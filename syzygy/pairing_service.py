from datetime import datetime
from typing import Any, Callable, Optional
from uuid import UUID

from fastapi import HTTPException
from sqlalchemy import and_, exists, func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, aliased

from syzygy import audit
from syzygy.models import (
    DMP_LOGIC_NAME,
    HARMONY_LOGIC_NAME,
    BaitSet,
    PairingLogic,
    PairingTable,
    PooledMachine,
    Sample,
    utcnow,
)
from syzygy.bait_sets import (
    classify_bait_set,
    consent_gate_condition,
    resolve_bait_set_logic,
)
from syzygy.pairing_strategies import (
    get_pairing_strategy,
    source_active_pairable,
    strategies,
)
from syzygy.schemas import TumorOrNormal


# Bulk passes (DMP / HARMONY) commit every ``N`` newly-paired tumors
# instead of per created pairing: each per-row commit is a per-row
# fsync, and stacking it over ~150k tumors is one of the stacked causes
# of the hours-long bulk pass. A plain int default (not a FastAPI
# ``Query``) so the service stays directly callable from tests without a
# request context.
BULK_PASS_COMMIT_BATCH_SIZE = 500


def ensure_pooled_machine(db: Session, sample: Sample) -> Optional[PooledMachine]:
    """Advisory pooled_machines registry: auto-register the pool machine
    of an ingested Pooled Normal sample.

    When a sample with ``sample_type == "Pooled Normal"`` is ingested and
    its machine name (the raw ``run_mode``) has no pooled_machines row
    yet, insert one with ``machine_class="unknown"`` and
    ``machine_type=""`` so the pooled tier can pair it — with a visible
    warning note — instead of silently dropping the pair (the 2026-11-18
    NovaSeq X cohort incident). Idempotent: an existing row — an
    auto-registered "unknown" row, or a real class later set via the
    machines router — is never touched, and
    ``pairing_strategies.seed_pooled_machines`` skips existing rows the
    same way, so the two paths cannot fight. No-op for non-pooled
    samples and for pooled samples without a run_mode. Does NOT commit:
    the caller's transaction owns the commit. Returns the row (existing
    or newly added), or None when the sample is not a Pooled Normal with
    a machine name.
    """
    if sample is None:
        return None
    sample_type = str(getattr(sample, "sample_type", None) or "").strip()
    if sample_type.lower() != "pooled normal":
        return None
    name = str(getattr(sample, "run_mode", None) or "").strip()
    if not name:
        return None
    row = db.scalar(
        select(PooledMachine).where(
            func.lower(PooledMachine.machine_name) == name.lower()
        )
    )
    if row is None:
        row = PooledMachine(machine_name=name, machine_class="unknown", machine_type="")
        db.add(row)
        db.flush()
    return row


def _ensure_active(logic: PairingLogic) -> None:
    if not logic.active:
        raise HTTPException(status_code=400, detail=f"Pairing logic '{logic.name}' is not active")


# Pairing-logic names that alias a canonical row. IMPACT is the assay the
# ARGOS pipeline sequences, so IMPACT data is paired by the ARGOS logic;
# CHRONOS data is paired by the TEMPO logic. An exact-name match always
# wins; the alias is only consulted when no row carries the given name.
PAIRING_LOGIC_ALIASES: dict[str, str] = {
    "IMPACT": "ARGOS",
    "CHRONOS": "TEMPO",
}


def find_logic_by_name(db: Session, name: str) -> Optional[PairingLogic]:
    """Exact pairing-logic name lookup with alias fallback."""
    logic = db.scalar(select(PairingLogic).where(PairingLogic.name == name))
    if logic is None and name in PAIRING_LOGIC_ALIASES:
        logic = db.scalar(
            select(PairingLogic).where(PairingLogic.name == PAIRING_LOGIC_ALIASES[name])
        )
    return logic


def resolve_pairing_logic(
    db: Session,
    pairing_logic_id: Optional[UUID] = None,
    pairing_logic_name: Optional[str] = None,
    default_name: Optional[str] = None,
) -> Optional[PairingLogic]:
    logic: Optional[PairingLogic] = None
    if pairing_logic_id is not None:
        logic = db.get(PairingLogic, pairing_logic_id)
        if logic is None:
            raise HTTPException(status_code=404, detail="Pairing logic not found")
    elif pairing_logic_name is not None:
        logic = find_logic_by_name(db, pairing_logic_name)
        if logic is None:
            raise HTTPException(status_code=404, detail="Pairing logic not found")
    elif default_name is not None:
        logic = find_logic_by_name(db, default_name)
        if logic is None or not logic.active:
            return None

    if logic is not None:
        _ensure_active(logic)
    return logic


def resolve_filter_logic(db: Session, pairing_logic: Optional[str]) -> Optional[PairingLogic]:
    """Resolve the optional ``pairing_logic`` *listing-filter* param.

    Shared by GET /sample/, GET /patient/ and GET /request/. Unlike
    ``resolve_pairing_logic`` (pairing *execution*, which requires an
    active logic):

    - ``None`` / blank / ``ALL`` (any case) -> ``None``: no restriction
      (the listings' pre-pagination default behavior is untouched).
    - a known name -> that logic, active *or inactive* — browse filters
      are read-only, so an inactive logic may still scope a listing.
      Match order: exact name, ``PAIRING_LOGIC_ALIASES`` fallback, then a
      case-insensitive name match (hand-typed query params shouldn't 400
      on case; an exact match always wins).
    - an unknown name -> HTTP 400 (client error, so a typo never
      masquerades as an empty result set).
    """
    if pairing_logic is None or not pairing_logic.strip():
        return None
    name = pairing_logic.strip()
    if name.upper() == "ALL":
        return None
    logic = find_logic_by_name(db, name)
    if logic is None:
        logic = db.scalar(
            select(PairingLogic).where(func.lower(PairingLogic.name) == name.lower())
        )
    if logic is None:
        raise HTTPException(status_code=400, detail=f"Unknown pairing logic '{name}'")
    return logic


def is_pairable(sample: Optional[Sample]) -> bool:
    """The single pairing-exclusion chokepoint (spec R1, REDACTION_TICKETS.md;
    C5, BAM_REGISTRY_TICKETS.md).

    A sample is pairable iff it is not redacted and not inactive at the
    source. Redacted samples and samples whose BAM-registry row is
    ``source_active == False`` (a source deletion; NULL = legacy/active,
    so pairable) are excluded from all automatic pairing — every
    strategy's candidate query and the bulk pairing sweeps filter them
    out in SQL — and explicit pairing triggers on them raise 400
    (``trigger_pairing``). Neither flag ever retires existing pairings
    (pairing history is immutable); ``_create_pairing`` and the strategy
    ``select_*`` methods never see an excluded sample through any of
    these paths.
    """
    if sample is None:
        return False
    if sample.redacted:
        return False
    # C5 (BAM_REGISTRY_TICKETS.md): ``source_active == False`` marks a
    # source deletion — the row is kept but never pairs. NULL = legacy
    # (the column postdates the rows) and True stay pairable. This
    # supersedes the 2026-11-20 store-only decision for ``active``.
    return sample.source_active is not False


def _not_pairable_detail(role: str, sample: Sample) -> str:
    """The 400 detail for an explicit trigger on a non-pairable sample.

    Redaction is reported first (the local flag, spec R1); a sample that
    is only source-inactive gets the C5 message pointing at the source.
    """
    if sample.redacted:
        return f"{role} sample is redacted: un-redact it to pair"
    return (
        f"{role} sample is inactive in the source (deleted): "
        "restore it at the source to pair"
    )


