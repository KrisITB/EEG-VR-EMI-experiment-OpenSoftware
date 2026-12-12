"""Lightweight exact inventory for ordinary Experiment 1 analysis inputs."""

from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from pathlib import Path

from eeg.acquisition.attempts import AttemptRegistry
from eeg import main_test_mode
from eeg.acquisition.io import atomic_write_json
from eeg.contracts.registry_lock import registry_write_lock
from eeg.mains_frequency_provenance import (
    DATASET_SCHEMA_VERSION as MAINS_DATASET_SCHEMA_VERSION,
    aggregate_accepted_mains_frequency,
)
from eeg.run_count import (
    main_planned_run_count,
    pair_count,
    run_count_of,
    slot_ids,
    study_run_count,
    validate_main_planned_run_count,
    validate_run_count,
)
from eeg.research_provenance import (
    ResearchProvenanceError,
    ResearchProvenanceStore,
    verify_raw_inventory,
)

from .context_authority import frozen_context_match
from .contracts import ExperimentDatasetRef, ExtractionError
from .ordinary import ORDINARY_EXTRACTION_FILENAME, verify_ordinary_run_extraction
from .report_authority import build_report_authority_slots, load_freeze_record


EXPERIMENT_DATASET_SCHEMA = "experiment1_experiment_dataset_manifest.v1"
EXPERIMENT_DATASET_FILENAME = "experiment_dataset_manifest.json"
DATASET_CONFIG_ID = "experiment1_accepted_main_v1"
PIPELINE_TEST_DATASET_CONFIG_ID = "experiment1_pipeline_test_complete24_v1"
SYNTHETIC_DATASET_STATEMENT = "complete synthetic software-validation dataset; not accepted Main evidence"
# a technical-validation campaign analysed in pipeline-test mode.
TV_DATASET_SOURCE = "technical_validation"
TV_DATASET_SOURCE_TYPE = "technical_validation_campaign"
TV_DATASET_STATEMENT = (
    "pipeline-test dataset built from a technical-validation campaign (D-84); "
    "not a result, not cited, not Main evidence"
)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _allocate_id(root: Path) -> str:
    today = datetime.now(timezone.utc).strftime("%Y%m%d")
    allocation = root / ".dataset_allocation.json"
    with registry_write_lock(allocation):
        value = {"date": today, "last": 0}
        if allocation.exists():
            try:
                observed = json.loads(allocation.read_text(encoding="utf-8"))
                if observed.get("date") == today:
                    value["last"] = int(observed.get("last") or 0)
            except (OSError, ValueError, json.JSONDecodeError):
                pass
        while True:
            value["last"] += 1
            dataset_id = f"dataset_{today}_{value['last']:03d}"
            if not (root / dataset_id).exists():
                atomic_write_json(allocation, value)
                return dataset_id


def main_dataset_planned_run_count(data_root: str | Path) -> int:
    """The Main planned Run count the analysis-input side uses (PM pm162).

    Read through the step-1 API (:func:`eeg.run_count.main_planned_run_count`): the count
    the first Main booking recorded in the study state, durable on disk (24 when a booked
    record lacks it). Before any Main booking (no real Main data can exist then; synthetic
    fixtures only) the step-1 API returns the configured count, 24 by default. Refused as
    ``ExtractionError`` when it cannot be read.
    """

    try:
        return main_planned_run_count(data_root)
    except Exception as exc:  # noqa: BLE001 -- an unreadable count is refused by code
        raise ExtractionError(
            getattr(exc, "code", None) or "main_planned_run_count_unavailable",
            f"The Main planned Run count cannot be read from the study state ({exc})",
        ) from exc


def _main_experiment_attempt_counts(data_root: str | Path, planned: int | None = None) -> dict:
    """Attempted/excluded Run counts for the accepted Main inventory (the planned slots).

    ``planned`` is the Main planned Run count (PM pm162; the slot pool of 24 when None):
    only the planned slots 1..N are counted.

    ``attempted_count``
    and ``excluded_count`` were previously hard-coded to ``None`` in
    ``eeg/reports/results_summary.py``. This sources them from the durable
    attempt-registry projection (:class:`eeg.acquisition.attempts.
    AttemptRegistry`, itself a read of the same server-owned provenance the
    accepted-attempt authority already uses) once, at dataset-creation time,
    and saves the result into the frozen dataset manifest -- never
    recomputed live at report time (CLAUDE.md §1 stage isolation: a later
    stage reads the durable output of an earlier one, not live state).

    "Attempted" counts every physical attempt recorded against any of the N
    planned formal Main slots, across every reversal-pair generation -- a superseded
    attempt (pair recollection) was still a real, physically recorded
    attempt. "Excluded" is every one of those attempts that did not itself
    become the accepted attempt for its slot. This is a correct definition
    only because :func:`create_experiment_dataset` runs exactly once all N
    planned slots are ACCEPTED (it raises otherwise, above) -- every non-accepted
    attempt on an already-resolved slot is therefore a terminal, preserved,
    never-repaired exclusion (``RETRYABLE_DISPOSITIONS``/``FINAL_DISPOSITIONS``
    in ``eeg/research_provenance.py``), never an attempt still open or in
    progress.

    DA-1 ``repeated_attempt_count`` counts
    *attempts*, not slots -- the number of re-attempts beyond the first on
    each formal slot (``max(0, attempts_on_slot - 1)`` summed over the N
    planned slots). This is the definition consistent with the report classifier's
    ``attempted > expected + repeated`` check: with every slot attempted at
    least once, ``attempted == N + repeated`` exactly, so a slot attempted
    three times (repeated = 2) is not spuriously "not evaluable", which a
    slot-count definition would cause.
    """

    registry = AttemptRegistry(data_root)
    attempted = 0
    accepted = 0
    repeated = 0
    count = study_run_count() if planned is None else validate_main_planned_run_count(planned)
    for number in range(1, count + 1):
        attempts = registry.main_experiment_attempts(number)
        attempted += len(attempts)
        repeated += max(0, len(attempts) - 1)
        accepted += sum(
            1 for item in attempts if str(item.get("status") or "").upper() == "ACCEPTED"
        )
    return {
        "attempted_count": attempted,
        "excluded_count": max(0, attempted - accepted),
        "repeated_attempt_count": repeated,
    }


