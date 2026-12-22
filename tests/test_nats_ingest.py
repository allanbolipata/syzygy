"""NATS ingest foundation tests.

Covers the Settings defaults, subject dispatch, and the internal ingest
endpoint's auth/422 behavior (router functions called directly, per the
suite's pattern). The last test exercises a real round trip against a
live dev NATS server and is skipped when none answers at
127.0.0.1:4222 with the MDB_STREAM stream present.
"""
import json
import logging
from pathlib import Path

import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import syzygy.database as database
from syzygy.database import Base, Settings
from syzygy.models import Sample
from syzygy.nats_ingest import dispatch
from syzygy.routers.nats_ingest import NatsIngestIn, ingest_nats
from sqlalchemy import select

NEW_REQUEST = "MDB_STREAM.server.cpt-gateway.cmo-new-request"
REQUEST_UPDATE = "MDB_STREAM.server.cpt-gateway.cmo-request-update"
SAMPLE_UPDATE = "MDB_STREAM.server.cpt-gateway.cmo-sample-update"
# DMP key data arrives in the syzygy DB record format (ticket 2/8) — the
# exact fields dmp_translator.to_dmp_sample_kwargs maps.
DMP_SAMPLE = "MDB_STREAM.server.dmp-gateway.dmp-sample"
SUBJECTS = {
    "new-request": NEW_REQUEST,
    "request-update": REQUEST_UPDATE,
    "sample-update": SAMPLE_UPDATE,
    "dmp-sample": DMP_SAMPLE,
}
LIVE_NATS_URL = "nats://127.0.0.1:4222"
FIXTURE_DIR = Path(__file__).resolve().parent / "fixtures" / "nats"


@pytest.fixture(scope="module")
def pg_engine():
    engine = create_engine(
        "sqlite://",
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
    )
    Base.metadata.create_all(bind=engine)
    yield engine
    engine.dispose()


@pytest.fixture
def db(pg_engine):
    SessionLocal = sessionmaker(bind=pg_engine, expire_on_commit=False)
    session = SessionLocal()
    try:
        yield session
    finally:
        session.rollback()
        session.close()
        with pg_engine.begin() as conn:
            for table in reversed(Base.metadata.sorted_tables):
                conn.execute(table.delete())


def test_settings_defaults(monkeypatch):
    for var in ("NATS_INGEST_TOKEN", "NATS_NEW_REQUEST_SUBJECT",
                "NATS_REQUEST_UPDATE_SUBJECT", "NATS_SAMPLE_UPDATE_SUBJECT",
                "NATS_DMP_SAMPLE_SUBJECT", "NATS_BAM_REGISTRY_SUBJECT"):
        monkeypatch.delenv(var, raising=False)
    s = Settings(_env_file=None)
    assert s.nats_ingest_token == ""
    assert s.nats_new_request_subject == NEW_REQUEST
    assert s.nats_request_update_subject == REQUEST_UPDATE
    assert s.nats_sample_update_subject == SAMPLE_UPDATE
    assert s.nats_dmp_sample_subject == DMP_SAMPLE
    # BAM registry live feed (BAM_REGISTRY_TICKETS.md C3): prod subject
    # ACELA_BAMS_ALL; dev overrides with NATS_BAM_REGISTRY_SUBJECT.
    assert s.nats_bam_registry_subject == "ACELA_BAMS_ALL"
    monkeypatch.setenv("NATS_BAM_REGISTRY_SUBJECT", "ACELA_BAMS_TEST")
    assert Settings(_env_file=None).nats_bam_registry_subject == "ACELA_BAMS_TEST"


def test_dispatch_routes_each_production_subject(db, caplog):
    caplog.set_level(logging.INFO)
    # request-update carries a JSON array (beagle ground truth); the other
    # two events carry JSON objects. All three handlers are implemented.
    caplog.clear()
    # An entry without a igoRequestId is a reported missing request, not a
    # crash: dispatch still returns "ok" with the per-entry report.
    result = dispatch(db, REQUEST_UPDATE, [{"id": "x"}])
    assert result["status"] == "ok"
    assert result["summary"]["entries"] == 1
    assert result["summary"]["missing_requests"] == 1
    # A new-request object without samples is a no-op, not an error.
    result = dispatch(db, NEW_REQUEST, {"id": "x"})
    assert result["status"] == "ok"
    # An update without latestSampleMetadata is a reported error.
    result = dispatch(db, SAMPLE_UPDATE, {"id": "x"})
    assert result["status"] == "error"
    assert "latestSampleMetadata" in result["detail"]


def test_dispatch_unknown_subject_is_error(db):
    result = dispatch(db, "MDB_STREAM.server.cpt-gateway.unknown", {})
    assert result["status"] == "error"
    assert "unknown subject" in result["detail"]


# ---------------------------------------------------------------------------
# DMP ingest (ticket 2/8): the payload arrives in the syzygy DB record
# format and is stored as-is (dmp_translator); no key-file-shaped parsing.
# ---------------------------------------------------------------------------

def _dmp_record(**overrides):
    """A DMP record in the exact DB-format (beagle 'DMP BAMs' filemetadata)."""
    record = {
        "sample": "P-7700123-T01-IM6",
        "type": "T",
        "assay": "IM6",
        "cmo_assay": "IMPACT468",
        "anon_id": "ab3f9k2m",
        "patient": {"cmo": "DMPAT12", "dmp": "P-7700123"},
        "coverage": 687,
        "project_name": "poolA",
        "sample_type": "0",
        "external_id": "EXT-7700123-T01",
        "tumor_type": "lung",
        "updated": "2024-04-30T12:00:00",
        "version": 1,
    }
    record.update(overrides)
    return record