def _get_latest_pairings(
    db: Session, tumor_id: UUID, pairing_logic_id: UUID
) -> list[PairingTable]:
    """All latest rows for (tumor, logic), newest first.

    Single-winner logics have at most one (the unique partial index
    enforces it); multi_pair logics (DMP fan-out) have one per matched
    normal.
    """
    return list(
        db.scalars(
            select(PairingTable)
            .where(
                PairingTable.tumor_id == tumor_id,
                PairingTable.pairing_logic_id == pairing_logic_id,
                PairingTable.latest == True,
            )
            .order_by(PairingTable.created_date.desc(), PairingTable.id.desc())
        ).all()
    )


def _get_latest_pairing(
    db: Session, tumor_id: UUID, pairing_logic_id: UUID
) -> Optional[PairingTable]:
    rows = _get_latest_pairings(db, tumor_id, pairing_logic_id)
    return rows[0] if rows else None


def _mismatch_key_labels(mismatched_keys: Optional[list]) -> Optional[list]:
    """Key labels only, from mismatch reason strings (AL1 sanitization).

    Reasons are formatted ``"{key} mismatch (a vs b)"`` — the ``(a vs b)``
    part carries key VALUES (patient ids, panels, run modes), which the
    binding sanitization rule keeps out of audit payloads (ids and names
    only). Fixed-text reasons (redaction, DMP manual-only, unresolvable
    preservation) carry no values and are kept verbatim.
    """
    if not mismatched_keys:
        return None
    labels = [str(reason).split(" mismatch")[0].strip() for reason in mismatched_keys]
    return [label for label in labels if label] or None


def _pairing_created_payload(
    trigger_type: Optional[str],
    tumor: Sample,
    normal: Sample,
    mismatched_keys: Optional[list],
    replaced: Optional[PairingTable],
) -> dict:
    """``pairing.created`` payload (ids/names only, spec decision 3)."""
    payload = {
        "trigger_type": trigger_type,
        "tumor_name": tumor.cmo_sample_name,
        "normal_name": normal.cmo_sample_name,
    }
    labels = _mismatch_key_labels(mismatched_keys)
    if labels:
        payload["mismatched_keys"] = labels
    if replaced is not None:
        payload["replaced_pairing_id"] = str(replaced.id)
    return payload


def _conflict_fallback(
    db: Session,
    tumor: Sample,
    normal: Sample,
    pairing_logic: PairingLogic,
    multi_pair: bool,
) -> Optional[PairingTable]:
    """Resolve a pair-scoped unique-index collision: return the row the
    conflicting transaction left behind, or ``None`` (caller re-raises)."""
    if multi_pair:
        # Fan-out rows: the pair-scoped unique index is what
        # collided (a duplicate (tumor, normal, logic) latest row)
        # — the tumor-scoped index exempts multi_pair rows, so the
        # single-winner fallback does not apply.
        return db.scalar(
            select(PairingTable).where(
                PairingTable.tumor_id == tumor.id,
                PairingTable.normal_id == normal.id,
                PairingTable.pairing_logic_id == pairing_logic.id,
                PairingTable.latest == True,
            )
        )
    return _get_latest_pairing(db, tumor.id, pairing_logic.id)


def _create_pairing(
    db: Session,
    tumor: Sample,
    normal: Sample,
    pairing_logic: PairingLogic,
    trigger_type: Optional[str] = None,
    mismatched_keys: Optional[list] = None,
    notes: Optional[list] = None,
    multi_pair: bool = False,
    commit: bool = True,
    actor: Any = None,
    replaced: Optional[PairingTable] = None,
    in_bulk: bool = False,
    reverse_of: Optional[UUID] = None,
) -> PairingTable:
    pairing = PairingTable(
        tumor_id=tumor.id,
        normal_id=normal.id,
        pairing_logic_id=pairing_logic.id,
        latest=True,
        trigger_type=trigger_type,
        mismatched_keys=mismatched_keys,
        notes=notes,
        multi_pair=multi_pair,
    )
    db.add(pairing)
    # AL1: flush before the audit event so `pairing.id` (the event's
    # entity_id) is already assigned. This also moves a pair-scoped
    # unique-index violation to flush time, handled by the same
    # fallback as a commit-time collision.
    try:
        db.flush()
    except IntegrityError:
        db.rollback()
        existing = _conflict_fallback(db, tumor, normal, pairing_logic, multi_pair)
        if existing is not None:
            return existing
        raise
    # AL1: pairing.created — one event per created row, in the caller's
    # transaction (an IntegrityError rollback below discards it with the
    # failed row — no event without a row). Bulk passes cap the detail
    # events (the pass's pairing.bulk summary carries the full counts).
    audit.record_pairing_created(
        db,
        actor,
        pairing=pairing,
        logic_name=pairing_logic.name,
        payload=_pairing_created_payload(trigger_type, tumor, normal, mismatched_keys, replaced),
        in_bulk=in_bulk,
        reverse_of=reverse_of,
    )
    if not commit:
        # Bulk-pass deferred commit: the caller (a bulk pairing pass) owns
        # the transaction and commits every N newly-paired tumors, rolling
        # back the open batch on failure — so the per-row commit/fsync is
        # off the hot path.
        return pairing
    try:
        db.commit()
    except IntegrityError:
        # A concurrent commit may have created this pair between our
        # flush and commit.
        db.rollback()
        existing = _conflict_fallback(db, tumor, normal, pairing_logic, multi_pair)
        if existing is not None:
            return existing
        raise
    db.refresh(pairing)
    return pairing


def _mark_stale(
    db: Session,
    existing: PairingTable,
    actor: Any = None,
    logic_name: Optional[str] = None,
) -> None:
    existing.latest = False
    existing.modified_date = utcnow()
    # AL1: pairing.retired — one event per retired row (ids only; the
    # replacing pairing.created event carries replaced_pairing_id, so
    # the link runs forward from the new row).
    audit.record(
        db,
        actor,
        "pairing.retired",
        entity_type="pairing",
        entity_id=existing.id,
        pairing_logic=logic_name,
        payload={
            "pairing_id": str(existing.id),
            "tumor_id": str(existing.tumor_id),
            "normal_id": str(existing.normal_id),
        },
    )


def _multi_pair_representative(db: Session, existing: list[PairingTable]) -> PairingTable:
    """The row reported for a multi_pair row set: the one whose normal
    has the smallest primary_id — stable across re-triggers."""
    normals = db.scalars(
        select(Sample).where(Sample.id.in_({r.normal_id for r in existing}))
    ).all()
    rep = min(normals, key=lambda s: str(s.primary_id))
    return next(r for r in existing if r.normal_id == rep.id)


