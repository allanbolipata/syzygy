"""One-time ACELA DMP import: ACELA Postgres -> syzygy ingest endpoint.

Reads one JSON envelope per row from ACELA's Postgres and POSTs each to
syzygy's internal NATS ingest endpoint (subject: dmp-gateway dmp-sample),
which is the SAME path the live dmp-gateway uses — so translation
(dmp_translator), patient__dmp imputation, additional_metadata merge,
file_group tagging and upsert semantics all apply identically.

Upserts are idempotent (keyed on Sample.primary_id == the DMP ``sample``
value) and partial-safe: re-running after a fix only updates what changed.

SECURITY / PHI: rows are real patient records. This script never logs
payload contents — only sample ids are never printed either; counts and
error categories only. Keep the SQL file and any row dumps inside the
trusted network; never paste payloads into chat, issues, or commits.

Usage
-----
    export ACELA_PG_DSN='postgresql://user:***@acela-host:5432/acela'
    export SYZYGY_APP_URL='http://staging-host:8123'
    export SYZYGY_NATS_TOKEN='***'
    python scripts/import_acela_dmp.py --sql acela_dmp.sql [--dry-run] [--limit N]

The SQL file must return exactly ONE column per row: a JSON text value
shaped as the ACELA envelope (preferred) or a flat DMP record:

    {"path": "/…/x.bam",
     "metadata": {"sample": "P-0001234-N01-IM6", "type": "T", …},
     "pathChecks": {"mirror": {"status": "OK", …}}}

Required metadata keys: ``sample`` (non-empty str) and ``type`` ("T"/"N").
Everything else maps per syzygy/dmp_translator.py (single source of truth).
"""
import argparse
import json
import os
import sys
import time

import httpx
import psycopg2
import psycopg2.extras

SUBJECT = os.environ.get(
    "SYZYGY_DMP_SUBJECT", "MDB_STREAM.server.dmp-gateway.dmp-sample"
)
INGEST_PATH = "/v1/ingest/nats"
BATCH_LOG_EVERY = 1000


def validate_envelope(obj) -> str | None:
    """Return an error string for a payload that cannot create a row."""
    if not isinstance(obj, dict):
        return "not a JSON object"
    meta = obj["metadata"] if isinstance(obj.get("metadata"), dict) else obj
    sid = meta.get("sample")
    if not isinstance(sid, str) or not sid.strip():
        return "missing 'sample'"
    if meta.get("type") not in ("T", "N"):
        return f"bad/missing 'type' ({meta.get('type')!r})"
    return None


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--sql", required=True, help="path to SQL file (one JSON column per row)")
    ap.add_argument("--dry-run", action="store_true",
                    help="fetch + validate rows, do NOT POST")
    ap.add_argument("--limit", type=int, default=0, help="cap rows (smoke test)")
    args = ap.parse_args()

    dsn = os.environ["ACELA_PG_DSN"]
    app_url = os.environ["SYZYGY_APP_URL"].rstrip("/")
    token = os.environ["SYZYGY_NATS_TOKEN"]
    url = app_url + INGEST_PATH
    headers = {"X-NATS-Token": token}

    with open(args.sql) as fh:
        query = fh.read()

    t0 = time.time()
    created = updated = errored = skipped = 0
    conn = psycopg2.connect(dsn)
    cur = conn.name_cursor("acela_dmp")  # server-side cursor: streams, no RAM blowup
    cur.execute(query)

    client = httpx.Client(timeout=30.0)
    n = 0
    for (raw,) in cur:
        n += 1
        if args.limit and n > args.limit:
            n -= 1
            break
        try:
            payload = raw if isinstance(raw, dict) else json.loads(raw)
        except (TypeError, json.JSONDecodeError):
            errored += 1
            continue
        bad = validate_envelope(payload)
        if bad:
            # category only — never log payload contents (PHI)
            errored += 1
            if errored <= 20:
                print(f"row {n}: invalid: {bad}", file=sys.stderr)
            continue
        if args.dry_run:
            continue
        resp = client.post(url, json={"subject": SUBJECT, "payload": payload},
                           headers=headers)
        if resp.status_code >= 400:
            errored += 1
            if errored <= 20:
                print(f"row {n}: HTTP {resp.status_code}: {resp.text[:200]}",
                      file=sys.stderr)
            continue
        action = (resp.json().get("summary") or {}).get("action")
        if action == "created":
            created += 1
        elif action == "updated":
            updated += 1
        else:
            skipped += 1
        if n % BATCH_LOG_EVERY == 0:
            print(f"{n} rows processed "
                  f"(created={created} updated={updated} errored={errored}) "
                  f"in {time.time()-t0:.0f}s")
    client.close()
    conn.close()

    mode = "DRY-RUN" if args.dry_run else "LIVE"
    print(f"[{mode}] rows={n} created={created} updated={updated} "
          f"errored={errored} other={skipped} in {time.time()-t0:.0f}s")
    return 1 if errored else 0


if __name__ == "__main__":
    sys.exit(main())