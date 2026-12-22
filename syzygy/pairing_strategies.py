"""Pluggable sample pairing strategies.

A strategy decides which normal sample pairs with a tumor. Strategies are
registered under a name and referenced from a PairingLogic row via
``strategy_name``, so per-logic behavior can differ without new endpoints.
A logic's ``config`` dict customizes the strategy at use time (see
``get_pairing_strategy``).

Registered strategies:
  * ``default`` — patient-scoped matching on (patient__cmo, gene_panel,
    bait_set) with a request-first cascade: normals ingested under the
    same ``request_id`` are preferred, then all other normals for the
    patient.
  * ``argos`` — WES strategy aligned with beagle's argos pairing logic
    (v2_3.0). Matches on (patient__cmo, gene_panel, bait_set) with
    run-mode (sequencer) bucket matching, a request-first cascade, and a
    pooled normal tier (shared across patients). Beagle's v2.3.0 logic
    does not key on specimen/sample type, so it is not a matching key
    here (still stored on the sample). Preservation is a gate on every
    tier, pooled included: each side's (preservation, sample_origin)
    resolves to a category ("ffpe"/"frozen") or is not considered when
    both fields are empty (see ``resolve_preservation``); two considered
    sides must agree, a not-considered side never blocks, and an
    unresolvable side (a within-side conflict, or a junk origin when
    preservation is empty) blocks the pair.
    The pooled tier also resolves run mode through the pooled_machines
    table (pool machine name -> machine class; tumor run_mode ->
    novaseq/hiseq family). DMP samples (``sample_type`` == "DMP") are
    manual-pairing only: the automatic cascade never selects them, and
    any pair involving a DMP sample always carries a "DMP: manual
    pairing only" mismatch reason, so they surface in the Sample
    Pairing view as overridable candidates. The candidate scope lists
    them by patient only: a non-DMP sample lists every same-patient
    opposite-type DMP sample, and a DMP sample lists the same-patient
    opposite-type samples keyed on ``patient__dmp`` (the P- id) when
    available, or ``patient__cmo`` for legacy rows.
  * ``tempo`` — TEMPO_MPGEN / CHRONOS strategy aligned with beagle's
    tempo_patient.py: a historical-pairing tier (beagle's pre_pairing /
    pairing.tsv) retained unconditionally, then patient-wide matching on
    bait_set (case-insensitive) and run-mode bucket. Gene panel and
    sample_type are not keys; there is no request cascade or pooled tier.
  * ``dmp`` — DMP-group-only pairing aligned with the reference
    ``pair_tumor_with_normal.R`` (docs/dmp_reference_alignment.md,
    section b): two tiers, no winner selection — every matching
    (tumor, normal) pair is a row. Tier 1 matches a DMP tumor to every
    DMP normal on (patient, pool_id); tumors with no tier-1 match are
    rescued by tier 2, matching on (patient, IM_ver). Keys are the
    in-syzygy remap of the reference columns (spec g): patient =
    ``patient__dmp`` (stored column wins, name parse is the NULL-column
    fallback), pool_id = ``additional_metadata.pool_id`` else
    ``project_name``, IM_ver = the last dash-segment of the sample name.
    Comparison is exact (case-sensitive). gene_panel is no longer a
    pairing key. Never crosses into LIMS or pooled samples.
  * ``ACCESS`` — alias for ``default``.
  * ``IMPACT`` — alias for ``argos`` (IMPACT is the assay the ARGOS
    pipeline sequences; see ``PAIRING_LOGIC_ALIASES`` in
    ``pairing_service`` for the logic-name side of the same grouping).
  * ``TEMPO`` / ``CHRONOS`` — aliases for ``tempo``.

Every selection returns a ``NormalSelection`` whose ``notes`` record which
tiers were consulted and why candidates were skipped; the service stores
them on the pairing row and surfaces them in API errors.
"""

from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Dict, List, Optional, Protocol, Sequence

from fastapi import HTTPException

from syzygy import audit
from sqlalchemy import func, or_, select, text
from sqlalchemy.orm import Session

from syzygy.dmp_translator import remap_dmp_record
from syzygy.models import PairingLogic, PairingTable, PooledMachine, Sample
from syzygy.schemas import TumorOrNormal

# Sentinel used to sort rows without a sequencing_date to the end. It is
# never compared against a real timestamp: tuple comparison short-circuits
# on the first element when a date is missing.
_NULL_DATE = datetime.min
_MAX_DATE = datetime.max


def _comparable_dt(value: Optional[datetime]) -> datetime:
    """Normalize a timestamp for total ordering.

    ``DateTime(timezone=True)`` round-trips timezone-aware on PostgreSQL
    but timezone-naive on SQLite (the dialect drops the offset).  A
    session can therefore hold in-memory aware values side by side with
    freshly loaded naive ones, and comparing them directly raises
    ``TypeError``.  Aware values are converted to their UTC wall time;
    naive values are already UTC wall time by the app's storage
    convention (``utcnow``).
    """
    if value is None:
        return _NULL_DATE
    if value.tzinfo is not None:
        return value.astimezone(timezone.utc).replace(tzinfo=None)
    return value

# Default mapping from raw run-mode / sequencer substrings to buckets,
# checked in order (most specific first). Unknown non-empty values map to
# themselves, so they only match an identical unknown value. Configurable
# per pairing logic via the ``run_mode_map`` config key (same shape).
DEFAULT_RUN_MODE_MAP: Dict[str, str] = {
    "novaseq x": "novaseq_x",
    "novaseq": "novaseq",
    "hiseq": "hiseq",
}

# beagle's TEMPO/CHRONOS run-mode buckets (tempo_sample._map_run_modes):
# any value containing "novaseq" -> NovaSeq, containing "hiseq" -> HiSeq,
# otherwise the raw value; compared case-insensitively. Note the simpler
# bucketing than DEFAULT_RUN_MODE_MAP: "NovaSeq X 1000" and "NovaSeq 6000"
# both land in "novaseq" here.
TEMPO_RUN_MODE_MAP: Dict[str, str] = {
    "novaseq": "novaseq",
    "hiseq": "hiseq",
}

# sample_type values that mark a shared (pooled) normal. Pooled normals
# belong to no patient (patient__cmo is null) and are offered as a last
# resort by the argos strategy. Configurable per pairing logic via the
# ``pooled_sample_types`` config key.
DEFAULT_POOLED_SAMPLE_TYPES: tuple = ("Pooled Normal",)

# Default machine reference rows for the pooled_machines table (used by
# seed_pooled_machines at startup and by tests). machine_class is the
# family used for pooled run-mode matching; machine_type is display-only.
# The NovaSeq X pool machines (fauci2/bono) are registered as the
# novaseq family: beagle v2.3.0 collapses NovaSeq X into novaseq for
# pooled matching, mirroring _tumor_machine_family on the tumor side.
DEFAULT_POOLED_MACHINES: tuple = (
    ("bono", "novaseq", "NovaSeq X"),
    ("diana", "novaseq", "NovaSeq 6000"),
    ("fauci2", "novaseq", "NovaSeq X"),
    ("jax", "hiseq", "HiSeq 4000"),
    ("kim", "hiseq", "HiSeq 2500"),
    ("liz", "hiseq", "HiSeq 2500"),
    ("michelle", "novaseq", "NovaSeq 6000"),
    ("momo", "hiseq", "HiSeq 2500"),
    ("pitt", "hiseq", "HiSeq 4000"),
    ("ruth", "novaseq", "NovaSeq 6000"),
)


def seed_pooled_machines(db: Session) -> None:
    """Idempotently insert DEFAULT_POOLED_MACHINES (missing rows only).

    Called from app startup so a fresh database gets the machine table;
    safe to call again (existing rows are left untouched).
    """
    for name, machine_class, machine_type in DEFAULT_POOLED_MACHINES:
        existing = db.scalar(
            select(PooledMachine).where(
                func.lower(PooledMachine.machine_name) == name.lower()
            )
        )
        if existing is None:
            machine = PooledMachine(
                machine_name=name,
                machine_class=machine_class,
                machine_type=machine_type,
            )
            db.add(machine)
            db.flush()
            # AL1: machine.created (bootstrap seed — create only, system
            # actor; ids/names only).
            audit.record(
                db,
                audit.SYSTEM_ACTOR,
                "machine.created",
                entity_type="machine",
                entity_id=machine.id,
                payload={"machine_name": name, "machine_class": machine_class},
            )
    db.commit()



# Sample-origin entries (lower-cased) that resolve to the "frozen"
# category. "ffpe" resolves to "ffpe"; any other sample-origin entry is
# unresolvable.
_FROZEN_ORIGIN_VALUES = frozenset({"fresh or frozen", "frozen"})


def _value_set(value) -> set:
    """Lower-cased, stripped, non-empty entries of a JSON metadata field.

    preservation / sample_origin are JSON columns that may hold a list
    (mirroring beagle's list-valued metadata) or a scalar; every entry
    is considered, so any entry matching a category token qualifies.
    """
    if value is None:
        return set()
    items = value if isinstance(value, (list, tuple)) else (value,)
    return {str(v).strip().lower() for v in items if str(v).strip()}