def _get_dmp_row(db):
    return db.scalar(select(Sample).where(Sample.primary_id == "P-7700123-T01-IM6"))


def test_dmp_dispatch_routes_db_format_record(db):
    # A record object on the dmp subject routes to the DMP handler (an
    # un-routed subject would report 'unknown subject').
    result = dispatch(db, DMP_SAMPLE, _dmp_record())
    assert result["status"] == "ok"
    assert result["summary"]["action"] == "created"


def test_dmp_full_record_created(db):
    dispatch(db, DMP_SAMPLE, _dmp_record())
    row = _get_dmp_row(db)
    assert row is not None
    assert row.sample_type == "DMP"
    assert row.tumor_or_normal == "TUMOR"
    assert row.patient__dmp == "P-7700123"
    assert row.patient__cmo == "C-DMPAT12"
    assert row.anon_id == "ab3f9k2m"
    assert row.gene_panel == "IMPACT468"
    assert row.bait_set == "IMPACT468"
    assert row.cmo_sample_name == "EXT-7700123-T01"
    # Same group as the beagle dump import assigns, so rows ingested via
    # NATS and via the dump are indistinguishable in that column.
    assert row.file_group == "DMP BAMs"
    # The rest of the record is stored as-is in additional_metadata.
    assert row.additional_metadata["coverage"] == 687
    assert row.additional_metadata["project_name"] == "poolA"
    assert row.additional_metadata["tumor_type"] == "lung"


def test_dmp_consent_real_value_stored(db):
    # ACELA bam.consent via the export envelope's metadata consent key
    # (wired by Allan 2026-12-07): true and false both land on the column.
    dispatch(db, DMP_SAMPLE, _dmp_record(consent=True))
    assert _get_dmp_row(db).consent is True
    dispatch(db, DMP_SAMPLE, _dmp_record(consent=False))
    assert _get_dmp_row(db).consent is False


def test_dmp_consent_absent_defaults_false_and_never_resets(db):
    # Fail-closed on create: no consent key -> False.
    dispatch(db, DMP_SAMPLE, _dmp_record())
    assert _get_dmp_row(db).consent is False
    # Stored True must survive a partial re-send WITHOUT the consent key
    # (source-absent guard, like the other fallback-derived columns).
    dispatch(db, DMP_SAMPLE, _dmp_record(consent=True))
    assert _get_dmp_row(db).consent is True
    dispatch(db, DMP_SAMPLE, {"sample": "P-7700123-T01-IM6", "coverage": 42})
    assert _get_dmp_row(db).consent is True


def test_dmp_bam_registry_fields_stored(db):
    # BAM_REGISTRY_TICKETS.md C2: change_seq/bam_id/active ride the
    # envelope metadata (same injection pattern as consent); the single
    # translator point maps change_seq + active onto their columns and
    # bam_id stays verbatim in additional_metadata.
    result = dispatch(
        db, DMP_SAMPLE, _dmp_record(change_seq=101, active=True, bam_id=555001)
    )
    assert result["status"] == "ok"
    row = _get_dmp_row(db)
    assert row.change_seq == 101
    assert row.source_active is True
    assert row.additional_metadata["bam_id"] == 555001
    # A later re-send with a newer change_seq and active=false (source
    # deletion tombstone — keep the row, never pair) updates both.
    result = dispatch(db, DMP_SAMPLE, _dmp_record(change_seq=102, active=False))
    assert result["status"] == "ok"
    row = _get_dmp_row(db)
    assert row.change_seq == 102
    assert row.source_active is False


def test_dmp_bam_registry_partial_never_clears_stored(db):
    # A partial re-send without the keys must not clear the stored
    # change_seq / source_active (source-absent guard, like consent) —
    # otherwise the live compare-and-skip guard goes blind on the row.
    dispatch(
        db, DMP_SAMPLE, _dmp_record(change_seq=101, active=False, bam_id=555001)
    )
    result = dispatch(db, DMP_SAMPLE, {"sample": "P-7700123-T01-IM6", "coverage": 42})
    assert result["status"] == "ok"
    row = _get_dmp_row(db)
    assert row.change_seq == 101        # not cleared
    assert row.source_active is False   # tombstone survives
    assert row.additional_metadata["bam_id"] == 555001  # metadata preserved
    assert row.additional_metadata["coverage"] == 42    # updated


def test_dmp_bam_registry_envelope_carries_fields(db):
    # The backfill export SQL injects change_seq/bam_id/active into the
    # envelope metadata; the handler flattens and stores them through
    # the same translator point as flat records.
    result = dispatch(db, DMP_SAMPLE, {
        "path": "/dmp/mirror/impact468/I/T/dev.bam",
        "metadata": {
            "sample": "P-00ACEL03-T01-IM6",
            "type": "T",
            "assay": "IM6",
            "patient": {"cmo": "ACEL03", "dmp": "P-00ACEL03"},
            "cmo_assay": "IMPACT468",
            "change_seq": 77,
            "bam_id": 424242,
            "active": True,
        },
        "pathChecks": {"mirror": {"status": "OK", "size_bytes": 1, "checked_at": "t"}},
    })
    assert result["status"] == "ok"
    sample = db.scalar(
        select(Sample).where(Sample.primary_id == "P-00ACEL03-T01-IM6")
    )
    assert sample is not None
    assert sample.change_seq == 77
    assert sample.source_active is True
    assert sample.additional_metadata["bam_id"] == 424242


