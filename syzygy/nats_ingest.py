"""Subject dispatch for the internal NATS ingest endpoint.

The standalone smile-listener service POSTs every consumed JetStream
message to /v1/ingest/nats; dispatch() routes it to the per-event
handler by subject.

Payloads are the JSON-decoded message bodies: a JSON object for
new-request, sample-update and dmp-sample (the dmp-sample object is the
DB-format DMP record — docs/dmp_reference_alignment.md, section f), and a
JSON array for request-update (matching
beagle's smile_callback, which branches on isinstance(data, list)).
The tempo cohort subject (cohort-validate) also carries a JSON object;
its handler returns the validation report under a ``"report"`` key,
which the router passes through to the listener.

Known limitation (re-pairing on update): the cmo-sample-update path
re-runs the same cascade as ingestion — TUMOR samples go through
``trigger_pairing`` with the ``automatic`` trigger, which returns the
existing latest pairing WITHOUT re-running the strategy. Key changes on
an already-paired sample are therefore not re-evaluated;
``POST /pairing/trigger-all`` remains the gap-fill.
"""
import json
import logging
import os
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

import jsonschema
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from syzygy.database import settings
from syzygy.models import PairingTable, PendingNatsPublish, Sample
from syzygy.bait_sets import resolve_bait_set_logic
from syzygy.cohort.cohort_crf import write_crf
from syzygy.cohort.cohort_schema import validate_cohort_request, validate_report
from syzygy.cohort.cohort_validation import classify_cohort
from syzygy.dmp_translator import flatten_acela_record, to_dmp_sample_kwargs
from syzygy.pairing_service import (
    ensure_pooled_machine,
    trigger_pairing,
    trigger_pairing_for_normal,
)
from syzygy.request_metadata import request_exists, update_request_metadata

logger = logging.getLogger(__name__)

from syzygy import audit  # noqa: E402  (AL1 write hooks)

# Provenance bucket for samples registered via NATS ingestion.
SMILE_FILE_GROUP = "SMILE"

# Sample-level payload keys that map onto Sample columns. Every other
# sample key (importDate, qcReports, cmoSampleIdFields, status,
# sampleAliases, patientAliases, additionalProperties, datasource,
# libraries, ...) is preserved verbatim in additional_metadata.
_SAMPLE_COLUMN_KEYS = frozenset({
    "primaryId",
    "cmoSampleName",
    "cmoPatientId",
    "sampleType",
    "genePanel",
    "baitSet",
    "tumorOrNormal",
    "preservation",
    "sampleOrigin",
    "libraries",
})

# Top-level payload keys that are not part of the request-level metadata
# blob: per-sample data, and fields that have their own home (status ->
# the requestStatus metadata key, requestJson -> the source of
# requestMetadata itself).
_REQUEST_BLOB_EXCLUDED = frozenset({"samples", "requestJson", "status"})

# latestSampleMetadata keys consumed into Sample columns (or into
# run_mode / sequencing_date via libraries); everything else present in
# latestSampleMetadata is preserved in additional_metadata.
_UPDATE_COLUMN_KEYS = frozenset({
    "primaryId",
    "cmoSampleName",
    "cmoPatientId",
    "sampleType",
    "genePanel",
    "baitSet",
    "tumorOrNormal",
    "preservation",
    "sampleOrigin",
    "igoRequestId",
    "libraries",
})

# Column changes that require re-running the pairing cascade (the same
# set the ingest path treats as pairing-relevant).
_PAIRING_RELEVANT_COLUMNS = (
    "tumor_or_normal",
    "gene_panel",
    "bait_set",
    "preservation",
    "sample_origin",
    "run_mode",
    "patient__cmo",
)


def _first_run(sample_entry: Dict[str, Any]) -> Dict[str, Any]:
    """The run carrying runMode/runDate: libraries[0].runs[0]."""
    libraries = sample_entry.get("libraries")
    if not isinstance(libraries, list) or not libraries:
        return {}
    first_library = libraries[0]
    if not isinstance(first_library, dict):
        return {}
    runs = first_library.get("runs")
    if not isinstance(runs, list) or not runs:
        return {}
    first_run = runs[0]
    return first_run if isinstance(first_run, dict) else {}


def _collect_run_ids(sample_entry: Dict[str, Any]) -> List[str]:
    """Distinct raw runIds from ``libraries[].runs[].runId``, order-preserving.

    The ARGOS pooled tier's beagle-exact machine matching reads
    ``additional_metadata["run_ids"]`` (raw runIds; machine = first
    underscore token, normalized at pairing time). Accumulation semantics
    mirror ``scripts/import_beagle_dump._accumulate_run_ids``.
    """
    seen: List[str] = []
    libraries = sample_entry.get("libraries")
    if not isinstance(libraries, list):
        return seen
    for library in libraries:
        if not isinstance(library, dict):
            continue
        runs = library.get("runs")
        if not isinstance(runs, list):
            continue
        for run in runs:
            if not isinstance(run, dict):
                continue
            run_id = str(run.get("runId") or "").strip()
            if run_id and run_id not in seen:
                seen.append(run_id)
    return seen


def _merge_run_ids(prior: Any, new: List[str]) -> List[str]:
    """Accumulate new runIds onto a sample's stored list (prior first,
    distinct). Tolerates a legacy single-string value."""
    merged: List[str] = []
    if isinstance(prior, str):
        prior = [prior]
    for run_id in [*(prior or []), *new]:
        run_id = str(run_id).strip()
        if run_id and run_id not in merged:
            merged.append(run_id)
    return merged


def _parse_run_date(value: Any) -> Optional[datetime]:
    """SMILE runDate -> UTC datetime; date-only values become midnight."""
    if not value:
        return None
    text = str(value).strip()
    try:
        parsed = datetime.strptime(text, "%Y-%m-%d").replace(tzinfo=timezone.utc)
    except ValueError:
        try:
            parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            logger.warning("nats new-request: unparseable runDate %r", value)
            return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def _request_metadata_blob(payload: Dict[str, Any]) -> Dict[str, Any]:
    """The request-level blob stored as requestMetadata on each sample:
    the parsed requestJson when present, otherwise the top-level request
    fields themselves (minus samples/status/requestJson)."""
    request_json = payload.get("requestJson")
    parsed: Optional[Dict[str, Any]] = None
    if isinstance(request_json, str) and request_json.strip():
        try:
            candidate = json.loads(request_json)
        except ValueError as exc:
            logger.warning("nats new-request: requestJson is not valid JSON: %s", exc)
            candidate = None
        if isinstance(candidate, dict):
            parsed = candidate
    elif isinstance(request_json, dict):
        parsed = request_json
    if parsed is not None:
        return parsed
    return {
        key: value
        for key, value in payload.items()
        if key not in _REQUEST_BLOB_EXCLUDED
    }