def _origin_category(origin: set) -> Optional[str]:
    """Category of a sample-origin value set: "ffpe", "frozen", or None.

    Case-insensitive exact token match: "ffpe" -> "ffpe"; "fresh or
    frozen" or "frozen" -> "frozen". Any other value — or a set mixing
    both categories — is unresolvable (None).
    """
    cats = set()
    if "ffpe" in origin:
        cats.add("ffpe")
    if _FROZEN_ORIGIN_VALUES & origin:
        cats.add("frozen")
    if len(cats) != 1:
        return None
    return cats.pop()


def normalize_run_mode(value: Optional[str], mapping: Optional[Dict[str, str]] = None) -> str:
    """Map a raw run-mode string (e.g. "NovaSeq X 1000") to a bucket.

    Empty/None map to "". Known substrings map to their bucket; unknown
    non-empty values map to themselves (lower-cased, stripped).
    """
    if not value:
        return ""
    v = str(value).strip().lower()
    for key, bucket in (mapping or DEFAULT_RUN_MODE_MAP).items():
        if key in v:
            return bucket
    return v


def resolve_preservation(preservation, sample_origin) -> Optional[str]:
    """Resolve (preservation, sample_origin) for the ARGOS preservation
    gate.

    Returns one of:
      * ``"ffpe"`` / ``"frozen"`` — the side's resolved category;
      * ``""`` (empty string) — unresolvable: the fields conflict
        (preservation says ffpe but the origin names frozen, or
        vice versa), or preservation is empty and the origin alone
        does not resolve to a category. An unresolvable side blocks
        the pair;
      * ``None`` — not considered: both fields empty. The gate does
        not apply to that side and it never blocks.

    Fuzzy, case-insensitive resolution:
      * preservation non-empty -> "ffpe" if any entry is "ffpe",
        otherwise "frozen" (anything else). sample_origin is then free
        (junk origins like "Tissue" no longer block) unless it names
        the OPPOSITE category: an ffpe-side with origin "frozen" /
        "fresh or frozen", or a frozen-side with origin "ffpe", is
        unresolvable (within-side conflict);
      * preservation empty, sample_origin non-empty -> the origin's
        category: "ffpe" for "ffpe"; "frozen" for "fresh or frozen" or
        "frozen"; any other origin value is unresolvable;
      * both empty -> not considered (None).
    """
    p = _value_set(preservation)
    o = _value_set(sample_origin)
    if not p and not o:
        return None
    p_cat = "ffpe" if "ffpe" in p else "frozen" if p else None
    if p_cat is None:
        # Preservation empty: the origin alone decides.
        return _origin_category(o) or ""
    if (p_cat == "ffpe" and _FROZEN_ORIGIN_VALUES & o) or (
        p_cat == "frozen" and "ffpe" in o
    ):
        # Preservation present, but the origin names the opposite
        # category: within-side conflict -> unresolvable.
        return ""
    return p_cat


@dataclass
class NormalSelection:
    """Result of a strategy's normal selection.

    ``normal`` is the chosen normal (None when no candidate qualified);
    ``notes`` carries human-readable tier notes, including why candidates
    were skipped.
    """

    normal: Optional[Sample] = None
    notes: List[str] = field(default_factory=list)


def _norm_key(value) -> Optional[str]:
    """Case-insensitive comparison form of a key value (None stays None)."""
    return None if value is None else str(value).lower()


def _key_condition(column, value):
    """Case-insensitive hard-key equality for candidate queries.

    ``None`` values match only NULL columns: SQLAlchemy renders
    ``column == None`` as ``IS NULL``, which is the pre-existing
    behavior for null keys.
    """
    if value is None:
        return column.is_(None)
    return func.lower(column) == str(value).lower()


def source_active_pairable():
    """SQL predicate for the C5 pairing exclusion (BAM_REGISTRY_TICKETS.md).

    A row is pairable by source activity when ``source_active`` is NULL
    (legacy rows — the BAM-registry column postdates them) or True.
    ``False`` marks a source deletion: the row is kept but never pairs,
    mirroring the ``redacted`` exclusion (spec R1) in every candidate
    query and bulk sweep. This supersedes the 2026-11-20 store-only
    decision for ``active`` (DMP_ACELA_ENVELOPE_TICKETS.md).
    """
    return or_(Sample.source_active.is_(None), Sample.source_active.is_(True))


class PairingStrategy(Protocol):
    # Whether the strategy offers a pooled-normal tier (argos does).
    HAS_POOLED_TIER: bool

    # True for strategies whose output is a set of (tumor, normal) rows —
    # one per match — rather than a single winner per tumor (DMP).
    MULTI_PAIR: bool

    def matches(
        self, tumor: Sample, normal: Sample, db: Optional[Session] = None
    ) -> bool:
        ...

    def mismatch_reasons(
        self, tumor: Sample, normal: Sample, db: Optional[Session] = None
    ) -> List[str]:
        ...

    def select_latest_normal(
        self,
        db: Session,
        tumor: Sample,
        logic: Optional[PairingLogic] = None,
    ) -> NormalSelection:
        ...

    def candidate_scope(
        self,
        db: Session,
        sample: Sample,
        logic: Optional[PairingLogic] = None,
    ) -> List[Sample]:
        """Every opposite-type sample this strategy's cascade can reach.

        Powers the Matches & Overrides view: the candidate list mirrors
        what the strategy can actually select, so it stays bounded
        instead of returning the whole opposite-type table.
        """
        ...

    def select_matching_tumors(
        self,
        db: Session,
        normal: Sample,
        logic: Optional[PairingLogic] = None,
    ) -> List[Sample]:
        ...

    def select_matching_normals(
        self,
        db: Session,
        tumor: Sample,
        logic: Optional[PairingLogic] = None,
    ) -> List[Sample]:
        """Every normal this strategy would pair ``tumor`` with.

        Single-winner strategies: ``[winner]`` or ``[]``. Multi-pair
        strategies (DMP): the full fan-out row set — one entry per
        matched normal, so an ambiguous tumor yields several.
        """
        ...

    def with_config(self, config: dict) -> "PairingStrategy":
        ...

    def _pooled_types(self) -> List[str]:
        ...

    def _is_pooled(self, sample: Sample) -> bool:
        ...

    def _is_dmp(self, sample: Sample) -> bool:
        ...


strategies: Dict[str, PairingStrategy] = {}


def register_pairing_strategy(name: str):
    def decorator(cls):
        strategies[name] = cls()
        return cls
    return decorator


