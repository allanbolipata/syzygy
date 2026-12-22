"""Translate DMP sample records into syzygy Sample kwargs.

DMP records (beagle ``file_system.filemetadata`` dumps from the DMP BAM
file group) use a different schema from LIMS/IGO filemetadata. This
module is the single point of translation so the same mapping can be
used by the dev ingestion script (``scripts/populate_from_beagle.py``)
and, later, the real DMP connector.

ACELA envelope (contract supplied by Allan 2026-11-20)
-------------------------------------------------------
Since 2026-11-20 the DMP BAM records arrive as an ACELA envelope::

    { "path": "/…/test.bam",
      "metadata": { …the flat DMP metadata… },
      "pathChecks": { "mirror": {status, size_bytes, checked_at},
                      "dms":    {…} } }

``flatten_acela_record`` is the single flatten point: it unwraps the
envelope into the flat DMP vocabulary (the ``metadata`` keys plus
``bam_path`` / ``path_checks`` / ``bam_exists``) so every ingest path
(NATS dmp-sample handler, beagle dump importer) funnels through one
mapping. A record whose ``metadata`` is not a dict is not an envelope
and passes through unchanged.

The ENTIRE (flattened) DMP record is stored. Field mapping (flat DMP
record -> syzygy Sample):
    sample              -> primary_id            (cmo_sample_name fallback)
    external_id         -> cmo_sample_name       (DMP's CMO sample label)
    patient.cmo         -> patient__cmo            ("C-" prefixed)
    patient.dmp         -> patient__dmp            (as-is, no prefix; when
                                                    absent, imputed from the
                                                    sample name's reference
                                                    P- prefix —
                                                    parse_dmp_patient)
    anon_id             -> anon_id
    cmo_assay           -> gene_panel            (fallback: ASSAY_MAPPING[assay])
    type ("T"/"N")      -> tumor_or_normal       (TUMOR / NORMAL)
    "DMP" (constant)    -> sample_type           (provenance marker)
    consent (bool)      -> consent               (real value when the record
                                                  carries it; else False —
                                                  see CONSENT below; NEVER
                                                  part_c_consent)
    change_seq          -> change_seq            (BAM registry: ACELA's
                                                  monotonic change counter —
                                                  the per-row write guard;
                                                  None when the record
                                                  carries none)
    active (bool)       -> source_active         (BAM registry: ACELA's
                                                  active flag; False = source
                                                  deletion — keep the row but
                                                  never pair it (C5); None =
                                                  legacy/active)
    bam_path            -> additional_metadata   (envelope bam path, verbatim)
    path_checks         -> additional_metadata   (envelope pathChecks, verbatim)
    bam_exists          -> additional_metadata   (1 iff path non-empty AND every
                                                  pathCheck status == "OK", else 0)
    every other key     -> additional_metadata   (verbatim under the
                                                  original key; null/empty
                                                  values skipped)

CONSENT: the real consent source is the ACELA ``bam.consent`` boolean
column (identified + wired by Allan 2026-12-07), delivered as the
``consent`` key of the export envelope's metadata (the column is NOT in
ACELA's entity-driven API/outbox payload — the direct-DB export adds it).
A record carrying ``consent`` sets ``Sample.consent`` from it; a record
without the key leaves the default ``False`` (fail-closed: unknown means
non-consented, matching the pre-wire placeholder behavior). It is NOT
``part_c_consent``, which is stored verbatim in ``additional_metadata``
and must never drive ``Sample.consent`` (audited: the two diverge —
part_c=1 implies consent=true, but 273k rows are consent=true with
part_c=0).

BAM REGISTRY (BAM_REGISTRY_TICKETS.md C2): the ACELA bam-registry feed
carries three extra envelope-metadata keys the direct-DB export injects
(next to ``consent``): ``change_seq`` (the monotonic change counter the
live handler's compare-and-skip write guard needs — backfilled rows must
be stamped or the guard is blind on them), ``active`` (the source-
deletion flag: False keeps the row but excludes it from new pairings,
C5), and ``bam_id`` (ACELA's bam.id — provenance only, stored verbatim
in ``additional_metadata`` like file_type/file_group/path_dms; NOT a
column). ``change_seq`` and ``active`` are column-mapped and therefore
excluded from ``additional_metadata``; ``bam_id`` is not.

``bam_path`` / ``path_checks`` / ``bam_exists`` land in the JSON
``additional_metadata`` column (no migration — same precedent as
``run_ids``); ``bam_exists`` is also the stored value that
``remap_dmp_record`` falls back to when the caller passes the default 0.

Only the column-mapped fields (EXCLUDED_DMP_KEYS) are excluded from
additional_metadata; everything else is kept, including project_name and
the DMP "sample_type" key — note that this key is a 1/0 metastasis flag,
NOT a sample type; storing it verbatim under its original name is
intentional.

DMP records carry no IGO/LIMS keys, so request_id, run_mode,
preservation, sample_origin, and sequencing_date are None; bait_set is set
to the gene_panel (beagle logic). In the ARGOS strategy DMP samples are
manual-pairing only: the automatic cascade never selects them, and any
pair involving a DMP sample reports a permanent "DMP: manual pairing only"
mismatch reason. Same-patient DMP samples are listed as potential matches
on the Sample Pairing page (candidate scope, tier "dmp") so an operator
can pin them via an override.
"""
from __future__ import annotations

