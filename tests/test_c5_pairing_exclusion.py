"""C5 (BAM_REGISTRY_TICKETS.md): pairing exclusion for ``source_active == false``.

The BAM-registry ingest (ACELA_BAMS_ALL) stamps ``samples.source_active``
with the ACELA ``active`` flag. NULL = legacy/active (the column
postdates the rows); False = source deletion. A source-inactive sample
is excluded from pairing exactly like a redacted one (spec R1):
candidate queries and bulk sweeps skip it, an explicit trigger on it
returns 400, candidate listings still show it (flagged), and existing
pairings are never retired. This supersedes the 2026-11-20 store-only
decision for ``active`` (DMP_ACELA_ENVELOPE_TICKETS.md).

Synthetic fixtures only (PHI rule).
"""

from datetime import datetime, timezone
from uuid import uuid4

import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from syzygy.database import Base
from syzygy.models import BaitSet, PairingLogic, PairingTable, Sample
from syzygy.pairing_service import (
    is_pairable,
    possible_matches,
    trigger_pairing,
    trigger_pairing_for_unpaired_tumors,
)
from syzygy.schemas import TumorOrNormal

ACTOR = {"email": "c5-test@lab.test"}


@pytest.fixture()
def db():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(bind=engine)
    SessionLocal = sessionmaker(bind=engine, expire_on_commit=False)
    session = SessionLocal()
    logic = PairingLogic(name="ACCESS", strategy_name="default")
    session.add(logic)
    session.flush()
    session.add(BaitSet(bait_set="B1", pairing_logic_id=logic.id))
    session.commit()
    yield session
    session.close()
    engine.dispose()


def _logic(db, name="ACCESS", strategy="default"):
    logic = db.scalar(select(PairingLogic).where(PairingLogic.name == name))
    if logic is None:
        logic = PairingLogic(name=name, strategy_name=strategy)
        db.add(logic)
        db.commit()
        db.refresh(logic)
    return logic


def _sample(db, role, cmo="CMO-1", panel="P1", bait="B1", request_id="REQ-1",
            sample_type="tissue", **kw):
    s = Sample(
        primary_id=f"PID-{uuid4().hex[:10]}",
        cmo_sample_name=f"CMO-{uuid4().hex[:10]}",
        patient__cmo=cmo,
        gene_panel=panel,
        bait_set=bait,
        request_id=request_id,
        tumor_or_normal=role,
        sample_type=sample_type,
        **kw,
    )
    db.add(s)
    db.commit()
    db.refresh(s)
    return s


def _dmp_sample(db, role, patient="P-1", pool="POOL-1", **kw):
    kwargs = dict(
        primary_id=f"DMP-{uuid4().hex[:10]}",
        cmo_sample_name=f"DMPN-{uuid4().hex[:10]}",
        tumor_or_normal=role,
        patient__cmo="C-1",
        patient__dmp=patient,
        sample_type="DMP",
        gene_panel="IMPACT468",
        bait_set=None,
        run_mode=None,
        preservation=None,
        sample_origin=None,
        additional_metadata={"pool_id": pool},
    )
    kwargs.update(kw)
    s = Sample(**kwargs)
    db.add(s)
    db.commit()
    db.refresh(s)
    return s


def _latest_rows(db, logic, tumor):
    return list(
        db.scalars(
            select(PairingTable).where(
                PairingTable.tumor_id == tumor.id,
                PairingTable.pairing_logic_id == logic.id,
                PairingTable.latest == True,  # noqa: E712
            )
        ).all()
    )


# -- the chokepoint -----------------------------------------------------------


def test_is_pairable_source_active_matrix():
    assert is_pairable(None) is False
    assert is_pairable(Sample(redacted=False, source_active=None)) is True
    assert is_pairable(Sample(redacted=False, source_active=True)) is True
    # C5: source deletion never pairs.
    assert is_pairable(Sample(redacted=False, source_active=False)) is False
    # Redaction keeps its own message/semantics (spec R1).
    assert is_pairable(Sample(redacted=True, source_active=None)) is False
    assert is_pairable(Sample(redacted=True, source_active=False)) is False