def test_dmp_partial_record_no_clobber(db):
    dispatch(db, DMP_SAMPLE, _dmp_record())
    # A partial re-send carrying only some fields must update those and
    # leave everything else as-is.
    result = dispatch(db, DMP_SAMPLE, {"sample": "P-7700123-T01-IM6", "coverage": 100})
    assert result["status"] == "ok"
    assert result["summary"]["action"] == "updated"
    row = _get_dmp_row(db)
    assert row.additional_metadata["coverage"] == 100        # updated
    assert row.gene_panel == "IMPACT468"                     # not reset
    assert row.cmo_sample_name == "EXT-7700123-T01"          # not reset to primary_id
    assert row.patient__dmp == "P-7700123"
    assert row.anon_id == "ab3f9k2m"
    assert row.tumor_or_normal == "TUMOR"
    # Metadata keys the partial record does not carry are preserved.
    assert row.additional_metadata["project_name"] == "poolA"
    assert row.additional_metadata["tumor_type"] == "lung"


def test_dmp_partial_explicit_fields_apply_even_without_others(db):
    # Regression: the per-column source check must not skip columns whose
    # source key IS present just because unrelated keys are absent.
    dispatch(db, DMP_SAMPLE, _dmp_record())
    result = dispatch(db, DMP_SAMPLE, {
        "sample": "P-7700123-T01-IM6",
        "patient": {"dmp": "P-7700999"},
        "anon_id": "zz99xx88",
    })
    assert result["status"] == "ok"
    row = _get_dmp_row(db)
    assert row.patient__dmp == "P-7700999"
    assert row.anon_id == "zz99xx88"
    # The absent patient.cmo does not clobber the stored cmo id...
    assert row.patient__cmo == "C-DMPAT12"
    # ...and unrelated columns are untouched.
    assert row.gene_panel == "IMPACT468"
    assert row.cmo_sample_name == "EXT-7700123-T01"


def test_dmp_partial_without_type_backfills_stored(db):
    dispatch(db, DMP_SAMPLE, _dmp_record(type="T"))
    result = dispatch(db, DMP_SAMPLE, {"sample": "P-7700123-T01-IM6", "coverage": 55})
    assert result["status"] == "ok"
    row = _get_dmp_row(db)
    assert row.tumor_or_normal == "TUMOR"
    assert row.additional_metadata["coverage"] == 55


# ---------------------------------------------------------------------------
# patient__dmp imputation from the sample name (t_9e6c5cd6): beagle DMP
# records carry the P- id only in the sample name, so ingest fills the
# stored column HARMONY's pairing checks — explicit values always win,
# and a re-arriving record without an explicit patient never clobbers.
# ---------------------------------------------------------------------------


def test_dmp_no_explicit_patient_imputes_from_name(db):
    rec = _dmp_record(sample="P-8800456-T01-IM6")
    del rec["patient"]
    result = dispatch(db, DMP_SAMPLE, rec)
    assert result["status"] == "ok"
    assert result["summary"]["action"] == "created"
    row = db.scalar(select(Sample).where(Sample.primary_id == "P-8800456-T01-IM6"))
    assert row is not None
    assert row.patient__dmp == "P-8800456"
    assert row.patient__cmo is None


def test_dmp_explicit_patient_beats_name_imputation(db):
    rec = _dmp_record(sample="P-8800456-T01-IM6", patient={"dmp": "P-0009999"})
    assert dispatch(db, DMP_SAMPLE, rec)["status"] == "ok"
    row = db.scalar(select(Sample).where(Sample.primary_id == "P-8800456-T01-IM6"))
    assert row is not None
    assert row.patient__dmp == "P-0009999"


def test_dmp_unparseable_name_without_patient_stays_null(db):
    rec = _dmp_record(sample="ISFAKE-T01")
    del rec["patient"]
    assert dispatch(db, DMP_SAMPLE, rec)["status"] == "ok"
    row = db.scalar(select(Sample).where(Sample.primary_id == "ISFAKE-T01"))
    assert row is not None
    assert row.patient__dmp is None


def test_dmp_reingest_without_patient_never_clobbers_stored(db):
    # A record that re-arrives with no explicit patient.dmp leaves the
    # stored value as-is (a backfill or manual correction survives).
    assert dispatch(db, DMP_SAMPLE, _dmp_record())["status"] == "ok"
    row = _get_dmp_row(db)
    row.patient__dmp = "P-000CORR"
    db.commit()
    rec = _dmp_record()
    del rec["patient"]
    assert dispatch(db, DMP_SAMPLE, rec)["status"] == "ok"
    assert _get_dmp_row(db).patient__dmp == "P-000CORR"


def test_dmp_new_record_without_type_rejected(db):
    rec = _dmp_record()
    del rec["type"]
    result = dispatch(db, DMP_SAMPLE, rec)
    assert result["status"] == "error"
    assert "type" in result["detail"]
    assert _get_dmp_row(db) is None


def test_dmp_invalid_type_rejected(db):
    result = dispatch(db, DMP_SAMPLE, _dmp_record(type="X"))
    assert result["status"] == "error"
    assert _get_dmp_row(db) is None


def test_dmp_missing_sample_id_rejected(db):
    rec = _dmp_record()
    del rec["sample"]
    result = dispatch(db, DMP_SAMPLE, rec)
    assert result["status"] == "error"
    assert "sample" in result["detail"]


def test_dmp_non_object_payload_rejected(db):
    result = dispatch(db, DMP_SAMPLE, [_dmp_record()])
    assert result["status"] == "error"
    assert "JSON object" in result["detail"]