def _trigger_multi_pair(
    db: Session,
    strategy,
    tumor: Sample,
    pairing_logic: PairingLogic,
    trigger_type: str,
    normal_id: Optional[UUID],
    strict: bool,
    commit: bool = True,
    actor: Any = None,
    in_bulk: bool = False,
) -> Optional[PairingTable]:
    """The multi_pair (DMP) branch of ``trigger_pairing``: one row per
    match, no winner (docs/dmp_reference_alignment.md, section b).

    The tumor's latest row set is the strategy's full match set
    (two-tier: same-pool first, else same-IM_ver rescue). An override
    (``normal_id``) replaces the row set with the single pinned row,
    mirroring the single-winner override. Returns the representative
    row (first in primary_id order) or None.
    """
    existing = _get_latest_pairings(db, tumor.id, pairing_logic.id)

    if normal_id is not None:
        normal = db.get(Sample, normal_id)
        if normal is None or normal.tumor_or_normal != TumorOrNormal.NORMAL.value:
            raise HTTPException(status_code=404, detail="Normal sample not found")
        # Spec R1 (REDACTION_TICKETS.md): an explicit pin of a redacted
        # normal is a 400 — redacted samples are never (re-)paired.
        # C5 (BAM_REGISTRY_TICKETS.md): a source-inactive pin is a 400 too.
        if not is_pairable(normal):
            raise HTTPException(
                status_code=400,
                detail=_not_pairable_detail("Normal", normal),
            )
        reasons = strategy.mismatch_reasons(tumor, normal, db)
        if strict and reasons:
            raise HTTPException(
                status_code=400,
                detail="Normal sample does not match tumor: " + "; ".join(reasons),
            )
        pinned = [r for r in existing if r.normal_id == normal.id]
        if pinned:
            return pinned[0]
        for row in existing:
            _mark_stale(db, row, actor, pairing_logic.name)
        result = _create_pairing(
            db,
            tumor,
            normal,
            pairing_logic,
            trigger_type=trigger_type,
            mismatched_keys=reasons or None,
            multi_pair=True,
            commit=commit,
            actor=actor,
            in_bulk=in_bulk,
        )
        # Race guard: a concurrent commit may have created this pair.
        if result.normal_id != normal.id:
            raise HTTPException(
                status_code=409,
                detail="Pairing conflict: a different pairing was created concurrently",
            )
        return result

    if trigger_type == "automatic" and existing:
        return _multi_pair_representative(db, existing)

    normals = strategy.select_matching_normals(db, tumor, pairing_logic)
    if not normals:
        return None

    existing_ids = {row.normal_id for row in existing}
    if existing_ids == {n.id for n in normals}:
        rep = min(normals, key=lambda s: str(s.primary_id))
        return next(r for r in existing if r.normal_id == rep.id)

    for row in existing:
        _mark_stale(db, row, actor, pairing_logic.name)
    selection_notes = strategy.select_latest_normal(db, tumor, pairing_logic).notes
    created: list[PairingTable] = []
    for normal in sorted(normals, key=lambda s: str(s.primary_id)):
        created.append(
            _create_pairing(
                db,
                tumor,
                normal,
                pairing_logic,
                trigger_type=trigger_type,
                notes=selection_notes or None,
                multi_pair=True,
                commit=commit,
                actor=actor,
                in_bulk=in_bulk,
            )
        )
    return created[0]


def trigger_pairing(
    db: Session,
    tumor: Sample,
    pairing_logic: Optional[PairingLogic],
    trigger_type: str,
    normal_id: Optional[UUID] = None,
    strict: bool = False,
    commit: bool = True,
    actor: Any = None,
    in_bulk: bool = False,
    reverse_of: Optional[UUID] = None,
) -> Optional[PairingTable]:
    """Create (or return) the current pairing rows for a tumor.

    Single-winner logics (default/argos/tempo):

    * ``normal_id`` given — override semantics: the pinned normal is paired
      even when matching keys differ, and the mismatches are recorded in
      the pairing's ``mismatched_keys``. With ``strict=True`` any mismatch
      is rejected with 400 instead.
    * ``automatic`` without ``normal_id`` — return the existing pairing if
      one exists, otherwise run the strategy cascade.
    * ``manual`` without ``normal_id`` — always re-run the strategy
      cascade; a different winner replaces the current pairing.

    Multi-pair logics (DMP — one row per matched normal, no winner):

    * ``normal_id`` given — the override replaces the row set with the
      single pinned row (mismatches recorded as above; strict rejects).
    * ``automatic`` — return the existing row set unchanged if one
      exists, otherwise create one row per strategy match.
    * ``manual`` — re-run the strategy; a changed row set is replaced
      (old rows retired, no duplicates).

    Returns a pairing row (the representative — first in primary_id
    order — for multi-pair logics), or None when the cascade finds no
    matching normal.
    """
    if tumor is None or tumor.tumor_or_normal != TumorOrNormal.TUMOR.value:
        return None
    if pairing_logic is None:
        return None
    # Spec R1 (REDACTION_TICKETS.md): a redacted tumor can never be
    # (re-)paired. C5 (BAM_REGISTRY_TICKETS.md): a source-inactive
    # tumor (``source_active == False``, a source deletion) likewise.
    # Explicit triggers (manual / pinned) are a 400; automatic triggers
    # skip it (None) — the bulk pairing sweeps already exclude them in
    # SQL, so this only guards a flag that lands mid-pass (never kills
    # the pass).
    if not is_pairable(tumor):
        if trigger_type == "automatic":
            return None
        raise HTTPException(
            status_code=400,
            detail=_not_pairable_detail("Tumor", tumor),
        )

    strategy = get_pairing_strategy(pairing_logic)
    if getattr(strategy, "MULTI_PAIR", False):
        return _trigger_multi_pair(
            db, strategy, tumor, pairing_logic, trigger_type, normal_id, strict,
            commit=commit, actor=actor, in_bulk=in_bulk,
        )

    existing = _get_latest_pairing(db, tumor.id, pairing_logic.id)

    if normal_id is not None:
        normal = db.get(Sample, normal_id)
        if normal is None or normal.tumor_or_normal != TumorOrNormal.NORMAL.value:
            raise HTTPException(status_code=404, detail="Normal sample not found")
        # Spec R1 (REDACTION_TICKETS.md): an explicit pin of a redacted
        # normal is a 400 — redacted samples are never (re-)paired.
        # C5 (BAM_REGISTRY_TICKETS.md): a source-inactive pin is a 400 too.
        if not is_pairable(normal):
            raise HTTPException(
                status_code=400,
                detail=_not_pairable_detail("Normal", normal),
            )
        reasons = strategy.mismatch_reasons(tumor, normal, db)
        if strict and reasons:
            raise HTTPException(
                status_code=400,
                detail="Normal sample does not match tumor: " + "; ".join(reasons),
            )
        if existing is not None and existing.normal_id == normal.id:
            return existing
        if existing is not None:
            _mark_stale(db, existing, actor, pairing_logic.name)
        # A pinned pooled normal on an unverified machine (no row, or a
        # class outside novaseq/hiseq) pairs under the advisory registry
        # and carries the same visible warning note as the automatic
        # cascade.
        notes = None
        if getattr(strategy, "HAS_POOLED_TIER", False) and strategy._is_pooled(normal):
            warning = strategy._pooled_machine_warning(db, normal)
            if warning:
                notes = [warning]
        result = _create_pairing(
            db,
            tumor,
            normal,
            pairing_logic,
            trigger_type=trigger_type,
            mismatched_keys=reasons or None,
            notes=notes,
            commit=commit,
            actor=actor,
            replaced=existing,
            in_bulk=in_bulk,
            reverse_of=reverse_of,
        )
        # Race guard: a concurrent commit may have won the "latest" slot.
        if result.normal_id != normal.id:
            raise HTTPException(
                status_code=409,
                detail="Pairing conflict: a different pairing was created concurrently",
            )
        return result

    if trigger_type == "automatic" and existing is not None:
        return existing

    selection = strategy.select_latest_normal(db, tumor, pairing_logic)
    if selection.normal is None:
        return None
    if existing is not None and existing.normal_id == selection.normal.id:
        return existing
    if existing is not None:
        _mark_stale(db, existing, actor, pairing_logic.name)
    return _create_pairing(
        db,
        tumor,
        selection.normal,
        pairing_logic,
        trigger_type=trigger_type,
        notes=selection.notes or None,
        commit=commit,
        actor=actor,
        replaced=existing,
        in_bulk=in_bulk,
        reverse_of=reverse_of,
    )