def _upsert_sample(
    db: Session,
    sample_entry: Dict[str, Any],
    request_id: Optional[str],
    request_metadata: Dict[str, Any],
    request_status: Any,
) -> tuple[Optional[Sample], bool, List[str]]:
    """Register or refresh one SMILE sample, keyed on primary_id.

    Returns (sample, created, errors); sample is None when the entry is
    invalid and must be skipped (errors explains why). Nothing is
    committed here — the message handler commits once per message.
    """
    errors: List[str] = []

    primary_id = sample_entry.get("primaryId")
    if not primary_id:
        errors.append("primaryId missing")

    # Required non-null columns (plus primaryId for the upsert key and a
    # valid tumor/normal role).
    for payload_key, column in (
        ("sampleType", "sample_type"),
        ("genePanel", "gene_panel"),
        ("cmoSampleName", "cmo_sample_name"),
    ):
        if not sample_entry.get(payload_key):
            errors.append(f"{payload_key} missing")
    tumor_or_normal = str(sample_entry.get("tumorOrNormal") or "").strip().upper()
    if tumor_or_normal not in ("TUMOR", "NORMAL"):
        errors.append(
            f"tumorOrNormal invalid ({sample_entry.get('tumorOrNormal')!r}); "
            "expected Tumor or Normal"
        )
    if errors:
        return None, False, errors

    run = _first_run(sample_entry)
    additional_metadata = {
        key: value
        for key, value in sample_entry.items()
        if key not in _SAMPLE_COLUMN_KEYS and value is not None
    }
    # Request-level data (Option A): carried on every sample of the
    # request, same keys update_request_metadata() maintains.
    additional_metadata["requestMetadata"] = request_metadata
    additional_metadata["requestStatus"] = request_status

    fields = {
        "primary_id": primary_id,
        "cmo_sample_name": sample_entry["cmoSampleName"],
        "patient__cmo": sample_entry.get("cmoPatientId"),
        "request_id": request_id,
        "sample_type": sample_entry["sampleType"],
        "gene_panel": sample_entry["genePanel"],
        "bait_set": sample_entry.get("baitSet"),
        "tumor_or_normal": tumor_or_normal,
        "preservation": sample_entry.get("preservation"),
        "sample_origin": sample_entry.get("sampleOrigin"),
        "run_mode": run.get("runMode"),
        "sequencing_date": _parse_run_date(run.get("runDate")),
        "additional_metadata": additional_metadata,
        "file_group": SMILE_FILE_GROUP,
    }

    # Application-level upsert (no schema change): the samples table has
    # no unique constraint on primary_id, so pick the first matching row.
    existing = db.scalar(select(Sample).where(Sample.primary_id == primary_id).limit(1))
    # runIds accumulate across messages (beagle semantics): merge this
    # entry's runIds onto the stored list before the wholesale
    # additional_metadata overwrite below.
    merged_run_ids = _merge_run_ids(
        (existing.additional_metadata or {}).get("run_ids") if existing else None,
        _collect_run_ids(sample_entry),
    )
    if merged_run_ids:
        additional_metadata["run_ids"] = merged_run_ids
    if existing is not None:
        for key, value in fields.items():
            setattr(existing, key, value)
        db.flush()
        # Advisory pooled_machines registry (covers updates that make a
        # sample a Pooled Normal on a new machine too).
        ensure_pooled_machine(db, existing)
        return existing, False, []
    sample = Sample(**fields)
    db.add(sample)
    db.flush()
    # Advisory pooled_machines registry: a Pooled Normal whose machine
    # has no row gets one (class "unknown").
    ensure_pooled_machine(db, sample)
    # AL1: one sample.created per registered sample (ids/names only —
    # the message-level nats.ingest event carries the request context).
    audit.record(
        db,
        audit.SYSTEM_ACTOR,
        "sample.created",
        entity_type="sample",
        entity_id=sample.id,
        payload={"sample_name": sample.cmo_sample_name, "primary_id": sample.primary_id},
    )
    return sample, True, []


def handle_new_request(
    db_session: Session, payload: Dict[str, Any]
) -> Dict[str, Any]:
    """Ingest a fresh, complete cmo-new-request message.

    Registers (upserts) every sample of the request — which also
    establishes the request's existence for later update messages — and
    triggers automatic pairing for each sample covered by a pairing
    logic: TUMOR samples go through the pairing cascade, NORMAL samples
    back-fill unpaired tumors. One commit per message; a summary dict is
    returned for the response/log.
    """
    if not isinstance(payload, dict):
        logger.warning("nats new-request: payload is not a JSON object")
        return {"status": "error", "detail": "new-request payload must be a JSON object"}

    samples_payload = payload.get("samples")
    if not isinstance(samples_payload, list):
        samples_payload = []
    request_id = payload.get("igoRequestId")
    request_metadata = _request_metadata_blob(payload)
    request_status = payload.get("status")

    pairings_before = (
        db_session.scalar(select(func.count()).select_from(PairingTable)) or 0
    )

    created = 0
    updated = 0
    skipped: List[Dict[str, Any]] = []
    uncovered: List[Dict[str, Any]] = []

    for entry in samples_payload:
        if not isinstance(entry, dict):
            skipped.append({"primary_id": None, "errors": ["sample entry is not an object"]})
            logger.warning("nats new-request: skipping non-object sample entry")
            continue

        sample, was_created, errors = _upsert_sample(
            db_session, entry, request_id, request_metadata, request_status
        )
        if sample is None:
            skipped.append({"primary_id": entry.get("primaryId"), "errors": errors})
            logger.warning(
                "nats new-request %s: skipping sample %s: %s",
                request_id, entry.get("primaryId"), "; ".join(errors),
            )
            continue
        if was_created:
            created += 1
        else:
            updated += 1

        # Coverage gate: only pair under the logic the bait set resolves
        # to; samples outside it are registered but never paired.
        logic = resolve_bait_set_logic(db_session, sample.bait_set)
        if logic is None:
            reason = f"no pairing logic for bait set {sample.bait_set!r}"
            uncovered.append(
                {"primary_id": sample.primary_id, "bait_set": sample.bait_set, "reason": reason}
            )
            logger.info(
                "nats new-request %s: sample %s not paired (%s)",
                request_id, sample.primary_id, reason,
            )
            continue
        if not logic.active:
            reason = f"pairing logic {logic.name} is not active"
            uncovered.append(
                {"primary_id": sample.primary_id, "bait_set": sample.bait_set, "reason": reason}
            )
            logger.info(
                "nats new-request %s: sample %s not paired (%s)",
                request_id, sample.primary_id, reason,
            )
            continue

        if sample.tumor_or_normal == "TUMOR":
            trigger_pairing(db_session, sample, logic, "automatic")
        else:
            trigger_pairing_for_normal(db_session, sample, logic)

    db_session.commit()
    pairings_after = (
        db_session.scalar(select(func.count()).select_from(PairingTable)) or 0
    )
    pairings_created = pairings_after - pairings_before

    detail = (
        f"request {request_id or '<no igoRequestId>'}: {created} sample(s) created, "
        f"{updated} sample(s) updated, {pairings_created} pairing(s) created, "
        f"{len(skipped)} skipped, {len(uncovered)} uncovered"
    )
    logger.info("nats new-request: %s", detail)
    return {
        "status": "ok",
        "detail": detail,
        "summary": {
            "request_id": request_id,
            "samples_created": created,
            "samples_updated": updated,
            "pairings_created": pairings_created,
            "skipped": skipped,
            "uncovered": uncovered,
        },
    }