@register_pairing_strategy("default")
class DefaultPairingStrategy:
    """Reference pairing strategy (used by ACCESS).

    Base keys: see ``HARD_KEYS`` (patient__cmo, gene_panel, bait_set).
    Cascade:
    prefer normals ingested under the same request_id (when the tumor has
    one), then all other normals for the patient.
    """

    # Sample attributes that must match on both sides of a pairing.
    # Overridden by strategies that align with other operators (argos).
    HARD_KEYS: tuple = ("patient__cmo", "gene_panel", "bait_set")
    # Whether the strategy offers a pooled-normal tier (argos does).
    HAS_POOLED_TIER: bool = False
    # Whether the strategy emits one row per (tumor, normal) match
    # instead of a single winner (DMP — docs/dmp_reference_alignment.md,
    # section b).
    MULTI_PAIR: bool = False

    def __init__(self, config: Optional[dict] = None):
        self.config = dict(config or {})

    def with_config(self, config: dict) -> "PairingStrategy":
        return type(self)(config=dict(config or {}))

    def _pooled_types(self) -> List[str]:
        raw = self.config.get("pooled_sample_types") or DEFAULT_POOLED_SAMPLE_TYPES
        return [str(t).lower() for t in raw]

    def _is_pooled(self, sample: Sample) -> bool:
        return False

    def _pooled_machine_warning(
        self, db: Optional[Session], sample: Sample
    ) -> Optional[str]:
        """Warning note for pairing against an unverified pool machine.

        The default strategy has no pooled tier, so there is nothing to
        warn about."""
        return None

    @staticmethod
    def _is_dmp(sample: Sample) -> bool:
        # DMP is an argos-strategy concept; other strategies treat
        # sample_type "DMP" as an ordinary sample type.
        return False

    # -- matching -------------------------------------------------------

    def _redaction_reasons(self, tumor: Sample, normal: Sample) -> List[str]:
        # Spec R1 (REDACTION_TICKETS.md): a redacted counterpart can never
        # be paired. ``candidate_scope`` intentionally still returns redacted
        # samples (the candidate listing must show them, flagged); this is
        # the reason that marks them as non-matching so they are never
        # auto-selected and the UI can badge them. Redaction never retires
        # existing pairings — this only governs new candidate matching.
        # C5 (BAM_REGISTRY_TICKETS.md): a source-inactive counterpart
        # (``source_active == False``, a source deletion) is excluded the
        # same way — listed, flagged, never auto-selected.
        reasons: List[str] = []
        if normal.redacted:
            reasons.append("normal redacted")
        elif normal.source_active is False:
            reasons.append("normal inactive in the source")
        if tumor.redacted:
            reasons.append("tumor redacted")
        elif tumor.source_active is False:
            reasons.append("tumor inactive in the source")
        return reasons

    def _base_mismatch_reasons(self, tumor: Sample, normal: Sample) -> List[str]:
        # Hard keys compare case-insensitively; None matches only NULL.
        reasons: List[str] = []
        reasons.extend(self._redaction_reasons(tumor, normal))
        for label in self.HARD_KEYS:
            t_val = getattr(tumor, label)
            n_val = getattr(normal, label)
            if _norm_key(t_val) != _norm_key(n_val):
                reasons.append(f"{label} mismatch ({t_val} vs {n_val})")
        return reasons

    def mismatch_reasons(
        self, tumor: Sample, normal: Sample, db: Optional[Session] = None
    ) -> List[str]:
        # ``db`` is accepted for protocol compatibility; the default
        # strategy has no pooled tier, so it never needs it.
        return self._base_mismatch_reasons(tumor, normal)

    def matches(
        self, tumor: Sample, normal: Sample, db: Optional[Session] = None
    ) -> bool:
        return not self.mismatch_reasons(tumor, normal, db)

    # -- candidate selection ---------------------------------------------

    def _candidate_stmt(
        self,
        tumor: Sample,
        request_id: Optional[str] = None,
        exclude_request_id: Optional[str] = None,
    ):
        # Spec R1 (REDACTION_TICKETS.md): redacted normals are never
        # auto-selected — the cascade's candidate scope excludes them.
        # C5 (BAM_REGISTRY_TICKETS.md): source-inactive normals
        # (``source_active == False``, a source deletion) are excluded the
        # same way; NULL = legacy/active, still pairable.
        conds = [
            Sample.tumor_or_normal == TumorOrNormal.NORMAL.value,
            Sample.redacted.is_(False),
            source_active_pairable(),
        ]
        conds.extend(
            _key_condition(getattr(Sample, key), getattr(tumor, key))
            for key in self.HARD_KEYS
        )
        stmt = select(Sample).where(*conds)
        if request_id is not None:
            stmt = stmt.where(Sample.request_id == request_id)
        if exclude_request_id is not None:
            stmt = stmt.where(Sample.request_id != exclude_request_id)
        return stmt

    def _soft_reasons(self, tumor: Sample, candidate: Sample) -> List[str]:
        """Extra gates beyond the base keys. Overridden by argos."""
        return []

    @staticmethod
    def _latest(candidates: List[Sample]) -> Sample:
        return max(
            candidates,
            key=lambda s: (
                s.sequencing_date is not None,
                _comparable_dt(s.sequencing_date),
                _comparable_dt(s.created_date),
                s.id,
            ),
        )

    def _select_in_candidates(
        self,
        tumor: Sample,
        candidates: Sequence[Sample],
        tier_label: str,
        reasons_fn,
    ):
        """Pick the latest candidate passing ``reasons_fn``; note the rest."""
        if not candidates:
            return None, [f"tier={tier_label}: no candidate normals"]
        ok: List[Sample] = []
        failures: Dict[str, int] = {}
        for candidate in candidates:
            reasons = reasons_fn(tumor, candidate)
            if reasons:
                for reason in reasons:
                    failures[reason] = failures.get(reason, 0) + 1
            else:
                ok.append(candidate)
        if ok:
            note = f"tier={tier_label}: {len(candidates)} candidate(s), {len(ok)} matched"
            if failures:
                note += "; " + ", ".join(f"{n} skipped ({r})" for r, n in sorted(failures.items()))
            return self._latest(ok), [note]
        note = f"tier={tier_label}: {len(candidates)} candidate(s), 0 matched"
        if failures:
            note += "; " + ", ".join(f"{n} skipped ({r})" for r, n in sorted(failures.items()))
        return None, [note]

    def select_latest_normal(
        self,
        db: Session,
        tumor: Sample,
        logic: Optional[PairingLogic] = None,
    ) -> NormalSelection:
        notes: List[str] = []
        if tumor.request_id:
            candidates = db.scalars(
                self._candidate_stmt(tumor, request_id=tumor.request_id)
            ).all()
            picked, tier_notes = self._select_in_candidates(
                tumor, candidates, "same_request", self._soft_reasons
            )
            notes.extend(tier_notes)
            if picked is not None:
                return NormalSelection(picked, notes)
        tier_label = "other_requests" if tumor.request_id else "patient-wide"
        candidates = db.scalars(
            self._candidate_stmt(tumor, exclude_request_id=tumor.request_id or None)
        ).all()
        picked, tier_notes = self._select_in_candidates(
            tumor, candidates, tier_label, self._soft_reasons
        )
        notes.extend(tier_notes)
        return NormalSelection(picked, notes)

    def candidate_scope(
        self,
        db: Session,
        sample: Sample,
        logic: Optional[PairingLogic] = None,
    ) -> List[Sample]:
        role = (
            TumorOrNormal.NORMAL.value
            if sample.tumor_or_normal == TumorOrNormal.TUMOR.value
            else TumorOrNormal.TUMOR.value
        )
        conds = [Sample.tumor_or_normal == role]
        conds.extend(
            _key_condition(getattr(Sample, key), getattr(sample, key))
            for key in self.HARD_KEYS
        )
        return list(db.scalars(select(Sample).where(*conds)).all())

    def select_matching_tumors(
        self,
        db: Session,
        normal: Sample,
        logic: Optional[PairingLogic] = None,
    ) -> List[Sample]:
        # Spec R1 (REDACTION_TICKETS.md): redacted tumors are never
        # auto-paired — the normal-side scope excludes them.
        # C5 (BAM_REGISTRY_TICKETS.md): source-inactive tumors likewise.
        conds = [
            Sample.tumor_or_normal == TumorOrNormal.TUMOR.value,
            Sample.redacted.is_(False),
            source_active_pairable(),
        ]
        conds.extend(
            _key_condition(getattr(Sample, key), getattr(normal, key))
            for key in self.HARD_KEYS
        )
        stmt = select(Sample).where(*conds)
        return list(db.scalars(stmt).all())

    def select_matching_normals(
        self,
        db: Session,
        tumor: Sample,
        logic: Optional[PairingLogic] = None,
    ) -> List[Sample]:
        """Single-winner default: the winner alone, or nothing."""
        selection = self.select_latest_normal(db, tumor, logic)
        return [selection.normal] if selection.normal is not None else []


for name in ("ACCESS",):
    strategies[name] = strategies["default"]