def trigger_pairing_for_normal(
    db: Session,
    normal: Sample,
    pairing_logic: Optional[PairingLogic],
    actor: Any = None,
) -> None:
    """Auto-pair a normal sample against its matching tumors.

    Single-winner logics: tumors that have no pairing yet are paired to
    the normal. No-op for pooled normals: with a null patient__cmo no
    tumor matches, so pooled normals enter pairing only when a tumor's
    cascade reaches the pooled tier.

    Multi-pair logics (DMP): the reference is tumor-driven; this is its
    mirror — every same-patient DMP tumor's row set is recomputed, and
    a changed set is replaced cleanly (old rows retired, no
    duplicates), so a normal-side ingest produces exactly the rows the
    tumor-side pass would.
    """
    if normal is None or normal.tumor_or_normal != TumorOrNormal.NORMAL.value:
        return
    if pairing_logic is None:
        return
    # Spec R1 (REDACTION_TICKETS.md): a redacted normal is never
    # auto-paired against its tumors (the strategy queries exclude it
    # too; this guard keeps the chokepoint explicit at the entry point).
    if not is_pairable(normal):
        return

    strategy = get_pairing_strategy(pairing_logic)

    if getattr(strategy, "MULTI_PAIR", False):
        for tumor in strategy.select_matching_tumors(db, normal, pairing_logic):
            existing = _get_latest_pairings(db, tumor.id, pairing_logic.id)
            normals = strategy.select_matching_normals(db, tumor, pairing_logic)
            if {n.id for n in normals} == {row.normal_id for row in existing}:
                continue
            for row in existing:
                _mark_stale(db, row, actor, pairing_logic.name)
            selection_notes = strategy.select_latest_normal(db, tumor, pairing_logic).notes
            for candidate in sorted(normals, key=lambda s: str(s.primary_id)):
                _create_pairing(
                    db,
                    tumor,
                    candidate,
                    pairing_logic,
                    trigger_type="automatic",
                    notes=selection_notes or None,
                    multi_pair=True,
                    actor=actor,
                )
        return

    tumors = strategy.select_matching_tumors(db, normal, pairing_logic)
    for tumor in tumors:
        existing = _get_latest_pairing(db, tumor.id, pairing_logic.id)
        if existing is not None:
            continue
        selection = strategy.select_latest_normal(db, tumor, pairing_logic)
        if selection.normal is None:
            continue
        _create_pairing(
            db,
            tumor,
            selection.normal,
            pairing_logic,
            trigger_type="automatic",
            notes=selection.notes or None,
            actor=actor,
        )


# ---------------------------------------------------------------------------
# Bulk backfill (POST /pairing/trigger-all)
# ---------------------------------------------------------------------------


def _is_dmp_sample(sample: Sample) -> bool:
    """Provenance flag for DMP-ingested samples."""
    return str(sample.sample_type or "").strip().upper() == "DMP"


def trigger_pairing_for_unpaired_tumors(
    db: Session, logic_name: Optional[str] = None
) -> dict:
    """Backfill pairings for every tumor that has no latest pairing yet.

    Intended as an occasional bulk operation (POST /pairing/trigger-all),
    e.g. after a bulk ingest or to pick up tumors that were unpairable
    at ingest time. Each tumor's pairing logic is resolved from its
    assigned bait set (``bait_sets.resolve_bait_set_logic``), and:

    * DMP tumors are skipped (paired automatically under the DMP logic);
    * tumors whose bait set has no assigned logic, or whose logic is not
      active, are skipped (never paired under a wrong or disabled logic);
    * tumors that already have a latest pairing under their resolved
      logic are left untouched — ``trigger_pairing`` with ``automatic``
      short-circuits on it, so nothing existing is ever replaced.

    With ``logic_name`` the backfill is scoped to that one non-DMP logic:
    only tumors whose bait-set-resolved logic is the requested logic are
    scanned (the DMP group is out of scope entirely) and the returned
    counts cover that scope only. Without it, every active logic runs
    exactly as before. The DMP logic cannot be requested (400) — it has
    its own trigger (POST /pairing/trigger-dmp).

    New pairings are recorded with ``trigger_type="automatic"``. Returns a
    summary dict: per-outcome counts (summing to ``scanned``) plus the
    newly created pairings in ``new_pairings``.
    """
    scoped_logic: Optional[PairingLogic] = None
    if logic_name is not None:
        scoped_logic = find_logic_by_name(db, logic_name)
        if scoped_logic is None:
            raise HTTPException(status_code=404, detail="Pairing logic not found")
        if strategies.get(scoped_logic.strategy_name) is strategies["dmp"]:
            raise HTTPException(
                status_code=400,
                detail="The DMP logic runs via POST /pairing/trigger-dmp",
            )
        _ensure_active(scoped_logic)

    # AL1: bulk pass — per-row pairing.created detail events are capped
    # by the bulk detail cap; the summary below carries the full counts.
    audit.begin_bulk_pass()

    tumors = db.scalars(
        select(Sample).where(
            Sample.tumor_or_normal == TumorOrNormal.TUMOR.value,
            # Spec R1 (REDACTION_TICKETS.md): redacted tumors are never
            # auto-paired — the backfill sweep skips them entirely (not
            # counted in the summary).
            # C5 (BAM_REGISTRY_TICKETS.md): source-inactive tumors (source
            # deletions) are skipped the same way.
            Sample.redacted.is_(False),
            source_active_pairable(),
        )
    ).all()

    scanned = 0
    already_paired = 0
    paired = 0
    unpaired = 0
    skipped_dmp = 0
    skipped_no_logic = 0
    skipped_inactive_logic = 0
    new_pairings: list[PairingTable] = []

    for tumor in tumors:
        if scoped_logic is not None:
            if _is_dmp_sample(tumor):
                # DMP group is out of scope for a non-DMP per-logic run.
                continue
            logic = resolve_bait_set_logic(db, tumor.bait_set)
            if logic is None or logic.id != scoped_logic.id:
                # Another logic's tumor (or no logic): outside this run's
                # scope, not part of the returned counts.
                continue
            scanned += 1
        else:
            scanned += 1
            if _is_dmp_sample(tumor):
                skipped_dmp += 1
                continue
            logic = resolve_bait_set_logic(db, tumor.bait_set)
            if logic is None:
                skipped_no_logic += 1
                continue
            if not logic.active:
                skipped_inactive_logic += 1
                continue
        if _get_latest_pairing(db, tumor.id, logic.id) is not None:
            already_paired += 1
            continue
        pairing = trigger_pairing(db, tumor, logic, "automatic", in_bulk=True)
        if pairing is None:
            unpaired += 1
        else:
            paired += 1
            new_pairings.append(pairing)

    # AL1: one pairing.bulk summary per backfill pass (system actor).
    # Per-row pairings committed inside trigger_pairing, so the summary
    # flush needs its own commit to survive session close.
    audit.record(
        db,
        audit.SYSTEM_ACTOR,
        "pairing.bulk",
        entity_type="pairing_logic",
        entity_id=scoped_logic.name if scoped_logic is not None else "ALL",
        pairing_logic=scoped_logic.name if scoped_logic is not None else None,
        payload={
            "scope": scoped_logic.name if scoped_logic is not None else "ALL",
            "scanned": scanned,
            "already_paired": already_paired,
            "paired": paired,
            "unpaired": unpaired,
            "skipped_dmp": skipped_dmp,
            "skipped_no_logic": skipped_no_logic,
            "skipped_inactive_logic": skipped_inactive_logic,
            "detail_events_recorded": audit.bulk_detail_count(),
            "detail_cap": audit.BULK_AUDIT_DETAIL_CAP,
        },
    )
    db.commit()

    return {
        "scanned": scanned,
        "already_paired": already_paired,
        "paired": paired,
        "unpaired": unpaired,
        "skipped_dmp": skipped_dmp,
        "skipped_no_logic": skipped_no_logic,
        "skipped_inactive_logic": skipped_inactive_logic,
        "new_pairings": new_pairings,
    }


# ---------------------------------------------------------------------------
# Automatic DMP pairing (POST /pairing/trigger-dmp)
# ---------------------------------------------------------------------------