def handle_request_update(
    db_session: Session, payload: Dict[str, Any] | List[Any]
) -> Dict[str, Any]:
    """Ingest a cmo-request-update message: merge REQUEST-LEVEL metadata
    onto every sample of each request it names.

    The payload is a JSON ARRAY of entries, each
    ``{igoRequestId, requestMetadataJson (a JSON-STRING of the request
    metadata), importDate, status {validationStatus, validationReport}}``.

    Updates NEVER create anything: a request exists iff at least one
    ``Sample`` row carries its ``igoRequestId`` as ``request_id``. An
    unknown request is skipped with a WARN naming the request id and is
    counted in the per-message result; processing continues with the
    remaining entries.

    Entries are applied in order. When several entries target the same
    request, the later entry (later importDate) wins: each call to
    ``request_metadata.update_request_metadata`` stamps
    ``requestMetadata`` / ``requestStatus`` / ``requestImportDate`` onto
    every sample of the request, replacing prior values.
    """
    if not isinstance(payload, list):
        logger.warning("nats request-update: payload is not a JSON array")
        return {"status": "error", "detail": "request-update payload must be a JSON array"}

    per_entry: List[Dict[str, Any]] = []
    requests_updated = 0
    missing_requests = 0
    errors = 0

    for entry in payload:
        if not isinstance(entry, dict):
            errors += 1
            per_entry.append(
                {"igo_request_id": None, "outcome": "error", "reason": "entry is not an object"}
            )
            logger.warning("nats request-update: skipping non-object entry")
            continue

        request_id = entry.get("igoRequestId")
        if not request_id:
            missing_requests += 1
            per_entry.append(
                {
                    "igo_request_id": None,
                    "outcome": "missing",
                    "reason": "entry has no igoRequestId",
                }
            )
            logger.warning("nats request-update: entry has no igoRequestId — skipped")
            continue
        if not request_exists(db_session, request_id):
            missing_requests += 1
            per_entry.append(
                {
                    "igo_request_id": request_id,
                    "outcome": "missing",
                    "reason": f"unknown request {request_id}",
                }
            )
            logger.warning(
                "nats request-update: unknown request %s — skipped, nothing created",
                request_id,
            )
            continue

        request_metadata_json = entry.get("requestMetadataJson")
        if not isinstance(request_metadata_json, str) or not request_metadata_json.strip():
            errors += 1
            per_entry.append(
                {
                    "igo_request_id": request_id,
                    "outcome": "error",
                    "reason": "requestMetadataJson missing or not a string",
                }
            )
            logger.warning(
                "nats request-update %s: requestMetadataJson missing or not a string",
                request_id,
            )
            continue
        try:
            request_metadata = json.loads(request_metadata_json)
        except ValueError as exc:
            errors += 1
            per_entry.append(
                {
                    "igo_request_id": request_id,
                    "outcome": "error",
                    "reason": f"requestMetadataJson is not valid JSON: {exc}",
                }
            )
            logger.warning(
                "nats request-update %s: requestMetadataJson is not valid JSON: %s",
                request_id,
                exc,
            )
            continue

        samples_updated = update_request_metadata(
            db_session,
            request_id,
            request_metadata=request_metadata,
            status=entry.get("status"),
            import_date=entry.get("importDate"),
        )
        requests_updated += 1
        per_entry.append(
            {
                "igo_request_id": request_id,
                "outcome": "updated",
                "samples_updated": samples_updated,
                "import_date": entry.get("importDate"),
            }
        )

    detail = (
        f"{len(payload)} entrie(s): {requests_updated} request(s) updated, "
        f"{missing_requests} missing, {errors} error(s)"
    )
    logger.info("nats request-update: %s; per-entry: %s", detail, per_entry)
    return {
        "status": "ok",
        "detail": detail,
        "summary": {
            "entries": len(payload),
            "requests_updated": requests_updated,
            "missing_requests": missing_requests,
            "errors": errors,
            "per_entry": per_entry,
        },
    }


