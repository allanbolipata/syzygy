"""Standalone ACELA BAM-registry consumer (Shape A).

BAM_REGISTRY_TICKETS.md C4: a SEPARATE service from smile-listener,
consuming ACELA's bam-registry live feed (one message = one BAM, the
Java ``full()`` JSON schema) and POSTing each message to the app's
internal ingest endpoint — the same POST-to-``/v1/ingest/nats`` pattern
smile-listener uses, but on a different broker with different creds:

* broker: ACELA's JetStream bus (NOT our MDB_STREAM NATS), reached on
  the EXTERNAL docker network ``acela-bus`` ONLY;
* auth: user/password (ACELA differs from SMILE's cert setup);
* durable: ``syzygy``; subject env-configurable — dev/test
  ``ACELA_BAMS_TEST`` (default), prod ``ACELA_BAMS_ALL`` via the host
  environment.

Why not dual-homed (the Shape A decision, 2026-12-16): our stack names
its own broker ``nats``; a container on both networks would get
round-robin DNS across two brokers (split-brain). Because this service
sits on ``acela-bus`` only, it reaches the app through a
HOST-reachable address of the ingest endpoint (``SYZYGY_APP_URL``),
not the in-network ``app`` DNS name.

Delivery contract (ack policy):

* each message is POSTed as ``{"subject": <nats subject>, "payload":
  <decoded JSON>}`` with the ``X-NATS-Token`` shared secret;
* ack ONLY after a 2xx from the ingest endpoint;
* no ack on failure (5xx, transport error, undecodable body) — JetStream
  redelivers;
* a fetch ``TimeoutError`` is a normal idle cycle: continue the loop.

The app side routes the message by subject to ``handle_bam_registry``
(syzygy/nats_ingest.py): the app's own ``NATS_BAM_REGISTRY_SUBJECT``
setting must match the subject this consumer subscribes to (dev
``ACELA_BAMS_TEST``, prod ``ACELA_BAMS_ALL``).

Env contract (container side; see docker-compose.dev.yml for the
host-side mapping — the password is host-``.env``-only and never
appears in compose files, commits, or logs):

* ``NATS_URL``          required — the ACELA bus JetStream URL
* ``NATS_USER``         broker user (provisioned: ``syzygy-dev``)
* ``NATS_PASSWORD``     broker password (host .env only)
* ``NATS_SUBJECT``      subject to consume (default ``ACELA_BAMS_TEST``)
* ``BATCH_SIZE``        fetch batch (default 200; ACELA dev: one message
                        = one BAM, so batches are plain fetch sizes)
* ``SYZYGY_APP_URL``    required — host-reachable app URL
* ``SYZYGY_NATS_TOKEN`` X-NATS-Token shared secret (warn-only: the
                        ingest endpoint is fail-closed, so an unset
                        token means every POST is rejected and nothing
                        is ever acked)
* ``INBOX_PREFIX``      NATS inbox prefix (default ``_INBOX_syzygy`` —
                        the only one ACELA's ACL lets us subscribe)
"""
import asyncio
import json
import logging
import os
import signal
from dataclasses import dataclass
from typing import Any, Mapping, Optional

import httpx
import nats

logger = logging.getLogger("bam_consumer")

# JetStream durable on the ACELA bus (provisioned by ACELA, DECIDED
# 2026-12-16). Distinct from smile-listener's durables: different broker
# entirely, so the identical name cannot collide.
DURABLE = "syzygy"
# Default subject: the dev/test stream mirrors the prod schema; prod
# overrides via NATS_SUBJECT=ACELA_BAMS_ALL in the host environment.
DEFAULT_SUBJECT = "ACELA_BAMS_TEST"
# Inbox prefix ACELA's ACL lets us subscribe (nats/nats.conf: subscribe
# allow ["_INBOX_syzygy.>"]; the default _INBOX is DENIED — the 2026-12-22
# staging permissions violation). Mirrors ACELA's own per-user pattern
# (_INBOX_acela, _INBOX_fastapi).
DEFAULT_INBOX_PREFIX = "_INBOX_syzygy"
# Fetch batch default (env-tunable via BATCH_SIZE).
DEFAULT_BATCH_SIZE = 200
# Idle fetch timeout: a cycle that times out simply loops again (the
# card's contract: TimeoutError -> continue).
FETCH_TIMEOUT_S = 30.0
# Timeout for the ingest POST itself.
HTTP_TIMEOUT_S = 30.0
# App ingest endpoint (syzygy/routers/nats_ingest.py) — same POST
# target smile-listener uses.
INGEST_PATH = "/v1/ingest/nats"
# Backoff for NATS connect / pull-subscribe retries (mirrors
# listener/run.py: doubles per failure, capped).
RETRY_INITIAL_DELAY_S = 2.0
RETRY_MAX_DELAY_S = 60.0
# Pause after a failed fetch cycle before retrying (a fetch that raises
# anything but TimeoutError is a connection-level problem; short wait,
# then retry — the connection object self-heals via nats-py).
FETCH_RETRY_DELAY_S = 5.0