@register_pairing_strategy("argos")
class ArgosPairingStrategy(DefaultPairingStrategy):
    """ARGOS (WES) pairing strategy, aligned with beagle's argos pairing
    logic (v2_3.0).

    Matching keys (hard): patient__cmo, gene_panel, bait_set. Beagle's
    v2.3.0 logic never keys on specimen/sample type, so ``sample_type``
    is dropped from the hard keys; it remains stored on the sample and
    is surfaced in pairing notes/reads.

    Preservation is a soft gate on every tier, pooled included. Each
    side's (preservation, sample_origin) resolves via
    ``resolve_preservation``: a present preservation decides the
    category (any "ffpe" entry -> "ffpe", anything else -> "frozen"),
    with the sample origin free unless it names the opposite category
    (a within-side conflict -> unresolvable); a missing preservation
    lets a resolvable origin decide; both fields empty means the side
    is not considered. When both sides are considered their categories
    must agree; a not-considered side never blocks; an unresolvable
    side (conflict, or a junk origin-only value) blocks the pair.

    Extends the default strategy with:
      * run-mode (sequencer) matching — the raw ``run_mode`` strings are
        normalized to buckets and must be equal;
      * a request-first cascade (inherited) — normals ingested under the
        same ``request_id`` are preferred, then all other normals for the
        patient, with the latest ``sequencing_date`` winning within a
        tier (mirrors beagle's compare_dates "most recent" selection);
      * a pooled-normal tier — shared pooled normals (``sample_type`` in
        ``pooled_sample_types``, patient__cmo null), matched across patients
        on gene_panel + bait_set. A tumor carrying beagle runIds pairs
        beagle-exact: the pool's machine name (its raw run_mode) must be in
        the runId machine set (``runId.split("_")[0].lower()``), the
        earliest pool wins, and there is no cross-machine fallback. A
        runId-less (legacy) tumor resolves run mode through the
        pooled_machines table instead: the pool's machine name maps to a
        machine class, the tumor's run_mode maps to a novaseq/hiseq family,
        and the pair matches only when both resolve to the same family
        (unresolvable on either side blocks it). The preservation gate
        still applies;
      * DMP samples (``sample_type`` == "DMP") are manual-pairing only:
        the automatic cascade never selects them (``select_latest_normal``
        returns no selection for a DMP tumor, and ``select_matching_tumors``
        returns nothing for a DMP normal), and any pair involving a DMP
        sample always carries the "DMP: manual pairing only" mismatch
        reason, so the Sample Pairing view shows them as overridable
        candidates. The candidate scope lists them by patient only: a
        non-DMP sample lists every same-patient opposite-type DMP sample,
        and a DMP sample lists the same-patient opposite-type samples
        keyed on ``patient__dmp`` (the P- id) when the row carries one,
        or on ``patient__cmo`` for legacy rows. The run-mode and
        preservation gates are skipped when either side is DMP (the
        manual-only reason stands in for them).

    Per-logic config keys:
      * ``run_mode_map`` — dict of raw substring -> bucket, checked in
        order (default: DEFAULT_RUN_MODE_MAP);
      * ``pooled_sample_types`` — list of sample_type values marking a
        pooled normal (default: ["Pooled Normal"]).
    """

    HARD_KEYS: tuple = ("patient__cmo", "gene_panel", "bait_set")
    HAS_POOLED_TIER: bool = True

    def _run_mode_map(self) -> Dict[str, str]:
        return self.config.get("run_mode_map") or DEFAULT_RUN_MODE_MAP

    def _is_pooled(self, sample: Sample) -> bool:
        return str(sample.sample_type or "").lower() in self._pooled_types()

    @staticmethod
    def _resolved_preservation(sample: Sample) -> Optional[str]:
        return resolve_preservation(sample.preservation, sample.sample_origin)

    @staticmethod
    def _is_dmp(sample: Sample) -> bool:
        return str(sample.sample_type or "").strip().upper() == "DMP"

    def _soft_reasons(self, tumor: Sample, candidate: Sample) -> List[str]:
        # DMP samples are manual-pairing only: they are never
        # auto-selected, and any pair involving a DMP sample carries the
        # manual-only mismatch reason (so the Sample Pairing view shows
        # it as an overridable candidate). DMP records carry no
        # run_mode/preservation/sample_origin, so those gates do not
        # apply when either side is DMP; the manual-only reason stands
        # in for them.
        if self._is_dmp(tumor) or self._is_dmp(candidate):
            return ["DMP: manual pairing only"]
        reasons: List[str] = []
        t_bucket = normalize_run_mode(tumor.run_mode, self._run_mode_map())
        n_bucket = normalize_run_mode(candidate.run_mode, self._run_mode_map())
        if t_bucket != n_bucket:
            reasons.append(
                f"run_mode mismatch ({t_bucket or 'unknown'} vs {n_bucket or 'unknown'})"
            )
        reasons.extend(self._preservation_reasons(tumor, candidate))
        return reasons

    def _preservation_reasons(self, tumor: Sample, candidate: Sample) -> List[str]:
        """Preservation gate.

        Each side resolves via ``resolve_preservation`` to "ffpe",
        "frozen", "" (unresolvable), or None (not considered: both
        fields empty). An unresolvable side blocks the pair (even
        against a not-considered partner); a not-considered side never
        blocks; two considered sides must agree on category.
        """
        t_res = self._resolved_preservation(tumor)
        n_res = self._resolved_preservation(candidate)
        reasons: List[str] = []
        if t_res == "":
            reasons.append("preservation unresolvable on tumor")
        if n_res == "":
            reasons.append("preservation unresolvable on normal")
        if reasons:
            return reasons
        if t_res is None or n_res is None:
            return []
        if t_res != n_res:
            return [f"preservation mismatch ({t_res} vs {n_res})"]
        return []

    @staticmethod
    def _tumor_machine_family(run_mode: Optional[str]) -> str:
        """Machine family of a tumor's raw run_mode string,
        case-insensitive: 'novaseq', 'hiseq', or '' when missing or
        unresolvable (e.g. 'NextSeq')."""
        s = (run_mode or "").strip().lower()
        if "novaseq" in s:
            return "novaseq"
        if "hiseq" in s:
            return "hiseq"
        return ""

    def _pooled_machine_class(self, db: Optional[Session], pooled: Sample) -> str:
        """Machine class for a pooled normal, looked up in the
        pooled_machines table by its machine name (the pooled normal's
        raw run_mode value): 'novaseq'/'hiseq', or '' when the pooled
        normal has no run_mode or its machine is not in the table."""
        name = (pooled.run_mode or "").strip().lower()
        if not name or db is None:
            return ""
        row = db.scalar(
            select(PooledMachine).where(
                func.lower(PooledMachine.machine_name) == name
            )
        )
        return row.machine_class if row is not None else ""

    def _pooled_machine_status(
        self, db: Optional[Session], tumor: Sample, pooled: Sample
    ) -> tuple:
        """Machine-family status for a (tumor, pooled normal) pair.

        Returns (status, machine_class), where machine_class is the
        pooled normal's raw class from the pooled_machines table (""
        when the machine has no row). status is one of:
          "match"              known class (novaseq/hiseq) == tumor family
          "mismatch"           known class different from the tumor family
          "tumor_unresolvable" known class, but the tumor's run_mode
                               resolves to no family
          "unknown"            no pooled_machines row, or a class outside
                               the known novaseq/hiseq families
        The registry is ADVISORY: an unverified machine (no row, or a
        class outside the known families) must not silently drop a pair
        — the 2026-11-18 NovaSeq X cohort sat unpairable exactly that
        way. The selection layer records a warning note instead (see
        _pooled_machine_warning). A known class keeps the full
        beagle-faithful check.
        """
        p_class = self._pooled_machine_class(db, pooled)
        if p_class in ("novaseq", "hiseq"):
            t_family = self._tumor_machine_family(tumor.run_mode)
            if not t_family:
                return "tumor_unresolvable", p_class
            return ("match" if t_family == p_class else "mismatch"), p_class
        return "unknown", p_class

    def _pooled_reasons(
        self, db: Optional[Session], tumor: Sample, pooled: Sample
    ) -> List[str]:
        # Pooled run-mode check: the pool's machine name resolves to a
        # class via the pooled_machines table; the tumor's run_mode
        # resolves to a novaseq/hiseq family. A KNOWN class must agree
        # (mismatch rejects, as before); an unverified machine — no row,
        # or a class outside novaseq/hiseq — is advisory and does NOT
        # reject, so the pair is not silently dropped. The preservation
        # gate still applies too.
        reasons: List[str] = []
        # Spec R1: a redacted counterpart is never a valid pooled pair, so
        # the candidate listing flags it (see ``_redaction_reasons``).
        reasons.extend(self._redaction_reasons(tumor, pooled))
        if _norm_key(tumor.gene_panel) != _norm_key(pooled.gene_panel):
            reasons.append(f"gene_panel mismatch ({tumor.gene_panel} vs {pooled.gene_panel})")
        if _norm_key(tumor.bait_set) != _norm_key(pooled.bait_set):
            reasons.append(f"bait_set mismatch ({tumor.bait_set} vs {pooled.bait_set})")
        # Beagle-exact machine gate: a tumor carrying beagle runIds pairs
        # only with a pool on the same machine (runId prefix). This
        # supersedes the family-based run_mode check below — the runId is
        # the exact machine identity — and beagle has no cross-machine
        # fallback.
        run_machines = self._tumor_run_machines(tumor)
        if run_machines is not None:
            reasons.extend(self._pooled_machine_set_reasons(pooled, run_machines))
        else:
            status, p_class = self._pooled_machine_status(db, tumor, pooled)
            if status == "tumor_unresolvable":
                reasons.append("tumor run_mode unresolvable")
            elif status == "mismatch":
                t_family = self._tumor_machine_family(tumor.run_mode)
                reasons.append(f"run_mode mismatch ({t_family} vs {p_class})")
        reasons.extend(self._preservation_reasons(tumor, pooled))
        return reasons

    def _pooled_machine_warning(
        self, db: Optional[Session], pooled: Sample
    ) -> Optional[str]:
        """Visible warning for pairing against an unverified pool
        machine: None when the machine is registered with a known
        novaseq/hiseq class, otherwise a note naming the machine so an
        unverified pool never pairs silently."""
        name = (pooled.run_mode or "").strip()
        label = name or "missing"
        row = None
        if name and db is not None:
            row = db.scalar(
                select(PooledMachine).where(
                    func.lower(PooledMachine.machine_name) == name.lower()
                )
            )
        if row is None:
            return f"pooled machine '{label}' not in pooled_machines - family unverified"
        if row.machine_class not in ("novaseq", "hiseq"):
            return f"pooled machine '{label}' has unknown class in pooled_machines - family unverified"
        return None

    def _select_pooled(
        self, db: Optional[Session], tumor: Sample, candidates: Sequence[Sample]
    ):
        """Pooled-tier selection with the advisory machine registry.

        A tumor carrying beagle runIds pairs beagle-exact: candidates must
        sit on a machine in the runId machine set (exact runId-prefix
        match, no cross-machine fallback) and the earliest sequencing_date
        wins (beagle's cross-machine tie-break — the opposite of _latest).
        A runId-less tumor keeps the advisory behavior: a KNOWN same-family
        machine is preferred (latest wins within the group), and an
        unverified machine (no row, or a class outside novaseq/hiseq) is
        only picked when no known-family candidate passes. A known
        different-family machine never passes (see _pooled_reasons) —
        it is a real mismatch, not an unverified one. Returns
        (picked, notes)."""
        if not candidates:
            return None, ["tier=pooled: no candidate normals"]
        run_machines = self._tumor_run_machines(tumor)
        if run_machines is not None:
            return self._select_pooled_by_run_machines(
                db, tumor, candidates, run_machines
            )
        verified: List[Sample] = []
        unverified: List[Sample] = []
        failures: Dict[str, int] = {}
        for candidate in candidates:
            reasons = self._pooled_reasons(db, tumor, candidate)
            if reasons:
                for reason in reasons:
                    failures[reason] = failures.get(reason, 0) + 1
            elif self._pooled_machine_status(db, tumor, candidate)[0] == "match":
                verified.append(candidate)
            else:
                unverified.append(candidate)
        if verified:
            picked = self._latest(verified)
        elif unverified:
            picked = self._latest(unverified)
        else:
            picked = None
        matched = len(verified) + len(unverified)
        note = f"tier=pooled: {len(candidates)} candidate(s), {matched} matched"
        if failures:
            note += "; " + ", ".join(f"{n} skipped ({r})" for r, n in sorted(failures.items()))
        return picked, [note]

    @staticmethod
    def _tumor_run_machines(tumor: Sample) -> Optional[set]:
        """Beagle-exact machine set for a tumor, or None when it carries
        no runIds (legacy row -> family-based pooled behavior).

        Normalizes ``additional_metadata["run_ids"]`` at pairing time:
        machine = first underscore-delimited token, lower-cased (beagle:
        ``runId.split("_")[0].lower()``).
        """
        metadata = tumor.additional_metadata or {}
        raw = metadata.get("run_ids")
        if isinstance(raw, str):
            raw = [raw]
        if not raw:
            return None
        machines = set()
        for rid in raw:
            token = str(rid).split("_")[0].strip().lower()
            if token:
                machines.add(token)
        return machines or None

    def _pooled_machine_set_reasons(
        self, pooled: Sample, run_machines: set
    ) -> List[str]:
        """Beagle-exact machine reason for one pooled candidate: empty
        when the pool's machine (its raw run_mode) is in the tumor's runId
        machine set, otherwise the mismatch reason (beagle has no
        cross-machine fallback)."""
        name = (pooled.run_mode or "").strip()
        if name and name.lower() in run_machines:
            return []
        label = name or "missing"
        machines = ", ".join(sorted(run_machines))
        return [f"pooled machine mismatch (tumor machines {machines} vs pool {label})"]

    def _select_pooled_by_run_machines(
        self,
        db: Optional[Session],
        tumor: Sample,
        candidates: Sequence[Sample],
        run_machines: set,
    ):
        """Beagle-exact pooled selection for a runId-bearing tumor:
        candidates must pass the panel/bait/preservation gates AND sit on
        a machine in ``run_machines`` (exact runId-prefix match, no
        cross-machine fallback). Within the matched set the earliest
        sequencing_date wins — beagle's cross-machine tie-break, the
        opposite of ``_latest``. Returns (picked, notes)."""
        passing: List[Sample] = []
        failures: Dict[str, int] = {}
        for candidate in candidates:
            reasons = self._pooled_reasons(db, tumor, candidate)
            if reasons:
                for reason in reasons:
                    failures[reason] = failures.get(reason, 0) + 1
            else:
                passing.append(candidate)
        picked = self._earliest(passing) if passing else None
        note = (
            f"tier=pooled: {len(candidates)} candidate(s), {len(passing)} matched "
            f"(beagle-exact machines: {', '.join(sorted(run_machines))})"
        )
        if failures:
            note += "; " + ", ".join(
                f"{n} skipped ({r})" for r, n in sorted(failures.items())
            )
        return picked, [note]

    @staticmethod
    def _earliest(candidates: List[Sample]) -> Sample:
        """The candidate with the earliest sequencing_date (missing dates
        lose to dated candidates; ties break on created_date then id, as
        in ``_latest``). The inverse of ``_latest`` — beagle's
        cross-machine pooled tie-break."""
        return min(
            candidates,
            key=lambda s: (
                s.sequencing_date is None,
                s.sequencing_date or _MAX_DATE,
                s.created_date,
                s.id,
            ),
        )

    def mismatch_reasons(
        self, tumor: Sample, normal: Sample, db: Optional[Session] = None
    ) -> List[str]:
        if self._is_pooled(normal):
            # Pooled tier has its own relaxed key set (the machine-table
            # run-mode check needs the session).
            reasons = list(self._pooled_reasons(db, tumor, normal))
            # The pooled tier does not go through _soft_reasons, so the
            # DMP manual-only reason is added here (the non-pooled path
            # picks it up from _soft_reasons).
            if self._is_dmp(tumor) or self._is_dmp(normal):
                reasons.append("DMP: manual pairing only")
            return reasons
        reasons = self._base_mismatch_reasons(tumor, normal)
        reasons.extend(self._soft_reasons(tumor, normal))
        return reasons

    def matches(
        self, tumor: Sample, normal: Sample, db: Optional[Session] = None
    ) -> bool:
        return not self.mismatch_reasons(tumor, normal, db)

    def _pooled_candidate_stmt(self, tumor: Sample, include_redacted: bool = False):
        # ``include_redacted`` keeps redacted pooled normals in the result.
        # The automatic-selection path (``select_latest_normal``) leaves it
        # False — a redacted pooled normal is never auto-selected (spec R1);
        # the candidate-listing path (``candidate_scope``) passes True so a
        # redacted pooled normal still shows up, flagged (spec R1: redacted
        # candidates are listed, not hidden).
        # C5 (BAM_REGISTRY_TICKETS.md): the automatic path also excludes
        # source-inactive normals (``source_active == False``); the listing
        # path keeps them, flagged (same as redacted).
        conds = [
            Sample.tumor_or_normal == TumorOrNormal.NORMAL.value,
            func.lower(Sample.sample_type).in_(self._pooled_types()),
            _key_condition(Sample.gene_panel, tumor.gene_panel),
            _key_condition(Sample.bait_set, tumor.bait_set),
        ]
        if not include_redacted:
            conds.append(Sample.redacted.is_(False))
            conds.append(source_active_pairable())
        return select(Sample).where(*conds)

    def select_matching_tumors(
        self,
        db: Session,
        normal: Sample,
        logic: Optional[PairingLogic] = None,
    ) -> List[Sample]:
        # DMP normals are manual-pairing only: ingesting one never
        # auto-pairs it to a tumor.
        if self._is_dmp(normal):
            return []
        return super().select_matching_tumors(db, normal, logic)

    @staticmethod
    def _patient_key_condition(sample: Sample):
        """Same-patient condition for candidate listing.

        Keys on ``patient__dmp`` (the P- id) when the sample carries
        one, and falls back to ``patient__cmo`` for legacy rows (LIMS
        samples never carry ``patient__dmp``). Returns None when the
        sample carries neither.
        """
        if sample.patient__dmp is not None:
            return _key_condition(Sample.patient__dmp, sample.patient__dmp)
        if sample.patient__cmo is not None:
            return _key_condition(Sample.patient__cmo, sample.patient__cmo)
        return None

    def _dmp_candidates(self, db: Session, sample: Sample) -> List[Sample]:
        """Every opposite-type DMP sample for the sample's patient.

        "Same patient" keys on ``patient__dmp`` (the P- id) when the
        sample carries one, falling back to ``patient__cmo`` for legacy
        rows and LIMS samples.
        """
        patient_condition = self._patient_key_condition(sample)
        if patient_condition is None:
            # A patient-less sample has no "same patient" to share.
            return []
        role = (
            TumorOrNormal.NORMAL.value
            if sample.tumor_or_normal == TumorOrNormal.TUMOR.value
            else TumorOrNormal.TUMOR.value
        )
        return list(
            db.scalars(
                select(Sample).where(
                    Sample.tumor_or_normal == role,
                    patient_condition,
                    func.trim(func.upper(Sample.sample_type)) == "DMP",
                )
            ).all()
        )

    def select_latest_normal(
        self,
        db: Session,
        tumor: Sample,
        logic: Optional[PairingLogic] = None,
    ) -> NormalSelection:
        # DMP tumors are manual-pairing only: no automatic selection.
        # (The default cascade below also skips DMP normals via
        # _soft_reasons.)
        if self._is_dmp(tumor):
            return NormalSelection(
                None,
                ["tumor is DMP: manual pairing only (no automatic selection)"],
            )
        selection = super().select_latest_normal(db, tumor, logic)
        if selection.normal is not None:
            return selection
        notes = list(selection.notes)
        candidates = db.scalars(self._pooled_candidate_stmt(tumor)).all()
        picked, tier_notes = self._select_pooled(db, tumor, candidates)
        notes.extend(tier_notes)
        # The advisory machine warning applies only to the legacy (no
        # runIds) path: a beagle-exact pool already sits on the tumor's
        # own machine, so there is no unverified family to flag.
        if picked is not None and self._tumor_run_machines(tumor) is None:
            warning = self._pooled_machine_warning(db, picked)
            if warning:
                notes.append(warning)
        return NormalSelection(picked, notes)

    def candidate_scope(
        self,
        db: Session,
        sample: Sample,
        logic: Optional[PairingLogic] = None,
    ) -> List[Sample]:
        role = (
            TumorOrNormal.NORMAL.value
            if sample.tumor_or_normal == TumorOrNormal.TUMOR.value
            else TumorOrNormal.TUMOR.value
        )
        if self._is_dmp(sample):
            # A DMP sample: the same-patient opposite-type samples are
            # potential override candidates, keyed on ``patient__dmp``
            # (the P- id) when the row carries one, or on
            # ``patient__cmo`` for legacy rows without it.
            patient_condition = self._patient_key_condition(sample)
            if patient_condition is not None:
                candidates = list(
                    db.scalars(
                        select(Sample).where(
                            Sample.tumor_or_normal == role,
                            patient_condition,
                        )
                    ).all()
                )
            else:
                candidates = []
            if role == TumorOrNormal.NORMAL.value:
                # The pooled tier still applies for a DMP tumor.
                # Listing path: include redacted pooled normals so they show
                # up flagged (spec R1); auto-selection filters them instead.
                pooled = list(
                    db.scalars(
                        self._pooled_candidate_stmt(sample, include_redacted=True)
                    ).all()
                )
                known = {c.id for c in candidates}
                candidates.extend(p for p in pooled if p.id not in known)
            return candidates
        if sample.tumor_or_normal == TumorOrNormal.TUMOR.value:
            candidates = super().candidate_scope(db, sample, logic)
            if sample.patient__cmo is None:
                # Patient-null hard-key scope already includes every
                # matching pooled normal; nothing extra to add.
                return candidates
            pooled = list(
                db.scalars(
                    self._pooled_candidate_stmt(sample, include_redacted=True)
                ).all()
            )
            dmp = self._dmp_candidates(db, sample)
            known = {c.id for c in candidates}
            candidates.extend(c for c in pooled + dmp if c.id not in known)
            return candidates
        if self._is_pooled(sample):
            # Only the pooled tier can pick a pooled normal: any tumor
            # sharing its gene_panel + bait_set, regardless of patient.
            conds = [
                Sample.tumor_or_normal == TumorOrNormal.TUMOR.value,
                _key_condition(Sample.gene_panel, sample.gene_panel),
                _key_condition(Sample.bait_set, sample.bait_set),
            ]
            return list(db.scalars(select(Sample).where(*conds)).all())
        # Non-pooled normal: base scope plus same-patient DMP tumors.
        candidates = super().candidate_scope(db, sample, logic)
        if sample.patient__cmo is not None:
            dmp = self._dmp_candidates(db, sample)
            known = {c.id for c in candidates}
            candidates.extend(c for c in dmp if c.id not in known)
        return candidates