import re
from typing import Any, Dict, Optional

ASSAY_MAPPING: dict[str, str] = {
    # DMP assay : CMO assay
    "IM3": "IMPACT341",
    "IM5": "IMPACT410",
    "IM6": "IMPACT468",
    "IM7": "IMPACT505",
    "IH3": "HEMEPACT_v3",
    "IH4": "HEMEPACT_v4",
}

# Fields mapped to Sample columns (or used to build them). These are the
# ONLY keys excluded from additional_metadata; every other key in the
# DMP record is stored there verbatim.
EXCLUDED_DMP_KEYS = (
    "sample",
    "external_id",
    "type",
    "patient",
    "cmo_assay",
    "assay",
    "anon_id",
    "consent",
    # BAM registry (BAM_REGISTRY_TICKETS.md C2): column-mapped — the
    # change_seq guard counter and the ACELA active flag (source_active);
    # bam_id is NOT excluded (it stays verbatim in additional_metadata).
    "change_seq",
    "active",
)


def resolve_gene_panel(meta: dict) -> Optional[str]:
    """DMP ``cmo_assay`` (already a CMO panel name), else ASSAY_MAPPING[assay]."""
    panel = meta.get("cmo_assay")
    if panel:
        return panel
    assay = meta.get("assay")
    return ASSAY_MAPPING.get(assay) if assay else None


def unmapped_metadata(meta: dict) -> dict:
    """The DMP record's keys that are not mapped to columns, verbatim.

    Null and empty-string values are skipped; ``0`` / ``False`` are kept.
    """
    return {
        k: v for k, v in meta.items()
        if k not in EXCLUDED_DMP_KEYS and v is not None and v != ""
    }


def flatten_acela_record(record: Dict[str, Any]) -> Dict[str, Any]:
    """Flatten an ACELA DMP bam-file envelope into the flat DMP record.

    The ACELA envelope (contract supplied by Allan 2026-11-20) wraps the
    flat DMP metadata under ``metadata`` and adds the bam ``path`` plus
    per-mirror ``pathChecks``::

        { "path": "/…/test.bam",
          "metadata": { …the flat DMP metadata… },
          "pathChecks": { "mirror": {status, …}, "dms": {…} } }

    A record whose ``metadata`` is a dict is an envelope and is unwrapped
    to the flat vocabulary: the ``metadata`` keys plus ``bam_path`` (the
    envelope ``path``), ``path_checks`` (``pathChecks`` verbatim) and
    ``bam_exists`` (1 iff the path is non-empty AND every present
    ``pathCheck`` has ``status == "OK"``, else 0). A record whose
    ``metadata`` is absent or not a dict is not an envelope and is
    returned unchanged.

    This is the SINGLE flatten point: every ingest path (NATS dmp-sample
    handler, beagle dump importer) funnels through it so one vocabulary
    is used everywhere. The three added keys are not column-mapped, so
    ``unmapped_metadata`` carries them verbatim into
    ``additional_metadata`` (JSON column, no migration).
    """
    if not isinstance(record, dict):
        return record
    meta = record.get("metadata")
    if not isinstance(meta, dict):
        # Not an ACELA envelope (legacy flat record) — pass through as-is.
        return record

    path = record.get("path") or ""
    path_checks = record.get("pathChecks")
    checks = path_checks if isinstance(path_checks, dict) else {}
    all_ok = all(
        isinstance(check, dict) and check.get("status") == "OK"
        for check in checks.values()
    )
    flat = dict(meta)
    flat["bam_path"] = path
    flat["path_checks"] = path_checks
    flat["bam_exists"] = 1 if (path and all_ok) else 0
    return flat