class ConfigError(RuntimeError):
    """Missing or invalid required environment configuration."""


@dataclass(frozen=True)
class ConsumerConfig:
    """Everything the consumer loop needs, read once at startup."""

    nats_url: str
    nats_user: str
    nats_password: str
    subject: str
    batch_size: int
    app_url: str
    token: str
    inbox_prefix: str = DEFAULT_INBOX_PREFIX


def settings_from_env(env: Optional[Mapping[str, str]] = None) -> ConsumerConfig:
    """Read the consumer config from the environment (or a mapping).

    NATS_URL and SYZYGY_APP_URL are required — without them the process
    cannot do anything, so it exits instead of spinning. Everything else
    has the contract's default.
    """
    env = os.environ if env is None else env
    nats_url = (env.get("NATS_URL") or "").strip()
    if not nats_url:
        raise ConfigError(
            "NATS_URL is required (the ACELA bus JetStream URL, e.g. "
            "nats://acela-nats-host:4222)"
        )
    app_url = (env.get("SYZYGY_APP_URL") or "").strip()
    if not app_url:
        raise ConfigError(
            "SYZYGY_APP_URL is required (a HOST-reachable URL of the app's "
            "ingest endpoint; this container is not on syzygy-dev)"
        )
    raw_batch = (env.get("BATCH_SIZE") or "").strip()
    if raw_batch:
        try:
            batch_size = int(raw_batch)
        except ValueError:
            raise ConfigError(f"BATCH_SIZE must be an integer, got {raw_batch!r}")
        if batch_size <= 0:
            raise ConfigError("BATCH_SIZE must be a positive integer")
    else:
        batch_size = DEFAULT_BATCH_SIZE
    # The password is used raw (never stripped, never logged); the rest
    # of the values are whitespace-trimmed.
    return ConsumerConfig(
        nats_url=nats_url,
        nats_user=(env.get("NATS_USER") or "").strip(),
        nats_password=env.get("NATS_PASSWORD") or "",
        subject=(env.get("NATS_SUBJECT") or "").strip() or DEFAULT_SUBJECT,
        batch_size=batch_size,
        app_url=app_url,
        token=env.get("SYZYGY_NATS_TOKEN") or "",
        inbox_prefix=(env.get("INBOX_PREFIX") or "").strip() or DEFAULT_INBOX_PREFIX,
    )


async def deliver(msg: Any, http: Any, app_url: str, token: str, stream: str) -> bool:
    """Deliver one NATS message to the app's ingest endpoint.

    Returns True ONLY on a 2xx response — the caller acks then. Every
    failure path (undecodable body, transport error, non-2xx) returns
    False WITHOUT acking, so JetStream redelivers (C4 contract). The
    message payload is never logged (PHI rule); only the subject and
    the endpoint URL are.

    The POSTed ``subject`` is the STREAM the consumer binds
    (``ACELA_BAMS_TEST``/``ACELA_BAMS_ALL``), NOT the per-message NATS
    subject (``acela.bamtest.<bam_id>``): the app dispatches on its
    configured ``NATS_BAM_REGISTRY_SUBJECT``, which names the stream —
    the per-message subject carries only the bam_id, already present in
    the payload (staging UAT 422, 2026-12-22).
    """
    try:
        payload = json.loads(msg.data)
    except (ValueError, TypeError):
        logger.error(
            "bam-consumer: message on %s is not valid JSON; not acking "
            "(redelivery; publisher-side bug)",
            msg.subject,
        )
        return False
    url = app_url.rstrip("/") + INGEST_PATH
    try:
        response = await http.post(
            url,
            json={"subject": stream, "payload": payload},
            headers={"X-NATS-Token": token},
        )
    except Exception:
        logger.exception(
            "bam-consumer: ingest POST to %s failed; not acking", url
        )
        return False
    if 200 <= response.status_code < 300:
        return True
    logger.warning(
        "bam-consumer: ingest returned HTTP %d; not acking (redelivery)",
        response.status_code,
    )
    return False


async def consume(
    sub: Any,
    http: Any,
    app_url: str,
    token: str,
    batch_size: int,
    shutdown: asyncio.Event,
    stream: str = DEFAULT_SUBJECT,
) -> None:
    """Fetch-and-deliver loop; returns when ``shutdown`` is set.

    Contract (BAM_REGISTRY_TICKETS.md C4): ack only after a 2xx; no ack
    on failure (JetStream redelivers); a fetch ``TimeoutError`` is a
    normal idle cycle — continue the loop. A fetch that raises anything
    else is a connection-level problem: log, pause briefly, retry.

    On shutdown mid-batch the remaining messages are left unacked, so
    JetStream redelivers them to the next run (at-least-once; the app's
    change_seq guard makes redelivery idempotent).
    """
    while not shutdown.is_set():
        try:
            msgs = await sub.fetch(batch=batch_size, timeout=FETCH_TIMEOUT_S)
        except asyncio.TimeoutError:
            # Idle cycle: nothing arrived within the fetch timeout.
            # Normal — loop again. (nats.errors.TimeoutError subclasses
            # asyncio.TimeoutError, so the real client's exception is
            # caught here too.)
            continue
        except Exception:
            logger.exception("bam-consumer: fetch failed; retrying")
            await _sleep_unless(shutdown, FETCH_RETRY_DELAY_S)
            continue
        for msg in msgs:
            if shutdown.is_set():
                # Leave the rest of the batch unacked -> redelivery.
                return
            if await deliver(msg, http, app_url, token, stream):
                await msg.ack()