def handle_sample_update(
    db_session: Session, payload: Dict[str, Any]
) -> Dict[str, Any]:
    """Ingest a cmo-sample-update message: refresh one sample's
    SAMPLE-LEVEL metadata.

    Updates NEVER create anything. The sample row is resolved by
    ``latestSampleMetadata.primaryId`` (the key syzygy stores), falling
    back to the ``sampleAliases`` entry of namespace ``igoId``; the
    request key comes from ``latestSampleMetadata.igoRequestId``
    (fallback ``additionalProperties.igoRequestId``). A missing row is
    rejected and reported: no sample carries the igoRequestId ->
    "unknown request <id> for sample <key>"; the request is known but the
    sample is not registered under it -> "sample <key> not registered
    under existing request <id>". Either way nothing is created.

    Only sample-level fields present in ``latestSampleMetadata`` are
    written (same mapping as new-request ingest; absent fields are left
    as-is). The remaining keys (importDate, qcReports,
    cmoSampleIdFields, status, investigatorSampleId, sampleName,
    additionalProperties, ...) are merged into ``additional_metadata``,
    replacing same-named keys, and the full ``sampleMetadataList``
    history is stored verbatim under ``sampleMetadataList``.

    When a pairing-relevant field changed, the ingestion path is re-run:
    logic via ``resolve_bait_set_logic``, TUMOR -> ``trigger_pairing``
    ("automatic"), NORMAL -> ``trigger_pairing_for_normal``. See the
    module docstring for the known "automatic" short-circuit limitation.
    """
    if not isinstance(payload, dict):
        logger.warning("nats sample-update: payload is not a JSON object")
        return {"status": "error", "detail": "sample-update payload must be a JSON object"}

    latest = payload.get("latestSampleMetadata")
    if not isinstance(latest, dict):
        logger.warning("nats sample-update: latestSampleMetadata missing or not an object")
        return {"status": "error", "detail": "sample-update payload requires a latestSampleMetadata object"}

    # Sample key: primaryId (the key syzygy stores); fallback is the
    # sampleAliases entry with namespace "igoId".
    sample_key = latest.get("primaryId")
    if not sample_key:
        aliases = payload.get("sampleAliases")
        if isinstance(aliases, list):
            for alias in aliases:
                if (
                    isinstance(alias, dict)
                    and alias.get("namespace") == "igoId"
                    and alias.get("value")
                ):
                    sample_key = alias["value"]
                    break
    if not sample_key:
        logger.warning("nats sample-update: no primaryId or igoId alias in payload")
        return {"status": "error", "detail": "sample-update payload has no primaryId or igoId alias"}

    # Request key: latestSampleMetadata.igoRequestId, with the
    # additionalProperties fallback.
    request_id = latest.get("igoRequestId")
    additional_properties = latest.get("additionalProperties")
    if not request_id and isinstance(additional_properties, dict):
        request_id = additional_properties.get("igoRequestId")

    sample = db_session.scalar(
        select(Sample).where(Sample.primary_id == sample_key).limit(1)
    )
    if sample is None:
        # Guard (agreed semantics): updates NEVER create anything.
        if request_id is None or not request_exists(db_session, request_id):
            request_label = request_id if request_id is not None else "<none>"
            message = f"unknown request {request_label} for sample {sample_key}"
        else:
            message = f"sample {sample_key} not registered under existing request {request_id}"
        logger.warning("nats sample-update: %s — skipped, nothing created", message)
        return {
            "status": "skipped",
            "detail": message,
            "summary": {"sample_id": sample_key, "request_id": request_id, "reason": message},
        }

    fields: Dict[str, Any] = {}
    if latest.get("tumorOrNormal"):
        role = str(latest["tumorOrNormal"]).strip().upper()
        if role in ("TUMOR", "NORMAL"):
            fields["tumor_or_normal"] = role
        else:
            logger.warning(
                "nats sample-update %s: invalid tumorOrNormal %r, leaving unchanged",
                sample_key, latest["tumorOrNormal"],
            )
    for payload_key, column in (
        ("genePanel", "gene_panel"),
        ("baitSet", "bait_set"),
        ("sampleType", "sample_type"),
        ("preservation", "preservation"),
        ("sampleOrigin", "sample_origin"),
        ("cmoSampleName", "cmo_sample_name"),
    ):
        if latest.get(payload_key):
            fields[column] = latest[payload_key]
    if request_id:
        fields["request_id"] = request_id
    patient_cmo = latest.get("cmoPatientId")
    if not patient_cmo:
        patient = payload.get("patient")
        if isinstance(patient, dict):
            cmo = patient.get("cmoPatientId")
            # The update envelope wraps patient.cmoPatientId as
            # {"value": ..., "namespace": ...} while
            # latestSampleMetadata carries it as a plain string — accept
            # both shapes.
            if isinstance(cmo, dict):
                cmo = cmo.get("value")
            if cmo:
                patient_cmo = cmo
    if patient_cmo:
        fields["patient__cmo"] = patient_cmo
    run = _first_run(latest)
    if run.get("runMode"):
        fields["run_mode"] = run["runMode"]
    if run.get("runDate"):
        parsed_date = _parse_run_date(run["runDate"])
        if parsed_date is not None:
            fields["sequencing_date"] = parsed_date

    # Everything else in latestSampleMetadata goes to additional_metadata
    # (merge, replacing same-named keys), plus the full metadata history.
    meta = dict(sample.additional_metadata or {})
    meta_keys_touched: List[str] = []
    for key, value in latest.items():
        if key in _UPDATE_COLUMN_KEYS or value is None:
            continue
        meta[key] = value
        meta_keys_touched.append(key)
    if isinstance(payload.get("sampleMetadataList"), list):
        meta["sampleMetadataList"] = payload["sampleMetadataList"]
        meta_keys_touched.append("sampleMetadataList")
    # runIds accumulate across updates (beagle semantics), same as the
    # new-request path.
    merged_run_ids = _merge_run_ids(meta.get("run_ids"), _collect_run_ids(latest))
    if merged_run_ids:
        meta["run_ids"] = merged_run_ids
        meta_keys_touched.append("run_ids")

    changed = []
    for column, value in fields.items():
        if getattr(sample, column) != value:
            setattr(sample, column, value)
            changed.append(column)
    if changed or meta_keys_touched:
        sample.additional_metadata = meta

    pairing: Dict[str, Any] = {
        "triggered": False,
        "reason": "no pairing-relevant field changed",
    }
    if any(column in changed for column in _PAIRING_RELEVANT_COLUMNS):
        pairings_before = (
            db_session.scalar(select(func.count()).select_from(PairingTable)) or 0
        )
        logic = resolve_bait_set_logic(db_session, sample.bait_set)
        if logic is None:
            pairing = {
                "triggered": True,
                "pairing_created": False,
                "reason": f"no pairing logic for bait set {sample.bait_set!r}",
            }
        elif not logic.active:
            pairing = {
                "triggered": True,
                "pairing_created": False,
                "reason": f"pairing logic {logic.name} is not active",
            }
        elif sample.tumor_or_normal == "TUMOR":
            latest_pairing = trigger_pairing(db_session, sample, logic, "automatic")
            pairings_after = (
                db_session.scalar(select(func.count()).select_from(PairingTable)) or 0
            )
            pairing = {
                "triggered": True,
                "trigger_type": "automatic",
                # "automatic" may return the existing latest pairing
                # without creating a row (module-docstring limitation);
                # report the truth.
                "pairing_created": pairings_after > pairings_before,
                "pairing_id": str(latest_pairing.id) if latest_pairing else None,
                "normal_id": str(latest_pairing.normal_id) if latest_pairing else None,
            }
        else:
            trigger_pairing_for_normal(db_session, sample, logic)
            pairings_after = (
                db_session.scalar(select(func.count()).select_from(PairingTable)) or 0
            )
            pairing = {
                "triggered": True,
                "backfill": True,
                "pairings_created": pairings_after - pairings_before,
            }
        logger.info("nats sample-update %s: re-paired (%s)", sample_key, pairing)

    # Advisory pooled_machines registry: the update may have made this
    # sample a Pooled Normal on a machine without a registry row.
    ensure_pooled_machine(db_session, sample)
    # AL1: sample.updated — ids/names only (the pairing sub-events are
    # emitted by pairing_service itself, in this same transaction).
    audit.record(
        db_session,
        audit.SYSTEM_ACTOR,
        "sample.updated",
        entity_type="sample",
        entity_id=sample.id if sample is not None else sample_key,
        payload={
            "sample_name": sample.cmo_sample_name if sample is not None else None,
            "primary_id": sample_key,
            "request_id": request_id,
        },
    )
    db_session.commit()

    detail = (
        f"sample {sample_key}: {len(changed)} column field(s) changed {changed}, "
        f"{len(meta_keys_touched)} metadata key(s) refreshed; pairing: {pairing}"
    )
    logger.info("nats sample-update: %s", detail)
    return {
        "status": "ok",
        "detail": detail,
        "summary": {
            "sample_id": sample_key,
            "request_id": request_id,
            "fields_changed": changed,
            "metadata_keys": meta_keys_touched,
            "pairing": pairing,
        },
    }