def _pipeline_test_attempt_counts(
    data_root: str | Path,
    context_id: str,
    accepted_count: int,
    *,
    source_tree: str = "pipeline_test",
    run_count: int | None = None,
    campaign_id: str | None = None,
) -> dict:
    """Attempted/excluded counts for a PIPELINE_TEST (synthetic rehearsal)
    dataset, mirroring :func:`_main_experiment_attempt_counts` above.

    PIPELINE_TEST attempts carry no scientific/pair-generation authority
    (``eeg.acquisition.attempts.AttemptRegistry`` only projects the Main
    tree), so this counts attempt directories directly under each formal
    slot's own PIPELINE_TEST purpose root using the same attempt-ID
    validation :class:`AttemptRegistry` itself uses
    (``_ordinary_attempt_dirs``), rather than inventing a second parser.

    ``campaign_id`` (S1): technical-validation campaigns share the slot folders
    ``experiment1/technical_validation/<context>/run_00N/``. When it is given,
    only attempt folders whose run manifest names that campaign are counted
    (:func:`eeg.tv_rerecord._manifest_campaign_id`, the same reading the
    technical-validation buttons use); a folder whose manifest is missing,
    unreadable or names no campaign is not counted. When it is None every
    attempt folder is counted, as before.
    """

    purpose_root = Path(data_root) / "experiment1" / source_tree / str(context_id)
    belongs = None
    if campaign_id is not None:
        # imported here, not at module level: eeg.tv_rerecord pulls in the campaign modules.
        from eeg.tv_rerecord import _manifest_campaign_id

        store = ResearchProvenanceStore(data_root)

        def belongs(attempt_dir: Path) -> bool:
            try:
                return _manifest_campaign_id(store.load(attempt_dir)) == str(campaign_id)
            except Exception:  # noqa: BLE001 - an unreadable manifest is not counted for a campaign
                return False

    attempted = 0
    repeated = 0
    for run_id in slot_ids(study_run_count() if run_count is None else run_count):
        run_root = purpose_root / run_id
        attempt_dirs = AttemptRegistry._ordinary_attempt_dirs(run_root)
        if belongs is not None:
            attempt_dirs = [path for path in attempt_dirs if belongs(path)]
        slot_attempts = len(attempt_dirs)
        attempted += slot_attempts
        repeated += max(0, slot_attempts - 1)
    return {
        "repeated_attempt_count": repeated,
        "attempted_count": attempted,
        "excluded_count": max(0, attempted - int(accepted_count)),
    }