async def connect_with_retry(cfg: ConsumerConfig) -> Any:
    """Connect to the ACELA bus, retrying with backoff until it works.

    Auth is user/password (NOT cert — ACELA differs from SMILE's setup).
    Unset user/password connect without auth (the broker rejects if it
    requires auth; nothing is ever sent unauthenticated on purpose).
    """
    delay = RETRY_INITIAL_DELAY_S
    while True:
        try:
            return await nats.connect(
                cfg.nats_url,
                user=cfg.nats_user or None,
                password=cfg.nats_password or None,
                # ACELA's ACL only lets this user subscribe its own
                # inbox prefix; the default _INBOX is a permissions
                # violation (nats/nats.conf, verified on staging
                # 2026-12-22).
                inbox_prefix=cfg.inbox_prefix.encode(),
            )
        except Exception as exc:
            # The exception text (which may name the server URL) is
            # logged; credentials never are — nats-py keeps them out of
            # its error messages, and nothing here formats them in.
            logger.warning(
                "bam-consumer: NATS connect failed (%s); retrying in %.0fs",
                exc,
                delay,
            )
            await asyncio.sleep(delay)
            delay = min(delay * 2, RETRY_MAX_DELAY_S)


async def pull_subscribe_with_retry(js: Any, stream: str, inbox_prefix: str) -> Any:
    """BIND to the durable ``syzygy`` on ``stream``, retrying with backoff.

    BIND, never pull_subscribe: ACELA's ACL forbids consumer creation and
    any JetStream API beyond INFO/NEXT/ACK for our durable
    (nats/nats.conf + nats/setup.sh — the durable is provisioned by
    ACELA's setup.sh on both ACELA_BAMS_ALL and ACELA_BAMS_TEST).
    ``pull_subscribe`` would attempt CREATE/STREAM.INFO calls that the
    broker denies, which is what wedged the consumer on staging
    2026-12-22.
    """
    delay = RETRY_INITIAL_DELAY_S
    while True:
        try:
            return await js.pull_subscribe_bind(
                DURABLE, stream, inbox_prefix=f"{inbox_prefix}.".encode()
            )
        except Exception:
            logger.warning(
                "bam-consumer: pull_subscribe_bind(%s) failed; retrying in %.0fs",
                stream,
                delay,
            )
            await asyncio.sleep(delay)
            delay = min(delay * 2, RETRY_MAX_DELAY_S)


async def _sleep_unless(shutdown: asyncio.Event, seconds: float) -> None:
    """Sleep ``seconds`` unless the shutdown event fires first."""
    try:
        await asyncio.wait_for(shutdown.wait(), timeout=seconds)
    except asyncio.TimeoutError:
        pass


def _install_signals(loop: asyncio.AbstractEventLoop, shutdown: asyncio.Event) -> None:
    """SIGINT/SIGTERM set the shutdown event (clean wind-down)."""
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, shutdown.set)


async def _run() -> None:
    cfg = settings_from_env()
    if not cfg.token:
        # The ingest endpoint is fail-closed: without a matching token
        # every POST is rejected (403), so nothing would ever be acked.
        logger.warning(
            "SYZYGY_NATS_TOKEN not set: the ingest endpoint (fail-closed) "
            "will reject every message this consumer sends"
        )
    shutdown = asyncio.Event()
    _install_signals(asyncio.get_running_loop(), shutdown)
    logger.info(
        "bam-consumer starting: subject=%s durable=%s batch=%d",
        cfg.subject,
        DURABLE,
        cfg.batch_size,
    )
    nc = await connect_with_retry(cfg)
    http = httpx.AsyncClient(timeout=HTTP_TIMEOUT_S)
    try:
        js = nc.jetstream()
        sub = await pull_subscribe_with_retry(js, cfg.subject, cfg.inbox_prefix)
        await consume(
            sub, http, cfg.app_url, cfg.token, cfg.batch_size, shutdown, cfg.subject
        )
    finally:
        await http.aclose()
        await nc.close()
    logger.info("bam-consumer stopped")


def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )
    try:
        asyncio.run(_run())
    except ConfigError as exc:
        logger.error("bam-consumer: %s", exc)
        raise SystemExit(2)


if __name__ == "__main__":
    main()