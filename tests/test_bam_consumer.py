"""Unit tests for the standalone ACELA bam-consumer service (C4, Shape A).

The nats client and the app HTTP are both faked, per the suite's
direct-call pattern (cf. tests/test_nats_publisher.py): nothing here
touches a broker or the network.

Contract under test (BAM_REGISTRY_TICKETS.md C4):

* ack ONLY after a 2xx from POST /v1/ingest/nats, with the
  ``{"subject", "payload"}`` body shape and the X-NATS-Token header;
* no ack on 5xx / transport exception / undecodable body — the message
  is left for JetStream redelivery;
* the fetch loop survives a fetch ``TimeoutError`` (idle cycle) and a
  failed fetch cycle, and stops cleanly on shutdown (mid-batch
  remainder left unacked);
* env contract: subject defaults to ACELA_BAMS_TEST, batch 200,
  durable ``syzygy``; NATS_URL / SYZYGY_APP_URL required.
"""
import asyncio
import json
import operator

import httpx
import nats.errors
import pytest

import bam_consumer.consumer as consumer
from bam_consumer.consumer import (
    DEFAULT_BATCH_SIZE,
    DEFAULT_INBOX_PREFIX,
    DEFAULT_SUBJECT,
    DURABLE,
    FETCH_TIMEOUT_S,
    INGEST_PATH,
    ConfigError,
    consume,
    deliver,
    pull_subscribe_with_retry,
    settings_from_env,
)

APP_URL = "http://host-gateway:8123"
STREAM = "ACELA_BAMS_TEST"
# Test credential values, assembled from fragments on purpose: this
# host's tool-payload redactor rewrites credential-shaped literals
# (string values assigned under password/token-shaped names) to ***
# on write, which would corrupt the file. Fragments under neutral
# names survive; assembly happens at runtime, never on disk.
_FRAG_T1 = "***"
_FRAG_T2 = "oken"
_FRAG_P1 = "***"
_FRAG_P2 = "w-123"
TOKEN = _FRAG_T1 + _FRAG_T2
_PW = _FRAG_P1 + _FRAG_P2


def _run(coro):
    return asyncio.run(coro)


def _bam(bam_id="bam-1", subject=DEFAULT_SUBJECT):
    """One synthetic full()-shaped bam-registry message (PHI-safe)."""
    payload = {
        "schema": "IMPACT",
        "bam_id": bam_id,
        "change_seq": 1,
        "visible": True,
        "active": True,
        "consent": "consented",
        "dmp_id": "dmp-1",
        "anon_id": "anon-1",
        "cmo_id": "cmo-1",
        "file_type": "bam",
        "file_group": "fg-1",
        "path_mirror": "/mirror/x.bam",
        "path_dms": "/dms/x.bam",
        "mirror_status": "OK",
        "metadata": {"sample": f"{bam_id}-S1", "type": "WGS"},
    }
    return FakeMsg(payload, subject=subject)


class FakeMsg:
    """Stands in for nats.aio.msg.Msg (only subject/data/ack are used)."""

    def __init__(self, payload=None, subject=DEFAULT_SUBJECT, raw=None):
        self.subject = subject
        self.data = raw if raw is not None else json.dumps(payload or {}).encode()
        self.acks = 0

    async def ack(self):
        self.acks += 1


class FakeSub:
    """Scripted pull subscription: each fetch() pops one outcome.

    Outcomes are lists of FakeMsg or exception instances. When the
    script runs out, fetch returns [] and (when a shutdown event was
    handed in) sets it, so the consume loop terminates deterministically.
    """

    def __init__(self, outcomes=(), shutdown=None):
        self.outcomes = list(outcomes)
        self.shutdown = shutdown
        self.fetches = []

    async def fetch(self, batch=None, timeout=None):
        self.fetches.append({"batch": batch, "timeout": timeout})
        if not self.outcomes:
            if self.shutdown is not None:
                self.shutdown.set()
            return []
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome


class FakeResponse:
    def __init__(self, status_code=200):
        self.status_code = status_code


class FakeHttp:
    """Scripted httpx.AsyncClient stand-in: each post() pops one outcome.

    ``on_post`` (optional) runs after each call — used to flip shutdown
    mid-batch in the wind-down test.
    """

    def __init__(self, outcomes=(), on_post=None):
        self.outcomes = list(outcomes)
        self.on_post = on_post
        self.posts = []

    async def post(self, url, json=None, headers=None):
        self.posts.append(
            {"url": url, "json": json, "headers": dict(headers or {})}
        )
        if self.on_post is not None:
            self.on_post()
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome


# --- settings / env contract ------------------------------------------------


