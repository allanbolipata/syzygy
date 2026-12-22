# Syzygy — Sample Pairing Service

FastAPI + SQLAlchemy 2 service that pairs tumor and normal samples per
patient using pluggable pairing logic. The `argos` strategy (used by
the seeded ARGOS logic, which also serves IMPACT data via name alias)
is aligned with beagle's ARGOS v2.3.0 pairing logic (run-mode buckets
and a pooled-normal tier); the `tempo` strategy (seeded TEMPO logic,
which also serves CHRONOS data via name alias) is aligned with
beagle's tempo_patient.py (historical-pairing tier first, then
patient-wide bait/run-mode matching); and the `default` strategy
(seed: ACCESS) pairs by request first, then within the patient.

## Setup

    python -m venv .venv && . .venv/bin/activate
    pip install -r requirements.txt        # runtime
    pip install -r requirements-dev.txt    # runtime + test tooling

`requirements-dev.txt` includes the runtime requirements plus test
tooling (pytest, testcontainers). The Docker image installs only
`requirements.txt` (runtime deps).

Configuration comes from environment variables or a local `.env` file
(gitignored; see `Settings` in `syzygy/database.py`):

- `DATABASE_URL` — SQLAlchemy database URL
  (default `postgresql+psycopg2://postgres:postgres@localhost:5432/postgres`)
- `DEFAULT_PAIRING_LOGIC_NAME` — optional pairing logic applied
  automatically when samples are created

## Repository layout

    conftest.py                     pytest bootstrap (stays at the root)
    syzygy/                         the app package
      main.py                       FastAPI assembly (uvicorn target: syzygy.main:app)
      database.py models.py schemas.py auth.py …  core app modules
      cohort/                       cohort trio (request/report schemas, CRF, validation)
      routers/                      /v1 endpoint routers
      data/                         vendored data files — the cohort JSON schemas;
                                    data-only, never importable code (chosen over a
                                    schemas/ dir to end the old schemas.py name clash)
    scripts/ static/ docs/ tests/  repo tools, web UI, docs, test suite (not packaged)
    listener/                       standalone smile-listener service: its own image
                                    and build context ./listener, NOT part of the package
    bam_consumer/                   standalone ACELA BAM-registry consumer (Shape A,
                                    C4): its own image + build context ./bam_consumer;
                                    dev compose only, external `acela-bus` network
    requirements*.txt Dockerfile docker-compose*.yml   packaging/config at the root

Run targets follow the package: `uvicorn main:app` became
`uvicorn syzygy.main:app` (Dockerfile CMD and compose dev command included).

## Running

    uvicorn syzygy.main:app --reload

At startup the app creates any missing tables and seeds, idempotently:
the default pairing logics (`ARGOS` → `argos`, `TEMPO` → `tempo`,
`ACCESS` → `default`), pooled-machine reference rows for the `argos`
pooled tier (`pairing_strategies.seed_pooled_machines`), and bait-set →
primary pairing logic assignments (`bait_sets.seed_bait_sets`; explicit
lists of known TEMPO and ACCESS bait sets). `syzygy/models.py` defines the
complete schema; `create_all` builds it for new databases and never
alters existing tables.

## Setting up on a new machine

Self-contained walkthrough from a fresh checkout to a working app.
Prerequisites: Docker (engine + Compose plugin v2 — Docker Desktop on
macOS/Windows, or the CLI on Linux) and Python 3.11+.

### Quickstart: local dev with dummy data

The fastest path to a running app with fixture data — no Keycloak client
setup, no user allow-list. It seeds all five pairing logics (ACCESS, ARGOS,
TEMPO, DMP, HARMONY) with synthetic samples and (optionally) replays the dev
NATS fixtures through the real ingest chain, using the *Keycloak-free local
login* (a static dev token; see the Authentication (Keycloak) section). Same
prerequisites as the section above: Docker/Podman + Compose for the NATS
step, Python 3.11+ for the app and the seed/mock scripts.

1. Clone and configure. `.env.example` already sets every dev value this path
   needs (`DATABASE_URL` on `127.0.0.1:5435`, `DEV_AUTH_TOKEN`,
   `DEFAULT_PAIRING_LOGIC_NAME=ARGOS`, `CRF_OUTPUT_DIR=./crf_output_dev`,
   `NATS_INGEST_TOKEN`), so no further `.env` edits are required:

       git clone git@github.com:allanbolipata/syzygy.git
       cd syzygy
       cp .env.example .env

   (For a zero-Docker seed-only session, set `DATABASE_URL` to the SQLite
   default and skip steps 2 and 5.)

2. Start the dev stack. The in-container `app` (port 8123, *not* published)
   is the `smile-listener`'s NATS ingest target, so it stays up for step 5;
   Keycloak is not started (this path uses dev-token login):

       docker compose -f docker-compose.yml -f docker-compose.dev.yml \
           up -d db nats nats-init app smile-listener

   (`podman compose ...` on Podman hosts — if the first `up` appears to
   stall silently during image pulls, that is `podman-compose`'s built-in
   pull: interrupt it, `podman pull postgres:17 nats:2.15.2` manually, and
   re-run the same `up`.) The first run builds the app image
   and creates the shared `syzygy-dev` network plus the `syzygy_db_data`
   named volume, where all local data persists. Both the container app
   (`db:5432`) and the host-side uvicorn (`127.0.0.1:5435`) point at the same
   dev Postgres, so ingested and seeded data both appear in the host UI. Once
   `nats-init` has finished, `curl http://127.0.0.1:8222/jsz` reports
   `"streams": 1` (the `MDB_STREAM` stream the fixtures publish to).

3. Run the app on the host and sign in with the dev token (no Keycloak
   round trip, no allow-list row — see *Keycloak-free local login*):

       python3 -m venv .venv && source .venv/bin/activate
       pip install -r requirements.txt
       uvicorn syzygy.main:app --reload

   Open <http://localhost:8000/login> and click *Sign in (local dev admin)*.
   The token (`dev-syzygy-token`) is also accepted as `Authorization: Bearer
   dev-syzygy-token` for API scripts.

4. Seed the fixture data — all five pairing logics with synthetic samples,
   creating real `pairing_table` rows through the app's own per-tumor trigger.
   Idempotent (safe to re-run); it prints a per-logic summary (OK/MISMATCH)
   and totals. To wipe the seeded fixtures first, add `--reset`:

       python scripts/seed_dev_data.py

   If you are reusing an existing `syzygy_db_data` volume after pulling
   newer code, bring the schema up to date first — `create_all` only
   builds *new* tables and never ALTERs existing ones, so a stale volume
   fails the seed with `column ... does not exist`:

       python scripts/alembic_bootstrap.py   # idempotent; stamps + upgrades to head

