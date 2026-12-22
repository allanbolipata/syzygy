from typing import Optional

from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy import create_engine
from sqlalchemy.orm import DeclarativeBase, sessionmaker


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    database_url: str = "postgresql+psycopg2://postgres:postgres@localhost:5432/postgres"
    default_pairing_logic_name: Optional[str] = None
    keycloak_url: str = "http://localhost:8080"
    keycloak_realm: str = "master"
    keycloak_client_id: str = "syzygy"
    keycloak_client_secret: str = ""

    # Dev-only local login: when dev_auth_token is non-empty, that static
    # token (sent as Bearer or in the auth_token cookie) authenticates as
    # the local dev admin WITHOUT contacting Keycloak or consulting
    # allowed_users. Default "" = disabled; never set in production.
    dev_auth_token: str = ""
    dev_auth_email: str = "dev-admin@syzygy.local"

    # Per-user pairing-logic visibility gating (dark-launched): when
    # False, behavior is exactly today's (everyone sees everything) and
    # every principal gets the full logic set + admin on /auth/me, so the
    # UI needs no flag knowledge. When True, allowed_logics come from the
    # token's list claim (fail-closed: no claim -> empty set) and
    # is_logic_admin from the boolean admin claim. Claim names are
    # CONFIGURATION, not code: the org's Keycloak group->mapper scheme is
    # not yet decided, so adapting is a .env change, not a code change.
    logic_gating_enabled: bool = False
    logic_claim_name: str = "syzygy_logics"
    logic_admin_claim: str = "syzygy_admin"
    # P3 consent gate: name of the access-token claim carrying the
    # non-consent DMP entitlement. Reference shape (integration option a):
    # the built-in Group Membership mapper on the NONCONSENT realm group.
    # CAUTION — verified live on Keycloak 26.8.1 (class
    # GroupMembershipMapper, oidc-group-membership-mapper): that mapper
    # ignores ``claim.value`` as a filter — its bytecode never references
    # it — and emits ALL of the user's group names into the claim for ANY
    # user who has at least one group. So the claim's value is the
    # user's full group-name list, present for essentially everyone, and
    # the entitlement is "the NONCONSENT group name is IN that list",
    # not "the claim is truthy". A scalar truthy claim (integration
    # option b, org-configured) is also honored. Fail-closed: absent
    # claim -> non-consent samples hidden. Gating off (dark launch) ->
    # the flag is ignored and the gate never applies (every principal
    # sees everything, as today).
    nonconsent_claim: str = "syzygy_nonconsent"
    # The realm-group name that carries the P3 entitlement; the app
    # checks for this exact name inside the list claim above.
    nonconsent_group: str = "NONCONSENT"
    # Default-open pairing logics (P1, asymmetric policy): a comma list of
    # EXACT pairing-logic names that every authenticated principal sees
    # WITHOUT enrollment, on top of the claim-derived set (allowed = open
    # union claim). The asymmetric policy makes ARGOS/TEMPO/ACCESS open to
    # everyone; DMP/HARMONY stay gated (claim-only). Empty value = the
    # uniform fail-closed model (claim-derived only). Only applies while
    # logic_gating_enabled is True — the flag-off dark launch still returns
    # the full set + admin and never consults this. Unknown names are
    # ignored with a warning (same rule as the token claim).
    gating_open_logics: str = "ARGOS,TEMPO,ACCESS"

    # Optional read-only beagle DB (the restored beagle dump — local data,
    # never in production) used ONLY to resolve the DMP pair file's
    # bam_exists column (docs/dmp_reference_alignment.md section f, the
    # sanctioned deviation from the reference's BAM-mirror scan): a
    # sample's file record with a non-empty path -> 1, else 0. Unset or
    # unreachable -> bam_exists 0 (unresolvable -> 0).
    beagle_database_url: Optional[str] = None

    # NATS ingest (internal endpoint used by the standalone smile-listener;
    # the app itself never connects to NATS). Fail-closed: an empty token
    # (the default) DISABLES the endpoint — every request is rejected 403.
    # The listener must send the same value as X-NATS-Token.
    nats_ingest_token: str = ""
    # Production subject names (JetStream stream MDB_STREAM); dispatch maps
    # each to its handler, so the mapping follows these settings values.
    nats_new_request_subject: str = (
        "MDB_STREAM.server.cpt-gateway.cmo-new-request"
    )
    nats_request_update_subject: str = (
        "MDB_STREAM.server.cpt-gateway.cmo-request-update"
    )
    nats_sample_update_subject: str = (
        "MDB_STREAM.server.cpt-gateway.cmo-sample-update"
    )
    # DMP sample records from the dmp-gateway service: the JSON record in
    # the exact syzygy DB record format (docs/dmp_reference_alignment.md,
    # section f) — upserted as-is via dmp_translator.to_dmp_sample_kwargs.
    nats_dmp_sample_subject: str = (
        "MDB_STREAM.server.dmp-gateway.dmp-sample"
    )
    # ACELA bam-registry live feed (BAM_REGISTRY_TICKETS.md C3): the prod
    # subject is ACELA_BAMS_ALL on the external ACELA bus (Shape A: a
    # standalone bam-consumer POSTs each message to /v1/ingest/nats under
    # this subject; dispatch routes it to handle_bam_registry). Dev sets
    # NATS_BAM_REGISTRY_SUBJECT=ACELA_BAMS_TEST.
    nats_bam_registry_subject: str = "ACELA_BAMS_ALL"

    # NATS cohort (TEMPO) subjects (docs/nats_topics.md): ONE inbound
    # cohort topic — submit-vs-update needs no distinct subjects because
    # a CRF is never written unless every sample passed validation.
    nats_cohort_validate_subject: str = (
        "MDB_STREAM.syzygy.inbound.tempo-cohort-validate"
    )
    nats_cohort_result_subject: str = (
        "MDB_STREAM.server.syzygy.outbound.tempo-cohort-result"
    )
    crf_output_dir: str = "./crf_output"
    cohort_publish_enabled: bool = False


settings = Settings()

#: Explicit pool sizing instead of SQLAlchemy's defaults (pool_size 5,
#: max_overflow 10, pool_timeout 30). A bulk pairing pass holds one session for
#: its entire multi-minute Python loop, and FastAPI runs `def` endpoints on a
#: 40-token AnyIO threadpool, so a few concurrent panel loads could check out
#: more connections than the pool had and raise
#: `QueuePool limit of size 5 overflow 10 reached ... timeout 30.00` mid
#: request. main.py caps the threadpool at THREADPOOL_TOKENS so in-flight DB
#: work can never outnumber POOL_SIZE + POOL_MAX_OVERFLOW.
POOL_SIZE = 10
POOL_MAX_OVERFLOW = 10
POOL_TIMEOUT_SECONDS = 10
THREADPOOL_TOKENS = 12

engine = create_engine(
    settings.database_url,
    echo=False,
    pool_pre_ping=True,
    pool_size=POOL_SIZE,
    max_overflow=POOL_MAX_OVERFLOW,
    pool_timeout=POOL_TIMEOUT_SECONDS,
)

SessionLocal = sessionmaker(bind=engine, expire_on_commit=False)


class Base(DeclarativeBase):
    pass


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