#: Name of the pairing logic under which DMP samples pair automatically
#: (DMP_LOGIC_NAME, defined in models.py so the SQL-side listing filters
#: can use it without a circular import). The DMP strategy is strictly
#: DMP-group scoped (DMP tumor <-> DMP normal, two-tier same-pool /
#: same-IM_ver matching), so running it in bulk can only create DMP-DMP
#: pairings and never touches other sample groups.


def _run_bulk_pair_pass(
    db: Session,
    logic_name: str,
    batch_size: int = BULK_PASS_COMMIT_BATCH_SIZE,
    progress: Optional[Callable[[dict], None]] = None,
    tumor_has_patient: Optional[Callable[[Sample], bool]] = None,
) -> dict:
    """The shared bulk pairing pass behind the DMP and HARMONY triggers.

    Both triggers scan the full DMP tumor group; they differ only in the
    logic row they pair under and in how "patient resolvable" is decided
    (``tumor_has_patient``).

    ``progress``, when given, is called with a counter snapshot
    (``scanned``, ``total``, ``already_paired``, ``missing_patient__dmp``,
    ``paired``, ``unpaired``) after every scanned tumor settles — the
    router's background-job status endpoint hooks into it.

    Snapshot semantics (why the trigger runs as a background job):
    the tumor list is materialized when this function RUNS. The router
    invokes it from the worker thread, i.e. at job start — not when the
    trigger's HTTP request arrives — so an in-flight import is picked up
    by the main scan instead of being silently missed (the frozen
    request-time snapshot used to under-report ``scanned`` on staging).
    Tumors ingested MID-pass are handled by the end-of-pass re-check:
    a second sweep over DMP tumors created on/after ``started_at``.
    Anything still unpaired after that re-check — e.g. a tumor whose
    normal is still being imported — is reported in ``needs_follow_up``;
    trigger another pass once the import settles (idempotent: already-
    paired tumors are skipped, only the unpaired are re-attempted).
    """
    logic = find_logic_by_name(db, logic_name)
    if logic is None or not logic.active:
        raise HTTPException(
            status_code=400,
            detail=(
                f"No active pairing logic named '{logic_name}': the "
                f"{logic_name} pairing trigger has nothing to run against."
            ),
        )

    # AL1: bulk pass — per-row pairing.created detail events are capped
    # by the bulk detail cap; the summary below carries the full counts.
    audit.begin_bulk_pass()

    # Pass start: timestamp the pass so the end-of-pass re-check can find
    # DMP tumors ingested mid-pass (created on/after this moment).
    started_at = utcnow()

    # Tumors already carrying a latest pairing under this logic — one query
    # instead of a lookup per tumor.
    already_paired_ids = set(
        db.scalars(
            select(PairingTable.tumor_id).where(
                PairingTable.pairing_logic_id == logic.id,
                PairingTable.latest.is_(True),
            )
        ).all()
    )

    tumors = db.scalars(
        select(Sample).where(
            Sample.sample_type == "DMP",
            Sample.tumor_or_normal == TumorOrNormal.TUMOR.value,
            # Spec R1 (REDACTION_TICKETS.md): redacted tumors are never
            # auto-paired — the bulk pass skips them entirely (not
            # counted in the summary).
            # C5 (BAM_REGISTRY_TICKETS.md): source-inactive tumors (source
            # deletions) are skipped the same way.
            Sample.redacted.is_(False),
            source_active_pairable(),
        )
    ).all()

    strategy = get_pairing_strategy(logic)
    strategy_keys = getattr(strategy, "pairing_keys", None)

    def _default_has_patient(tumor: Sample) -> bool:
        # Patient resolvable = stored patient__dmp or the reference's
        # name-parse fallback (the strategy's remapped key, spec g).
        if strategy_keys is not None:
            return bool(strategy_keys(tumor)["patient"])
        return bool((tumor.patient__dmp or "").strip())

    if tumor_has_patient is None:
        tumor_has_patient = _default_has_patient

    scanned = already_paired = missing_patient = paired = unpaired = 0
    total = len(tumors)
    new_pairings: list[PairingTable] = []
    since_commit = 0

    def _report() -> None:
        if progress is not None:
            progress(
                {
                    "scanned": scanned,
                    "total": total,
                    "already_paired": already_paired,
                    "missing_patient__dmp": missing_patient,
                    "paired": paired,
                    "unpaired": unpaired,
                }
            )

    def _sweep(tumor_list, recheck_paired: bool = False) -> None:
        nonlocal scanned, already_paired, missing_patient, paired, unpaired
        nonlocal since_commit
        for tumor in tumor_list:
            scanned += 1
            if tumor.id in already_paired_ids:
                already_paired += 1
                _report()
                continue
            # The re-check sweep re-validates pairing status per tumor:
            # the pass-start snapshot above is stale for mid-pass ingests
            # (a normal-side ingest may have paired the tumor while this
            # pass was running).
            if recheck_paired and _get_latest_pairing(db, tumor.id, logic.id) is not None:
                already_paired += 1
                _report()
                continue
            if not tumor_has_patient(tumor):
                missing_patient += 1
                _report()
                continue
            # commit=False defers the per-row commit: the pass owns the
            # transaction and commits every ``batch_size`` newly-paired
            # tumors, so the per-row fsync is off the hot path.
            pairing = trigger_pairing(db, tumor, logic, "automatic", commit=False, in_bulk=True)
            if pairing is None:
                unpaired += 1
            else:
                paired += 1
                new_pairings.append(pairing)
                since_commit += 1
                if since_commit >= batch_size:
                    db.commit()
                    since_commit = 0
            _report()

    stragglers = 0
    # Publish the counters (with ``total``) as soon as the main list is
    # materialized, so the status endpoint shows scanned/total from the very
    # start of the pass — not only after the first tumor settles.
    _report()
    try:
        _sweep(tumors)
        if since_commit:
            db.commit()
            since_commit = 0
        # End-of-pass re-check: DMP tumors ingested while this pass was
        # running (created on/after ``started_at``) are not in the main
        # list above — sweep them now, re-checking pairing status per
        # tumor. ``main_ids`` keeps the re-check from ever re-scanning a
        # main-list row (all of them predate ``started_at`` anyway).
        main_ids = {t.id for t in tumors}
        mid_pass = [
            t
            for t in db.scalars(
                select(Sample).where(
                    Sample.sample_type == "DMP",
                    Sample.tumor_or_normal == TumorOrNormal.TUMOR.value,
                    Sample.created_date >= started_at,
                    # Spec R1 (REDACTION_TICKETS.md): redacted tumors are
                    # never auto-paired.
                    # C5 (BAM_REGISTRY_TICKETS.md): source-inactive tumors
                    # (source deletions) are skipped the same way.
                    Sample.redacted.is_(False),
                    source_active_pairable(),
                )
            ).all()
            if t.id not in main_ids
        ]
        if mid_pass:
            total += len(mid_pass)
            _report()
            _sweep(mid_pass, recheck_paired=True)
            if since_commit:
                db.commit()
                since_commit = 0
        # Final verification: DMP tumors ingested after the re-check sweep
        # (or still unpairable mid-pass ingests, e.g. their normal is still
        # being imported) are left to a follow-up pass — the pass cannot
        # wait for an in-flight import to finish.
        stragglers = db.scalar(
            select(func.count())
            .select_from(Sample)
            .where(
                Sample.sample_type == "DMP",
                Sample.tumor_or_normal == TumorOrNormal.TUMOR.value,
                Sample.created_date >= started_at,
                # Spec R1 (REDACTION_TICKETS.md): redacted tumors are
                # never auto-paired — they are not follow-up stragglers
                # (a follow-up pass would skip them too).
                # C5 (BAM_REGISTRY_TICKETS.md): source-inactive tumors
                # (source deletions) are not stragglers either.
                Sample.redacted.is_(False),
                source_active_pairable(),
                ~exists(
                    select(PairingTable.id).where(
                        PairingTable.tumor_id == Sample.id,
                        PairingTable.pairing_logic_id == logic.id,
                        PairingTable.latest.is_(True),
                    )
                ),
            )
        ) or 0
    except Exception:
        # A mid-pass failure rolls back only the open (unfinished) batch;
        # pairings from already-committed batches persist.
        db.rollback()
        raise

    _report()
    # AL1: one pairing.bulk summary per pass (system actor). Batch
    # commits above already persisted the pairings; this commit persists
    # the summary row (record only flushed).
    audit.record(
        db,
        audit.SYSTEM_ACTOR,
        "pairing.bulk",
        entity_type="pairing_logic",
        entity_id=logic.name,
        pairing_logic=logic.name,
        payload={
            "scope": logic.name,
            "scanned": scanned,
            "total": total,
            "already_paired": already_paired,
            "missing_patient__dmp": missing_patient,
            "paired": paired,
            "unpaired": unpaired,
            "needs_follow_up": stragglers > 0,
            "detail_events_recorded": audit.bulk_detail_count(),
            "detail_cap": audit.BULK_AUDIT_DETAIL_CAP,
        },
    )
    db.commit()
    return {
        "pairing_logic": logic.name,
        "scanned": scanned,
        "total": total,
        "already_paired": already_paired,
        "missing_patient__dmp": missing_patient,
        "paired": paired,
        "unpaired": unpaired,
        "new_pairings": new_pairings,
        "needs_follow_up": stragglers > 0,
    }