def _stage_cohort_report(
    db_session: Session, cohort_id: str, report: Dict[str, Any]
) -> None:
    """Stage a validation report for the listener's outbox flusher.

    Committed as part of this message's processing. (Classification's own
    pairing rows are committed internally by pairing_service, so this is
    the follow-up commit — on the pass path it lands only AFTER the CRF
    write succeeded, which is the ordering the invariants require.)
    """
    db_session.add(
        PendingNatsPublish(
            cohort_id=cohort_id,
            subject=settings.nats_cohort_result_subject,
            report_json=json.dumps(report),
        )
    )
    db_session.commit()


def _cohort_pipeline(
    db_session: Session,
    payload: Dict[str, Any],
    existing_content: Optional[str],
) -> Dict[str, Any]:
    """Shared validate -> classify -> (write CRF) -> stage-report flow for
    the cohort-validate handler.

    Locked invariants (all-or-nothing):
    * passesCheck = jsonSchemaValidated AND all samples valid;
    * on pass: the CRF is written FIRST (atomic) and the report is only
      staged/returned after the write succeeded — CRF write failure
      propagates as a 500 with no pass report (recovery: a manual
      re-send from SMILE; the overwrite is idempotent and any pairing
      rows classification committed along the way are harmless);
    * on fail: report only — a CRF is NEVER written (no partial CRFs, no
      blank rows);
    * the report lists only problem samples; absence = valid.
    """
    cohort_id = payload.get("cohortId")
    if not isinstance(cohort_id, str) or not cohort_id:
        logger.warning("nats cohort-validate: payload has no usable cohortId")
        return {
            "status": "error",
            "detail": "cohort-validate payload has no usable cohortId",
        }

    # 1. Request schema validation (T3). On failure: a schema-failure
    # report (jsonSchemaValidated=false, passesCheck=false, no findings),
    # staged and returned — never a 500.
    try:
        cohort = validate_cohort_request(payload)
    except jsonschema.ValidationError as exc:
        logger.warning(
            "nats cohort-validate %s: request failed schema validation: %s",
            cohort_id, exc.message,
        )
        report = {
            "cohortId": cohort_id,
            "jsonSchemaValidated": False,
            "passesCheck": False,
        }
        _stage_cohort_report(db_session, cohort_id, report)
        detail = f"cohort {cohort_id}: request failed schema validation; report staged for publish"
        return {"status": "ok", "detail": detail, "report": report}

    # 2. Classification (T5) against the validated, normalized cohort.
    passes, findings, resolved_pairs = classify_cohort(db_session, cohort)

    if not passes:
        # Fail: report only — never write a CRF.
        report = {
            "cohortId": cohort_id,
            "jsonSchemaValidated": True,
            "passesCheck": False,
            "samples": findings,
        }
        _stage_cohort_report(db_session, cohort_id, report)
        detail = f"cohort {cohort_id}: {len(findings)} problem sample(s); report staged for publish"
        logger.info("nats cohort-validate: %s", detail)
        return {"status": "ok", "detail": detail, "report": report}

    # 3. Pass: write the CRF FIRST (atomic), rows from classification's
    # resolved pairs — no pass report without a CRF.
    try:
        crf_path = write_crf(
            settings.crf_output_dir, cohort, resolved_pairs, existing=existing_content
        )
    except Exception:
        # CRF write failure: NO pass report without a CRF — the error
        # propagates to a 500 (recovery: manual re-send from SMILE; the
        # overwrite is idempotent). Pairing rows classification committed
        # along the way are harmless for the re-send: the current match
        # then wins classification. Rollback guards any other uncommitted
        # session state.
        db_session.rollback()
        logger.exception("nats cohort-validate %s: CRF write failed", cohort_id)
        raise

    report = {
        "cohortId": cohort_id,
        "jsonSchemaValidated": True,
        "passesCheck": True,
        "samples": findings,
    }
    validate_report(report)  # self-check before publish (T3)
    _stage_cohort_report(db_session, cohort_id, report)
    detail = (
        f"cohort {cohort_id}: all samples valid; CRF written to {crf_path}; "
        "report staged for publish"
    )
    logger.info("nats cohort-validate: %s", detail)
    return {"status": "ok", "detail": detail, "report": report}