# -- the two-candidate fixture (acceptance) ------------------------------------


def test_two_candidate_fixture_inactive_excluded_active_pairs(db):
    """The C5 acceptance fixture: two candidate normals for one tumor —
    the source-inactive one is excluded, the active one still pairs."""
    logic = _logic(db)
    tumor = _sample(db, TumorOrNormal.TUMOR.value)
    n_inactive = _sample(db, TumorOrNormal.NORMAL.value, source_active=False)
    n_active = _sample(db, TumorOrNormal.NORMAL.value, source_active=None)

    pairing = trigger_pairing(
        db, tumor, logic, "explicit", commit=True, actor=ACTOR
    )
    assert pairing is not None
    assert pairing.normal_id == n_active.id
    assert pairing.normal_id != n_inactive.id
    # The inactive row is simply never selected — no pairing, no history.
    assert _latest_rows(db, logic, tumor)[0].normal_id == n_active.id


def test_null_source_active_is_pairable_legacy(db):
    """NULL (legacy rows — the column postdates them) pairs as before."""
    logic = _logic(db)
    tumor = _sample(db, TumorOrNormal.TUMOR.value)
    normal = _sample(db, TumorOrNormal.NORMAL.value, source_active=None)
    pairing = trigger_pairing(
        db, tumor, logic, "explicit", commit=True, actor=ACTOR
    )
    assert pairing is not None
    assert pairing.normal_id == normal.id


# -- explicit trigger -> 400 (mirroring redacted) ------------------------------


def test_explicit_trigger_inactive_tumor_400(db):
    logic = _logic(db)
    tumor = _sample(db, TumorOrNormal.TUMOR.value, source_active=False)
    _sample(db, TumorOrNormal.NORMAL.value)
    with pytest.raises(HTTPException) as exc:
        trigger_pairing(db, tumor, logic, "manual", commit=False, actor=ACTOR)
    assert exc.value.status_code == 400
    detail = str(exc.value.detail).lower()
    assert "inactive" in detail and "source" in detail


def test_explicit_trigger_inactive_normal_400(db):
    logic = _logic(db)
    tumor = _sample(db, TumorOrNormal.TUMOR.value)
    n_inactive = _sample(db, TumorOrNormal.NORMAL.value, source_active=False)
    with pytest.raises(HTTPException) as exc:
        trigger_pairing(
            db, tumor, logic, "explicit", normal_id=n_inactive.id,
            commit=False, actor=ACTOR,
        )
    assert exc.value.status_code == 400
    detail = str(exc.value.detail).lower()
    assert "inactive" in detail and "source" in detail


def test_automatic_trigger_inactive_tumor_skipped(db):
    """Automatic triggers skip an inactive tumor (None) — never a 400."""
    logic = _logic(db)
    tumor = _sample(db, TumorOrNormal.TUMOR.value, source_active=False)
    _sample(db, TumorOrNormal.NORMAL.value)
    assert (
        trigger_pairing(db, tumor, logic, "automatic", commit=False) is None
    )


# -- bulk sweep exclusion -------------------------------------------------------


def test_bulk_sweep_skips_inactive_tumor(db):
    logic = _logic(db)
    # Two unpaired tumors, each with a matching normal available.
    t_inactive = _sample(db, TumorOrNormal.TUMOR.value, source_active=False)
    n_for_inactive = _sample(db, TumorOrNormal.NORMAL.value)
    t_active = _sample(db, TumorOrNormal.TUMOR.value, source_active=None)
    n_for_active = _sample(db, TumorOrNormal.NORMAL.value)

    summary = trigger_pairing_for_unpaired_tumors(db)

    assert _latest_rows(db, logic, t_active), "the active tumor still pairs"
    assert not _latest_rows(db, logic, t_inactive), (
        "the source-inactive tumor is skipped by the sweep even though a "
        "matching normal exists"
    )
    # Sanity: the fixture really offered both tumors a candidate.
    assert n_for_inactive is not None and n_for_active is not None


# -- DMP candidate queries -------------------------------------------------------