def trigger_dmp_pairing(
    db: Session,
    batch_size: int = BULK_PASS_COMMIT_BATCH_SIZE,
    progress: Optional[Callable[[dict], None]] = None,
) -> dict:
    """Bulk automatic DMP pairing under the DMP pairing logic.

    Every unpaired DMP tumor is paired with every matching DMP normal
    under the two-tier rule (same patient, same pool first; else same
    IM_ver rescue) — one row per match, no winner. Existing pairings
    are never modified: a tumor that already has a latest pairing under
    the DMP logic is skipped, whatever that pairing's trigger type is.

    The tumor list is materialized when this function RUNS — the router
    calls it from the background-job worker thread, i.e. at job start,
    not when the trigger's HTTP request arrives — so an in-flight import
    is picked up by the main scan (the old frozen request-time snapshot
    silently missed those tumors). Tumors ingested mid-pass are re-checked
    at the end of the pass; anything still unpaired after that is reported
    in ``needs_follow_up`` and needs a follow-up pass (trigger again once
    the import settles — the pass is idempotent and only re-attempts the
    unpaired). ``progress`` (see ``_run_bulk_pair_pass``) reports the
    counters to the status endpoint.

    Returns ``{"pairing_logic", "scanned", "total", "already_paired",
    "missing_patient__dmp", "paired", "unpaired", "new_pairings",
    "needs_follow_up"}`` where the four outcome counts sum to ``scanned``.
    DMP tumors with no resolvable patient (neither ``patient__dmp`` nor a
    ``P-`` id in the sample name) cannot match (the strategy is
    patient-scoped) and are reported in ``missing_patient__dmp``.

    Pairings are committed in batches: every ``batch_size`` newly-paired
    tumors (default ``BULK_PASS_COMMIT_BATCH_SIZE``, 500) flushes a single
    commit instead of a per-pairing commit/fsync. A mid-pass failure rolls
    back only the open (unfinished) batch; pairings from already-committed
    batches persist.

    Raises ``HTTPException(400)`` when no active pairing logic named
    "DMP" exists: the trigger has nothing to run against.
    """
    return _run_bulk_pair_pass(
        db, DMP_LOGIC_NAME, batch_size=batch_size, progress=progress
    )


# ---------------------------------------------------------------------------
# Automatic HARMONY pairing (POST /pairing/trigger-harmony)
# ---------------------------------------------------------------------------

#: ``HARMONY_LOGIC_NAME`` ("HARMONY") is defined on the models layer
#: (next to ``DMP_LOGIC_NAME``) so the SQL-side listing filter (bait_sets
#: ``logic_membership_condition``) and this trigger share one source of
#: truth. HARMONY is its OWN pairing logic row and pairing space,
#: separate from the DMP logic: the two may drift over time (a future
#: HARMONY strategy class the HARMONY row points at), so this trigger
#: resolves "HARMONY" by name and never touches the DMP logic row or its
#: pairings. For now the HARMONY row reuses the ``dmp`` strategy (same
#: matching: DMP-group only, ``patient__dmp`` + gene panel).


def trigger_harmony_pairing(
    db: Session,
    batch_size: int = BULK_PASS_COMMIT_BATCH_SIZE,
    progress: Optional[Callable[[dict], None]] = None,
) -> dict:
    """Bulk automatic HARMONY pairing under the HARMONY pairing logic.

    Modeled on ``trigger_dmp_pairing`` but resolves the "HARMONY" logic
    row by name and runs the same automatic cascade under it. Every
    unpaired DMP tumor is paired with its best DMP normal (same
    ``patient__dmp`` and gene panel) via the strategy the HARMONY row
    points at (currently the ``dmp`` strategy), recorded under the
    HARMONY logic id — a separate pairing space from the DMP logic.
    Existing pairings are never modified: a tumor that already has a
    latest pairing under the HARMONY logic is skipped, whatever that
    pairing's trigger type is.

    Snapshot semantics are the same as the DMP trigger (see
    ``_run_bulk_pair_pass``): the tumor list is materialized at job
    start, mid-pass ingests are re-checked at the end of the pass, and
    ``needs_follow_up`` reports anything left unpaired.

    Returns ``{"pairing_logic", "scanned", "total", "already_paired",
    "missing_patient__dmp", "paired", "unpaired", "new_pairings",
    "needs_follow_up"}`` where the four outcome counts sum to ``scanned``.
    DMP tumors without a stored ``patient__dmp`` cannot match (the
    strategy is patient-scoped) and are reported in
    ``missing_patient__dmp``.

    Pairings are committed in batches: every ``batch_size`` newly-paired
    tumors (default ``BULK_PASS_COMMIT_BATCH_SIZE``, 500) flushes a single
    commit instead of a per-pairing commit/fsync. A mid-pass failure rolls
    back only the open (unfinished) batch; pairings from already-committed
    batches persist.

    Raises ``HTTPException(400)`` when no active pairing logic named
    "HARMONY" exists: the trigger has nothing to run against.
    """
    return _run_bulk_pair_pass(
        db,
        HARMONY_LOGIC_NAME,
        batch_size=batch_size,
        progress=progress,
        # HARMONY keeps the stored-column patient check (no name-parse
        # fallback): a tumor without ``patient__dmp`` is reported missing
        # rather than attempted under a parsed key.
        tumor_has_patient=lambda tumor: bool((tumor.patient__dmp or "").strip()),
    )


# ---------------------------------------------------------------------------
# Pairing overview: evaluate (dry-run) and per-logic unpaired count
# ---------------------------------------------------------------------------


def _is_dmp_strategy(logic: PairingLogic) -> bool:
    return strategies.get(logic.strategy_name) is strategies["dmp"]