def cohort_validate_handler(
    db_session: Session, payload: Dict[str, Any]
) -> Dict[str, Any]:
    """Ingest a tempo cohort-validate message (JSON only — no protobuf,
    no PLACEHOLDER path).

    New cohort or update — one topic for both (docs/nats_topics.md):
    validates the request against the vendored request schema, classifies
    every tumor against live Syzygy data, and — only when every sample is
    valid — writes the cohort's CRF atomically before staging the
    validation report for publishing on the cohort-result subject.

    The CRF is locked in once made: when the cohort's CRF already exists
    the write is a header-only merge — the existing file's content is
    passed to write_crf, which replaces the ``#`` header lines and
    preserves the data rows verbatim (already-validated rows are never
    rewritten, even if the new payload's classification would differ; an
    existing CRF is by construction fully validated). A missing file gets
    a full write (idempotent overwrite — the re-send recovery path).
    """
    if not isinstance(payload, dict):
        logger.warning("nats cohort-validate: payload is not a JSON object")
        return {"status": "error", "detail": "cohort-validate payload must be a JSON object"}
    existing: Optional[str] = None
    cohort_id = payload.get("cohortId")
    if isinstance(cohort_id, str) and cohort_id:
        crf_path = os.path.join(settings.crf_output_dir, f"{cohort_id}.cohort.txt")
        if os.path.isfile(crf_path):
            with open(crf_path, "r", encoding="utf-8") as f:
                existing = f.read()
    return _cohort_pipeline(db_session, payload, existing)
# File group holding the DMP data structure — same value the beagle dump
# import assigns (scripts/import_beagle_dump.py, DMP_FILEGROUP), so rows
# ingested via NATS and via the dump are indistinguishable in that column.
DMP_FILE_GROUP = "DMP BAMs"


def _dmp_field_source_absent(payload: Dict[str, Any], column: str) -> bool:
    """True when the payload omits the record key ``column`` is derived
    from, so a partial update must leave the column as-is (no-clobber
    semantics).

    Checked PER COLUMN: a payload that explicitly carries e.g. ``patient``
    or ``anon_id`` updates those columns even when unrelated keys
    (``assay``, ``external_id``) are absent. (Columns whose derived value
    is None are skipped by the caller's None rule regardless.)"""
    if column == "cmo_sample_name":
        # Without external_id the translator falls back to the primary_id,
        # which would clobber a stored EXT-… name on a partial re-send.
        return "external_id" not in payload
    if column in ("gene_panel", "bait_set"):
        # Both derive from cmo_assay with the assay mapping as fallback.
        return "cmo_assay" not in payload and "assay" not in payload
    if column == "patient__dmp":
        patient = payload.get("patient")
        return not isinstance(patient, dict) or "dmp" not in patient
    if column == "patient__cmo":
        patient = payload.get("patient")
        return not isinstance(patient, dict) or "cmo" not in patient
    if column == "anon_id":
        return "anon_id" not in payload
    if column == "consent":
        # Real consent (ACELA bam.consent via the export envelope): a
        # partial re-send without the key must not reset a stored value.
        return "consent" not in payload
    if column == "change_seq":
        # BAM registry (BAM_REGISTRY_TICKETS.md C2): the ACELA monotonic
        # change counter rides the envelope metadata; a partial re-send
        # without the key must not clear a stored sequence — the live
        # handler's compare-and-skip guard would go blind on the row.
        return "change_seq" not in payload
    if column == "source_active":
        # BAM registry: active=false is a tombstone (keep the row, never
        # pair it); a partial re-send without the active key must not
        # clear it (source-absent pattern, like consent).
        return "active" not in payload
    return False