5. (Optional) Replay the dev NATS fixtures through the real ingest chain
   (NATS → `smile-listener` → `POST /v1/ingest/nats`). Publishes all eight
   payloads in `tests/fixtures/nats/dev/` in a deterministic ingest order
   (new-requests → sample-update → request-update → dmp-sample →
   cohort-validate), one per second; `--dry-run` prints the plan without
   connecting to NATS:

       python scripts/mock_smile.py pub-dir tests/fixtures/nats/dev

**Expected state.** Step 4's summary is the ground truth for the seeded set
(it reports **25 samples, 10 pairing rows, 3 unmatched tumors**, all `OK`);
step 5 adds the `991xx` ingested fixtures. Per pairing logic:

| Logic | Fixture | Pairs? | Why |
|---|---|---|---|
| ACCESS | C-DEV001 (tumor + normal, one request) | 1 row | patient/panel/bait hard keys match — same-request tier |
| ACCESS | C-DEV002 (tumor's own request has no normal) | 1 row | other-request cascade finds a matching normal from another request |
| ACCESS | C-DEV003 (bait v2 tumor vs bait v1 normal) | no pair | bait-set version mismatch (v2 vs v1) — the FFPE/frozen split is only the visible annotation |
| ACCESS | 99102 (ingested tumor + normal) | 1 row | one request's tumor + normal → request-first tier |
| ARGOS | C-DEV010 (NovaSeq 6000 + FFPE) | 1 row | run-mode bucket + preservation match (patient tier) |
| ARGOS | C-DEV011 (HiSeq tumor vs NovaSeq normal) | no pair | run-mode **family** mismatch (hiseq vs novaseq), rejected by both the patient tier and the pooled tier. (A fine-bucket `novaseq_x` vs `novaseq` split *would* be rescued by the pooled tier, so the seeder uses a family mismatch for a deterministic unmatched case.) |
| ARGOS | C-DEV012 (NovaSeq 6000 tumor, pooled `diana` normal) | 1 row | rescued by the pooled tier (no same-patient normal); `diana` resolves to the novaseq family |
| ARGOS | 99101 (ingested) | 1 row | same run mode + preservation + bait set → automatic pairing |
| TEMPO | C-DEV020 (NovaSeq X 1000 vs NovaSeq 6000) | 1 row | different fine run modes skip the run-mode tier → the **coarse exome bucket** pairs them |
| TEMPO | C-DEV021 (HiSeq vs NovaSeq) | no pair | coarse run-mode mismatch (hiseq vs novaseq) |
| TEMPO | 99103 (ingested) | 1 row | NovaSeq X 1000 vs NovaSeq 6000 → coarse (exome) bucket |
| DMP | P-00DEV01 (same pool `POOL-A1`) | 1 row | tier-1 same-pool |
| DMP | P-00DEV02 (diff pool, same `IM_ver`) | 1 row | tier-2 same-`IM_ver` rescue |
| DMP | P-00DEV03 (two same-pool normals) | 2 rows | fan-out: the tumor pairs with both same-pool normals |
| DMP | P-00DEV09 (ingested tumor + normal, pool `poolDEV9`) | none at ingest | DMP pairing is reference-alignment-driven, not ingest-triggered — run the DMP pairing trigger to pair them |
| HARMONY | P-00HARM01 | 1 row | one DMP-shaped pair under the HARMONY logic |

The ingested `99102` sample-update flips `99102_2` from Normal→Tumor (a
known no-op — 99102 then has no Normal left, so no new pairing row); the
`99101` request-update re-imports metadata with no pairing change; and
`dev_cohort_validate` round-trips on the cohort subjects (validation only —
no samples or pairs).

**Where to look in the UI** (`/ui`): the **Samples** tab (search the
`C-DEVxx` / `DEV-xxx` ids, or filter `file_group=dev-fixture` for the seeded
set; the `991xx` ids are the ingested ones), the **Pair report** tab (pick a
logic to list its current pairs and export CSV/TSV), and **Matches &
overrides** (a sample's current match plus per-logic potential matches, with
cascade tier and mismatch reasons). Seeded DMP/HARMONY patients carry a
synthetic CMO bridge (`C-DEV030`–`C-DEV032`, `C-DEV040`), so their Pair
Report patient links navigate into the Patients tab; the ingested
`P-00DEV9` deliberately has no bridge, so its link shows the no-match
info banner instead.

**Reset / full wipe:**

       python scripts/seed_dev_data.py --reset
       docker compose -f docker-compose.yml -f docker-compose.dev.yml down -v

`--reset` removes the seeded `dev-fixture` samples and their pairing rows
(the ingested `991xx` fixtures survive it); `down -v` is the full clean slate
(deletes the dev Postgres and Keycloak data volumes).

If the `db` container instead dies with `FATAL: database files are
incompatible with server`, the `syzygy_db_data` volume was initialized by an
older Postgres major version than the current image (major versions do not
share on-disk formats, and the entrypoint skips initialization on a
non-empty volume). Dev data is disposable: `down -v`, `up` again (the volume
re-initializes on the next start), and re-seed.

### Full local environment (app + database + Keycloak)

1. Clone and configure:

       git clone git@github.com:allanbolipata/syzygy.git
       cd syzygy
       cp .env.example .env

2. Start the dev stack (app on **8000**, syzygy Postgres on
   **5435** — the default 5432 is commonly owned by the host's own
   Postgres — and dev Keycloak on **8080** with its own Postgres):

       docker compose -f docker-compose.yml -f docker-compose.dev.yml up -d

   The first run builds the app image and creates the shared
   `syzygy-dev` network plus two named volumes (`syzygy_db_data`,
   `syzygy_keycloak_db_data`). **That is where all local data
   persists** — `down`/`up` cycles keep it; only `down -v` wipes it.

3. One-time Keycloak setup at <http://localhost:8080> (**master**
   realm, `admin`/`admin`): create the confidential client `syzygy`
   with redirect URI `http://localhost:8000/auth/callback` and web
   origin `http://localhost:8000`; copy its client secret into
   `.env` (`KEYCLOAK_CLIENT_SECRET`); create your user. Then
   **log out of Keycloak** (http://localhost:8080/realms/master/account)
   — the browser otherwise keeps the `admin` session, and app logins
   silently re-authenticate as admin (no email → `403 User not
   allowed`) without ever showing the login form.

4. Run the app **on the host**, not in the compose `app` container
   (the token's `iss` claim must equal the browser-side Keycloak
   URL, which the container cannot use — see Authentication below):

       python3 -m venv .venv && source .venv/bin/activate
       pip install -r requirements.txt
       docker compose -f docker-compose.yml -f docker-compose.dev.yml stop app
       uvicorn syzygy.main:app --reload

5. Allow-list your user and log in:

       python scripts/manage_allowed_users.py add --email you@example.com
       # then open http://localhost:8000/ui

   To run the test suite: `pip install -r requirements-dev.txt` then
   `pytest tests/` (it spins up its own Postgres via testcontainers,
   independent of the compose DB).

### Against an existing Postgres (no local database)

Per the Running section, the app builds the schema on startup
(`create_all`) and seeds idempotently — **an empty database is fine**.
An *existing* database needs the schema brought up to head once:
`python scripts/alembic_bootstrap.py` (see *Schema migrations*). The connecting role just needs `CREATE` privilege
on the database. Point `DATABASE_URL` at it:

    DATABASE_URL=postgresql+psycopg2://user:pass@db-host:5432/dbname \
    KEYCLOAK_URL=... KEYCLOAK_CLIENT_SECRET=*** \
    docker compose -f docker-compose.yml up -d

The same command is the production deployment shape when the
deployment's database is external: point `DATABASE_URL` at it and the
bundled `db` service starts unused (to remove it entirely, delete the
`db` service and the `app`'s `depends_on` from `docker-compose.yml` and
the `db` override from `docker-compose.dev.yml`). For *local
development* against an existing database, set `DATABASE_URL` in the
dev override instead. The dev Keycloak always comes from the override
file.

## Docker compose

The deployment is split into a base file and a local-development
override:

| File | Services | Role |
|------|----------|------|
| `docker-compose.yml` | `app` (**8000**), `db` (app Postgres, not published on the host) | **Production base.** App plus its bundled Postgres — data on the host via the `PG_DATA_DIR` bind mount (named volume `db_data` when unset). Wires the app to an external Keycloak (`KEYCLOAK_URL`, `KEYCLOAK_REALM`, `KEYCLOAK_CLIENT_ID`, `KEYCLOAK_CLIENT_SECRET`). |
| `docker-compose.dev.yml` | adapts `db` (dev credentials, published on **5435**); adds `keycloak` (**8080**), `keycloak-db` (Keycloak's own Postgres, not published on the host), `nats`, `nats-init`, `smile-listener`, and the standalone `bam-consumer` (external `acela-bus` network only — see [ACELA BAM-registry consumer](#acela-bam-registry-consumer-bam-consumer)) | **Local development override.** Layered on the base: adapts the bundled `db` for dev, adds the dev-only services, and overrides the app's env with dev values. |

Both files declare the project name `syzygy`. Local development layers
both files and pins its services to the shared `syzygy-dev` network;
production runs the base file alone on its default network.

**Local development:**

    docker compose -f docker-compose.yml -f docker-compose.dev.yml up -d

Tear down (add `-v` to also delete the dev Postgres data volumes):

    docker compose -f docker-compose.yml -f docker-compose.dev.yml down

**Production:** run the base file alone. The app's Postgres is bundled
(`db`); put its data on the host by setting `PG_DATA_DIR` (and
`chown -R 999:999` that directory on a Linux host), and set the
required variables on the command line (shell environment wins over
any `.env` in this directory):

    PG_DATA_DIR=/var/lib/postgres/syzygy/app \
    POSTGRES_PASSWORD='change-me-strong-password' \
    DATABASE_URL=postgresql+psycopg2://syzygy:change-me-strong-password@db:5432/syzygy \
    KEYCLOAK_URL=https://keycloak.example.org \
    KEYCLOAK_CLIENT_SECRET=*** \
    docker compose -f docker-compose.yml up -d

Point `KEYCLOAK_URL` at the externally managed org Keycloak. To use an
external database instead of the bundled one, point `DATABASE_URL` at
it (the bundled `db` then starts unused). Every value in the base
file's `app` and `db` environment is overridable, so deployment-
specific values can be injected the same way without editing the
compose files.

**Staging (this branch):** identical shape, two differences — the app
is published on host port **1337** (`1337:8000`; in-network services
still reach it at `app:8000`), and the listener uses **test durables**
(`syzygy-staging` / `syzygy-tmp-staging`) so it can never share
beagle's prod durables. Copy `staging.env.example` to `.env` on the
staging host and fill it in. Until the gateway team provisions
staging-scoped NATS subjects, bring the stack up without the listener:

    docker compose up -d db app

### Pointing Postgres at a database

The app's Postgres (`db` in the base file) stores its data in
`/var/lib/postgresql/data` inside the container. Three ways to point
that at a database (the dev Keycloak's own Postgres, `keycloak-db`,
always uses its own named volume `keycloak_db_data`):

1. **A directory on the host (bind mount — the production default).**
   Set `PG_DATA_DIR` to a host path; the base file mounts it as
   `- ${PG_DATA_DIR:-db_data}:/var/lib/postgresql/data`. The directory
   may be empty (Postgres initializes it on first start) or already
   hold a cluster built by a compatible PostgreSQL (the container
   adopts it as-is). The cluster data is written as the `postgres`
   user (uid 999): on a Linux host, chown the directory first
   (`chown -R 999:999 <dir>` as root) so the container's entrypoint
   does not have to re-chown it. On macOS (Docker Desktop), bind
   mounts to the data directory do not work: the VM mount rejects
   `chown` and macOS will not chown to uid 999 without root, so the
   entrypoint aborts with `chown: Permission denied` — leave
   `PG_DATA_DIR` unset there (the dev default) to use the named
   volume. Point at most one stack at a given directory.
2. **Named volume (the dev default).** Leave `PG_DATA_DIR` unset and
   the mount resolves to the named volume `db_data` (declared at the
   bottom of both compose files). Docker/Podman keeps the volume
   outside the repo and it survives container recreation; `docker
   compose down -v` deletes it. This is what the dev stack uses
   (including on macOS, where bind mounts fail).
3. **An existing database, no compose Postgres.** Point
   `DATABASE_URL` anywhere: a host Postgres, a managed cluster, or
   another container. The bundled `db` service then starts but is
   unused — to disable it entirely, remove the `db` service (and the
   `app` service's `depends_on` on it) from `docker-compose.yml` and
   the `db` override from `docker-compose.dev.yml`. If the external
   database's container sits on `syzygy-dev`, reference it by its
   service or container name in the URL.

## Schema migrations

Schema changes are managed with [Alembic](https://alembic.sqlalchemy.org/):
an ordered chain of revisions under `alembic/` plus an `alembic_version`
table recording which ones a given database has. The URL is not
hard-coded — `alembic/env.py` reads the same `DATABASE_URL` the app
uses (`.env` / `syzygy.database.settings`); set `ALEMBIC_DATABASE_URL`
for a one-off run against a different database. The chain starts at
`0001_baseline`, a hand-written snapshot of the full current schema
(`create_all` output plus the four DMP `GENERATED ... STORED` key
columns, which autogenerate cannot express), and continues at
`0002_patient_columns`, `0003_consent` and
`0004_dmp_generated_columns` — the hand-written Alembic twins of the
legacy migrate scripts (ticket A2), each guarded so it is a no-op when
the change is already present. `migrate_logic_names.py` deliberately
has no revision: it is a pure data migration (row renames in
`pairing_logic`), not a schema change (see its docstring).

**A new schema change:**

    alembic revision -m "add the widget column"
    # hand-review the generated revision before running it — autogenerate
    # does NOT understand the DMP generated columns, so every revision is
    # reviewed by hand (and those four columns are always hand-written).
    alembic upgrade head

**Bringing a database under Alembic** (existing or fresh):

    python scripts/alembic_bootstrap.py

On an existing database it spot-checks the schema via `information_schema`
and **stamps** `0001_baseline` (the baseline is never *run* against a
live database), then runs `alembic upgrade head` so the later
revisions apply only what is missing (on a fully migrated legacy
database each of them is a guarded no-op, so the database simply lands
at head); on a fresh database it runs `alembic upgrade head`
straightaway. Idempotent — a second run changes nothing. If the
baseline spot-check refuses with *missing samples.dmp_*_key*, the
database predates even the legacy migrate scripts — run
`python scripts/migrate_dmp_generated_columns.py` once, then re-run
the bootstrap. The app still
runs `Base.metadata.create_all` at startup (it only builds *new*
tables; it never ALTERs existing ones) and the startup drift check
(`syzygy/schema_check.py`) still warns about missing columns.

**Legacy databases (pre-Alembic):** the original migration scripts in
`scripts/migrate_*.py` are now **legacy shims** — each has an
equivalent Alembic revision, and the scripts remain functional for one
release cycle so existing pre-Alembic databases keep their established
update path:

    python scripts/migrate_patient_columns.py        # equivalent Alembic revision: 0002_patient_columns
    python scripts/migrate_consent_column.py         # equivalent Alembic revision: 0003_consent
    python scripts/migrate_dmp_generated_columns.py  # equivalent Alembic revision: 0004_dmp_generated_columns
    python scripts/migrate_logic_names.py            # no revision — pure data migration (row renames), see its docstring

Each script self-checks `information_schema` before touching anything,
so running any of them — in any order, any number of times — against
any database is safe. `Base.metadata.create_all` only builds *new*
tables; it never ALTERs existing ones, so **after pulling a new
version against an existing database, run the migration scripts** (each
uses the app's configured `DATABASE_URL`, or pass one as an argument):

Against a containerized deployment the container already has the scripts
and the right `DATABASE_URL`:

    docker exec syzygy-app python scripts/migrate_dmp_generated_columns.py

The app also checks for known missing columns at every startup and logs
one `schema drift: <table>.<column> is missing — run scripts/<script>`
WARNING per gap (see `syzygy/schema_check.py`); a quiet boot log means
the database is current.

**Contributing rule:** when you add a new `scripts/migrate_*.py` that
adds a column, add the corresponding `(table, column) -> script` line to
`SCHEMA_REQUIREMENTS` in `syzygy/schema_check.py` — the startup check
and its tests only know about what is listed there.

## Mocking the production SMILE flow (dev NATS)

In production the app does **not** connect to NATS. SMILE publishes
`cmo-new-request`, `cmo-sample-update` and `cmo-request-update`
messages onto the `MDB_STREAM` JetStream stream, and a standalone
**smile-listener** service — a standalone `listener/` service that
pip-installs the upstream [mskcc/smile-client](https://github.com/mskcc/smile-client)
package (pinned to a commit in `listener/Dockerfile`; no vendored copy in
the repo), running as the `smile-listener` compose service — consumes
them and POSTs each message to the app's internal `POST /v1/ingest/nats`
endpoint. The endpoint is fail-closed: it rejects every request (403)
unless `NATS_INGEST_TOKEN` is set, and the listener must send the same
value as its `SYZYGY_NATS_TOKEN` (the dev compose sets both to the same
dev value). For local work, `scripts/mock_smile.py` stands in for SMILE.

**1. Bring up the full stack** (this Mac has no Docker — Podman):

    podman compose -f docker-compose.yml -f docker-compose.dev.yml up -d

Services: `app` (in-container ingest target on :8123, not published to
the host), `db` (:5435), `keycloak` (:8080), `keycloak-db`, `nats`
(:4222 client / :8222 monitor), one-shot `nats-init` (creates the
`MDB_STREAM` stream), and `smile-listener`. Verify: `curl
http://127.0.0.1:8000/health` (the host-side app), `curl
http://127.0.0.1:8080/health/ready`, and `curl http://127.0.0.1:8222/jsz`
(the JetStream summary — `streams: 1` once `MDB_STREAM` is created).

**2. Log in through dev Keycloak** — open
`http://127.0.0.1:8000/login` in a browser (realm `master`; the one-time
client/user setup and the allow-listed user are described in the
[Authentication (Keycloak)](#authentication-keycloak) section). Browser
login runs against the host-side uvicorn process, not the container app.

**3. Publish the vendored fixtures** in this order:

    python scripts/mock_smile.py pub new-request   tests/fixtures/nats/99908_C_new_request.json
    python scripts/mock_smile.py pub update-sample tests/fixtures/nats/99908_C_1_update_sample.json
    python scripts/mock_smile.py pub request-update tests/fixtures/nats/99990_D_request_update.json

**Expected state** (verify against `127.0.0.1:5435`, user `app`):

- the 5 samples of request `99908_C` are registered with
  `file_group = 'SMILE'`; each carries
  `additional_metadata["requestMetadata"]` (parsed from `requestJson`)
  and `["requestStatus"]`;
- `99908_C_1` ends up `TUMOR` (the update flips it) with its
  `sampleMetadataList` preserved; its `Frozen` + `Tissue`
  preservation/origin combination is unresolvable, so it stays unpaired
  by design;
- `99990_D_2` has no registered samples, so the request-update is
  reported missing (WARN in the app log) and changes nothing. If the
  dev DB already holds `99990_D_2` samples from an earlier populate,
  they are updated in place instead.

**Proving the auto-pairing path:** the fixtures alone complete no
pairing. `scripts/e2e_nats.py` therefore also publishes one synthetic
`new-request` whose single TUMOR mirrors an existing pairable NORMAL
(patient, gene panel, bait set, run mode and preservation copied from
it) and asserts the resulting `pairing_table` row has
`trigger_type = 'automatic'`.

**4. Re-runnable automation** (assumes the stack is already up):

    python scripts/e2e_nats.py

It idempotently re-publishes the three fixtures, re-runs every assertion
above, proves the auto-pairing path and exits 0/1 with a printed
summary. The matching integration test is `tests/test_nats_e2e.py`
(skips only when the NATS server or the dev DB is genuinely
unreachable).

## ACELA BAM-registry consumer (`bam-consumer`)

The BAM-registry live feed from ACELA (prod `ACELA_BAMS_ALL`, dev/test
`ACELA_BAMS_TEST` — one message = one BAM, the Java `full()` JSON
schema) is consumed by a **standalone service**, not by
`smile-listener`: different broker (ACELA's JetStream bus, not our
MDB_STREAM NATS), different auth (user/password, not SMILE's certs),
different docker network. It POSTs each message to the app's
`/v1/ingest/nats` endpoint (the same pattern `smile-listener` uses),
acknowledging only after a 2xx; on any failure (5xx, transport error,
undecodable body) the message is left unacked so JetStream redelivers.
Redelivery is safe: the app's `handle_bam_registry` drops stale/equal
`change_seq` updates (at-least-once in, idempotent).

Shape A (DECIDED 2026-12-16): the service attaches to the **external
docker network `acela-bus` ONLY** — deliberately NOT dual-homed with
`syzygy-dev`. This stack names its own broker `nats`; a container on
both networks would get round-robin DNS across two brokers
(split-brain). Consequence: the app is unreachable at the in-network
`app` DNS name — `SYZYGY_APP_URL` must be a host-reachable address of
the ingest endpoint (the dev stack publishes the in-container app on
`127.0.0.1:8123`; from the consumer container that is the
host-gateway address, e.g. `http://host.docker.internal:8123` on
Docker, or the host's bridge-gateway IP on Podman).

### Prerequisites

1. **The network must exist before `up`.** Compose declares `acela-bus`
   as `external` — it never creates it. The consumer must run on the
   SAME Docker/Podman host that provides ACELA's NATS:

       # One-time, on the host running ACELA's NATS (if it does not exist yet):
       docker network create acela-bus

2. Host `.env` values (see `.env.example`):
   - `NATS_BAM_URL` — the ACELA bus JetStream URL. This is a SEPARATE
     variable from the SMILE gateway's `NATS_URL`: different broker.
     Compose feeds the consumer's `NATS_URL` container env from
     `NATS_BAM_URL`, so the two can never cross-wire.
   - `NATS_USER` (provisioned value: `syzygy-dev`) and `NATS_PASSWORD`
     — operator-set in the host `.env` ONLY; the password never appears
     in compose files, commits, or logs.
   - `SYZYGY_APP_URL` — host-reachable app ingest URL (required; unset =
     the consumer exits at startup).
   - The ingest token reuses `NATS_INGEST_TOKEN` above — same host
     variable as `smile-listener`'s `SYZYGY_NATS_TOKEN` (one secret,
     both consumers, no drift).
   - Optional: `NATS_SUBJECT` (default `ACELA_BAMS_TEST`; prod overrides
     to `ACELA_BAMS_ALL` via the host environment) and `BATCH_SIZE`
     (default 200; the fetch timeout is fixed at 30s).
   The app's own `NATS_BAM_REGISTRY_SUBJECT` must match the subject the
   consumer subscribes to — the dev overlay already defaults the app to
   `ACELA_BAMS_TEST` (overridable via the host environment).

### Run it

    # With the external network in place and the .env filled in:
    podman compose -f docker-compose.yml -f docker-compose.dev.yml up -d bam-consumer

Hosts WITHOUT the ACELA bus: do not create a dummy network — bring the
rest of the stack up selectively instead (the quickstart above already
does: `up -d db nats nats-init app smile-listener`). A bare `up -d`
fails on the missing external network.

The durable is `syzygy` on the ACELA stream (provisioned by ACELA).
`bam_consumer/` is its own image (nats-py + httpx only — no Django);
its unit tests are in `tests/test_bam_consumer.py` with a faked nats
client and app HTTP (no broker needed).

## API

- `GET /health` — liveness probe.
- `POST /v1/sample` — create a sample. Tumor samples are paired
  automatically against the latest matching normal; normal samples are
  paired against tumors that have no pairing yet. Optional
  `pairing_logic_id` / `pairing_logic_name` select the logic; otherwise
  the `DEFAULT_PAIRING_LOGIC_NAME` logic is used (inactive or missing
  logic skips auto-pairing). Sample fields include `request_id`,
  `run_mode` (raw sequencer string, e.g. "NovaSeq X 1000"),
  `preservation` and `sample_origin` (raw preservation data, e.g.
  `["FFPE"]` or `"Fresh or Frozen"`), `sequencing_date`, and
  `file_group` (provenance: the source beagle file group for imported
  rows).
- `GET /v1/sample` — list samples, newest first. Optional filters
  (combined with AND): `q` matches any of `primary_id`,
  `cmo_sample_name`, `patient__cmo`, `request_id`; `primary_id`,
  `cmo_sample_name`, `patient__cmo`, `request_id`, `sample_type`,
  `gene_panel`, `bait_set`, `run_mode`, `file_group` are
  case-insensitive partial matches; `tumor_or_normal` is exact
  (`TUMOR`/`NORMAL`); `no_patient=true` restricts to samples with a
  null `patient__cmo` (e.g. pooled normals); `limit` / `offset`
  paginate.
- `GET /v1/sample/lookup?q=&limit=&offset=` — case-insensitive
  partial-match lookup on `primary_id` and `cmo_sample_name` only (the
  sample identifiers used in manual pairing workflows), newest first;
  powers the Try Pairing tab's sample picker.
- `GET /v1/patient` — patients derived from samples (a patient is a
  distinct non-null `patient__cmo`), sorted by `patient__cmo`. Returns
  sample/tumor/normal counts, the patient's distinct `request_id`s, and
  patient-level `metadata` (species, sex, oncotreeCode, diagnosisDate)
  derived from the samples' `additional_metadata` (first non-null value
  per key; tumor samples take priority). `q` is a case-insensitive
  partial match on `patient__cmo`; `limit` / `offset` paginate.
- `GET /v1/request` — requests derived from samples (a request is a
  distinct non-null `request_id`), sorted by `request_id`. Returns
  sample/tumor/normal counts, the request's distinct `patient__cmo`s, and
  the distinct `sample_type`s and `gene_panel`s carried by its samples.
  `q` is a case-insensitive partial match on `request_id`; `limit` /
  `offset` paginate.
- `GET /v1/sample/{sample_id}/possible-matches` — the sample's current
  match(es) plus all potential matches: `current_matches` lists every
  current pairing (`current_match` keeps the first one, for backward
  compatibility; a normal can be currently paired to several tumors).
  Candidates are same-patient normals/tumors, plus pooled normals for
  strategies with a pooled tier (`argos`); the `argos` strategy
  additionally lists same-patient DMP samples (tier `dmp`) — DMP
  pairing is manual, so they are always reported as mismatches and
  exist purely as override targets. Each candidate reports its cascade
  tier (`same_request`, `other_request`, `dmp`, `pooled`), whether it
  passes every matching key (`matched`), and the reasons it does not
  (`mismatched_keys`); for a tumor, `would_be_selected` marks the
  candidate the strategy cascade would pick. `other_matches` is a
  bounded page (`limit`/`offset`; default `limit` 500, max 5000);
  `other_matches_total` / `other_matches_matched` /
  `other_matches_tiers` / `other_matches_breakdown` describe the full
  candidate scope regardless of the page. Supports manual pairing (e.g.
  pinning a DMP normal via `POST /v1/pairing/trigger`). Optional
  `pairing_logic_id` / `pairing_logic_name` selects the logic; when
  neither is given, the sample's bait-set-assigned primary logic is
  used (see the bait-set endpoints below) and `DEFAULT_PAIRING_LOGIC_NAME`
  only when no bait-set assignment exists.
- `POST /v1/pairing/trigger` — create or override a pairing for a
  tumor. `trigger_type` is `manual`, `automatic`, or `override`.
  `normal_id` pins a specific normal sample: with it, the normal is
  paired even when matching keys differ and the differences are
  recorded in the pairing's `mismatched_keys`. Without it, `automatic`
  keeps the tumor's existing pairing when one exists and runs the
  strategy cascade only when it does not; `manual` (and `override`,
  which behaves like `manual`) always re-run the cascade against the
  latest matching normal. `strict=true` rejects a pinned `normal_id`
  with 400 when the strategy reports any mismatch instead of
  recording it.
- `GET /v1/pairing` — list pairings, newest first. Optional filters
  (combined with AND): `latest` (`true`/`false`, default `false`)
  restricts to current pairings; `sample_id` matches pairings where the
  sample is tumor or normal; `request_id`, `run_mode` (case-insensitive
  exact match), and the sample fields `primary_id`, `cmo_sample_name`,
  `patient__cmo`, `sample_type`, `gene_panel`, `bait_set` match a sample
  on either side (when several are given, they must all match the same
  sample); `tumor_or_normal` scopes that match to the tumor or normal
  role; `pairing_logic_id` / `pairing_logic_name` select the logic;
  `created_after` / `created_before` (inclusive, ISO 8601) bound the
  pairing creation date; `limit` / `offset` paginate. Pairings carry
  `trigger_type`, `mismatched_keys`, and `notes` (per-tier selection
  notes describing candidates considered and why others were skipped).
- `GET /v1/pairing-logic?limit=&offset=` — list pairing logics,
  newest first.
- `POST /v1/pairing-logic` — register a pairing logic. `strategy_name`
  must be a registered strategy (`default`, `argos`, `tempo`;
  `ACCESS` aliases `default`, `IMPACT` aliases `argos`, and
  `TEMPO`/`CHRONOS` alias `tempo`). Logic *names* also resolve with
  aliases: `IMPACT` resolves to the `ARGOS` row and `CHRONOS` to the
  `TEMPO` row when no row carries the given name (exact names always
  win). Payload fields:
  `name`, `description` (optional), `active` (default `true`),
  `strategy_name`, and `config` (optional per-logic strategy settings,
  see Pairing strategies). Duplicate names are rejected with 409.
- `GET /v1/machines` — list pooled-machine reference rows
  (`machine_name`, `machine_class`, `machine_type`), ordered by
  machine name.
- `POST /v1/machines` — create or update a pooled-machine row (upsert
  on `machine_name`, case-insensitive; `machine_name` and
  `machine_class` required, `machine_type` optional; 400 when a
  required field is blank). These rows resolve a pooled normal's raw
  `run_mode` (its machine name) to a machine class (`novaseq`/`hiseq`)
  for the `argos` pooled tier's run-mode check (see Pairing
  strategies). Seeded at startup by `seed_pooled_machines` (idempotent;
  existing rows are left untouched).
- `GET /v1/bait-sets` — list bait-set → primary pairing logic
  assignments, ordered by bait-set name.
- `GET /v1/bait-sets/lookup?name=...` — the assigned logic for a bait
  set. Unregistered names matching a naming rule (`ACCESS` in the name
  → ACCESS; `HEMEPACT` or `IMPACT` in the name → ARGOS) are registered
  on first lookup; returns `null` when no assignment exists.
- `POST /v1/bait-sets` — create or reassign a bait set's primary
  pairing logic (`pairing_logic_name`; 404 when no logic carries that
  name). Bait-set assignments decide the logic `possible-matches` uses
  when no logic is passed explicitly. Seeded at startup by
  `seed_bait_sets` from explicit lists of known TEMPO and ACCESS bait
  sets (idempotent; existing rows are left untouched).

## Front end

A basic static web UI (no build step, no extra dependencies) is served
at `/ui`; the root path `/` redirects there. It has tabs for samples,
patients, requests, pooled normals, pair report, matches &
overrides, and a read-only Try Pairing dry-run tab, and lets you:

- query and filter samples (search plus per-field filters on
  primary_id, cmo_sample_name, patient, request, sample type, gene
  panel, bait set, run mode, file group, and role) with pagination;
- browse patients: each patient's metadata, sample counts, and all
  their samples with their current match per pairing logic
  (`GET /v1/patient` + `GET /v1/pairing?latest=true`);
- browse requests: each request's sample counts, distinct patients and
  sample types, and all its samples and patients — clicking a sample
  opens its matches & overrides and clicking a patient opens the
  patient's view (`GET /v1/request` + `GET /v1/pairing?latest=true`);
- browse pooled normals: the shared patient-less pooled normals
  (`sample_type` "Pooled Normal", null `patient__cmo` — the ARGOS
  cascade's last-resort tier) with search and field filters (gene
  panel, bait set, run mode, file group) and pagination (`GET
  /v1/sample` with `no_patient=true`); the same view shows the
  pooled-machine reference table and lets you add or edit machines
  (`GET /v1/machines` + `POST /v1/machines`, upsert on machine name);
- view a sample's current match and all potential matches per pairing
  logic (via `possible-matches`), with cascade tier, match status,
  mismatch reasons, and the candidate the cascade would pick; the
  Matches & Overrides tab picks a sample by search, and clicking a
  sample (from the samples, patients, requests, or pooled view) opens
  it directly, pre-selecting the logic the sample is currently paired
  under when known;
- browse the pair report: pick a pairing logic to list its current
  pairs (`GET /v1/pairing?latest=true`) and download the table as CSV
  or TSV. A left-side split-panel filter (collapsible to a small
  show/hide toggle) groups the selectable columns by side (tumor /
  normal / pairing) or by pairing logic (one group per logic); each
  group header shows its column count and toggles every column in the
  group, and the table and export update live as columns are checked.
  The selectable columns are the original three (tumor `primary_id`,
  normal `primary_id`, bait set) plus per-side sample metadata (patient
  id, `cmo_sample_name`, role, sample type, gene panel, request id, run
  mode, file group, preservation, sample origin, sequencing date,
  additional metadata, errors, sample id) and pairing-level fields
  (logic, trigger type, mismatched keys, created date); All / None /
  Default buttons reset the selection, and the export contains exactly
  the selected columns. The DMP logic switches to the legacy DMP export
  columns (tumor_sample, patient, tumor_idx, tumor_IM_ver,
  tumor_bamname, tumor_group, tumor_matched, tumor_bam_exists,
  tumor_bam_coverage, normal_sample, normal_bamname, normal_IM_ver,
  pool_id, normal_bam_exists, normal_bam_coverage), unmatched DMP
  samples appear with the opposite-side columns empty, and an
  "About these columns" panel (plus header tooltips) explains where
  each value comes from;
- submit overrides: pin a candidate normal as the tumor's current
  pairing for the selected logic (`POST /v1/pairing/trigger` with
  `trigger_type=override`), optionally in strict mode, with the
  recorded mismatches shown afterwards;
- dry-run pairing (Try Pairing tab, read-only — never creates, updates,
  or overrides a pairing): resolve a sample by `primary_id` or
  `cmo_sample_name` (case-insensitive, via `GET /v1/sample/lookup`),
  pick any pairing logic (the sample's bait-set logic is preselected
  when known), and preview what the cascade would do — cascade tier,
  candidates, mismatch reasons, and the candidate the cascade would
  pick — via `GET /v1/sample/{id}/possible-matches`; an explainer panel
  describes how the selected logic pairs, sourced from
  `syzygy/pairing_strategies.py`.

Navigation state lives in the URL hash (`#/samples`,
`#/patients/<patient__cmo>`, `#/requests/<request_id>`,
`#/matches/<primary_id>`, `#/try/<primary_id>`, `#/pooled`,
`#/pairs`), so the browser Back/Forward buttons, page reloads, and
shared links all work; every navigation pushes a history entry.

## Authentication (Keycloak)

All `/v1` API endpoints require a Keycloak token. The app reads
`KEYCLOAK_URL`, `KEYCLOAK_REALM`, `KEYCLOAK_CLIENT_ID` and
`KEYCLOAK_CLIENT_SECRET` (see `Settings` in `syzygy/database.py`); in
production `KEYCLOAK_URL` points at an externally managed Keycloak.
The dev Keycloak in `docker-compose.dev.yml` is strictly for local
development.

**Flow (browser):** a browser without a session lands on the `/login`
page, which redirects through `/auth/redirect` (adds a `state`
parameter) to Keycloak's authorize endpoint. After authenticating,
Keycloak returns to `/auth/callback`, which exchanges the
authorization code for a token, stores it in an `HttpOnly`
`auth_token` cookie, and sends the browser to `/ui`. API clients skip
the browser dance and send `Authorization: Bearer <token>` instead.
`GET /auth/logout` clears the cookie and returns to `/login`;
`GET /auth/me` returns the current user (`sub`, `email`,
`display_name`) for a valid token — the UI uses it to show the
signed-in user and sign out (it is also mounted at `/v1/auth/me`).

**Allow-list:** only emails that have an *active* row in
`allowed_users` may log in; a valid Keycloak token for anyone else
gets `403`. Provision users with:

    python scripts/manage_allowed_users.py add --email name@example.com

**Per-logic data gating** (dark launch, `LOGIC_GATING_ENABLED=false` by
default): with the flag on, each user's accessible pairing logics come
from a token claim (`LOGIC_CLAIM_NAME`, default `syzygy_logics` — a JSON
list of exact logic names) and their logic-admin flag from
`LOGIC_ADMIN_CLAIM` (default `syzygy_admin` — any truthy value). Listings
filter to the user's logics, logic-scoped reads 403, and trigger /
pairing-logic writes require the admin claim; a user with no claim gets
no logics (fail-closed). The org's Keycloak approach is not yet decided —
the Keycloak group + mapper walkthrough, claim shapes, env flags and the
rollout order (populate groups → flip the flag) are documented as a
**reference implementation** in
[docs/logic_gating_setup.md](docs/logic_gating_setup.md).

**Local development:**

1. Start the dev stack (app on **8000**, Keycloak on the default port
   **8080** with admin credentials `admin`/`admin`, syzygy Postgres
   on **5435** — the host's own Postgres occupies the default
   5432 — and Keycloak on its own Postgres):

       docker compose -f docker-compose.yml -f docker-compose.dev.yml up -d

2. One-time setup at <http://localhost:8080>, in the **master** realm:
   - **Clients** → create client `syzygy`: Client authentication
     **ON** (confidential), Standard flow **ON**, Valid redirect URI
     `http://localhost:8000/auth/callback`, Web Origins
     `http://localhost:8000`; then copy the client secret.
   - **Users** → create a user with a real email (e.g.
     `you@example.com`) and set a password.
   - **Log out of Keycloak** afterwards (top-right of the admin
     console, or <http://localhost:8080/realms/master/account>). The
     browser keeps the `admin` session, and app logins silently
     re-authenticate as admin (no email → `403 User not allowed`)
     without ever showing the login form. If it happens anyway, the
     login page shows the reason (e.g. *"'admin' has no email
     address — the allow-list is per-email"*); log out of Keycloak
     and sign in again.

   Keycloak stores this setup in its own Postgres (volume
   `keycloak_db_data`), so it survives `docker compose down`; only
   `down -v` wipes it.

3. Configure and run the app **on the host**, not in the compose
   `app` container — the token's `iss` claim is stamped from the
   URL the *browser* uses to reach Keycloak, so the app's
   `KEYCLOAK_URL` must equal that browser-side URL, which is
   unreachable from inside the app container and the code exchange
   would fail. Stop the compose app first so the host app owns
   port 8000:

       docker compose -f docker-compose.yml -f docker-compose.dev.yml stop app
       cp .env.example .env   # then set KEYCLOAK_CLIENT_SECRET
       source .venv/bin/activate
       uvicorn syzygy.main:app --reload

   The `.env.example` defaults already match the compose ports.

4. Allow-list the user:

       python scripts/manage_allowed_users.py add --email you@example.com

5. Open <http://localhost:8000/ui> and log in. In production, point
   `KEYCLOAK_URL` at the externally managed org Keycloak instead
   (see Docker compose).

**Keycloak-free local login (dev only):** to skip Keycloak entirely
(client setup, user creation, allow-list provisioning), set
`DEV_AUTH_TOKEN` in the app environment (e.g. add `DEV_AUTH_TOKEN=...`
to `.env`) and start only the services you need — `db`, plus
`nats`/`nats-init`/`smile-listener` when testing ingest:

    podman compose -f docker-compose.yml -f docker-compose.dev.yml up -d db
    DEV_AUTH_TOKEN=*** uvicorn syzygy.main:app --reload

`http://localhost:8000/login` then shows a *Sign in (local dev
admin)* button; clicking it issues the `auth_token` cookie directly —
no Keycloak round trip — and signs you in with a full local session
(`sub` `dev-admin`, email from `DEV_AUTH_EMAIL`, default
`dev-admin@syzygy.local`) with no `allowed_users` row needed. The
token is also accepted as `Authorization: Bearer <token>` for API
scripts. When `DEV_AUTH_TOKEN` is empty (the default; always in
production) this path is off and the Keycloak flow is the only one.
The login page detects the mode via `GET /auth/dev-login`, which
returns only the boolean flag — never the token.

`/health`, `/`, `/login`, `/ui`, `/docs`, `/redoc` and
`/openapi.json` stay public, as do the OAuth dance paths
`/auth/redirect`, `/auth/callback` and `/auth/logout`; `/auth/me`
requires a token.

## Pairing strategies

Strategies are registered in `syzygy/pairing_strategies.py` and selected per
pairing logic via `PairingLogic.strategy_name`; a logic's `config`
dict customizes the strategy at use time.

- `default` — patient-scoped matching on hard keys
  (`patient__cmo`, `gene_panel`, `bait_set`) with a
  request-first cascade: normals ingested under the tumor's own
  `request_id` are preferred, then all other normals of the same
  patient; the latest matching `sequencing_date` wins (tie-break on
  `created_date`, then `id`). `sample_type` is not a matching key
  (aligned with beagle v2.3.0). `ACCESS` registers as an alias of
  this strategy.
- `argos` — WES strategy aligned with beagle's ARGOS pairing logic
  (v2.3.0). Hard keys are (`patient__cmo`, `gene_panel`, `bait_set`);
  `sample_type` is not a matching key (beagle v2.3.0 never gates on
  it; it remains stored on the sample). Extends `default` with:
  - **run-mode gating** — raw `run_mode` strings are normalized to
    buckets (default map: "novaseq x" → `novaseq_x`, "novaseq" →
    `novaseq`, "hiseq" → `hiseq`) and must be equal on both sides; in
    the pooled tier the pool's machine name resolves through
    `pooled_machines` (machine class `novaseq`/`hiseq`), which must
    match the tumor's run-mode family (a NovaSeq X run is a NovaSeq
    machine).
  - **preservation gating** — each side's `preservation` /
    `sample_origin` resolves to a category, fuzzily
    (case-insensitive): a present `preservation` decides (an entry
    containing `FFPE` → ffpe, anything else → frozen), and
    `sample_origin` is free then unless it names the opposite
    category (a within-side conflict → unresolvable); a missing
    `preservation` lets a resolvable `sample_origin` decide (`FFPE` →
    ffpe; `Fresh or Frozen` / `frozen` → frozen; anything else →
    unresolvable); both fields empty means the side is **not
    considered**. When both sides are considered their categories must
    agree; a not-considered side never blocks; an unresolvable side
    blocks the pair — including in the pooled tier.
  - **pooled-normal tier** — when no patient-level match exists,
    shared pooled normals (`sample_type` in `pooled_sample_types`,
    default `["Pooled Normal"]`) are considered across patients,
    matched on `gene_panel` + `bait_set`; run mode is ignored for
    pooled matches (run/machine data is not tracked), while the
    preservation gate still applies.
  - Per-logic config keys: `run_mode_map` (raw substring → bucket,
    checked in order) and `pooled_sample_types`.
- `tempo` — TEMPO_MPGEN / CHRONOS strategy aligned with beagle's
  `tempo_patient.py`. A historical tier first: the tumor's existing
  latest pairing for the logic (syzygy's equivalent of beagle's
  `pre_pairing` / `pairing.tsv`) is retained by identity with
  bait/run-mode checks bypassed, and there is no fallback when the
  historical normal is missing. Then patient-wide matching on
  `bait_set` (case-insensitive) and run-mode bucket (default map:
  "novaseq" → `novaseq`, "hiseq" → `hiseq`; both "NovaSeq X 1000"
  and "NovaSeq 6000" land in `novaseq`); the latest `sequencing_date`
  wins. No request cascade, no pooled tier; `gene_panel` and
  `sample_type` are not keys. `TEMPO` and `CHRONOS` register as
  aliases of this strategy.

## Sample redaction

A sample can be **redacted**: flagged as excluded from pairing with an
audit trail (`redacted` boolean plus `redacted_at` / `redacted_by` /
`redaction_reason` columns on `samples`). Redaction is the single
pairing choke point (`is_pairable` in `pairing_service.py`): a
redacted **tumor** is never auto-paired (the bulk sweeps, `trigger-all`
and the DMP/HARMONY passes skip it in SQL) and an explicit
`POST /v1/pairing/trigger` on it returns 400; a redacted **normal** is
never offered as a candidate by any strategy's automatic selection, and
an explicit pin (`normal_id`) of it returns 400. Redacted samples still
appear in candidate listings (`possible_matches` / `evaluate`), each
carrying `redacted: true` and its reason, so they are visible but
unselectable. Redaction **never retires an existing pairing** — pairing
history is immutable and the UI badges it instead; un-redacting
restores pairing eligibility while preserving the audit fields.
Endpoints: `POST /v1/sample/{id}/redact` (optional `reason`) and
`POST /v1/sample/{id}/unredact` (both idempotent);
`GET /v1/sample/` gains a `redacted=true|false` filter.

### Source deletion (BAM registry)

The BAM-registry ingest (ACELA_BAMS_ALL) stamps samples with
`samples.source_active` (NULL = legacy/active — the column postdates
the rows; `false` = source deletion). A sample with
`source_active == false` is excluded from pairing exactly like a
redacted one: the same choke point (`is_pairable` in
`pairing_service.py`), the same candidate-query and bulk-sweep
exclusions (NULL stays pairable), the same 400 on an explicit trigger,
and the same "listed but flagged" behaviour in candidate listings.
Existing pairings are never retired by it. This **supersedes the
2026-11-20 store-only decision** for the BAM-registry `active` flag
(DMP_ACELA_ENVELOPE_TICKETS.md): `active` now drives pairing
exclusion, not just storage (BAM_REGISTRY_TICKETS.md ticket C5).

## Tests

    pip install -r requirements-dev.txt
    pytest

Tests run against PostgreSQL via testcontainers when Docker is
available and fall back to an in-memory SQLite database otherwise.