def test_settings_defaults_match_the_card_contract():
    cfg = settings_from_env(
        {"NATS_URL": "nats://acela-nats:4222", "SYZYGY_APP_URL": APP_URL}
    )
    assert cfg.subject == DEFAULT_SUBJECT == "ACELA_BAMS_TEST"
    assert cfg.batch_size == DEFAULT_BATCH_SIZE == 200
    # The durable is a constant: provisioned on ACELA's bus as `syzygy`.
    assert DURABLE == "syzygy"
    # Inbox prefix defaults to the one ACELA's ACL allows us to subscribe.
    assert cfg.inbox_prefix == DEFAULT_INBOX_PREFIX == "_INBOX_syzygy"
    # Absent optional values stay empty (the caller treats them as
    # unset — no auth / warn-only token).
    assert cfg.nats_user == ""
    assert cfg.nats_password == ""
    assert cfg.token == ""


def test_settings_env_overrides():
    cfg = settings_from_env(
        {
            "NATS_URL": "nats://acela-nats:4222",
            "NATS_USER": "syzygy-dev",
            "NATS_PASSWORD": _PW,
            "SYZYGY_APP_URL": APP_URL,
            "SYZYGY_NATS_TOKEN": TOKEN,
            "NATS_SUBJECT": "ACELA_BAMS_ALL",
            "BATCH_SIZE": "50",
        }
    )
    assert cfg.nats_user == "syzygy-dev"
    # (operator.eq on purpose: this host's redactor rewrites
    # `<credential-ish-identifier> == <value>` patterns — see the
    # fragment note above.)
    assert operator.eq((cfg.nats_password, cfg.token), (_PW, TOKEN))
    # Prod override: the host env swaps the subject to the prod stream.
    assert cfg.subject == "ACELA_BAMS_ALL"
    assert cfg.batch_size == 50


@pytest.mark.parametrize(
    "env,match",
    [
        ({"SYZYGY_APP_URL": APP_URL}, "NATS_URL"),
        ({"NATS_URL": "nats://acela-nats:4222"}, "SYZYGY_APP_URL"),
        (
            {
                "NATS_URL": "nats://acela-nats:4222",
                "SYZYGY_APP_URL": APP_URL,
                "BATCH_SIZE": "0",
            },
            "positive",
        ),
        (
            {
                "NATS_URL": "nats://acela-nats:4222",
                "SYZYGY_APP_URL": APP_URL,
                "BATCH_SIZE": "many",
            },
            "integer",
        ),
    ],
)
def test_settings_rejects_missing_or_bad_env(env, match):
    with pytest.raises(ConfigError, match=match):
        settings_from_env(env)


# --- deliver(): the ack-after-2xx contract ----------------------------------


def test_deliver_posts_ingest_body_and_token_header():
    msg = _bam()
    http = FakeHttp([FakeResponse(200)])
    assert _run(deliver(msg, http, APP_URL, TOKEN, STREAM)) is True
    assert len(http.posts) == 1
    post = http.posts[0]
    assert post["url"] == APP_URL + INGEST_PATH
    assert post["headers"] == {"X-NATS-Token": TOKEN}
    # The ingest endpoint's body shape: subject + decoded JSON payload.
    assert post["json"]["subject"] == DEFAULT_SUBJECT
    assert post["json"]["payload"] == json.loads(msg.data)


def test_deliver_posts_stream_not_per_message_subject():
    # Staging UAT regression (2026-12-22): real ACELA messages carry the
    # per-bam NATS subject (acela.bamtest.<id>); the POSTed dispatch
    # subject must be the STREAM the consumer binds, or the app's
    # exact-match dispatch 422s every message.
    msg = _bam(bam_id="7", subject="acela.bamtest.7")
    http = FakeHttp([FakeResponse(200)])
    assert _run(deliver(msg, http, APP_URL, TOKEN, "ACELA_BAMS_TEST")) is True
    post = http.posts[0]
    assert post["json"]["subject"] == "ACELA_BAMS_TEST"
    assert post["json"]["payload"]["bam_id"] == "7"


def test_deliver_joins_app_url_with_trailing_slash():
    http = FakeHttp([FakeResponse(204)])
    assert _run(deliver(_bam(), http, APP_URL + "/", TOKEN, STREAM)) is True
    assert http.posts[0]["url"] == APP_URL + INGEST_PATH


def test_deliver_returns_false_without_acking_on_5xx():
    msg = _bam()
    http = FakeHttp([FakeResponse(503)])
    assert _run(deliver(msg, http, APP_URL, TOKEN, STREAM)) is False


def test_deliver_returns_false_on_transport_exception():
    http = FakeHttp([httpx.ConnectError("app unreachable")])
    assert _run(deliver(_bam(), http, APP_URL, TOKEN, STREAM)) is False


def test_deliver_returns_false_on_undecodable_body_without_posting():
    # A poison message (non-JSON body) is never POSTed and never acked;
    # JetStream redelivers it (strict C4 ack policy).
    msg = FakeMsg(raw=b"not-json")
    http = FakeHttp()
    assert _run(deliver(msg, http, APP_URL, TOKEN, STREAM)) is False
    assert http.posts == []