def test_dmp_acela_envelope_ingest(db):
    # ACELA delivers {path, metadata, pathChecks}; the handler flattens it
    # through the same translator as legacy flat records.
    result = dispatch(db, DMP_SAMPLE, {
        "path": "/dmp/mirror/impact468/I/N/dev.bam",
        "metadata": {
            "sample": "P-00ACEL01-T01-IM6",
            "type": "T",
            "assay": "IM6",
            "anon_id": "acel01t01im6",
            "patient": {"cmo": "ACEL01", "dmp": "P-00ACEL01"},
            "coverage": 500,
            "cmo_assay": "IMPACT468",
            "project_name": "ISFAKE0000000001",
            "part_c_consent": 1,
        },
        "pathChecks": {
            "mirror": {"status": "OK", "size_bytes": 100, "checked_at": "t"},
            "dms": {"status": "OK", "size_bytes": 100, "checked_at": "t"},
        },
    })
    assert result["status"] == "ok"
    sample = db.scalar(
        select(Sample).where(Sample.primary_id == "P-00ACEL01-T01-IM6")
    )
    assert sample is not None
    assert sample.file_group == "DMP BAMs"
    # consent stays the placeholder: part_c_consent is NOT the consent
    # source (Allan 2026-11-20; real ACELA consent field TBD).
    assert sample.consent is False
    meta = sample.additional_metadata
    assert meta["bam_path"] == "/dmp/mirror/impact468/I/N/dev.bam"
    assert meta["bam_exists"] == 1
    assert meta["path_checks"]["mirror"]["status"] == "OK"


def test_dmp_acela_recheck_updates_bam_exists(db):
    envelope = {
        "path": "/dmp/mirror/impact468/I/N/dev.bam",
        "metadata": {
            "sample": "P-00ACEL02-T01-IM6",
            "type": "T",
            "assay": "IM6",
            "patient": {"cmo": "ACEL02", "dmp": "P-00ACEL02"},
            "cmo_assay": "IMPACT468",
        },
        "pathChecks": {"mirror": {"status": "OK", "size_bytes": 1, "checked_at": "t"}},
    }
    assert dispatch(db, DMP_SAMPLE, envelope)["status"] == "ok"
    # A later pathCheck reports the bam gone: bam_exists flips to 0.
    envelope["pathChecks"]["mirror"]["status"] = "MISSING"
    assert dispatch(db, DMP_SAMPLE, envelope)["status"] == "ok"
    sample = db.scalar(
        select(Sample).where(Sample.primary_id == "P-00ACEL02-T01-IM6")
    )
    assert sample.additional_metadata["bam_exists"] == 0


def test_dmp_envelope_non_dict_metadata_error_not_crash(db):
    # An envelope whose metadata is not a dict is NOT an envelope (DA1
    # pass-through): with no top-level 'sample' id the handler reports an
    # error result — it must not crash and must not create a row.
    result = dispatch(db, DMP_SAMPLE, {
        "path": "/dmp/mirror/impact468/I/N/dev.bam",
        "metadata": "corrupt",
        "pathChecks": {"mirror": {"status": "OK", "size_bytes": 1, "checked_at": "t"}},
    })
    assert result["status"] == "error"
    assert "sample" in result["detail"]
    assert db.scalar(select(Sample).limit(1)) is None


def _runid_request(run_ids_by_lib):
    """New-request payload whose single tumor carries the given runIds
    spread across libraries (one run per library entry)."""
    return {
        "igoRequestId": "99909_RUN",
        "requestJson": json.dumps(
            {"requestId": "99909_RUN", "projectId": "PRJ_RUN", "dataAccessEmails": []}
        ),
        "samples": [
            {
                "primaryId": "RUNID_T1",
                "cmoSampleName": "RUN-T1",
                "cmoPatientId": "C-RUN-1",
                "sampleType": "Biopsy",
                "tumorOrNormal": "Tumor",
                "genePanel": "HC_IMPACT",
                "baitSet": "IMPACT505_BAITS",
                "libraries": [
                    {"runs": [{"runId": rid, "runMode": "NovaSeq X", "runDate": "2026-01-01"}]}
                    for rid in run_ids_by_lib
                ],
            }
        ],
    }


def _stored_run_ids(db):
    sample = db.scalar(select(Sample).where(Sample.primary_id == "RUNID_T1"))
    assert sample is not None
    return (sample.additional_metadata or {}).get("run_ids")


def test_new_request_carries_run_ids(db):
    # ARGOS pooled beagle-exact matching reads additional_metadata["run_ids"]
    # (raw runIds, normalized at pairing time). SMILE carries runId in
    # libraries[].runs[].runId — ingest must accumulate it, deduped,
    # order-preserving (mirrors import_beagle_dump._accumulate_run_ids).
    result = dispatch(db, NEW_REQUEST, _runid_request(["ST-001_1", "ST-002_2", "ST-001_1"]))
    assert result["status"] == "ok"
    assert _stored_run_ids(db) == ["ST-001_1", "ST-002_2"]


def test_new_request_rerun_accumulates_run_ids(db):
    dispatch(db, NEW_REQUEST, _runid_request(["ST-001_1"]))
    # A later message for the same sample adds a run; prior runIds survive
    # (beagle accumulates distinct runIds across the sample's history).
    dispatch(db, NEW_REQUEST, _runid_request(["ST-003_3", "ST-001_1"]))
    assert _stored_run_ids(db) == ["ST-001_1", "ST-003_3"]