@register_pairing_strategy("tempo")
class TempoPairingStrategy(DefaultPairingStrategy):
    """TEMPO_MPGEN / CHRONOS pairing strategy, aligned with beagle's
    tempo_patient.py (identical logic in both operators).

    Per patient, per tumor, beagle's rules are:
      1. Historical pairing (``pre_pairing`` — loaded from pairing.tsv,
         the previous run's output, optionally overridden). When a tumor
         has a historical normal, that normal is returned by identity and
         all other checks (bait, run mode, panel) are bypassed. There is
         no fallback: if the historical normal is gone the tumor stays
         unpaired.
      2. Otherwise patient-wide matching: the normal must be for the same
         patient, and match the tumor's bait_set (case-insensitive) and
         run mode (beagle buckets "novaseq"/"hiseq" substrings and
         compares case-insensitively). The most recent run date wins.

    Syzygy mapping:
      * The historical tier reads the tumor's current latest pairing row
        for this pairing logic (syzygy's equivalent of pairing.tsv).
      * Run dates come from ``sequencing_date``.
    Gene panel and sample_type are not keys (beagle uses sample_class
    only to classify tumor vs normal). There is no request cascade or
    pooled tier: beagle's TEMPO/CHRONOS pairing is patient-wide.

    Per-logic config keys:
      * ``run_mode_map`` — dict of raw substring -> bucket, checked in
        order (default: TEMPO_RUN_MODE_MAP).
    """

    HARD_KEYS: tuple = ("patient__cmo",)

    def _run_mode_map(self) -> Dict[str, str]:
        return self.config.get("run_mode_map") or TEMPO_RUN_MODE_MAP

    def _bait_reasons(self, tumor: Sample, candidate: Sample) -> List[str]:
        t = str(tumor.bait_set or "").strip().lower()
        n = str(candidate.bait_set or "").strip().lower()
        if t != n:
            return [f"bait_set mismatch ({t or 'unknown'} vs {n or 'unknown'})"]
        return []

    def _soft_reasons(self, tumor: Sample, candidate: Sample) -> List[str]:
        reasons = self._bait_reasons(tumor, candidate)
        t_bucket = normalize_run_mode(tumor.run_mode, self._run_mode_map())
        n_bucket = normalize_run_mode(candidate.run_mode, self._run_mode_map())
        if t_bucket != n_bucket:
            reasons.append(
                f"run_mode mismatch ({t_bucket or 'unknown'} vs {n_bucket or 'unknown'})"
            )
        return reasons

    def mismatch_reasons(
        self, tumor: Sample, normal: Sample, db: Optional[Session] = None
    ) -> List[str]:
        # patient__cmo is the only hard key; bait_set + run_mode are soft.
        reasons = self._base_mismatch_reasons(tumor, normal)
        reasons.extend(self._soft_reasons(tumor, normal))
        return reasons

    def select_latest_normal(
        self,
        db: Session,
        tumor: Sample,
        logic: Optional[PairingLogic] = None,
    ) -> NormalSelection:
        # 1. Historical pairing tier (beagle's pre_pairing / pairing.tsv).
        if logic is not None:
            hist = db.scalar(
                select(PairingTable).where(
                    PairingTable.tumor_id == tumor.id,
                    PairingTable.pairing_logic_id == logic.id,
                    PairingTable.latest == True,  # noqa: E712
                )
            )
            if hist is not None:
                normal = db.get(Sample, hist.normal_id)
                if normal is not None and normal.tumor_or_normal == TumorOrNormal.NORMAL.value:
                    note = "historical pairing retained (beagle pre_pairing)"
                    reasons = self.mismatch_reasons(tumor, normal)
                    if reasons:
                        note += "; bait/run-mode checks bypassed: " + "; ".join(reasons)
                    return NormalSelection(normal, [note])
                # beagle: pre_pairing points at a missing normal -> the tumor
                # stays unpaired (no patient-wide fallback).
                return NormalSelection(
                    None,
                    [
                        "historical pairing present but its normal sample is missing; "
                        "beagle has no fallback, so the tumor stays unpaired"
                    ],
                )
        # 2. Patient-wide tier (no request cascade, no pooled tier).
        if tumor.patient__cmo is None:
            return NormalSelection(
                None, ["patient__cmo missing: tempo pairing is patient-scoped"]
            )
        candidates = db.scalars(
            select(Sample).where(
                Sample.tumor_or_normal == TumorOrNormal.NORMAL.value,
                _key_condition(Sample.patient__cmo, tumor.patient__cmo),
                # Spec R1 (REDACTION_TICKETS.md): redacted normals are
                # never auto-selected.
                Sample.redacted.is_(False),
                # C5 (BAM_REGISTRY_TICKETS.md): source-inactive normals
                # (source deletions) are never auto-selected either.
                source_active_pairable(),
            )
        ).all()
        picked, tier_notes = self._select_in_candidates(
            tumor, candidates, "patient-wide", self._soft_reasons
        )
        return NormalSelection(picked, tier_notes)

    def select_matching_tumors(
        self,
        db: Session,
        normal: Sample,
        logic: Optional[PairingLogic] = None,
    ) -> List[Sample]:
        if normal.patient__cmo is None:
            return []
        tumors = db.scalars(
            select(Sample).where(
                Sample.tumor_or_normal == TumorOrNormal.TUMOR.value,
                _key_condition(Sample.patient__cmo, normal.patient__cmo),
                # Spec R1 (REDACTION_TICKETS.md): redacted tumors are
                # never auto-paired.
                Sample.redacted.is_(False),
                # C5 (BAM_REGISTRY_TICKETS.md): source-inactive tumors
                # (source deletions) are never auto-paired either.
                source_active_pairable(),
            )
        ).all()
        return [t for t in tumors if not self._soft_reasons(t, normal)]

    def candidate_scope(
        self,
        db: Session,
        sample: Sample,
        logic: Optional[PairingLogic] = None,
    ) -> List[Sample]:
        # Tempo is patient-scoped (no pooled tier): everything the
        # patient-wide tier can reach is one same-patient query away.
        if sample.patient__cmo is None:
            return []
        role = (
            TumorOrNormal.NORMAL.value
            if sample.tumor_or_normal == TumorOrNormal.TUMOR.value
            else TumorOrNormal.TUMOR.value
        )
        conds = [
            Sample.tumor_or_normal == role,
            _key_condition(Sample.patient__cmo, sample.patient__cmo),
        ]
        return list(db.scalars(select(Sample).where(*conds)).all())