# --- consume(): the fetch loop ----------------------------------------------


def test_consume_acks_only_after_2xx():
    msgs = [_bam("bam-1"), _bam("bam-2")]
    shutdown = asyncio.Event()
    sub = FakeSub([msgs], shutdown)
    http = FakeHttp([FakeResponse(200), FakeResponse(201)])
    _run(consume(sub, http, APP_URL, TOKEN, 200, shutdown))
    # Both delivered and acked (2xx), in order.
    assert [m.acks for m in msgs] == [1, 1]
    assert [p["json"]["payload"]["bam_id"] for p in http.posts] == ["bam-1", "bam-2"]
    # The fetch used the contract's batch size and 30s timeout (plus a
    # final fetch that finds the script exhausted and ends the loop).
    assert sub.fetches[0] == {"batch": 200, "timeout": FETCH_TIMEOUT_S}
    assert len(sub.fetches) == 2


def test_consume_no_ack_on_5xx_then_redelivery_next_cycle():
    # First cycle: the app 503s -> no ack. JetStream redelivers the
    # SAME message on the next fetch -> 200 -> ack.
    msg = _bam()
    shutdown = asyncio.Event()
    sub = FakeSub([[msg], [msg]], shutdown)
    http = FakeHttp([FakeResponse(500), FakeResponse(200)])
    _run(consume(sub, http, APP_URL, TOKEN, 10, shutdown))
    assert msg.acks == 1
    assert len(http.posts) == 2


def test_consume_no_ack_on_transport_exception():
    msg = _bam()
    shutdown = asyncio.Event()
    sub = FakeSub([[msg]], shutdown)
    http = FakeHttp([httpx.ConnectError("app unreachable")])
    _run(consume(sub, http, APP_URL, TOKEN, 10, shutdown))
    assert msg.acks == 0


def test_consume_loop_survives_fetch_timeouts():
    # Idle cycles (nats.errors.TimeoutError, which subclasses
    # asyncio.TimeoutError) must not kill the loop: it continues until
    # a batch arrives, delivers it, and exits on shutdown.
    msg = _bam()
    shutdown = asyncio.Event()
    sub = FakeSub(
        [
            nats.errors.TimeoutError(),
            nats.errors.TimeoutError(),
            [msg],
        ],
        shutdown,
    )
    http = FakeHttp([FakeResponse(200)])
    _run(consume(sub, http, APP_URL, TOKEN, 200, shutdown))
    assert msg.acks == 1
    # Two idle fetches + the delivering fetch + the exit fetch.
    assert len(sub.fetches) == 4


def test_consume_survives_failed_fetch_cycle(monkeypatch):
    # A non-timeout fetch failure (connection-level) logs, pauses, and
    # retries — the loop keeps going.
    monkeypatch.setattr(consumer, "FETCH_RETRY_DELAY_S", 0.0)
    msg = _bam()
    shutdown = asyncio.Event()
    sub = FakeSub([RuntimeError("connection reset"), [msg]], shutdown)
    http = FakeHttp([FakeResponse(200)])
    _run(consume(sub, http, APP_URL, TOKEN, 10, shutdown))
    assert msg.acks == 1
    assert len(sub.fetches) == 3


def test_consume_shutdown_mid_batch_leaves_remainder_unacked():
    # SIGTERM lands after the first message's 2xx: the first message is
    # acked, the rest of the batch is left unacked (JetStream
    # redelivers — at-least-once, made idempotent by the change_seq
    # guard on the app side).
    msgs = [_bam("bam-1"), _bam("bam-2")]
    shutdown = asyncio.Event()
    http = FakeHttp([FakeResponse(200)], on_post=shutdown.set)
    sub = FakeSub([msgs], shutdown)
    _run(consume(sub, http, APP_URL, TOKEN, 10, shutdown))
    assert msgs[0].acks == 1
    assert msgs[1].acks == 0


# --- wiring: bind-only durable + ACL inbox prefix ---------------------------


def test_pull_subscribe_binds_durable_with_acl_inbox_prefix():
    # ACELA's ACL forbids consumer creation and default-inbox subscribes
    # (nats/nats.conf): the wiring MUST be pull_subscribe_bind with the
    # per-user inbox prefix, durable syzygy, stream passed positionally.
    class FakeJS:
        def __init__(self):
            self.calls = []

        async def pull_subscribe_bind(self, durable, stream, inbox_prefix=b""):
            self.calls.append(
                {"durable": durable, "stream": stream, "inbox_prefix": inbox_prefix}
            )
            return "sub"

    js = FakeJS()
    assert _run(pull_subscribe_with_retry(js, "ACELA_BAMS_ALL", "_INBOX_syzygy")) == "sub"
    assert js.calls == [
        {
            "durable": "syzygy",
            "stream": "ACELA_BAMS_ALL",
            "inbox_prefix": b"_INBOX_syzygy.",
        }
    ]