def _logic_bait_set_names(db: Session, logic: PairingLogic) -> list[str]:
    """Lower-cased bait-set names whose samples pair under ``logic``.

    The union of registered ``bait_sets`` rows assigned to the logic and
    unregistered sample bait names the classification rules map to it —
    the same scope ``resolve_bait_set_logic`` computes per tumor, but
    read-only: unlike that helper it never registers a new bait set.
    """
    names: set[str] = set()
    for name in db.scalars(
        select(BaitSet.bait_set).where(BaitSet.pairing_logic_id == logic.id)
    ).all():
        if name and name.strip():
            names.add(name.strip().lower())
    for name in db.scalars(
        select(Sample.bait_set)
        .where(Sample.bait_set.isnot(None))
        .distinct()
    ).all():
        if name and name.strip() and classify_bait_set(name) == logic.name:
            names.add(name.strip().lower())
    return sorted(names)


def _logic_tumor_scope(db: Session, logic: PairingLogic) -> list[Sample]:
    """The tumors a backfill for ``logic`` would consider (read-only).

    DMP: the DMP-group tumors. Any other logic: non-DMP tumors whose
    bait set resolves to the logic (see ``_logic_bait_set_names``).
    """
    if _is_dmp_strategy(logic):
        stmt = select(Sample).where(
            Sample.sample_type == "DMP",
            Sample.tumor_or_normal == TumorOrNormal.TUMOR.value,
            # Spec R1 (REDACTION_TICKETS.md): redacted tumors are never
            # auto-paired — the dry-run scope matches the backfill.
            # C5 (BAM_REGISTRY_TICKETS.md): source-inactive tumors are
            # excluded from the scope the same way.
            Sample.redacted.is_(False),
            source_active_pairable(),
        )
    else:
        names = _logic_bait_set_names(db, logic)
        if not names:
            return []
        stmt = select(Sample).where(
            Sample.tumor_or_normal == TumorOrNormal.TUMOR.value,
            func.upper(func.coalesce(Sample.sample_type, "")) != "DMP",
            func.lower(Sample.bait_set).in_(names),
            # Spec R1 (REDACTION_TICKETS.md): redacted tumors are never
            # auto-paired — the dry-run scope matches the backfill.
            # C5 (BAM_REGISTRY_TICKETS.md): source-inactive tumors are
            # excluded from the scope the same way.
            Sample.redacted.is_(False),
            source_active_pairable(),
        )
    return list(db.scalars(stmt).all())


def evaluate_logic(db: Session, logic_name: str) -> dict:
    """Read-only dry-run of a backfill for one pairing logic.

    Counts, over the logic's unpaired tumor scope (the same scope
    ``trigger_pairing_for_unpaired_tumors`` backfills): how many are
    already paired, how many *would* pair (the strategy finds at least
    one matching normal) and how many would stay unpaired. Performs no
    writes of any kind — in particular no ``PairingTable`` rows and no
    bait-set registrations.

    ``missing_patient__dmp`` (DMP logics only) counts the DMP tumors in
    scope whose patient is not resolvable — neither ``patient__dmp``
    nor a ``P-`` id in the sample name (the strategy's remapped key);
    those are a subset of ``would_stay_unpaired``. For any logic,
    ``already_paired + would_pair + would_stay_unpaired == scope_total``.
    """
    logic = find_logic_by_name(db, logic_name)
    if logic is None:
        raise HTTPException(status_code=404, detail="Pairing logic not found")
    _ensure_active(logic)
    is_dmp = _is_dmp_strategy(logic)
    strategy = get_pairing_strategy(logic)

    scope = _logic_tumor_scope(db, logic)
    already_paired_ids = set(
        db.scalars(
            select(PairingTable.tumor_id).where(
                PairingTable.pairing_logic_id == logic.id,
                PairingTable.latest.is_(True),
            )
        ).all()
    )

    already_paired = would_pair = would_stay_unpaired = missing_patient = 0
    for tumor in scope:
        if tumor.id in already_paired_ids:
            already_paired += 1
            continue
        if is_dmp:
            # Mirrors trigger_dmp_pairing's pre-filter: a DMP tumor
            # whose patient is not resolvable (no stored patient__dmp
            # and no P- id in the name) can never match.
            _keys = getattr(strategy, "pairing_keys", None)
            _has_patient = (
                bool(_keys(tumor)["patient"])
                if _keys is not None
                else bool((tumor.patient__dmp or "").strip())
            )
            if not _has_patient:
                missing_patient += 1
                would_stay_unpaired += 1
                continue
        selection = strategy.select_latest_normal(db, tumor, logic)
        if selection.normal is None:
            would_stay_unpaired += 1
        else:
            would_pair += 1

    return {
        "logic": logic.name,
        "scope_total": len(scope),
        "already_paired": already_paired,
        "would_pair": would_pair,
        "would_stay_unpaired": would_stay_unpaired,
        "missing_patient__dmp": missing_patient,
    }


def count_unpaired(db: Session, logic_name: str, consent_gated: bool = False) -> dict:
    """Per-logic paired/unpaired counts for the Pairing overview strip.

    ``paired``: the logic's latest report rows where both the tumor
    and the normal sides are present — the server-side form of the
    Pair Report's "Paired" strip value (the report row rule
    ``r.tumor && r.normal``). ``unpaired``: DMP: every DMP sample
    (tumor or normal, mirroring ``GET /pairing/unmatched/``) with no
    latest DMP-logic pairing. Any other logic: the logic's unpaired
    tumor population (the backfill scope, see ``_logic_tumor_scope``).
    Read-only.

    ``consent_gated`` (P3): when set (gating ON and the caller lacks
    the NONCONSENT entitlement), non-consent DMP samples (``consent IS
    FALSE``) are withheld from both counts — the same rule the Layer B
    listings and the Pair Report apply. Hidden samples must not count
    toward the strip's aggregates (a security boundary: a count leak is
    a leak). Non-DMP samples are provably unaffected (their consent is
    NULL), so only the DMP branches gain the predicate.
    """
    logic = find_logic_by_name(db, logic_name)
    if logic is None:
        raise HTTPException(status_code=404, detail="Pairing logic not found")
    # "Paired" strip value: this logic's latest rows with both sides
    # present (the explicit null guards state the report row rule).
    paired_stmt = (
        select(func.count())
        .select_from(PairingTable)
        .where(
            PairingTable.pairing_logic_id == logic.id,
            PairingTable.latest.is_(True),
            PairingTable.tumor_id.isnot(None),
            PairingTable.normal_id.isnot(None),
        )
    )
    if consent_gated:
        # P3 consent gate: hide a paired row when EITHER side is a
        # non-consent DMP sample (consent IS NOT FALSE on both sides).
        tumor_alias = aliased(Sample)
        normal_alias = aliased(Sample)
        paired_stmt = (
            paired_stmt
            .join(tumor_alias, PairingTable.tumor_id == tumor_alias.id)
            .join(normal_alias, PairingTable.normal_id == normal_alias.id)
            .where(
                and_(
                    consent_gate_condition(sample=tumor_alias),
                    consent_gate_condition(sample=normal_alias),
                )
            )
        )
    paired_count = int(db.scalar(paired_stmt) or 0)
    paired = exists(
        select(PairingTable.id).where(
            or_(
                PairingTable.tumor_id == Sample.id,
                PairingTable.normal_id == Sample.id,
            ),
            PairingTable.latest.is_(True),
            PairingTable.pairing_logic_id == logic.id,
        )
    )
    if _is_dmp_strategy(logic):
        stmt = select(func.count()).select_from(Sample).where(
            Sample.sample_type == "DMP", ~paired
        )
        if consent_gated:
            # P3 consent gate: same rule as the /pairing/unmatched/ read.
            stmt = stmt.where(consent_gate_condition())
    else:
        names = _logic_bait_set_names(db, logic)
        if not names:
            return {"pairing_logic": logic.name, "unpaired": 0, "paired": paired_count}
        stmt = select(func.count()).select_from(Sample).where(
            Sample.tumor_or_normal == TumorOrNormal.TUMOR.value,
            func.upper(func.coalesce(Sample.sample_type, "")) != "DMP",
            func.lower(Sample.bait_set).in_(names),
            ~paired,
        )
    return {
        "pairing_logic": logic.name,
        "unpaired": int(db.scalar(stmt) or 0),
        "paired": paired_count,
    }