# -- DMP sargable candidate query (generated columns) ----------------------
# The DMP strategy's candidate query filters on the remapped join keys.
# On a Postgres database where scripts/migrate_dmp_generated_columns.py
# has run, those keys are materialized as GENERATED ALWAYS ... STORED
# columns (dmp_patient_key / dmp_ver_key / dmp_pool_id_key /
# sample_type_norm) plus a partial index over the DMP rows, so the whole
# filter is sargable SQL — no table scan, no Python re-filter. Everywhere
# else (the SQLite test fallback, or a Postgres before the migration) the
# strategy keeps the legacy path: SQL scopes on the stored column plus
# NULL-column rows, and remap_dmp_record finishes the job in Python. The
# generated expressions are the exact remap (docs/dmp_reference_alignment.
# md, section g), so both paths return the same row sets.
_GEN_COL_CACHE: Dict[tuple, bool] = {}
_DMP_GEN_COLUMNS = (
    "dmp_patient_key",
    "dmp_ver_key",
    "dmp_pool_id_key",
    "sample_type_norm",
)


def _has_dmp_generated_columns(db: Session) -> bool:
    """Whether ``samples`` carries the DMP generated-key columns.

    Probed once per database and cached: a single information_schema
    query on Postgres (non-Postgres dialects short-circuit to False
    without touching the DB — SQLite cannot express generated columns).
    Any probe failure falls back to the legacy path.
    """
    bind = db.get_bind()
    dialect = bind.dialect.name
    if dialect != "postgresql":
        return False
    url = bind.url
    key = (dialect, url.database, url.host, url.port)
    if key in _GEN_COL_CACHE:
        return _GEN_COL_CACHE[key]
    try:
        n = db.execute(
            text(
                "SELECT count(*) FROM information_schema.columns "
                "WHERE table_name = 'samples' AND is_generated = 'ALWAYS' "
                "AND column_name IN "
                "('dmp_patient_key', 'dmp_ver_key', 'dmp_pool_id_key', "
                "'sample_type_norm')"
            )
        ).scalar_one()
        ok = n == len(_DMP_GEN_COLUMNS)
    except Exception:
        ok = False  # probe failed -> conservative legacy path
    _GEN_COL_CACHE[key] = ok
    return ok