def test_sample_update_accumulates_run_ids(db):
    dispatch(db, NEW_REQUEST, _runid_request(["ST-001_1"]))
    result = dispatch(
        db,
        SAMPLE_UPDATE,
        {
            "latestSampleMetadata": {
                "primaryId": "RUNID_T1",
                "igoRequestId": "99909_RUN",
                "libraries": [{"runs": [{"runId": "ST-004_4", "runMode": "NovaSeq X"}]}],
            }
        },
    )
    assert result["status"] == "ok"
    assert _stored_run_ids(db) == ["ST-001_1", "ST-004_4"]


def test_router_dispatch_returns_200_shape(monkeypatch, db, caplog):
    caplog.set_level(logging.INFO)
    monkeypatch.setattr(database.settings, "nats_ingest_token", "secret")
    body = NatsIngestIn(subject=REQUEST_UPDATE, payload=[{"id": "x"}])
    result = ingest_nats(body, db, x_nats_token="secret")
    assert set(result) == {"subject", "status", "detail"}
    assert result["subject"] == REQUEST_UPDATE
    assert result["status"] == "ok"
    # The entry names no known request: reported in the detail line.
    assert "1 missing" in result["detail"]


def test_router_accepts_list_payload(monkeypatch, db, caplog):
    """request-update bodies are JSON arrays; they must dispatch, not 422."""
    caplog.set_level(logging.INFO)
    monkeypatch.setattr(database.settings, "nats_ingest_token", "secret")
    body = NatsIngestIn(subject=REQUEST_UPDATE, payload=[{"igoRequestId": "x"}])
    result = ingest_nats(body, db, x_nats_token="secret")
    assert result["status"] == "ok"
    # The named request has no sample rows: reported as missing, nothing
    # created.
    assert "1 missing" in result["detail"]


def test_router_unknown_subject_is_422(monkeypatch, db):
    monkeypatch.setattr(database.settings, "nats_ingest_token", "secret")
    body = NatsIngestIn(subject="MDB_STREAM.server.cpt-gateway.bogus", payload={})
    with pytest.raises(HTTPException) as exc:
        ingest_nats(body, db, x_nats_token="secret")
    assert exc.value.status_code == 422


def test_router_rejects_everything_when_token_unconfigured(monkeypatch, db):
    """Fail-closed: no token configured => 403 even with a presented header."""
    monkeypatch.setattr(database.settings, "nats_ingest_token", "")
    body = NatsIngestIn(subject=NEW_REQUEST, payload={})
    with pytest.raises(HTTPException) as exc:
        ingest_nats(body, db, x_nats_token="anything")
    assert exc.value.status_code == 403
    with pytest.raises(HTTPException) as exc_missing:
        ingest_nats(body, db, x_nats_token=None)
    assert exc_missing.value.status_code == 403


def test_router_token_rejects_wrong_or_missing(monkeypatch, db):
    monkeypatch.setattr(database.settings, "nats_ingest_token", "secret")
    body = NatsIngestIn(subject=NEW_REQUEST, payload={})
    with pytest.raises(HTTPException) as wrong:
        ingest_nats(body, db, x_nats_token="nope")
    assert wrong.value.status_code == 403
    with pytest.raises(HTTPException) as missing:
        ingest_nats(body, db, x_nats_token=None)
    assert missing.value.status_code == 403
    # The right token passes auth and dispatches normally.
    result = ingest_nats(body, db, x_nats_token="secret")
    assert result["status"] == "ok"


def _live_nats_available() -> bool:
    """True if a NATS server answers at 127.0.0.1:4222 with MDB_STREAM."""
    try:
        import asyncio

        import nats

        async def probe() -> bool:
            try:
                nc = await nats.connect(servers=[LIVE_NATS_URL])
            except Exception:
                return False
            try:
                await nc.jetstream().stream_info("MDB_STREAM")
                return True
            except Exception:
                return False
            finally:
                await nc.close()

        return asyncio.run(probe())
    except Exception:
        return False


@pytest.mark.skipif(
    not _live_nats_available(),
    reason="no live NATS server with MDB_STREAM at 127.0.0.1:4222",
)
def test_live_nats_round_trip():
    """Publish a vendored fixture to the live dev stream and pull it back."""
    import asyncio

    import nats

    fixture_path = FIXTURE_DIR / "99908_C_new_request.json"
    original = fixture_path.read_bytes()

    async def run() -> bytes:
        nc = await nats.connect(servers=[LIVE_NATS_URL])
        sub = None
        try:
            js = nc.jetstream()
            ack = await js.publish(NEW_REQUEST, original)
            assert ack.stream == "MDB_STREAM"
            sub = await js.pull_subscribe(NEW_REQUEST, stream="MDB_STREAM")
            # Ephemeral consumer, deliver_policy all: our message must be in
            # the fetched batch (compare bytes rather than assuming order).
            msgs = await sub.fetch(batch=64, timeout=10.0)
            for msg in msgs:
                if msg.data == original:
                    return msg.data
            await sub.fetch(batch=64, timeout=5.0)  # drain, then fail below
            raise AssertionError("published message not found in stream")
        finally:
            if sub is not None:
                await sub.unsubscribe()
            await nc.close()

    data = asyncio.run(run())
    assert json.loads(data) == json.loads(original)


# ---------------------------------------------------------------------------
# BAM registry live feed (BAM_REGISTRY_TICKETS.md C3): messages on the
# ACELA_BAMS_ALL subject — flat top-level bam-table columns (ACELA Java
# full() contract) plus a metadata object in the dmp-sample envelope
# vocabulary. Synthetic patient ids only (PHI rule).
# ---------------------------------------------------------------------------