# Default page size for the bounded ``other_matches`` slice. The strategy
# candidate scope is bounded by design, but patientless samples can still
# reach tens of thousands of candidates, so the endpoint returns a page
# by default and reports the full-scope totals alongside it.
DEFAULT_OTHER_MATCHES_LIMIT = 500
MAX_OTHER_MATCHES_LIMIT = 5000


def possible_matches(
    db: Session,
    sample: Sample,
    logic: PairingLogic,
    limit: Optional[int] = None,
    offset: Optional[int] = None,
) -> dict:
    """The sample's current matches and all potential matches.

    ``current_matches`` is the list of every latest pairing for the
    selected logic on the sample's side: a tumor has at most one, but a
    normal matches 1-to-many and can list several tumors. (``current_match``
    mirrors ``current_matches[0]`` for backward compatibility.)

    Candidates are exactly the opposite-type samples this strategy's
    cascade can reach (``strategy.candidate_scope``): its hard keys,
    compared case-insensitively, plus the strategy's extra tiers (e.g.
    argos's pooled-normal tier and same-patient DMP samples). This
    mirrors pairing, so the list stays bounded instead of returning the
    whole opposite-type table. DMP candidates (tier "dmp") under the
    argos strategy are always mismatches: DMP samples are
    manual-pairing only and are never auto-selected, so they are listed
    purely as override targets. Under the dmp strategy the candidate
    scope is DMP-group only; matching DMP candidates are ``matched``.

    For a tumor input, ``would_be_selected`` marks the candidates that
    would become pairing rows: the single winner under single-winner
    strategies; under the multi_pair (DMP) strategy there is no winner,
    so EVERY candidate in the tumor's two-tier row set is marked —
    each one would get its own pairing row.

    ``other_matches`` is a bounded page of that scope (``limit``/``offset``,
    default ``DEFAULT_OTHER_MATCHES_LIMIT``); ``other_matches_total``
    counts the whole scope, and ``other_matches_matched`` /
    ``other_matches_tiers`` / ``other_matches_breakdown`` summarize it
    without depending on the page. Each candidate that is not already a
    current match is evaluated with the strategy's ``mismatch_reasons``:
    ``matched`` is true when it would pass every matching key; otherwise
    ``mismatched_keys`` lists the reasons it does not. Used to support
    manual pairing (e.g. pinning a DMP normal via
    POST /pairing/trigger).
    """
    strategy = get_pairing_strategy(logic)
    is_tumor = sample.tumor_or_normal == TumorOrNormal.TUMOR.value

    # Current matches: every latest pairing row with this sample on its
    # side. A single-winner tumor has at most one (unique per tumor +
    # logic); a multi_pair (DMP) tumor has one per matched normal; a
    # normal matches 1-to-many, so it can carry several latest rows —
    # one per distinct tumor currently paired to it.
    if is_tumor:
        current_rows = _get_latest_pairings(db, sample.id, logic.id)
    else:
        current_rows = list(
            db.scalars(
                select(PairingTable)
                .where(
                    PairingTable.normal_id == sample.id,
                    PairingTable.pairing_logic_id == logic.id,
                    PairingTable.latest == True,  # noqa: E712
                )
                .order_by(PairingTable.created_date.desc(), PairingTable.id.desc())
            ).all()
        )

    current_matches: list[dict] = []
    for row in current_rows:
        counterpart = (
            db.get(Sample, row.normal_id) if is_tumor else db.get(Sample, row.tumor_id)
        )
        if counterpart is None:
            continue
        current_matches.append(
            {
                "pairing_id": row.id,
                "trigger_type": row.trigger_type,
                "mismatched_keys": row.mismatched_keys,
                "notes": row.notes,
                "sample": counterpart,
            }
        )
    current_ids = {m["sample"].id for m in current_matches}

    # Candidate scope: every opposite-type sample this strategy's cascade
    # can actually reach (its hard keys, case-insensitive, plus extra
    # tiers such as argos's pooled normals) — bounded by design.
    candidates = strategy.candidate_scope(db, sample, logic)

    if is_tumor and getattr(strategy, "MULTI_PAIR", False):
        # No winner under fan-out: every candidate in the tumor's
        # two-tier row set would become its own pairing row.
        would_selected_ids = {
            n.id for n in strategy.select_matching_normals(db, sample, logic)
        }
    elif is_tumor:
        winner = strategy.select_latest_normal(db, sample, logic).normal
        would_selected_ids = {winner.id} if winner is not None else set()
    else:
        would_selected_ids = set()

    tier_rank = {"same_request": 0, "other_request": 1, "dmp": 2, "pooled": 3}
    others: list[dict] = []
    for cand in candidates:
        if cand.id in current_ids:
            continue
        tumor, normal = (sample, cand) if is_tumor else (cand, sample)
        if strategy.HAS_POOLED_TIER and strategy._is_pooled(normal):
            tier = "pooled"
        elif strategy._is_dmp(cand):
            # The candidate itself is a DMP sample: under argos it is
            # the manual-pairing tier (never auto-selected); under the
            # dmp strategy it is the DMP-group cascade tier. Non-DMP
            # candidates keep their natural tier.
            tier = "dmp"
        elif normal.request_id is not None and normal.request_id == tumor.request_id:
            tier = "same_request"
        else:
            tier = "other_request"
        reasons = strategy.mismatch_reasons(tumor, normal, db)
        others.append(
            {
                "sample": cand,
                "tier": tier,
                "matched": not reasons,
                "mismatched_keys": reasons or None,
                "would_be_selected": cand.id in would_selected_ids,
            }
        )
    others.sort(
        key=lambda c: (
            tier_rank[c["tier"]],
            0 if c["matched"] else 1,
            c["sample"].sequencing_date is None,
            c["sample"].sequencing_date or datetime.min,
            c["sample"].primary_id,
        )
    )

    # Whole-scope summary (independent of the page) + the bounded slice.
    total = len(others)
    matched_count = sum(1 for c in others if c["matched"])
    tiers: dict[str, int] = {}
    for c in others:
        tiers[c["tier"]] = tiers.get(c["tier"], 0) + 1
    # Mismatch profile: how many candidates fail on exactly which set of
    # keys (key labels only, so e.g. "bait_set" groups regardless of which
    # bait it differs on).
    groups: dict[tuple, int] = {}
    for c in others:
        if c["matched"]:
            continue
        keys = tuple(sorted(r.split(" (")[0] for r in c["mismatched_keys"]))
        groups[keys] = groups.get(keys, 0) + 1
    breakdown = [
        {"mismatched_keys": list(keys), "count": count}
        for keys, count in sorted(groups.items(), key=lambda kv: (-kv[1], kv[0]))
    ]
    page_limit = (
        DEFAULT_OTHER_MATCHES_LIMIT
        if limit is None
        else max(1, min(int(limit), MAX_OTHER_MATCHES_LIMIT))
    )
    page_offset = 0 if offset is None else max(0, int(offset))

    # ``current_match`` is kept for backward compatibility as the first
    # current match; ``current_matches`` is the authoritative full list.
    current_match = current_matches[0] if current_matches else None

    return {
        "sample": sample,
        "pairing_logic": logic.name,
        "current_match": current_match,
        "current_matches": current_matches,
        "other_matches": others[page_offset:page_offset + page_limit],
        "other_matches_total": total,
        "other_matches_matched": matched_count,
        "other_matches_tiers": tiers,
        "other_matches_breakdown": breakdown,
    }