@register_pairing_strategy("dmp")
class DmpPairingStrategy(DefaultPairingStrategy):
    """DMP pairing strategy aligned with the reference
    ``pair_tumor_with_normal.R`` (docs/dmp_reference_alignment.md,
    sections b and g).

    Automatic DMP pairing is strictly within the DMP samples group
    (``sample_type == "DMP"``): it never touches LIMS samples, pooled
    normals, or cross-group DMP<->LIMS pairs (those stay manual under
    the argos strategy).

    Two-tier pairing with NO winner selection — the reference's
    left_join fan-out: every matching (tumor, normal) pair becomes its
    own pairing row.

    * **Tier 1 — pool match.** Every DMP normal whose remapped
      ``patient`` equals the tumor's AND whose ``pool_id`` equals the
      tumor's (both non-empty — a missing/NA key never matches, as in
      dplyr). A tumor with K same-pool normals yields K rows.
    * **Tier 2 — IM_ver rescue.** ONLY for tumors with no tier-1
      match: every DMP normal whose remapped ``patient`` equals the
      tumor's AND whose ``ver`` (the IM_ver, the last dash-segment of
      the sample name) equals the tumor's. A tumor whose name carries
      no IM_ver has no tier-2 match.

    A normal may appear in several rows: it matches every applicable
    tumor (it is shared across same-pool tumors) and appears once per
    match under an ambiguous tumor.

    Keys — the in-syzygy remap of the reference columns (spec g), one
    implementation shared with the Pair Report (ticket 4/8) via
    ``dmp_translator.remap_dmp_record``:
      * patient = ``patient__dmp``; when the stored column is NULL the
        reference's name parse is the fallback (``(P-\\d+)-...``);
      * pool_id = ``additional_metadata.pool_id`` falling back to
        ``additional_metadata.project_name``;
      * ver = the IM_ver, the last dash-segment of the sample name.
    Comparison is exact (case-sensitive), as in the R joins — syzygy's
    former case-insensitive DMP matching is retired. ``gene_panel`` is
    no longer a pairing key (the reference joins do not use it; it
    stays stored, and ARGOS cross-logic matching is untouched).

    Per-logic config keys: none.
    """

    HARD_KEYS: tuple = ()
    HAS_POOLED_TIER: bool = False
    MULTI_PAIR: bool = True

    @staticmethod
    def _is_dmp(sample: Sample) -> bool:
        return str(sample.sample_type or "").strip().upper() == "DMP"

    # -- join keys (spec g) ----------------------------------------------

    def pairing_keys(self, sample: Sample) -> dict:
        """The reference join keys for one sample (spec g).

        Empty string = NA: a missing key never matches (dplyr
        semantics). Also used by the service for the patient-scope
        count in ``trigger_dmp_pairing``.
        """
        rec = remap_dmp_record(sample)
        return {
            "patient": rec["patient"] or "",
            "pool_id": rec["pool_id"] or "",
            "ver": rec["ver"] or "",
        }

    def _gen_key_select(
        self,
        db: Session,
        role: str,
        patient: str,
        pool_id: Optional[str] = None,
        ver: Optional[str] = None,
    ) -> List[Sample]:
        """The sargable candidate query on the DMP generated-key columns.

        DMP samples of ``role`` whose generated patient key equals
        ``patient``, plus optional pool/ver key equalities, in
        ``primary_id`` order. Every filter is a generated column, so the
        partial index over the DMP rows does all the work and no Python
        re-filter is needed (the generated expressions are the exact
        remap, so the row sets are identical to the legacy path).
        """
        conds = [
            Sample.tumor_or_normal == role,
            Sample.sample_type_norm == "DMP",
            Sample.dmp_patient_key == patient,
        ]
        if pool_id is not None:
            conds.append(Sample.dmp_pool_id_key == pool_id)
        if ver is not None:
            conds.append(Sample.dmp_ver_key == ver)
        return list(
            db.scalars(select(Sample).where(*conds).order_by(Sample.primary_id)).all()
        )

    def _same_patient_dmp(
        self, db: Session, role: str, patient: str
    ) -> List[Sample]:
        """DMP samples of ``role`` whose remapped patient equals ``patient``.

        Where the generated-key columns exist the whole filter is one
        sargable predicate on ``dmp_patient_key`` (stored column wins,
        name parse fills the NULLs — the exact remap). Otherwise the
        legacy path: SQL scopes on the stored column (plus NULL-column
        rows, whose patient comes from the reference name parse) and the
        remap filter finishes the job in Python.
        """
        if _has_dmp_generated_columns(db):
            return self._gen_key_select(db, role, patient)
        stmt = (
            select(Sample)
            .where(
                Sample.tumor_or_normal == role,
                func.trim(func.upper(Sample.sample_type)) == "DMP",
                or_(
                    Sample.patient__dmp == patient,
                    Sample.patient__dmp.is_(None),
                ),
            )
            .order_by(Sample.primary_id)
        )
        return [
            s
            for s in db.scalars(stmt).all()
            if self.pairing_keys(s)["patient"] == patient
        ]

    def _tier1_normals(self, db: Session, tumor: Sample) -> List[Sample]:
        """The tumor's tier-1 row set: same-patient, same-pool normals."""
        keys = self.pairing_keys(tumor)
        if not keys["patient"] or not keys["pool_id"]:
            return []
        # The generated path binds keys["pool_id"] against a TEXT column.
        # pairing_keys returns the raw JSON pool value, so a truthy
        # non-string (a degenerate int/bool pool_id) would bind text=int
        # and diverge from the legacy typed == ; fall back to the legacy
        # path for those. Real DMP pool_id / project_name are strings, so
        # this is the only guard the fast path needs (patient and ver are
        # always str from the remap).
        if _has_dmp_generated_columns(db) and isinstance(keys["pool_id"], str):
            return self._gen_key_select(
                db, TumorOrNormal.NORMAL.value, keys["patient"],
                pool_id=keys["pool_id"],
            )
        return [
            n
            for n in self._same_patient_dmp(
                db, TumorOrNormal.NORMAL.value, keys["patient"]
            )
            if self.pairing_keys(n)["pool_id"] == keys["pool_id"]
        ]

    # -- selection ---------------------------------------------------------

    def select_matching_normals(
        self,
        db: Session,
        tumor: Sample,
        logic: Optional[PairingLogic] = None,
    ) -> List[Sample]:
        """The tumor's full row set: tier-1 normals, else the tier-2
        (IM_ver rescue) normals, else nothing."""
        if not self._is_dmp(tumor) or tumor.tumor_or_normal != TumorOrNormal.TUMOR.value:
            return []
        # Spec R1 (REDACTION_TICKETS.md): a redacted tumor is never
        # auto-paired — its row set is empty. C5
        # (BAM_REGISTRY_TICKETS.md): a source-inactive tumor likewise.
        if tumor.redacted or tumor.source_active is False:
            return []
        keys = self.pairing_keys(tumor)
        if not keys["patient"]:
            return []
        # Redacted normals are never auto-paired (spec R1), and neither
        # are source-inactive ones (C5) — a tumor whose only tier-1
        # normals are excluded falls through to the tier-2 rescue.
        tier1 = [
            n for n in self._tier1_normals(db, tumor)
            if not n.redacted and n.source_active is not False
        ]
        if tier1:
            return tier1
        if not keys["ver"]:
            return []
        if _has_dmp_generated_columns(db):
            normals = self._gen_key_select(
                db, TumorOrNormal.NORMAL.value, keys["patient"],
                ver=keys["ver"],
            )
            return [
                n for n in normals
                if not n.redacted and n.source_active is not False
            ]
        candidates = self._same_patient_dmp(
            db, TumorOrNormal.NORMAL.value, keys["patient"]
        )
        return [
            n for n in candidates
            if self.pairing_keys(n)["ver"] == keys["ver"]
            and not n.redacted
            and n.source_active is not False
        ]

    def select_latest_normal(
        self,
        db: Session,
        tumor: Sample,
        logic: Optional[PairingLogic] = None,
    ) -> NormalSelection:
        """A representative selection for single-winner plumbing.

        The DMP strategy emits one row per match (no winner); this
        method exists so notes and candidate views keep working: it
        returns a deterministic representative — the first matched
        normal in ``primary_id`` order — with notes describing the full
        set.
        """
        if not self._is_dmp(tumor):
            return NormalSelection(
                None,
                ["tumor is not a DMP sample: dmp pairing is DMP-group only"],
            )
        if tumor.tumor_or_normal != TumorOrNormal.TUMOR.value:
            return NormalSelection(None, ["tumor is not a tumor sample"])
        keys = self.pairing_keys(tumor)
        if not keys["patient"]:
            return NormalSelection(
                None,
                [
                    "patient__dmp missing (and no P- id in the sample name): "
                    "dmp pairing is patient-scoped"
                ],
            )
        normals = self.select_matching_normals(db, tumor, logic)
        if not normals:
            notes = [
                "no DMP normal matches under the two-tier rule "
                "(docs/dmp_reference_alignment.md, section b)"
            ]
            if keys["pool_id"]:
                notes.append(
                    f"tier 1: no same-pool DMP normal (pool_id={keys['pool_id']})"
                )
            if keys["ver"]:
                notes.append(
                    f"tier 2 (IM_ver rescue): no same-IM_ver DMP normal "
                    f"(IM_ver={keys['ver']})"
                )
            else:
                notes.append(
                    "tier 2 (IM_ver rescue): the tumor name carries no IM_ver"
                )
            return NormalSelection(None, notes)
        winner = min(normals, key=lambda s: str(s.primary_id))
        return NormalSelection(
            winner,
            [
                f"tier=dmp: {len(normals)} normal(s) matched; no winner "
                "selection — one pairing row per match; representative "
                f"(first in primary_id order): {winner.primary_id}"
            ],
        )

    # -- matching verdicts --------------------------------------------------

    def mismatch_reasons(
        self, tumor: Sample, normal: Sample, db: Optional[Session] = None
    ) -> List[str]:
        # Spec R1 (REDACTION_TICKETS.md): a redacted counterpart is never a
        # valid DMP pairing row — even when the two-tier keys match, so the
        # candidate listing flags it (``candidate_scope`` still lists it).
        # The two-tier verdict below decides the rest.
        return list(self._redaction_reasons(tumor, normal)) + self._dmp_pair_reasons(
            tumor, normal, db
        )

    def _dmp_pair_reasons(
        self, tumor: Sample, normal: Sample, db: Optional[Session] = None
    ) -> List[str]:
        """Empty when the pair is a row of the tumor's two-tier row set.

        Tier 1 (same pool) always matches. Otherwise the pair matches
        only via tier 2 — same IM_ver — AND only when the tumor has no
        tier-1 normal at all (rescue eligibility is a property of the
        tumor's tier-1 set, not of the pair). Tier-2 eligibility needs
        the tumor's tier-1 set, i.e. the database; without one the
        verdict is conservatively "does not match".
        """
        if not (self._is_dmp(tumor) and self._is_dmp(normal)):
            return ["not a DMP sample"]
        tk = self.pairing_keys(tumor)
        nk = self.pairing_keys(normal)
        if not tk["patient"] or not nk["patient"] or tk["patient"] != nk["patient"]:
            return [
                f"patient__dmp mismatch ({tk['patient'] or '—'} vs "
                f"{nk['patient'] or '—'})"
            ]
        if tk["pool_id"] and tk["pool_id"] == nk["pool_id"]:
            return []  # tier-1 (pool) match
        pool_reason = (
            f"pool_id mismatch ({tk['pool_id'] or '—'} vs {nk['pool_id'] or '—'})"
        )
        if tk["ver"] == nk["ver"]:
            if not tk["ver"]:
                # Both NA: dplyr never joins NA keys — no rescue possible.
                return [pool_reason, "IM_ver missing on both: no tier-2 rescue possible"]
            # Equal and non-empty: the rescue applies iff the tumor has
            # no tier-1 normal at all.
            if db is None:
                return [
                    pool_reason,
                    "IM_ver matches but tier-2 eligibility needs the tumor's "
                    "tier-1 set (no database session)",
                ]
            if self._tier1_normals(db, tumor):
                return [
                    pool_reason,
                    "IM_ver matches but tier-2 rescue not applicable: the "
                    "tumor has same-pool normals",
                ]
            return []
        if not tk["ver"] or not nk["ver"]:
            return [pool_reason, "IM_ver missing: no tier-2 rescue possible"]
        return [pool_reason, f"IM_ver mismatch ({tk['ver']} vs {nk['ver']})"]

    # -- normal-side backfill scope ------------------------------------------

    def select_matching_tumors(
        self,
        db: Session,
        normal: Sample,
        logic: Optional[PairingLogic] = None,
    ) -> List[Sample]:
        """DMP tumors the normal can enter the row set of.

        The reference is tumor-driven; this is the mirror scope for the
        normal-side backfill (``trigger_pairing_for_normal``): every
        same-patient DMP tumor. Each tumor's row set is then recomputed
        by ``select_matching_normals``, which decides whether this
        normal actually belongs to it.
        """
        if not self._is_dmp(normal) or normal.tumor_or_normal != TumorOrNormal.NORMAL.value:
            return []
        # Spec R1 (REDACTION_TICKETS.md): a redacted normal is never
        # auto-paired — its tumor scope is empty. C5
        # (BAM_REGISTRY_TICKETS.md): a source-inactive normal likewise.
        if normal.redacted or normal.source_active is False:
            return []
        keys = self.pairing_keys(normal)
        if not keys["patient"]:
            return []
        # Redacted tumors are never auto-paired (spec R1), and neither
        # are source-inactive ones (C5).
        return [
            t
            for t in self._same_patient_dmp(db, TumorOrNormal.TUMOR.value, keys["patient"])
            if not t.redacted and t.source_active is not False
        ]

    # -- candidate view (Sample Pairing UI) ------------------------------------

    def candidate_scope(
        self,
        db: Session,
        sample: Sample,
        logic: Optional[PairingLogic] = None,
    ) -> List[Sample]:
        """Same-patient DMP samples of the opposite type — the reach of
        both tiers. A non-DMP sample, or a DMP sample without a
        remapped patient, has no scope here (cross-group pairing stays
        manual under argos, not here)."""
        if not self._is_dmp(sample):
            return []
        keys = self.pairing_keys(sample)
        if not keys["patient"]:
            return []
        role = (
            TumorOrNormal.NORMAL.value
            if sample.tumor_or_normal == TumorOrNormal.TUMOR.value
            else TumorOrNormal.TUMOR.value
        )
        return self._same_patient_dmp(db, role, keys["patient"])


# Strategy-name aliases: a PairingLogic row may reference a strategy by
# its pipeline name rather than its canonical name. IMPACT is the assay
# the ARGOS pipeline sequences, so it pairs with the argos strategy.
strategies["IMPACT"] = strategies["argos"]
for name in ("TEMPO", "CHRONOS"):
    strategies[name] = strategies["tempo"]


def get_pairing_strategy(logic: PairingLogic) -> PairingStrategy:
    strategy = strategies.get(logic.strategy_name)
    if strategy is None:
        raise HTTPException(
            status_code=400,
            detail=f"Unknown pairing strategy: {logic.strategy_name}",
        )
    if logic.config:
        strategy = strategy.with_config(logic.config)
    return strategy