def handle_dmp_sample(
    db_session: Session, payload: Dict[str, Any]
) -> Dict[str, Any]:
    """Ingest a DMP sample record (dmp-gateway subject).

    The payload is the DMP record in the exact format syzygy already
    stores (docs/dmp_reference_alignment.md, section f) — NOT a
    key-file-shaped payload. Since the ACELA contract (2026-11-20) the
    payload may be the flat record OR the ACELA envelope
    ``{path, metadata, pathChecks}``: envelopes are flattened through
    ``flatten_acela_record`` — the single flatten point — at entry,
    before the ``sample`` id check, so both shapes store the same
    vocabulary (the metadata keys plus ``bam_path`` / ``path_checks`` /
    ``bam_exists``). A non-dict ``metadata`` marks the payload as NOT an
    envelope (DA1 pass-through): it then fails the missing-``sample``
    check below and is reported as an error result, not a crash.

    The record is upserted as-is via
    ``to_dmp_sample_kwargs``: mapped keys become Sample columns,
    everything else merges into ``additional_metadata`` (same behavior
    as the beagle dump import path). No key-file fields are parsed.

    Upserts are partial: a record re-arriving with only some fields
    never clobbers the stored row — derived columns whose source key is
    absent are left as-is, and values that resolve to None are skipped
    so a partial record cannot clear a column. A record missing
    ``type`` cannot create a row (tumor/normal is required); for an
    existing row the stored ``tumor_or_normal`` is back-filled so the
    update can proceed.

    Poison-pill guard (issue #52): ``samples.gene_panel`` is NOT NULL,
    so a record that does not resolve to a gene panel cannot CREATE a
    row — the INSERT would raise IntegrityError -> 500 -> the durable
    consumer would redeliver the same message forever (one bad row
    wedging the stream). Data-content failures cannot be fixed by
    retry: such a record is SKIPPED (``status="skipped"`` — the router
    200s anything but ``"error"``, so the consumer acks and moves on).
    ``resolve_gene_panel`` passes any NON-EMPTY ``cmo_assay`` through
    verbatim, so the guard fires only when ``cmo_assay`` is
    absent/empty AND ``assay`` is absent/empty/not in ASSAY_MAPPING.
    It is create-path only (``sample is None``): an existing row's
    partial update is unaffected (the update loop skips None values).

    No pairing is triggered here: DMP pairing is driven by the
    reference-alignment strategy (tickets 3/8-5/8 of the series).
    """
    if not isinstance(payload, dict):
        logger.warning("nats dmp-sample: payload is not a JSON object")
        return {"status": "error", "detail": "DMP payload must be a JSON object"}

    # ACELA envelope -> flat DMP vocabulary at the single flatten point
    # (design DECIDED 2026-11-20, DMP_ACELA_ENVELOPE_TICKETS.md); legacy
    # flat records pass through unchanged.
    payload = flatten_acela_record(payload)

    sample_id = payload.get("sample")
    if not isinstance(sample_id, str) or not sample_id.strip():
        logger.warning("nats dmp-sample: record has no 'sample' id")
        return {"status": "error", "detail": "DMP record is missing 'sample'"}
    sample_id = sample_id.strip()

    sample = db_session.scalar(
        select(Sample).where(Sample.primary_id == sample_id).limit(1)
    )

    record = dict(payload)
    if record.get("type") is None and sample is not None:
        # Partial re-send: back-fill from the stored row so the
        # translator can build the row without the key.
        record["type"] = "T" if sample.tumor_or_normal == "TUMOR" else "N"
    try:
        kwargs = to_dmp_sample_kwargs(sample_id, record)
    except ValueError as exc:
        logger.warning("nats dmp-sample: %s", exc)
        return {
            "status": "error",
            "detail": f"DMP record for {sample_id}: {exc}",
        }

    # Poison-pill guard (issue #52): gene_panel is NOT NULL, so a NEW row
    # whose record does not resolve to a gene panel cannot be inserted —
    # the IntegrityError would 500 the ingest endpoint and wedge the
    # durable consumer in a redelivery loop. Data-content failures
    # cannot be fixed by retry: skip + ack (status "skipped" -> router
    # 200; never "error", which would keep the loop). A non-empty
    # cmo_assay always resolves (resolve_gene_panel passes it through
    # verbatim), so this fires only when cmo_assay is absent/empty AND
    # assay is absent/empty/not in ASSAY_MAPPING. Create-path only:
    # an existing row's partial update never clobbers (the update loop
    # below skips None values), so it is unaffected. The raw cmo_assay /
    # assay values are non-PHI and named in the WARN; the payload
    # itself is never logged.
    if sample is None and kwargs.get("gene_panel") is None:
        logger.warning(
            "nats dmp-sample: %s does not resolve to a gene panel "
            "(cmo_assay=%r, assay=%r) — skipped, nothing created",
            sample_id,
            payload.get("cmo_assay"),
            payload.get("assay"),
        )
        return {
            "status": "skipped",
            "summary": {
                "sample_id": sample_id,
                "action": "skipped_unresolvable_gene_panel",
            },
            "detail": (
                f"DMP sample {sample_id} does not resolve to a gene panel "
                "(no cmo_assay, and assay is missing or not in ASSAY_MAPPING) "
                "— skipped, nothing created"
            ),
        }

    if sample is None:
        sample = Sample(**kwargs)
        sample.file_group = DMP_FILE_GROUP
        db_session.add(sample)
        db_session.commit()
        return {
            "status": "ok",
            "summary": {"sample_id": sample_id, "action": "created"},
            "detail": f"created DMP sample {sample_id}",
        }

    metadata = kwargs.pop("additional_metadata")
    if metadata:
        # The new record's keys overwrite the stored ones — including
        # bam_exists flipping to 0 when a re-sent envelope's pathChecks
        # failed (0 survives unmapped_metadata, so the update clobbers the
        # stored 1); keys the new record does not carry are preserved.
        merged = dict(sample.additional_metadata or {})
        merged.update(metadata)
        sample.additional_metadata = merged
    for column, value in kwargs.items():
        if value is None:
            continue  # a partial record never clears a column
        if _dmp_field_source_absent(payload, column):
            continue  # never reset a fallback-derived column
        if getattr(sample, column) != value:
            setattr(sample, column, value)
    db_session.commit()
    return {
        "status": "ok",
        "summary": {"sample_id": sample_id, "action": "updated"},
        "detail": f"updated DMP sample {sample_id}",
    }


# --- BAM registry live feed (ACELA_BAMS_ALL) -------------------------------

# ACELA tags every bam-registry message with a schema version. The live
# wire value is the INTEGER 1 (BamMessage.SCHEMA in mskcc/acela
# nats-bam-feed branch, verified 2026-12-22); the legacy strings IMPACT
# and ACCESS (the earlier contract's key-file names) stay accepted for
# anything already published. Unknown values are forward-tolerated: WARN
# and keep processing — never reject on an unrecognized tag
# (DECIDED 2026-12-16).
KNOWN_BAM_REGISTRY_SCHEMAS = (1, "IMPACT", "ACCESS")

# Top-level bam-table columns that ride into the flat record under the
# names to_dmp_sample_kwargs already reads, so the C2 mapping applies
# unchanged (change_seq -> change_seq, active -> source_active, plus
# consent and anon_id). `schema` and `visible` are deliberately absent:
# schema is consumed by the forward-tolerance check, and visible is the
# NATS-server/ACELA-internal split flag — both ignored, never stored.
_BAM_REGISTRY_COLUMN_KEYS = ("consent", "change_seq", "active", "anon_id")
# Provenance-only columns: not model columns, so they ride into
# additional_metadata verbatim (unmapped-key pass-through). file_group
# included — Sample.file_group stays the provenance tag "DMP BAMs"; the
# ACELA file_group must never overwrite it (DECIDED 2026-12-16).
_BAM_REGISTRY_PROVENANCE_KEYS = ("bam_id", "file_type", "file_group", "path_dms")