def test_dmp_two_candidate_row_set_excludes_inactive(db):
    logic = _logic(db, name="DMP", strategy="dmp")
    tumor = _dmp_sample(db, TumorOrNormal.TUMOR.value)
    n_inactive = _dmp_sample(db, TumorOrNormal.NORMAL.value, source_active=False)
    n_active = _dmp_sample(db, TumorOrNormal.NORMAL.value, source_active=None)

    trigger_pairing(db, tumor, logic, "manual", commit=True, actor=ACTOR)
    rows = _latest_rows(db, logic, tumor)
    assert {r.normal_id for r in rows} == {n_active.id}
    assert n_inactive.id not in {r.normal_id for r in rows}


def test_dmp_inactive_tumor_row_set_empty(db):
    logic = _logic(db, name="DMP", strategy="dmp")
    tumor = _dmp_sample(db, TumorOrNormal.TUMOR.value, source_active=False)
    _dmp_sample(db, TumorOrNormal.NORMAL.value)
    assert (
        trigger_pairing(db, tumor, logic, "automatic", commit=True) is None
    )
    assert not _latest_rows(db, logic, tumor)


# -- existing pairings are untouched --------------------------------------------


def test_source_inactive_lands_after_pairing_pairing_survives(db):
    logic = _logic(db)
    tumor = _sample(db, TumorOrNormal.TUMOR.value)
    normal = _sample(db, TumorOrNormal.NORMAL.value)
    pairing = trigger_pairing(
        db, tumor, logic, "explicit", commit=True, actor=ACTOR
    )
    assert pairing is not None

    # The source deletion lands afterwards — the pairing is NOT retired.
    normal.source_active = False
    db.commit()

    again = trigger_pairing(
        db, tumor, logic, "automatic", commit=True, actor=ACTOR
    )
    assert again is not None
    assert again.id == pairing.id
    rows = _latest_rows(db, logic, tumor)
    assert len(rows) == 1 and rows[0].normal_id == normal.id

    # A bulk sweep does not retire it either (the tumor is already paired).
    trigger_pairing_for_unpaired_tumors(db)
    rows = _latest_rows(db, logic, tumor)
    assert len(rows) == 1 and rows[0].normal_id == normal.id


# -- candidate listings: listed, flagged, unselectable ---------------------------


def test_possible_matches_flags_inactive_candidate(db):
    logic = _logic(db)
    tumor = _sample(db, TumorOrNormal.TUMOR.value)
    n_inactive = _sample(db, TumorOrNormal.NORMAL.value, source_active=False)
    n_active = _sample(db, TumorOrNormal.NORMAL.value)

    result = possible_matches(db, tumor, logic)
    entries = {}
    for e in result.get("other_matches", []):
        sample = e.get("sample")
        entries[getattr(sample, "id", None)] = e

    inactive = entries.get(n_inactive.id)
    assert inactive is not None, "the inactive candidate is still listed"
    assert inactive.get("matched") is False
    assert "inactive" in str(inactive).lower()

    active = entries.get(n_active.id)
    assert active is not None
    assert active.get("matched") is True


# -- tempo patient-wide tier ------------------------------------------------------


def test_tempo_patient_wide_tier_excludes_inactive(db):
    logic = _logic(db, name="TEMPO", strategy="tempo")
    tumor = _sample(db, TumorOrNormal.TUMOR.value, cmo="CMO-T",
                    run_mode="NovaSeq X")
    n_inactive = _sample(db, TumorOrNormal.NORMAL.value, cmo="CMO-T",
                         run_mode="NovaSeq X", source_active=False,
                         sequencing_date=datetime(2026, 1, 2,
                                                  tzinfo=timezone.utc))
    n_active = _sample(db, TumorOrNormal.NORMAL.value, cmo="CMO-T",
                       run_mode="NovaSeq X", source_active=None,
                       sequencing_date=datetime(2026, 1, 1,
                                                tzinfo=timezone.utc))

    pairing = trigger_pairing(
        db, tumor, logic, "manual", commit=True, actor=ACTOR
    )
    assert pairing is not None
    assert pairing.normal_id == n_active.id