BAM_REGISTRY = "ACELA_BAMS_ALL"


def _bam_registry_message(**overrides):
    """One synthetic ACELA bam-registry message (Java ``full()`` shape)."""
    msg = {
        "schema": "IMPACT",
        "bam_id": 900123,
        "change_seq": 100,
        "visible": True,
        "active": True,
        "consent": True,
        "dmp_id": "P-00ACEL04",
        "anon_id": "acel04t01im6",
        "cmo_id": "ACEL04",
        "file_type": "BAM",
        "file_group": "ACELA_MIRROR",
        "path_mirror": "/dmp/mirror/impact468/I/T/acel04t01im6.bam",
        "path_dms": "/dms/archive/acel04t01im6.bam",
        "mirror_status": "OK",
        "metadata": {
            "sample": "P-00ACEL04-T01-IM6",
            "type": "T",
            "assay": "IM6",
            "cmo_assay": "IMPACT468",
            "coverage": 512,
            "project_name": "poolB",
        },
    }
    msg.update(overrides)
    return msg


def _get_registry_row(db, sample_id="P-00ACEL04-T01-IM6"):
    return db.scalar(select(Sample).where(Sample.primary_id == sample_id))


def test_bam_registry_dispatch_routes_message(db):
    # A bam-registry message on ACELA_BAMS_ALL routes to the registry
    # handler (an unrouted subject would report 'unknown subject').
    result = dispatch(db, BAM_REGISTRY, _bam_registry_message())
    assert result["status"] == "ok"
    assert result["summary"]["action"] == "created"
    assert result["summary"]["bam_id"] == 900123
    assert result["summary"]["change_seq"] == 100


def test_bam_registry_full_message_maps_fields(db):
    # Accept: field mapping via synthetic fixture — every mapped column
    # lands where the ticket's field-mapping table says it should.
    result = dispatch(db, BAM_REGISTRY, _bam_registry_message())
    assert result["status"] == "ok"
    row = _get_registry_row(db)
    assert row is not None
    assert row.sample_type == "DMP"
    assert row.tumor_or_normal == "TUMOR"
    # Top-level identity columns -> patient__dmp / patient__cmo / anon_id
    # (the handler presents dmp_id/cmo_id in the translator's patient
    # vocabulary — "accept both" shapes).
    assert row.patient__dmp == "P-00ACEL04"
    assert row.patient__cmo == "C-ACEL04"
    assert row.anon_id == "acel04t01im6"
    assert row.consent is True
    # Registry columns (alembic 0009).
    assert row.change_seq == 100
    assert row.source_active is True
    # Assay vocabulary unchanged from the dmp-sample path.
    assert row.gene_panel == "IMPACT468"
    assert row.bait_set == "IMPACT468"
    # file_group stays the provenance tag; ACELA's rides in metadata.
    assert row.file_group == "DMP BAMs"
    meta = row.additional_metadata
    assert meta["bam_path"] == "/dmp/mirror/impact468/I/T/acel04t01im6.bam"
    assert meta["bam_exists"] == 1
    assert meta["bam_id"] == 900123
    assert meta["file_type"] == "BAM"
    assert meta["file_group"] == "ACELA_MIRROR"
    assert meta["path_dms"] == "/dms/archive/acel04t01im6.bam"
    assert meta["coverage"] == 512
    # visible/schema are ignored (DECIDED 2026-12-16) — never stored.
    assert "visible" not in meta
    assert "schema" not in meta
    # Column-mapped registry fields are not duplicated into metadata.
    assert "change_seq" not in meta
    assert "active" not in meta
    assert "consent" not in meta


def test_bam_registry_stale_change_seq_skipped(db):
    # Accept: stale change_seq skipped — stored seq present AND incoming
    # <= stored -> skip the write (per-row compare-and-skip).
    first = dispatch(
        db, BAM_REGISTRY, _bam_registry_message(change_seq=100, consent=False)
    )
    assert first["status"] == "ok"
    # Equal sequence is stale (<=) — its consent flip must NOT apply.
    equal = dispatch(
        db, BAM_REGISTRY, _bam_registry_message(change_seq=100, consent=True)
    )
    assert equal["status"] == "skipped"
    assert "change_seq" in equal["detail"]
    # Strictly older is stale too.
    older = dispatch(
        db, BAM_REGISTRY, _bam_registry_message(change_seq=99, consent=True)
    )
    assert older["status"] == "skipped"
    row = _get_registry_row(db)
    assert row.change_seq == 100
    assert row.consent is False
    # A newer sequence applies normally.
    newer = dispatch(
        db, BAM_REGISTRY, _bam_registry_message(change_seq=101, consent=True)
    )
    assert newer["status"] == "ok"
    row = _get_registry_row(db)
    assert row.change_seq == 101
    assert row.consent is True


def test_bam_registry_accepts_when_stored_change_seq_missing(db):
    # Accept: missing stored change_seq -> accept (legacy/backfill-blind
    # rows must not be frozen out of the live feed).
    db.add(Sample(
        primary_id="P-00ACEL04-T01-IM6",
        cmo_sample_name="P-00ACEL04-T01-IM6",
        sample_type="DMP",
        tumor_or_normal="TUMOR",
        gene_panel="IMPACT468",
        bait_set="IMPACT468",
        file_group="DMP BAMs",
    ))
    db.commit()
    result = dispatch(db, BAM_REGISTRY, _bam_registry_message(change_seq=5))
    assert result["status"] == "ok"
    row = _get_registry_row(db)
    assert row.change_seq == 5