#: The reference DMP sample-name parse, shared by every code path that
#: resolves a DMP patient from the name: ``remap_dmp_record`` (spec g
#: fallback), the ingest-time ``patient__dmp`` imputation
#: (``to_dmp_sample_kwargs`` / ``parse_dmp_patient``), and the
#: ``dmp_patient_key`` generated column (alembic 0004 /
#: scripts/migrate_dmp_generated_columns.py, the same pattern in SQL).
#: A DMP sample name carries patient / tumor-code / IM_ver as
#: ``P-<digits>-<code>-<ver>`` (e.g. ``P-0001234-N01-IM6``); group 1 is
#: the patient id. Leftmost, unanchored — the exact search
#: ``remap_dmp_record`` has always run (docs/dmp_reference_alignment.md,
#: caveat 1).
DMP_NAME_RE = re.compile(r"(P-\d+)-(\w+)-(\w+)")


def parse_dmp_patient(primary_id: Optional[str]) -> Optional[str]:
    """The ``P-…`` patient id parsed out of a DMP sample name, or None.

    The same parse ``remap_dmp_record`` falls back to when the stored
    ``patient__dmp`` column is NULL (spec g) — group 1 of ``DMP_NAME_RE``.
    Beagle DMP records carry the P- id ONLY in the sample name (the
    payload has no explicit ``patient.dmp``), so ingest imputes
    ``patient__dmp`` with this parse: HARMONY's pairing deliberately
    checks the stored column only (no name-parse fallback), and a NULL
    ``patient__dmp`` made ~87,802 DMP tumors invisible to it
    (staging audit 2026-11-20).
    """
    match = DMP_NAME_RE.search(primary_id or "")
    return match.group(1) if match else None


def to_dmp_sample_kwargs(sample_id: str, meta: dict) -> dict:
    """Build ``Sample`` kwargs for one DMP record (the entire record).

    Parameters
    ----------
    sample_id: str
        The DMP ``sample`` value (e.g. ``P-0001234-N01-IM6``).
    meta: dict
        The record's ``metadata`` dict from the beagle dump.
    """
    tumor_type = meta.get("type")
    if tumor_type not in ("T", "N"):
        raise ValueError(
            f"DMP record {sample_id!r} has unknown type {tumor_type!r}; expected 'T' or 'N'"
        )

    patient = meta.get("patient") or {}
    patient_cmo = patient.get("cmo")
    patient_dmp = patient.get("dmp") or None
    if not patient_dmp:
        # No explicit patient.dmp: impute from the sample name with the
        # reference parse (the same one remap_dmp_record falls back to).
        # Beagle DMP records carry the P- id only in the sample name, and
        # HARMONY's stored-column patient check sees only what is stored
        # here (t_9e6c5cd6). Explicit values always win — this only fills
        # an absent one — and the ingest callers never let the imputed
        # value overwrite a stored non-empty value on update.
        patient_dmp = parse_dmp_patient(sample_id)
    kw: dict[str, Any] = dict(
        primary_id=sample_id,
        cmo_sample_name=meta.get("external_id") or sample_id,
        patient__cmo=f"C-{patient_cmo}" if patient_cmo else None,
        # Stored as-is (e.g. "P-0045965") — no prefix; imputed from the
        # sample name's reference P- prefix when the record carries none.
        patient__dmp=patient_dmp,
        anon_id=meta.get("anon_id") or None,
        request_id=None,
        sample_type="DMP",
        gene_panel=resolve_gene_panel(meta),
        # Beagle logic: DMP has no bait set; its gene panel stands in so the
        # sample can match LIMS data on the (gene_panel, bait_set) keys.
        bait_set=resolve_gene_panel(meta),
        tumor_or_normal="TUMOR" if tumor_type == "T" else "NORMAL",
        run_mode=None,
        preservation=None,
        sample_origin=None,
        sequencing_date=None,
        additional_metadata=unmapped_metadata(meta) or None,
        errors=None,
    )
    # CONSENT (real source wired by Allan 2026-12-07; supersedes the
    # 2026-11-05 placeholder): the ACELA bam.consent column arrives as the
    # ``consent`` metadata key of the direct-DB export envelope. When the
    # record carries it, its truthiness drives Sample.consent; when absent
    # the default stays False (fail-closed — unknown == non-consented, the
    # old placeholder behavior). part_c_consent NEVER drives this column;
    # it remains verbatim in additional_metadata.
    kw["consent"] = bool(meta["consent"]) if meta.get("consent") is not None else False
    # BAM REGISTRY (BAM_REGISTRY_TICKETS.md C2): the export envelope's
    # metadata injects change_seq / active / bam_id next to consent.
    # change_seq is the ACELA monotonic change counter (the live
    # handler's compare-and-skip write guard); active is the source-
    # deletion flag (False = keep the row but never pair it, C5). Both
    # map to their own columns (alembic 0009) and are excluded from
    # additional_metadata; absent keys stay None — the caller's None
    # rule skips them, so a partial record can never clear a stored
    # value (NULL = legacy/active). bam_id is NOT column-mapped: it
    # rides additional_metadata verbatim via unmapped_metadata.
    kw["change_seq"] = meta.get("change_seq")
    active = meta.get("active")
    kw["source_active"] = bool(active) if active is not None else None
    return kw