def handle_bam_registry(db_session: Session, payload: Dict[str, Any]) -> Dict[str, Any]:
    """Ingest one ACELA bam-registry live-feed message (ACELA_BAMS_ALL).

    Wire shape (ACELA Java ``full()``, verified 2026-12-16): flat
    top-level columns ``schema, bam_id, change_seq, visible, active,
    consent, dmp_id, anon_id, cmo_id, file_type, file_group,
    path_mirror, path_dms, mirror_status`` plus ``metadata`` — the
    bam_metadata JSON carrying ``sample``/``type``/assay keys (the
    dmp-sample envelope's metadata vocabulary).

    Pipeline (BAM_REGISTRY_TICKETS.md C3):

    1. ``schema`` forward tolerance: anything outside IMPACT/ACCESS logs
       a WARN and keeps processing.
    2. Flatten ``{**metadata, bam_path: path_mirror, bam_exists:
       mirror_status == "OK"}`` plus the top-level columns above into
       the flat DMP record vocabulary and hand it to
       :func:`handle_dmp_sample`, so the upsert semantics (partial-safe,
       source-absent no-clobber, audit via dispatch, NO pairing trigger)
       are reused verbatim. ``dmp_id``/``cmo_id`` ride as the
       translator's ``patient.dmp``/``patient.cmo`` vocabulary when
       present; a metadata ``patient`` dict fills any gaps — both shapes
       accepted. Top-level columns win over a same-named metadata key
       (the live bam-table value is authoritative; the jsonb copy can
       lag).
    3. Tombstone rule (DECIDED 2026-12-16): ``active=false`` for an
       UNKNOWN sample is skipped and logged — the backfill exports only
       ``active=true``, so a deletion event must never CREATE a row. A
       known sample keeps its row with ``source_active=false`` (stored
       by the upsert below).
    4. ``change_seq`` guard (DECIDED 2026-12-16): per-row
       compare-and-skip — stored sequence present AND incoming <= stored
       means a stale/replayed message: skip the write. A stored-NULL
       (legacy/backfill-blind) row accepts anything; a missing incoming
       sequence cannot be compared and is accepted (the None rule
       leaves the stored sequence untouched).

    ``visible`` is ignored (NATS-server/ACELA-internal split flag).
    Skipped messages return ``status="skipped"`` — a 200 the consumer
    acks; redelivery can never make a stale or unknown-sample message
    valid.
    """
    if not isinstance(payload, dict):
        logger.warning("nats bam-registry: payload is not a JSON object")
        return {
            "status": "error",
            "detail": "bam-registry payload must be a JSON object",
        }

    schema = payload.get("schema")
    if schema not in KNOWN_BAM_REGISTRY_SCHEMAS:
        logger.warning(
            "nats bam-registry: unknown schema %r — processing anyway "
            "(forward tolerance)",
            schema,
        )

    metadata = payload.get("metadata")
    if not isinstance(metadata, dict):
        logger.warning("nats bam-registry: payload has no metadata object")
        return {
            "status": "error",
            "detail": "bam-registry payload requires a metadata object",
        }
    sample_id = metadata.get("sample")
    if not isinstance(sample_id, str) or not sample_id.strip():
        logger.warning("nats bam-registry: metadata is missing a 'sample' id")
        return {
            "status": "error",
            "detail": "bam-registry metadata is missing 'sample'",
        }
    sample_id = sample_id.strip()

    active = payload.get("active")
    incoming_seq = payload.get("change_seq")
    bam_id = payload.get("bam_id")

    existing = db_session.scalar(
        select(Sample).where(Sample.primary_id == sample_id).limit(1)
    )

    # Tombstone rule: unknown bam + active=false -> skip + log. Never
    # create a row from a deletion event.
    if active is False and existing is None:
        logger.warning(
            "nats bam-registry: tombstone (active=false) for unknown "
            "bam (bam_id=%s, change_seq=%s) — skipped, nothing created",
            bam_id,
            incoming_seq,
        )
        return {
            "status": "skipped",
            "detail": (
                f"bam-registry tombstone for unknown bam (bam_id={bam_id}) "
                "— skipped, nothing created"
            ),
            "summary": {
                "bam_id": bam_id,
                "change_seq": incoming_seq,
                "action": "tombstone-unknown-bam",
            },
        }

    # change_seq guard: stored sequence present AND incoming <= stored
    # -> stale/replayed message, skip the write.
    if (
        existing is not None
        and existing.change_seq is not None
        and isinstance(incoming_seq, int)
        and incoming_seq <= existing.change_seq
    ):
        logger.info(
            "nats bam-registry: stale change_seq %s <= stored %s "
            "(bam_id=%s) — skipped",
            incoming_seq,
            existing.change_seq,
            bam_id,
        )
        return {
            "status": "skipped",
            "detail": (
                f"bam-registry change_seq {incoming_seq} <= stored "
                f"{existing.change_seq} — skipped"
            ),
            "summary": {
                "bam_id": bam_id,
                "change_seq": incoming_seq,
                "stored_change_seq": existing.change_seq,
                "action": "stale-change-seq",
            },
        }

    # Flatten to the flat DMP record vocabulary, then reuse the
    # dmp-sample upsert semantics verbatim.
    flat: Dict[str, Any] = dict(metadata)
    flat["bam_path"] = payload.get("path_mirror") or ""
    flat["bam_exists"] = 1 if payload.get("mirror_status") == "OK" else 0
    for key in _BAM_REGISTRY_COLUMN_KEYS + _BAM_REGISTRY_PROVENANCE_KEYS:
        value = payload.get(key)
        if value is not None:
            flat[key] = value
    dmp_id = payload.get("dmp_id")
    cmo_id = payload.get("cmo_id")
    if dmp_id is not None or cmo_id is not None:
        patient = dict(flat.get("patient") or {})
        if dmp_id is not None:
            patient["dmp"] = dmp_id
        if cmo_id is not None:
            patient["cmo"] = cmo_id
        flat["patient"] = patient

    result = handle_dmp_sample(db_session, flat)
    if result.get("status") == "ok":
        result["summary"]["bam_id"] = bam_id
        result["summary"]["change_seq"] = incoming_seq
        result["detail"] = (
            f"{result['detail']} (bam registry: bam_id={bam_id}, "
            f"change_seq={incoming_seq})"
        )
    return result


def dispatch(
    db_session: Session, subject: str, payload: Dict[str, Any] | List[Any]
) -> Dict[str, Any]:
    """Route an ingested NATS message to its handler by subject.

    Unknown subjects are logged and reported as an error result (the
    router turns that into a 422).
    """
    handlers: Dict[str, Any] = {
        settings.nats_new_request_subject: handle_new_request,
        settings.nats_request_update_subject: handle_request_update,
        settings.nats_sample_update_subject: handle_sample_update,
        settings.nats_cohort_validate_subject: cohort_validate_handler,
        settings.nats_dmp_sample_subject: handle_dmp_sample,
        settings.nats_bam_registry_subject: handle_bam_registry,
    }
    handler = handlers.get(subject)
    if handler is None:
        logger.warning("nats ingest: unknown subject %s", subject)
        return {"status": "error", "detail": f"unknown subject: {subject}"}
    result = handler(db_session, payload)
    if result.get("status") == "ok":
        # AL1: one nats.ingest event per ingested message — subject +
        # ids only, never the payload (no patient data in the log).
        request_id = payload.get("igoRequestId") if isinstance(payload, dict) else None
        cohort_id = payload.get("cohortId") if isinstance(payload, dict) else None
        audit.record(
            db_session,
            audit.SYSTEM_ACTOR,
            "nats.ingest",
            entity_type="ingest",
            entity_id=str(request_id or cohort_id or subject),
            payload={"subject": subject, "request_id": request_id, "cohort_id": cohort_id},
        )
        db_session.commit()
    return result