def test_bam_registry_tombstone_unknown_bam_skipped(db, caplog):
    # Accept: unknown-bam tombstone skipped — active=false for a sample
    # we never saw is logged and skipped; a deletion event must never
    # CREATE a row (the backfill exports only active=true).
    with caplog.at_level(logging.WARNING, logger="syzygy.nats_ingest"):
        result = dispatch(
            db, BAM_REGISTRY, _bam_registry_message(active=False, change_seq=7)
        )
    assert result["status"] == "skipped"
    assert "tombstone" in result["detail"].lower()
    assert _get_registry_row(db) is None
    assert db.scalar(select(Sample).limit(1)) is None
    assert "tombstone" in caplog.text.lower()


def test_bam_registry_known_tombstone_stores_source_active_false(db):
    # Accept: known tombstone stores source_active=false and KEEPS the
    # row (never deleted — mirrors redacted semantics; C5 excludes it
    # from new pairings).
    created = dispatch(db, BAM_REGISTRY, _bam_registry_message(change_seq=1))
    assert created["status"] == "ok"
    killed = dispatch(
        db, BAM_REGISTRY, _bam_registry_message(change_seq=2, active=False)
    )
    assert killed["status"] == "ok"
    row = _get_registry_row(db)
    assert row is not None
    assert row.source_active is False
    assert row.change_seq == 2


def test_bam_registry_schema_int_one_is_known_no_warn(db, caplog):
    # The live wire value is the INTEGER 1 (BamMessage.SCHEMA in
    # mskcc/acela nats-bam-feed, verified 2026-12-22): known schema ->
    # processed with NO forward-tolerance WARN.
    with caplog.at_level(logging.WARNING, logger="syzygy.nats_ingest"):
        result = dispatch(db, BAM_REGISTRY, _bam_registry_message(schema=1))
    assert result["status"] == "ok"
    assert "unknown schema" not in caplog.text
    assert _get_registry_row(db) is not None


def test_bam_registry_unknown_schema_warns_and_continues(db, caplog):
    # Accept: schema WARN — known values forward-tolerate; unknown ones
    # WARN and keep processing, never reject.
    with caplog.at_level(logging.WARNING, logger="syzygy.nats_ingest"):
        result = dispatch(
            db, BAM_REGISTRY, _bam_registry_message(schema="FUTURE_SCHEMA_X")
        )
    assert result["status"] == "ok"
    assert "unknown schema" in caplog.text
    assert _get_registry_row(db) is not None
    # A missing schema also warns and keeps processing (newer sequence so
    # the row is not stale-skipped by the first dispatch's change_seq).
    msg = _bam_registry_message(change_seq=101)
    del msg["schema"]
    with caplog.at_level(logging.WARNING, logger="syzygy.nats_ingest"):
        result = dispatch(db, BAM_REGISTRY, msg)
    assert result["status"] == "ok"
    assert "unknown schema" in caplog.text


def test_bam_registry_missing_sample_id_is_error(db):
    # Malformed messages report an error result (router 422) — no crash,
    # no row created.
    msg = _bam_registry_message()
    msg["metadata"] = {"type": "T"}  # no sample
    result = dispatch(db, BAM_REGISTRY, msg)
    assert result["status"] == "error"
    assert "sample" in result["detail"]
    result = dispatch(db, BAM_REGISTRY, {"schema": "IMPACT", "active": True})
    assert result["status"] == "error"
    assert db.scalar(select(Sample).limit(1)) is None


def test_bam_registry_mirror_not_ok_sets_bam_exists_zero(db):
    # bam_exists is 1 iff mirror_status == "OK" (the C3 flatten rule).
    assert dispatch(
        db, BAM_REGISTRY, _bam_registry_message(mirror_status="MISSING")
    )["status"] == "ok"
    row = _get_registry_row(db)
    assert row.additional_metadata["bam_exists"] == 0


def test_bam_registry_partial_message_never_clears_stored(db):
    # A partial message without the optional top-level columns must not
    # clear stored values (the handler carries only present keys; the
    # translator's None rule + source-absent guards do the rest).
    dispatch(db, BAM_REGISTRY, _bam_registry_message(change_seq=1))
    msg = _bam_registry_message()
    for key in ("consent", "active", "change_seq", "dmp_id", "cmo_id", "anon_id"):
        del msg[key]
    msg["metadata"] = {"sample": "P-00ACEL04-T01-IM6", "type": "T", "assay": "IM6"}
    result = dispatch(db, BAM_REGISTRY, msg)
    assert result["status"] == "ok"
    row = _get_registry_row(db)
    assert row.consent is True               # not cleared
    assert row.source_active is True         # not tombstoned
    assert row.change_seq == 1               # not cleared
    # Name-parse imputation cannot help here: the ACELA patient id is
    # not P-<digits>, so only the stored value survives.
    assert row.patient__dmp == "P-00ACEL04"
    assert row.anon_id == "acel04t01im6"     # not cleared


# ---------------------------------------------------------------------------
# Poison-pill guard (issue #52): samples.gene_panel is NOT NULL, so a NEW
# row whose record does not resolve to a gene panel would raise
# IntegrityError -> 500 -> the durable consumer (bam-consumer /
# smile-listener) never acks and JetStream redelivers the same message
# forever — ONE bad row wedging the stream. The guard skips + acks
# (status "skipped" -> router 200; only "error" 422s). A non-empty
# cmo_assay passes through VERBATIM as the panel and must still CREATE —
# the guard fires only when cmo_assay is absent/empty AND assay is
# absent/empty/not in ASSAY_MAPPING. Synthetic PHI-safe ids only.
# ---------------------------------------------------------------------------