def verify_experiment_dataset(root: str | Path, *, data_root: str | Path | None = None) -> dict:
    directory = Path(root)
    try:
        manifest = json.loads((directory / EXPERIMENT_DATASET_FILENAME).read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ExtractionError("dataset_manifest_invalid", "Experiment dataset manifest is unreadable") from exc
    if manifest.get("schema_version") != EXPERIMENT_DATASET_SCHEMA or manifest.get("dataset_id") != directory.name:
        raise ExtractionError("dataset_manifest_invalid", "Experiment dataset identity is invalid")
    # The dataset holds exactly the planned Run count its own manifest records.
    try:
        planned = run_count_of(manifest)
    except ValueError as exc:
        raise ExtractionError("scientific_scope_invalid", str(exc)) from exc
    entries = manifest.get("accepted_inputs")
    if not isinstance(entries, list) or len(entries) != planned:
        raise ExtractionError("scientific_scope_invalid", f"Experiment dataset requires exactly {planned} inputs")
    ordered = sorted(entries, key=lambda row: int(row.get("formal_run_number", -1)))
    if [int(row.get("formal_run_number", -1)) for row in ordered] != list(range(1, planned + 1)):
        raise ExtractionError("identity_conflict", f"Experiment dataset must contain ordered formal slots 1..{planned}")
    purpose = manifest.get("purpose")
    if purpose == "MAIN_EXPERIMENT":
        # PM pm162: a Main dataset holds the Main planned Run count (an even prefix 1..N of
        # the 24-slot pool); with a data root it must be the count the study state recorded.
        try:
            validate_main_planned_run_count(planned)
        except ValueError as exc:
            raise ExtractionError("scientific_scope_invalid", str(exc)) from exc
        if data_root is not None:
            recorded = main_dataset_planned_run_count(data_root)
            if planned != recorded:
                raise ExtractionError(
                    "main_planned_run_count_mismatch",
                    f"The Main dataset records {planned} planned Runs, but the study state recorded "
                    f"{recorded} at the first Main booking",
                )
    configuration = manifest.get("dataset_configuration") or {}
    if purpose not in {"MAIN_EXPERIMENT", "PIPELINE_TEST"}:
        raise ExtractionError("purpose_firewall", "Experiment dataset purpose is unsupported")
    if any(
        row.get("run_id") != f"run_{int(row['formal_run_number']):03d}"
        or row.get("formal_slot") != row.get("run_id")
        or row.get("purpose") != purpose
        for row in ordered
    ):
        raise ExtractionError(
            "purpose_firewall",
            "Experiment dataset entries must match their purpose in exact formal slots",
        )
    if (
        len({row.get("run_id") for row in ordered}) != planned
        or len({(row.get("run_id"), row.get("attempt_id")) for row in ordered}) != planned
    ):
        raise ExtractionError("identity_conflict", "Experiment dataset contains a duplicate Run or attempt")
    for odd in range(0, planned, 2):
        first, second = ordered[odd], ordered[odd + 1]
        if first.get("reversal_pair_id") != second.get("reversal_pair_id") or list(second.get("condition_sequence") or []) != list(reversed(first.get("condition_sequence") or [])):
            raise ExtractionError("identity_conflict", "Experiment dataset reversal-pair authority is invalid")
    is_tv_source = purpose == "PIPELINE_TEST" and manifest.get("source_type") == TV_DATASET_SOURCE_TYPE
    if purpose == "PIPELINE_TEST":
        expected_safety = {
            "scientific_authority": False,
            "production_eligible": False,
            "technical_validation_eligible": False,
            "main_slot_effect": "none",
            # a TV campaign is real recordings; the other flags are unchanged.
            "real_hardware": True if is_tv_source else False,
        }
        context_id = manifest.get("campaign_context")
        if (
            configuration.get("id") != PIPELINE_TEST_DATASET_CONFIG_ID
            or not isinstance(context_id, str)
            or Path(context_id).name != context_id
            or any(manifest.get(key) != value for key, value in expected_safety.items())
            or manifest.get("accepted_inventory_ref") is not None
            or manifest.get("dataset_statement")
            != (TV_DATASET_STATEMENT if is_tv_source else SYNTHETIC_DATASET_STATEMENT)
        ):
            raise ExtractionError("purpose_firewall", "PIPELINE_TEST dataset safety authority is invalid")
        if is_tv_source:
            mode = manifest.get("pipeline_test_mode") or {}
            if (
                mode.get("mode") != "PIPELINE_TEST"
                or mode.get("decision") != "D-84"
                or mode.get("source") != TV_DATASET_SOURCE
                or mode.get("campaign_context") != context_id
                or mode.get("cited_as_result") is not False
                or mode.get("joins_main") is not False
                or mode.get("reads_main_locations") is not False
                or mode.get("writes_main_locations") is not False
                or any(row.get("source_purpose") != "TECHNICAL_VALIDATION" for row in ordered)
            ):
                raise ExtractionError("purpose_firewall", "D-84 pipeline-test mode record is invalid")
        if any(row.get("campaign_context") != context_id for row in ordered):
            raise ExtractionError("identity_conflict", "PIPELINE_TEST dataset campaign binding is invalid")
    if data_root is not None and purpose == "MAIN_EXPERIMENT":
        store = ResearchProvenanceStore(data_root)
        accepted = store.accepted_index(trust_unchanged_files=False)["accepted"]
        if set(accepted) != set(slot_ids(planned)):
            raise ExtractionError("scientific_scope_invalid", f"Accepted Main inventory is not the exact {planned} slots")
        saved_fingerprint = manifest.get("config_fingerprint")
        current_fingerprint = uniform_main_config_fingerprint({
            row["run_id"]: store.load(store.root / "main" / row["run_id"] / row["attempt_id"])
            for row in ordered
        })
        if saved_fingerprint != current_fingerprint:
            raise ExtractionError(
                "dataset_authority_mismatch",
                "Dataset config_fingerprint differs from the accepted Run records",
            )
        for row in ordered:
            run_id, attempt_id = row["run_id"], row["attempt_id"]
            authority = accepted.get(run_id) or {}
            if authority.get("attempt_id") != attempt_id or authority.get("raw_checksums") != row.get("raw_checksums"):
                raise ExtractionError("dataset_authority_mismatch", "Dataset input no longer matches accepted-attempt authority")
            extraction = Path(data_root) / row["extraction_manifest_ref"]
            verified = verify_ordinary_run_extraction(
                extraction.parent,
                expected_run_id=run_id,
                expected_attempt_id=attempt_id,
                expected_config_id=row["extraction_config_id"],
            )
            if verified["manifest"].get("extraction_id") != row.get("extraction_id") or verified["manifest"].get("source", {}).get("raw_checksums") != row.get("raw_checksums"):
                raise ExtractionError("dataset_authority_mismatch", "Dataset extraction binding is invalid")
    elif data_root is not None and purpose == "PIPELINE_TEST":
        from eeg.analysis.run_features import verify_ordinary_run_features

        store = ResearchProvenanceStore(data_root)
        context_id = str(manifest["campaign_context"])
        source_tree = TV_DATASET_SOURCE if is_tv_source else "pipeline_test"
        source_identity_purpose = "TECHNICAL_VALIDATION" if is_tv_source else "PIPELINE_TEST"
        if is_tv_source:
            from eeg.analysis.technical_validation_pipeline import TechnicalValidationCampaignRefused

            from .tv_source import _assess

            try:
                assessment = _assess(
                    data_root, context_id, (manifest.get("pipeline_test_mode") or {}).get("campaign_id"), planned
                )
            except TechnicalValidationCampaignRefused as exc:
                raise ExtractionError("dataset_authority_mismatch", str(exc)) from exc
            if any(
                assessment["accepted_by_slot"][int(row["formal_run_number"])]["attempt_id"]
                != row["attempt_id"]
                for row in ordered
            ):
                raise ExtractionError(
                    "dataset_authority_mismatch",
                    "D-84 dataset attempts differ from the campaign's accepted attempts",
                )
        for row in ordered:
            run_id, attempt_id = str(row["run_id"]), str(row["attempt_id"])
            attempt = store.root / source_tree / context_id / run_id / attempt_id
            try:
                source_manifest = store.load(attempt)
                raw = verify_raw_inventory(attempt, source_manifest, trust_unchanged_files=False)
                state = store.state(attempt)
            except ResearchProvenanceError as exc:
                raise ExtractionError("dataset_authority_mismatch", str(exc)) from exc
            identity = source_manifest["scientific_identity"]
            if (
                identity.get("purpose") != source_identity_purpose
                or frozen_context_match(
                    source_manifest,
                    context_id=context_id,
                    campaign_id=(manifest.get("pipeline_test_mode") or {}).get("campaign_id"),
                    folder=context_id,
                )
                is None
                or int(identity.get("formal_run_number", -1)) != int(row["formal_run_number"])
                or identity.get("allocation_slot_entry_digest") != row.get("allocation_slot_entry_digest")
                or identity.get("sequence_digest") != row.get("sequence_digest")
                or identity.get("condition_sequence") != row.get("condition_sequence")
                or state.get("status") not in {"SD_ATTACHED", "QC_PASSED", "QC_FAILED", "QC_NOT_EVALUABLE"}
            ):
                raise ExtractionError("dataset_authority_mismatch", "PIPELINE_TEST attempt authority is invalid")
            raw_checksums = [
                {key: item[key] for key in ("relative_path", "byte_size", "sha256")}
                for item in raw
            ]
            if raw_checksums != row.get("raw_checksums"):
                raise ExtractionError("dataset_authority_mismatch", "PIPELINE_TEST raw inventory changed")
            extraction_config = str(row["extraction_config_id"])
            expected_extraction_ref = (
                f"experiment1/pipeline_test/{context_id}/{run_id}/{attempt_id}/"
                f"derived/extraction/{extraction_config}/{ORDINARY_EXTRACTION_FILENAME}"
            )
            if row.get("extraction_manifest_ref") != expected_extraction_ref:
                raise ExtractionError("dataset_authority_mismatch", "PIPELINE_TEST extraction path authority is invalid")
            extraction = verify_ordinary_run_extraction(
                (Path(data_root) / expected_extraction_ref).parent,
                expected_run_id=run_id,
                expected_attempt_id=attempt_id,
                expected_config_id=extraction_config,
                expected_purpose="PIPELINE_TEST",
                expected_context_id=context_id,
            )
            if (
                extraction["manifest"].get("extraction_id") != row.get("extraction_id")
                or extraction["manifest"].get("source", {}).get("raw_checksums") != raw_checksums
            ):
                raise ExtractionError("dataset_authority_mismatch", "PIPELINE_TEST extraction binding is invalid")
            feature_config = str(row["feature_config_id"])
            expected_feature_ref = (
                f"experiment1/pipeline_test/{context_id}/{run_id}/{attempt_id}/"
                f"derived/run_features/{feature_config}/run_features_manifest.json"
            )
            if row.get("feature_manifest_ref") != expected_feature_ref:
                raise ExtractionError("dataset_authority_mismatch", "PIPELINE_TEST feature path authority is invalid")
            feature = verify_ordinary_run_features(
                (Path(data_root) / expected_feature_ref).parent,
                expected_run_id=run_id,
                expected_attempt_id=attempt_id,
                expected_config_id=feature_config,
            )
            feature_manifest = feature["manifest"]
            if (
                feature_manifest.get("run_feature_id") != row.get("run_feature_id")
                or feature_manifest.get("scientific_purpose") != "PIPELINE_TEST"
                or (feature_manifest.get("source_run_extraction") or {}).get("extraction_id")
                != row.get("extraction_id")
            ):
                raise ExtractionError("dataset_authority_mismatch", "PIPELINE_TEST feature binding is invalid")
    mains_reference = (manifest.get("descriptive_acquisition_context") or {}).get("mains_frequency")
    if mains_reference is not None:
        relative = mains_reference.get("artifact") if isinstance(mains_reference, dict) else None
        if relative != "mains_frequency_context.v1.json":
            raise ExtractionError(
                "dataset_manifest_invalid",
                "Dataset mains-frequency context reference is invalid",
            )
        context_path = directory / relative
        try:
            context = json.loads(context_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ExtractionError(
                "dataset_manifest_invalid",
                "Dataset mains-frequency context is unreadable",
            ) from exc
        if (
            context.get("schema_version") != MAINS_DATASET_SCHEMA_VERSION
            or context.get("dataset_id") != manifest.get("dataset_id")
            or context.get("accepted_run_count") != planned
        ):
            raise ExtractionError(
                "dataset_manifest_invalid",
                "Dataset mains-frequency context identity is invalid",
            )
    return {"root": directory, "manifest": manifest, "entries": ordered}


def _run_config_fingerprint(manifest: dict) -> tuple:
    """``(value, conflict)`` for one Run manifest: the Arm-bound top-level ``config_fingerprint``
    (``ResearchProvenanceStore.record_config_fingerprint``) and the Main authority snapshot's own
    copy (``operational_authorities.config_fingerprint``); either may be absent, both must agree."""

    top = manifest.get("config_fingerprint")
    snapshot = (manifest.get("operational_metadata") or {}).get("purpose_snapshot") or {}
    authority = (snapshot.get("operational_authorities") or {}).get("config_fingerprint")
    if top and authority and top != authority:
        return None, True
    return (top or authority or None), False


def uniform_main_config_fingerprint(run_manifests: dict) -> str:
    """Audit A row 5 (pm144): the one study-configuration fingerprint every accepted Main Run was
    recorded under. Refused, naming the Runs, when a Run has none, when a Run's two copies differ,
    or when the Runs do not all carry the same value."""

    values: dict = {}
    missing, conflicting = [], []
    for run_id in sorted(run_manifests):
        value, conflict = _run_config_fingerprint(run_manifests[run_id])
        if conflict:
            conflicting.append(run_id)
        elif not value:
            missing.append(run_id)
        else:
            values.setdefault(str(value), []).append(run_id)
    if conflicting:
        raise ExtractionError(
            "dataset_authority_mismatch",
            "Main config_fingerprint differs inside the Run record of: " + ", ".join(conflicting),
        )
    if missing:
        raise ExtractionError(
            "dataset_authority_mismatch",
            "Main config_fingerprint is not recorded for: " + ", ".join(missing),
        )
    if len(values) != 1:
        groups = "; ".join(f"{fp}: {', '.join(runs)}" for fp, runs in sorted(values.items()))
        raise ExtractionError(
            "dataset_authority_mismatch",
            "Main config_fingerprint is not uniform across the accepted Runs (" + groups + ")",
        )
    return next(iter(values))


def create_experiment_dataset(
    data_root: str | Path,
    *,
    dataset_config_id: str = DATASET_CONFIG_ID,
    extraction_config_id: str = "experiment1_continuous_primary_v2",
) -> ExperimentDatasetRef:
    """Save the exact server-owned accepted Main inventory: the planned Runs 1..N.

    N is the Main planned Run count the study state recorded at the first Main booking
    (PM pm162; :func:`main_dataset_planned_run_count`), 24 by default.
    """

    if Path(dataset_config_id).name != dataset_config_id or Path(extraction_config_id).name != extraction_config_id:
        raise ExtractionError("unsupported_input_contract", "Dataset and extraction configuration IDs must be safe labels")
    store = ResearchProvenanceStore(data_root)
    try:
        accepted = store.accepted_index(trust_unchanged_files=False)["accepted"]
    except ResearchProvenanceError as exc:
        raise ExtractionError("dataset_authority_mismatch", str(exc)) from exc
    planned = main_dataset_planned_run_count(data_root)
    expected = slot_ids(planned)
    if set(accepted) != set(expected):
        raise ExtractionError(
            "scientific_scope_invalid",
            f"Dataset creation requires exactly the accepted Main slots 1..{planned} "
            f"(planned {planned}, accepted {len(accepted)})",
        )
    entries = []
    run_manifests = {}
    for number, run_id in enumerate(expected, 1):
        authority = accepted[run_id]
        attempt_id = str(authority["attempt_id"])
        attempt = store.root / "main" / run_id / attempt_id
        manifest = store.load(attempt)
        run_manifests[run_id] = manifest
        identity = manifest["scientific_identity"]
        if identity["purpose"] != "MAIN_EXPERIMENT" or int(identity["formal_run_number"]) != number:
            raise ExtractionError("purpose_firewall", "Dataset may contain only accepted Main attempts in their exact slots")
        extraction_dir = attempt / "derived" / "extraction" / extraction_config_id
        verified = verify_ordinary_run_extraction(
            extraction_dir,
            expected_run_id=run_id,
            expected_attempt_id=attempt_id,
            expected_config_id=extraction_config_id,
        )
        extraction = verified["manifest"]
        if extraction.get("source", {}).get("raw_checksums") != authority["raw_checksums"]:
            raise ExtractionError("dataset_authority_mismatch", "Extraction raw checksums do not bind the accepted attempt")
        entries.append({
            "formal_run_number": number,
            "formal_slot": run_id,
            "run_id": run_id,
            "attempt_id": attempt_id,
            "purpose": identity["purpose"],
            "extraction_id": extraction["extraction_id"],
            "extraction_config_id": extraction_config_id,
            "extraction_manifest_ref": (extraction_dir / ORDINARY_EXTRACTION_FILENAME).relative_to(Path(data_root)).as_posix(),
            "raw_checksums": authority["raw_checksums"],
            "run_manifest_ref": f"experiment1/main/{run_id}/{attempt_id}/run_manifest.json",
            "qc_ref": f"experiment1/main/{run_id}/{attempt_id}/qc.json",
            "reversal_pair_id": identity["reversal_pair_id"],
            "reversal_role": identity["reversal_role"],
            "condition_sequence": identity["condition_sequence"],
        })
    for offset in range(0, planned, 2):
        if entries[offset]["reversal_pair_id"] != entries[offset + 1]["reversal_pair_id"] or entries[offset + 1]["condition_sequence"] != list(reversed(entries[offset]["condition_sequence"])):
            raise ExtractionError("identity_conflict", f"Accepted Main inventory fails the {pair_count(planned)} exact reversal pairs")
    config_fingerprint = uniform_main_config_fingerprint(run_manifests)
    attempt_counts = _main_experiment_attempt_counts(data_root, planned)
    # M1: the six report-authority slots, bound once here from the freeze record and
    # the accepted Run manifests, saved with the dataset and never recomputed later.
    freeze_record = load_freeze_record(data_root)
    report_authority_slots = build_report_authority_slots(
        data_root, entries, freeze_record=freeze_record, run_manifests=run_manifests, run_count=planned,
    )
    root = Path(data_root) / "derived" / "experiment1" / "datasets"
    root.mkdir(parents=True, exist_ok=True)
    dataset_id = _allocate_id(root)
    destination = root / dataset_id
    destination.mkdir(parents=False, exist_ok=False)
    dataset_manifest = {
        "schema_version": EXPERIMENT_DATASET_SCHEMA,
        "dataset_id": dataset_id,
        "created_at": _now(),
        "purpose": "MAIN_EXPERIMENT",
        "dataset_configuration": {"id": dataset_config_id, "version": "1", "extraction_config_id": extraction_config_id},
        # Audit A row 5: the study configuration the planned Runs were recorded under (the report's
        # "Config fingerprint" row reads it); the runtime identity is the freeze's own slot.
        "config_fingerprint": config_fingerprint,
        "accepted_inventory_ref": "experiment1/main/accepted_attempts.json",
        "accepted_inputs": entries,
        "run_count": planned,
        "ordered_formal_slots": list(range(1, planned + 1)),
        "reversal_pair_count": pair_count(planned),
        "completeness_status": f"complete_{planned}_run_set",
        # (c) sourced from the attempt registry, not
        # hard-coded -- see _main_experiment_attempt_counts above.
        "attempted_count": attempt_counts["attempted_count"],
        "excluded_count": attempt_counts["excluded_count"],
        "repeated_attempt_count": attempt_counts["repeated_attempt_count"],
        "report_authority_freeze_record_digest": (
            freeze_record.get("freeze_record_digest") if freeze_record else None
        ),
        "report_authority_slots": report_authority_slots,
        "warnings": [],
        "errors": [],
    }
    try:
        mains_frequency_context = aggregate_accepted_mains_frequency(
            data_root,
            dataset_id,
            entries,
        )
        atomic_write_json(
            destination / "mains_frequency_context.v1.json",
            mains_frequency_context,
        )
        dataset_manifest["descriptive_acquisition_context"] = {
            "mains_frequency": {
                "artifact": "mains_frequency_context.v1.json",
                "schema_version": MAINS_DATASET_SCHEMA_VERSION,
                "scientific_role": mains_frequency_context["scientific_role"],
                "used_by_confirmatory_model": False,
            }
        }
        main_test_mode.stamp(dataset_manifest, data_root=data_root)  # pm160 label, no-op for real data
        atomic_write_json(destination / EXPERIMENT_DATASET_FILENAME, dataset_manifest)
        verify_experiment_dataset(destination, data_root=data_root)
    except Exception:
        try:
            (destination / EXPERIMENT_DATASET_FILENAME).unlink(missing_ok=True)
            (destination / "mains_frequency_context.v1.json").unlink(missing_ok=True)
            os.rmdir(destination)
        except OSError:
            pass
        raise
    return ExperimentDatasetRef(dataset_id, str(destination), "MAIN_EXPERIMENT", "created")


def create_pipeline_test_experiment_dataset(
    data_root: str | Path,
    campaign_context: str,
    run_results: list[dict],
    *,
    dataset_config_id: str = PIPELINE_TEST_DATASET_CONFIG_ID,
    source: str = "pipeline_test",
    placement_confirmation: dict | None = None,
    campaign_id: str | None = None,
    run_count: int | None = None,
) -> ExperimentDatasetRef:
    """Save one exact ordinary synthetic dataset of the campaign's planned Run count, without Main authority.

    ``run_count`` is the campaign's planned Run count (recorded when the campaign was created);
    None means the configured study count. The dataset holds exactly that many Runs, records it as
    ``run_count`` and is refused when the set falls short of it.

    ``source="technical_validation"`` is the pipeline-test mode: the
    attempts are read from ``experiment1/technical_validation/<context>`` (their
    purpose stays ``TECHNICAL_VALIDATION``, which remains QC-only everywhere
    else), the campaign is assessed FIRST so a partial one is refused before any
    output is created, and the dataset is stamped ``PIPELINE_TEST`` with source
    type ``technical_validation_campaign`` and the mode record. Nothing is
    read from or written to Main.
    """

    from eeg.analysis.run_features import verify_ordinary_run_features

    context_id = str(campaign_context)
    if (
        Path(context_id).name != context_id
        or Path(dataset_config_id).name != dataset_config_id
        or dataset_config_id != PIPELINE_TEST_DATASET_CONFIG_ID
        or source not in {"pipeline_test", TV_DATASET_SOURCE}
    ):
        raise ExtractionError("unsupported_input_contract", "PIPELINE_TEST dataset context/configuration is unsafe")
    try:
        planned = study_run_count() if run_count is None else validate_run_count(run_count)
    except ValueError as exc:
        raise ExtractionError("unsupported_input_contract", str(exc)) from exc
    is_tv_source = source == TV_DATASET_SOURCE
    source_tree = TV_DATASET_SOURCE if is_tv_source else "pipeline_test"
    source_identity_purpose = "TECHNICAL_VALIDATION" if is_tv_source else "PIPELINE_TEST"
    mode_record = None
    if is_tv_source:
        # assess the whole campaign, read the experimenter's placement confirmation
        # disk and require one -- all before anything is created.
        from eeg.analysis.technical_validation_pipeline import pipeline_test_mode_record

        from .tv_source import gate_technical_validation_campaign

        gated = gate_technical_validation_campaign(
            data_root, context_id, campaign_id=campaign_id,
            placement_confirmation=placement_confirmation, slot_count=planned,
        )
        assessment = gated["assessment"]
        mode_record = pipeline_test_mode_record(
            assessment, gated["placement_confirmation"], confirmation_count=gated.get("confirmation_count")
        )
        if gated["campaign_id"]:
            mode_record["campaign_id"] = gated["campaign_id"]
    if len(run_results) != planned:
        raise ExtractionError("scientific_scope_invalid", f"PIPELINE_TEST dataset requires exactly {planned} Runs")
    ordered_results = sorted(run_results, key=lambda row: int(row.get("run_number", -1)))
    store = ResearchProvenanceStore(data_root)
    entries = []
    config_fingerprints: set = set()
    for number, row in enumerate(ordered_results, 1):
        run_id = str(row.get("run_id") or "")
        attempt_id = str(row.get("attempt_id") or "")
        if (
            int(row.get("run_number", -1)) != number
            or run_id != f"run_{number:03d}"
            or row.get("purpose") != "PIPELINE_TEST"
            or row.get("campaign_context") != context_id
        ):
            raise ExtractionError("identity_conflict", "PIPELINE_TEST Run ordering/context is invalid")
        attempt = store.root / source_tree / context_id / run_id / attempt_id
        derived_attempt = store.root / "pipeline_test" / context_id / run_id / attempt_id
        if is_tv_source and attempt_id != assessment["accepted_by_slot"][number]["attempt_id"]:
            raise ExtractionError(
                "dataset_authority_mismatch",
                "D-84 dataset attempt is not the campaign's accepted attempt for its slot",
            )
        try:
            manifest = store.load(attempt)
            raw = verify_raw_inventory(attempt, manifest, trust_unchanged_files=False)
        except ResearchProvenanceError as exc:
            raise ExtractionError("dataset_authority_mismatch", str(exc)) from exc
        identity = manifest["scientific_identity"]
        if (
            identity.get("purpose") != source_identity_purpose
            or frozen_context_match(
                manifest,
                context_id=context_id,
                campaign_id=campaign_id,  # the CALLER's id, never the gate's chosen fallback
                folder=context_id,
            )
            is None
            or int(identity.get("formal_run_number", -1)) != number
        ):
            raise ExtractionError("purpose_firewall", "PIPELINE_TEST attempt authority is invalid")
        # (Dry Run 3 gap) the Arm-bound config fingerprint
        # (eeg.research_provenance.ResearchProvenanceStore.record_config_fingerprint)
        # is a fact about the one Arm session the whole campaign ran under --
        # every accepted Run in this dataset must carry the identical value.
        config_fingerprints.add(manifest.get("config_fingerprint"))
        extraction_ref = dict(row.get("run_extraction") or {})
        extraction_config = str(extraction_ref.get("extraction_config_id") or "")
        extraction_dir = derived_attempt / "derived" / "extraction" / extraction_config
        extraction = verify_ordinary_run_extraction(
            extraction_dir,
            expected_run_id=run_id,
            expected_attempt_id=attempt_id,
            expected_config_id=extraction_config,
            expected_purpose="PIPELINE_TEST",
            expected_context_id=context_id,
        )["manifest"]
        feature_ref = dict(row.get("run_features") or {})
        feature_config = str(feature_ref.get("feature_config_id") or "")
        feature_dir = derived_attempt / "derived" / "run_features" / feature_config
        feature = verify_ordinary_run_features(
            feature_dir,
            expected_run_id=run_id,
            expected_attempt_id=attempt_id,
            expected_config_id=feature_config,
        )["manifest"]
        if (
            extraction.get("extraction_id") != extraction_ref.get("extraction_id")
            or feature.get("run_feature_id") != feature_ref.get("run_feature_id")
            or (feature.get("source_run_extraction") or {}).get("extraction_id")
            != extraction.get("extraction_id")
        ):
            raise ExtractionError("dataset_authority_mismatch", "PIPELINE_TEST derived identity is invalid")
        raw_checksums = [
            {key: item[key] for key in ("relative_path", "byte_size", "sha256")}
            for item in raw
        ]
        entries.append({
            "formal_run_number": number,
            "formal_slot": run_id,
            "run_id": run_id,
            "attempt_id": attempt_id,
            "purpose": "PIPELINE_TEST",
            "campaign_context": context_id,
            "extraction_id": extraction["extraction_id"],
            "extraction_config_id": extraction_config,
            "extraction_manifest_ref": (extraction_dir / ORDINARY_EXTRACTION_FILENAME).relative_to(Path(data_root)).as_posix(),
            "run_feature_id": feature["run_feature_id"],
            "feature_config_id": feature_config,
            "feature_manifest_ref": (feature_dir / "run_features_manifest.json").relative_to(Path(data_root)).as_posix(),
            "raw_checksums": raw_checksums,
            "run_manifest_ref": (attempt / "run_manifest.json").relative_to(Path(data_root)).as_posix(),
            **({"source_purpose": "TECHNICAL_VALIDATION"} if is_tv_source else {}),
            "qc_ref": None,
            "allocation_slot_entry_digest": identity.get("allocation_slot_entry_digest"),
            "sequence_digest": identity.get("sequence_digest"),
            "reversal_pair_id": identity["reversal_pair_id"],
            "reversal_role": identity["reversal_role"],
            "condition_sequence": identity["condition_sequence"],
        })
    for offset in range(0, planned, 2):
        if (
            entries[offset]["reversal_pair_id"] != entries[offset + 1]["reversal_pair_id"]
            or entries[offset + 1]["condition_sequence"]
            != list(reversed(entries[offset]["condition_sequence"]))
        ):
            raise ExtractionError(
                "identity_conflict", f"PIPELINE_TEST dataset fails the {pair_count(planned)} exact reversal pairs"
            )
    if len(config_fingerprints) != 1:
        raise ExtractionError(
            "dataset_authority_mismatch",
            "PIPELINE_TEST config_fingerprint is not uniform across the accepted Runs",
        )
    config_fingerprint = next(iter(config_fingerprints))
    if is_tv_source:
        # S1: count only this campaign's attempts; other campaigns share the slot folders.
        attempt_counts = _pipeline_test_attempt_counts(
            data_root, context_id, len(entries), source_tree=source_tree, run_count=planned,
            campaign_id=gated["campaign_id"] or campaign_id,
        )
    else:
        attempt_counts = _pipeline_test_attempt_counts(
            data_root, context_id, len(entries), source_tree=source_tree, run_count=planned
        )
    root = Path(data_root) / "derived" / "experiment1" / "datasets"
    root.mkdir(parents=True, exist_ok=True)
    dataset_id = _allocate_id(root)
    destination = root / dataset_id
    destination.mkdir(parents=False, exist_ok=False)
    dataset_manifest = {
        "schema_version": EXPERIMENT_DATASET_SCHEMA,
        "dataset_id": dataset_id,
        "created_at": _now(),
        "purpose": "PIPELINE_TEST",
        "dataset_configuration": {"id": dataset_config_id, "version": "1"},
        "campaign_context": context_id,
        "config_fingerprint": config_fingerprint,
        "accepted_inventory_ref": None,
        "accepted_inputs": entries,
        "run_count": planned,
        "ordered_formal_slots": list(range(1, planned + 1)),
        "reversal_pair_count": pair_count(planned),
        "completeness_status": f"complete_{planned}_run_set",
        # (c) sourced from the attempt registry, not
        # hard-coded -- see _pipeline_test_attempt_counts above.
        "attempted_count": attempt_counts["attempted_count"],
        "excluded_count": attempt_counts["excluded_count"],
        "repeated_attempt_count": attempt_counts["repeated_attempt_count"],
        "source_type": TV_DATASET_SOURCE_TYPE if is_tv_source else "synthetic_raw_campaign",
        "scientific_authority": False,
        "production_eligible": False,
        "technical_validation_eligible": False,
        "main_slot_effect": "none",
        "real_hardware": bool(is_tv_source),
        "synthetic_fixture": False,
        "dataset_statement": TV_DATASET_STATEMENT if is_tv_source else SYNTHETIC_DATASET_STATEMENT,
        "warnings": [],
        "errors": [],
    }
    if mode_record is not None:
        dataset_manifest["pipeline_test_mode"] = mode_record
    try:
        main_test_mode.stamp(dataset_manifest, data_root=data_root)  # pm160 label, no-op for real data
        atomic_write_json(destination / EXPERIMENT_DATASET_FILENAME, dataset_manifest)
        verify_experiment_dataset(destination, data_root=data_root)
    except Exception:
        try:
            (destination / EXPERIMENT_DATASET_FILENAME).unlink(missing_ok=True)
            os.rmdir(destination)
        except OSError:
            pass
        raise
    return ExperimentDatasetRef(dataset_id, str(destination), "PIPELINE_TEST", "created")


__all__ = [
    "DATASET_CONFIG_ID",
    "PIPELINE_TEST_DATASET_CONFIG_ID",
    "EXPERIMENT_DATASET_FILENAME",
    "EXPERIMENT_DATASET_SCHEMA",
    "create_experiment_dataset",
    "create_pipeline_test_experiment_dataset",
    "verify_experiment_dataset",
]