# ---------------------------------------------------------------------------
# In-Syzygy remap onto the reference key-file columns (ticket 2/8)
# ---------------------------------------------------------------------------
# The 12 columns of the reference DMP tumor/normal key TSV
# (bam-mirror-tools/scripts/generate_dmp_tumor_normal_key.pl), in output
# order. docs/dmp_reference_alignment.md, section g, is the authoritative
# contract: which stored column feeds each, and when the remap applies.
DMP_REF_COLUMNS = (
    "sample",
    "patient",
    "idx",
    "ver",
    "bamname",
    "bprefix",
    "bsuffix",
    "group",
    "bam_exists",
    "coverage",
    "pool_id",
    "is_matched",
)


def remap_dmp_record(sample, bam_exists: int = 0) -> Dict[str, Any]:
    """Map one stored DMP ``Sample`` row onto the 12 reference key-file
    columns (contract: docs/dmp_reference_alignment.md, section g).

    Applied at pairing/report time by the strategy (ticket 3/8) and the
    Pair Report (ticket 4/8) — never at ingest. The derivations mirror
    bam-mirror-tools/scripts/generate_dmp_tumor_normal_key.pl exactly:
    ``patient``/``idx``/``ver`` are parsed out of the sample id
    (``P-\\d+`` prefix, tumor code, version), ``bprefix``/``bsuffix`` are
    the two ``\\w+`` halves of the bam name split on their first ``-``.

    Sources and gaps (documented in spec section g):
    - ``patient``: the stored ``patient__dmp`` column wins (it is also the
      DMP pairing key); the reference's name parse is the fallback for a
      NULL column. Caveat: the two can diverge in dev data (spec g,
      caveat 1).
    - ``bamname``: explicit ``bamname`` metadata wins; otherwise
      ``anon_id`` (the known format carries no ``bamname``).
    - ``bprefix``/``bsuffix``: parsed from ``bamname``; real ``anon_id``
      values carry no dash, so these are ``""`` for known-format records
      and must NOT be used as a tumor/normal signal (spec g, caveat 2).
    - ``pool_id``: explicit ``pool_id`` metadata wins; otherwise
      ``project_name`` (stakeholder-confirmed rename).
    - ``group``: no source in the real record format (audited absent) —
      an explicit value is passed through, else ``None``; consumers
      render "NA".
    - ``bam_exists``: an explicit non-zero caller resolution (resolved
      from the beagle file record) wins; the caller default 0 (=
      unresolved) falls back to the value stored at ingest in
      ``additional_metadata["bam_exists"]`` (computed by
      ``flatten_acela_record`` from the ACELA envelope's pathChecks),
      else 0.
    - ``is_matched``: an explicit ``matched_tag`` metadata value is passed
      through; otherwise ``None`` — the pairing strategy derives match
      status from the pairing result (audited absent from real records).
    - ``coverage``: as-is from ``additional_metadata``; ``None`` means NA
      (never coerced to 0 — the reference treats missing coverage as a
      distinct warning-4 case).
    """
    meta = sample.additional_metadata or {}
    # bam_exists: an explicit non-zero caller resolution wins; the default
    # 0 (= unresolved) falls back to the value stored at ingest in
    # additional_metadata (computed by flatten_acela_record from the ACELA
    # envelope's pathChecks), else 0.
    bam_exists = bam_exists or meta.get("bam_exists") or 0
    primary_id = sample.primary_id or ""
    match = DMP_NAME_RE.search(primary_id)
    idx = match.group(2) if match else ""
    ver = match.group(3) if match else ""
    patient = sample.patient__dmp
    if patient is None and match:
        patient = match.group(1)
    bamname = meta.get("bamname") or sample.anon_id or ""
    bam_match = re.search(r"(\w+)-(\w+)", bamname)
    bprefix = bam_match.group(1) if bam_match else ""
    bsuffix = bam_match.group(2) if bam_match else ""
    return {
        "sample": primary_id,
        "patient": patient or "",
        "idx": idx,
        "ver": ver,
        "bamname": bamname,
        "bprefix": bprefix,
        "bsuffix": bsuffix,
        "group": meta.get("group"),
        "bam_exists": bam_exists,
        "coverage": meta.get("coverage"),
        "pool_id": meta.get("pool_id") or meta.get("project_name"),
        "is_matched": meta.get("matched_tag"),
    }