def _poison_record(**overrides):
    """A DMP record with NO assay keys at all (unresolvable gene panel)."""
    record = {
        "sample": "P-9900520-T01-IM6",
        "type": "T",
        "patient": {"cmo": "DMPAT52", "dmp": "P-9900520"},
        "coverage": 1,
    }
    record.update(overrides)
    return record


def _get_poison_row(db, sample_id="P-9900520-T01-IM6"):
    return db.scalar(select(Sample).where(Sample.primary_id == sample_id))


def test_dmp_unresolvable_gene_panel_skipped(db, caplog):
    # Accept 1: a new-row message with NO assay keys at all -> status
    # "skipped", NO row created, and the WARN names the sample_id.
    with caplog.at_level(logging.WARNING, logger="syzygy.nats_ingest"):
        result = dispatch(db, DMP_SAMPLE, _poison_record())
    assert result["status"] == "skipped"
    assert result["summary"]["sample_id"] == "P-9900520-T01-IM6"
    assert result["summary"]["action"] == "skipped_unresolvable_gene_panel"
    assert "gene panel" in result["detail"]
    assert _get_poison_row(db) is None
    assert db.scalar(select(Sample).limit(1)) is None
    assert "P-9900520-T01-IM6" in caplog.text


def test_router_unresolvable_gene_panel_is_200_not_422(monkeypatch, db):
    # Accept 1 (HTTP level): "skipped" is NOT "error" — the router returns
    # the 200 body so the consumer acks; only status "error" 422s (which
    # would keep the redelivery loop alive).
    monkeypatch.setattr(database.settings, "nats_ingest_token", "secret")
    body = NatsIngestIn(subject=DMP_SAMPLE, payload=_poison_record())
    result = ingest_nats(body, db, x_nats_token="secret")
    assert result["status"] == "skipped"
    assert result["subject"] == DMP_SAMPLE
    assert db.scalar(select(Sample).limit(1)) is None


def test_dmp_unknown_assay_without_cmo_assay_skipped(db, caplog):
    # Accept 2: assay not in ASSAY_MAPPING and no cmo_assay -> same skip.
    with caplog.at_level(logging.WARNING, logger="syzygy.nats_ingest"):
        result = dispatch(
            db, DMP_SAMPLE,
            _poison_record(
                sample="P-9900521-T01-X", assay="NOT-A-REAL-PANEL-9000"
            ),
        )
    assert result["status"] == "skipped"
    assert result["summary"]["action"] == "skipped_unresolvable_gene_panel"
    assert _get_poison_row(db, "P-9900521-T01-X") is None
    # The WARN names the raw (non-PHI) assay value.
    assert "NOT-A-REAL-PANEL-9000" in caplog.text
    # An explicitly EMPTY cmo_assay + EMPTY assay is unresolvable too.
    result = dispatch(
        db, DMP_SAMPLE,
        _poison_record(sample="P-9900524-T01-X", cmo_assay="", assay=""),
    )
    assert result["status"] == "skipped"
    assert _get_poison_row(db, "P-9900524-T01-X") is None


def test_dmp_unknown_cmo_assay_passes_through_and_creates(db):
    # Accept 3 (regression guard against the wrong premise): an unknown
    # but NON-EMPTY cmo_assay resolves VERBATIM as the panel — the row is
    # created; the poison-pill guard must not fire on it.
    rec = _dmp_record(sample="P-9900522-T01-X", cmo_assay="NOT-A-REAL-PANEL-9000")
    del rec["assay"]
    result = dispatch(db, DMP_SAMPLE, rec)
    assert result["status"] == "ok"
    assert result["summary"]["action"] == "created"
    row = _get_poison_row(db, "P-9900522-T01-X")
    assert row is not None
    assert row.gene_panel == "NOT-A-REAL-PANEL-9000"
    assert row.bait_set == "NOT-A-REAL-PANEL-9000"


def test_dmp_existing_row_partial_without_assay_keys_updates(db):
    # Accept 4: the guard is create-path only — an existing row's partial
    # update without assay keys still updates (no-clobber intact).
    dispatch(db, DMP_SAMPLE, _dmp_record())
    result = dispatch(
        db, DMP_SAMPLE, {"sample": "P-7700123-T01-IM6", "coverage": 99}
    )
    assert result["status"] == "ok"
    assert result["summary"]["action"] == "updated"
    row = _get_dmp_row(db)
    assert row.additional_metadata["coverage"] == 99
    assert row.gene_panel == "IMPACT468"


def test_bam_registry_unresolvable_gene_panel_skipped(db, caplog):
    # Accept 5: handle_bam_registry delegates to handle_dmp_sample, so the
    # guard covers the bam-registry subject too — an active=true message
    # whose metadata carries no assay keys skips (acked), never 500-loops.
    msg = _bam_registry_message(bam_id=900777, change_seq=1)
    msg["metadata"] = {"sample": "P-9900523-T01-IM6", "type": "T", "coverage": 5}
    with caplog.at_level(logging.WARNING, logger="syzygy.nats_ingest"):
        result = dispatch(db, BAM_REGISTRY, msg)
    assert result["status"] == "skipped"
    assert result["summary"]["action"] == "skipped_unresolvable_gene_panel"
    assert result["summary"]["sample_id"] == "P-9900523-T01-IM6"
    assert _get_registry_row(db, "P-9900523-T01-IM6") is None
    assert db.scalar(select(Sample).limit(1)) is None
    assert "P-9900523-T01-IM6" in caplog.text
