"""Named test tiers and exact milestone validation."""

from __future__ import annotations

import json
import time
from pathlib import Path

from eeg.analysis.scientific_service import verify_ordinary_analysis
from eeg.contracts.canonical_json import canonical_json_sha256
from eeg.extraction.dataset import (
    PIPELINE_TEST_DATASET_CONFIG_ID,
    verify_experiment_dataset,
)
from eeg.reports.ordinary import verify_ordinary_report
from eeg.reports.contracts import ReportError

from .permutations import (
    cached_permutation_schedule,
    exact_milestone_permutation_policy,
    reduced_test_permutation_policy,
    verify_cached_permutation_schedule,
)


TEST_TIERS = {
    "tier1_focused": {
        "title": "Tier 1 — focused",
        "target": "normally under 30 seconds",
        "warning_budget_s": 30,
        "python": ".\\.venv\\Scripts\\python.exe -m pytest -p no:cacheprovider --basetemp=.t -m tier1",
        "groups": ["A"],
        "developer_maintenance": True,
        "includes": ["changed-module logic", "schemas", "serializers", "pure evaluators"],
    },
    "tier2_normal": {
        "title": "Tier 2 — normal pre-commit",
        "target": "approximately 1-2 minutes where practical",
        "warning_budget_s": 150,
        "python": ".\\.venv\\Scripts\\python.exe -m pytest -p no:cacheprovider --basetemp=.t -m \"not hardware and not slow and not milestone and not tier3\" --slow-report-count=20",
        "groups": ["A", "B"],
        "developer_maintenance": True,
        "includes": ["non-hardware regression", "synthetic workflows", "reporting", "export", "restart/reuse", "error handling"],
    },
    "tier3_checkpoint": {
        "title": "Tier 3 — checkpoint",
        "target": "approximately 4-6 minutes or better",
        "warning_budget_s": 360,
        "python": ".\\.venv\\Scripts\\python.exe -m pytest -p no:cacheprovider --basetemp=.t -m \"not hardware and not milestone\" --slow-report-count=20",
        "groups": ["A", "B", "C"],
        "developer_maintenance": True,
        "includes": ["complete non-hardware Python suite", "virtual pipeline", "operator-contract integration"],
    },
    "tier4_milestone": {
        "title": "Tier 4 — milestone campaign",
        "target": "major scientific checkpoints only",
        "python": ".\\.venv\\Scripts\\python.exe -m eeg.testing campaign --clock virtual --release-candidate --confirm-full-campaign --workspace-id <new-release-candidate-identity>",
        "create_evidence": ".\\.venv\\Scripts\\python.exe -m eeg.testing --workspace-root local_review/synthetic-harness/<new-release-candidate-identity> create-milestone <new-release-candidate-identity>",
        "read_only_verification": ".\\.venv\\Scripts\\python.exe -m eeg.testing --workspace-root local_review/synthetic-harness/<new-release-candidate-identity> verify-milestone <new-release-candidate-identity> --no-write",
        "groups": ["D"],
        "developer_maintenance": True,
        "includes": ["24 raw synthetic Runs", "12 reversal pairs", "2,304 epochs", "exact frozen allocation", "ordinary PIPELINE_TEST dataset", "ordinary scientific analysis", "10,000 permutations", "ordinary render-only report", "current expectation validation", "deterministic milestone evidence"],
    },
}


def public_test_tier_catalog() -> list[dict]:
    return [{"tier_id": key, **value} for key, value in TEST_TIERS.items()]


def _stable_fields(value: dict, fields: tuple[str, ...]) -> dict:
    return {field: value.get(field) for field in fields}


def milestone_validation_digest(canonical_evidence: dict) -> str:
    """Digest only the documented deterministic milestone-v2 evidence core."""

    if canonical_evidence.get("schema_version") != "synthetic_milestone_evidence.v2":
        raise ValueError("Milestone canonical evidence schema is unsupported")
    return canonical_json_sha256(canonical_evidence)


def _canonical_historical_milestone_evidence(
    workspace: str | Path,
    state: dict,
    schedule: dict,
) -> dict:
    """Project deterministic milestone evidence from an existing workspace."""

    root = Path(workspace).resolve(strict=False)
    result = state.get("result") or {}
    runs = list(state.get("completed_run_results") or [])
    run_slots = sorted(int(item.get("run_number") or item.get("run_slot") or 0) for item in runs)
    reversal_pairs: dict[str, int] = {}
    for item in runs:
        pair_id = str(item.get("reversal_pair_id") or "")
        reversal_pairs[pair_id] = reversal_pairs.get(pair_id, 0) + 1
    expectation_path = Path(result.get("expectation_report_path") or "")
    if root not in expectation_path.resolve(strict=False).parents:
        raise ValueError("Milestone expectation report escapes its workspace")
    expectation = json.loads(expectation_path.read_text(encoding="utf-8"))
    reuse = result.get("reuse_verification") or {}
    milestone_policy = exact_milestone_permutation_policy()
    manifest = schedule["manifest"]
    checks = {
        "campaign_complete": state.get("status") == "complete",
        "profile_exact": state.get("workflow_profile") == "synthetic_full_campaign.v1",
        "purpose_pipeline_test": state.get("purpose") == "PIPELINE_TEST",
        "production_ineligible": state.get("production_eligibility") is False,
        "24_runs": (state.get("run_progress") or {}) == {"completed": 24, "total": 24},
        "2304_epochs": (state.get("epoch_progress") or {}) == {"completed": 2304, "total": 2304},
        "expectation_pass": expectation.get("status") == "pass" and not expectation.get("failed_checks"),
        "release_candidate_marked": (
            state.get("validation_scope") == "software release-candidate validation only"
            and state.get("release_candidate_validation") is True
        ),
        "frozen_24_slot_inventory": run_slots == list(range(1, 25)),
        "12_reversal_pairs": (
            len(reversal_pairs) == 12
            and "" not in reversal_pairs
            and set(reversal_pairs.values()) == {2}
        ),
        "exact_experiment_extraction": bool(
            (result.get("experiment_extraction") or {}).get("experiment_extraction_id")
        ),
        "exact_run_features": (
            len(result.get("run_features") or []) == 24
            and all(item.get("run_feature_id") for item in result.get("run_features") or [])
        ),
        "sealed_analysis_and_report": bool(
            (result.get("analysis") or {}).get("analysis_id")
            and (result.get("report") or {}).get("report_id")
        ),
        "sealed_reuse_verified": reuse == {
            "experiment_extraction": "reused_verified",
            "run_features": "reused_verified",
            "analysis": "reused_verified",
            "report": "reused_verified",
        },
        "exact_10000_schedule": schedule["schedule"].shape == (10_000, 24, 4),
        "schedule_cache_verified": schedule["outcome"] in {
            "reused_verified",
            "verified_read_only",
        },
        "scientific_results_not_cached": manifest.get("scientific_results_cached") is False,
        "technical_validation_firewall_unchanged": (
            (state.get("synthetic_authorization") or {}).get("technical_validation_eligibility") is False
        ),
        "main_experiment_effect_none": (
            state.get("formal_slot_effect") == "none"
            and (state.get("synthetic_authorization") or {}).get("formal_gate_effect") == "none"
            and (state.get("synthetic_authorization") or {}).get("main_experiment_eligibility") is False
        ),
    }
    failed = [key for key, passed in checks.items() if not passed]
    run_evidence = []
    allocation_evidence = []
    for item in sorted(runs, key=lambda row: int(row.get("run_number") or 0)):
        allocation = {
            "run_number": int(item.get("run_number") or 0),
            "allocation_slot_entry_digest": item.get("allocation_slot_entry_digest"),
            "reversal_pair_id": item.get("reversal_pair_id"),
            "condition_sequence": item.get("condition_sequence"),
        }
        allocation_evidence.append(allocation)
        run_evidence.append(
            {
                **allocation,
                "run_id": item.get("run_id"),
                "epoch_count": item.get("epoch_count"),
                "sample_contract_verification": item.get(
                    "sample_contract_verification"
                ),
                "synthetic_source": _stable_fields(
                    item.get("synthetic_source") or {},
                    (
                        "synthetic_source_id",
                        "synthetic_source_seal_id",
                        "synthetic_source_seal_digest",
                        "policy_id",
                    ),
                ),
                "acquisition_core": _stable_fields(
                    item.get("acquisition_core") or {},
                    (
                        "acquisition_core_id",
                        "acquisition_core_seal_id",
                        "acquisition_core_seal_digest",
                    ),
                ),
                "bundle_revision": _stable_fields(
                    item.get("bundle_revision") or {},
                    (
                        "run_id",
                        "bundle_revision_id",
                        "bundle_seal_id",
                        "bundle_seal_digest",
                        "bundle_catalog_entry_id",
                    ),
                ),
                "run_extraction": _stable_fields(
                    item.get("run_extraction") or {},
                    (
                        "extraction_id",
                        "run_id",
                        "extraction_seal_id",
                        "extraction_seal_digest",
                        "scientific_purpose",
                    ),
                ),
                "production_eligible": item.get("production_eligible"),
                "formal_slot_effect": item.get("formal_slot_effect"),
            }
        )
    experiment = _stable_fields(
        result.get("experiment_extraction") or {},
        (
            "experiment_extraction_id",
            "extraction_seal_id",
            "extraction_seal_digest",
            "scientific_purpose",
        ),
    )
    features = [
        _stable_fields(
            item,
            (
                "run_feature_id",
                "run_feature_seal_id",
                "run_feature_seal_digest",
                "run_extraction_id",
                "scientific_purpose",
            ),
        )
        for item in result.get("run_features") or []
    ]
    analysis = _stable_fields(
        result.get("analysis") or {},
        (
            "analysis_id",
            "analysis_seal_id",
            "analysis_seal_digest",
            "scientific_purpose",
        ),
    )
    report = _stable_fields(
        result.get("report") or {},
        (
            "report_id",
            "report_seal_id",
            "report_seal_digest",
            "scientific_purpose",
        ),
    )
    return {
        "schema_version": "synthetic_milestone_evidence.v2",
        "milestone_policy": milestone_policy,
        "reduced_test_policy": reduced_test_permutation_policy(),
        "workspace_id": state.get("workspace_id"),
        "campaign_identity": {
            "workflow_profile": state.get("workflow_profile"),
            "purpose": state.get("purpose"),
            "validation_scope": state.get("validation_scope"),
            "release_candidate_validation": state.get("release_candidate_validation"),
            "run_progress": state.get("run_progress"),
            "epoch_progress": state.get("epoch_progress"),
            "expectation_policy_id": state.get("expectation_policy_id"),
            "expectation_policy_digest": state.get("expectation_policy_digest"),
            "production_eligibility": state.get("production_eligibility"),
            "formal_slot_effect": state.get("formal_slot_effect"),
        },
        "frozen_allocation_identity": canonical_json_sha256(allocation_evidence),
        "frozen_allocation": allocation_evidence,
        "runs": run_evidence,
        "experiment_extraction": experiment,
        "run_features": features,
        "analysis": analysis,
        "report": report,
        "expectation_report_identities": {
            "experiment_extraction_id": expectation.get("experiment_extraction_id"),
            "analysis_id": expectation.get("analysis_id"),
            "report_id": expectation.get("report_id"),
        },
        "schedule_identity": {
            "cache_key_digest": manifest["cache_key_digest"],
            "schedule_digest": manifest["schedule_digest"],
            "shape": manifest["shape"],
            "dtype": manifest["dtype"],
            "scientific_results_cached": manifest["scientific_results_cached"],
        },
        "synthetic_expectation_result": {
            "status": expectation.get("status"),
            "failed_checks": expectation.get("failed_checks"),
            "checks": expectation.get("checks"),
            "experiment_extraction_id": expectation.get("experiment_extraction_id"),
            "analysis_id": expectation.get("analysis_id"),
            "report_id": expectation.get("report_id"),
        },
        "reuse_verification": reuse,
        "artifact_inventory": {
            "run_count": len(run_evidence),
            "run_extraction_count": sum(
                bool(item["run_extraction"].get("extraction_id"))
                for item in run_evidence
            ),
            "run_feature_count": len(features),
            "sealed_bundle_count": sum(
                bool(item["bundle_revision"].get("bundle_seal_digest"))
                for item in run_evidence
            ),
        },
        "checks": checks,
        "failed_checks": failed,
        "status": "pass" if not failed else "fail",
    }


def _workspace_artifact(root: Path, value: object, label: str) -> Path:
    raw = str(value or "")
    if not raw:
        raise ValueError(f"Milestone {label} path is missing")
    selected = Path(raw)
    if not selected.is_absolute():
        selected = root / selected
    selected = selected.resolve(strict=False)
    if selected != root and root not in selected.parents:
        raise ValueError(f"Milestone {label} escapes its workspace")
    return selected


def _verify_retained_milestone_report(
    path: Path,
    *,
    expected_report_id: object,
) -> dict:
    """Verify current reports normally and one retained milestone format locally.

    The fallback is deliberately confined to read-only Tier-4 evidence.  It is
    not imported by the report service and cannot publish, repair, or select a
    historical report.
    """

    try:
        return verify_ordinary_report(
            path,
            expected_report_id=expected_report_id,
        )["manifest"]
    except ReportError:
        manifest_path = path / "report_manifest.json"
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        config = manifest.get("report_configuration") or {}
        renderer = manifest.get("renderer") or {}
        if (
            config.get("report_config_id") != "experiment1_report_v1"
            or renderer.get("renderer_id")
            != "phase7c_builtin_multiformat_renderer.v1"
        ):
            raise
        report_id = str(expected_report_id or "")
        if (
            not report_id
            or path.name != report_id
            or manifest.get("report_id") != report_id
            or manifest.get("execution_status") != "complete"
            or manifest.get("errors")
        ):
            raise ValueError("Retained milestone report identity is invalid")
        for item in manifest.get("output_files") or []:
            relative = Path(str(item.get("relative_path") or ""))
            candidate = (path / relative).resolve(strict=True)
            if (
                relative.is_absolute()
                or candidate == path
                or path not in candidate.parents
                or not candidate.is_file()
            ):
                raise ValueError(
                    "Retained milestone report output is missing or escapes its root"
                )
        return manifest


def _ordinary_run_projection(item: dict) -> dict:
    extraction = item.get("run_extraction") or {}
    feature = item.get("run_features") or {}
    finalization = item.get("finalization") or {}
    acquisition = item.get("acquisition") or {}
    return {
        "run_number": int(item.get("run_number") or 0),
        "run_id": item.get("run_id"),
        "attempt_id": item.get("attempt_id"),
        "campaign_context": item.get("campaign_context"),
        "allocation_slot_entry_digest": item.get("allocation_slot_entry_digest"),
        "reversal_pair_id": item.get("reversal_pair_id"),
        "condition_sequence": item.get("condition_sequence"),
        "epoch_count": item.get("epoch_count"),
        "sample_contract_verification": item.get("sample_contract_verification"),
        "synthetic_source": _stable_fields(
            item.get("synthetic_source") or {},
            ("synthetic_source_id", "policy_id"),
        ),
        "ordinary_acquisition": {
            "ordinary_acquisition_id": finalization.get("ordinary_acquisition_id")
            or acquisition.get("ordinary_acquisition_id"),
        },
        "ordinary_finalization": {
            "verification_status": finalization.get("verification_status"),
        },
        "run_extraction": _stable_fields(
            extraction,
            (
                "extraction_id",
                "run_id",
                "attempt_id",
                "extraction_config_id",
                "scientific_purpose",
                "outcome",
            ),
        ),
        "run_feature": _stable_fields(
            feature,
            (
                "run_feature_id",
                "run_id",
                "attempt_id",
                "feature_config_id",
                "outcome",
            ),
        ),
        "scientific_authority": item.get("scientific_authority"),
        "production_eligible": item.get("production_eligible"),
        "technical_validation_eligible": item.get(
            "technical_validation_eligible"
        ),
        "formal_slot_effect": item.get("formal_slot_effect"),
    }


def _ordinary_run_authority_verified(runs: list[dict], context_id: object) -> bool:
    expected_sample_contract = {
        "status": "pass",
        "epochs_verified": 96,
        "samples_per_epoch": {"wireless": 1250, "sd": 2500},
    }
    if len(runs) != 24:
        return False
    for number, item in enumerate(runs, 1):
        extraction = item["run_extraction"]
        feature = item["run_feature"]
        run_id = f"run_{number:03d}"
        attempt_id = item.get("attempt_id")
        if (
            item.get("run_number") != number
            or item.get("run_id") != run_id
            or not isinstance(attempt_id, str)
            or not attempt_id
            or item.get("campaign_context") != context_id
            or not item.get("allocation_slot_entry_digest")
            or not item.get("reversal_pair_id")
            or not isinstance(item.get("condition_sequence"), list)
            or len(item["condition_sequence"]) != 96
            or item.get("epoch_count") != 96
            or item.get("sample_contract_verification")
            != expected_sample_contract
            or not item["synthetic_source"].get("synthetic_source_id")
            or not item["synthetic_source"].get("policy_id")
            or not item["ordinary_acquisition"].get(
                "ordinary_acquisition_id"
            )
            or item["ordinary_finalization"].get("verification_status")
            != "ordinary_run_manifest_and_raw_inventory_verified"
            or extraction.get("run_id") != run_id
            or extraction.get("attempt_id") != attempt_id
            or not extraction.get("extraction_id")
            or not extraction.get("extraction_config_id")
            or extraction.get("scientific_purpose") != "PIPELINE_TEST"
            or feature.get("run_id") != run_id
            or feature.get("attempt_id") != attempt_id
            or not feature.get("run_feature_id")
            or not feature.get("feature_config_id")
            or item.get("scientific_authority") is not False
            or item.get("production_eligible") is not False
            or item.get("technical_validation_eligible") is not False
            or item.get("formal_slot_effect") != "none"
        ):
            return False
    return True


def _ordinary_reversal_pairs_verified(runs: list[dict]) -> bool:
    if len(runs) != 24:
        return False
    pair_ids: set[str] = set()
    for offset in range(0, 24, 2):
        first, second = runs[offset], runs[offset + 1]
        pair_id = first.get("reversal_pair_id")
        if (
            not isinstance(pair_id, str)
            or not pair_id
            or second.get("reversal_pair_id") != pair_id
            or second.get("condition_sequence")
            != list(reversed(first.get("condition_sequence") or []))
        ):
            return False
        pair_ids.add(pair_id)
    return len(pair_ids) == 12


def _ordinary_dataset_matches_runs(entries: list[dict], runs: list[dict]) -> bool:
    if len(entries) != 24 or len(runs) != 24:
        return False
    for entry, run in zip(entries, runs, strict=True):
        if any(
            (
                entry.get(field) != value
                for field, value in (
                    ("formal_run_number", run["run_number"]),
                    ("run_id", run["run_id"]),
                    ("attempt_id", run["attempt_id"]),
                    ("purpose", "PIPELINE_TEST"),
                    ("campaign_context", run["campaign_context"]),
                    (
                        "allocation_slot_entry_digest",
                        run["allocation_slot_entry_digest"],
                    ),
                    ("reversal_pair_id", run["reversal_pair_id"]),
                    ("condition_sequence", run["condition_sequence"]),
                    (
                        "extraction_id",
                        run["run_extraction"]["extraction_id"],
                    ),
                    (
                        "extraction_config_id",
                        run["run_extraction"]["extraction_config_id"],
                    ),
                    (
                        "run_feature_id",
                        run["run_feature"]["run_feature_id"],
                    ),
                    (
                        "feature_config_id",
                        run["run_feature"]["feature_config_id"],
                    ),
                )
            )
        ):
            return False
    return True


def _canonical_ordinary_milestone_evidence(
    workspace: str | Path,
    state: dict,
    schedule: dict,
) -> dict:
    """Project deterministic evidence from the current ordinary campaign."""

    root = Path(workspace).resolve(strict=False)
    result = state.get("result") or {}
    raw_runs = sorted(
        list(state.get("completed_run_results") or []),
        key=lambda row: int(row.get("run_number") or 0),
    )
    runs = [_ordinary_run_projection(item) for item in raw_runs]
    allocation_evidence = [
        _stable_fields(
            item,
            (
                "run_number",
                "allocation_slot_entry_digest",
                "reversal_pair_id",
                "condition_sequence",
            ),
        )
        for item in runs
    ]

    expectation_path = _workspace_artifact(
        root,
        result.get("expectation_report_path"),
        "expectation report",
    )
    expectation = json.loads(expectation_path.read_text(encoding="utf-8"))

    dataset_ref = result.get("experiment_dataset") or {}
    dataset_path = _workspace_artifact(
        root, dataset_ref.get("path"), "ordinary dataset"
    )
    dataset_verified = verify_experiment_dataset(
        dataset_path, data_root=root / "data"
    )
    dataset = dataset_verified["manifest"]
    dataset_entries = list(dataset_verified.get("entries") or [])

    analysis_ref = result.get("analysis") or {}
    analysis_path = _workspace_artifact(
        root, analysis_ref.get("path"), "ordinary analysis"
    )
    analysis = verify_ordinary_analysis(
        analysis_path,
        expected_analysis_id=analysis_ref.get("analysis_id"),
    )["manifest"]

    report_ref = result.get("report") or {}
    report_path = _workspace_artifact(
        root, report_ref.get("path"), "ordinary report"
    )
    report = _verify_retained_milestone_report(
        report_path,
        expected_report_id=report_ref.get("report_id"),
    )

    context_id = state.get("workspace_id")
    dataset_config = dataset.get("dataset_configuration") or {}
    analysis_config = analysis.get("analysis_configuration") or {}
    analysis_dataset = analysis.get("experiment_dataset") or {}
    analysis_source = analysis.get("source_metadata") or {}
    report_analysis = report.get("analysis") or {}
    report_config = report.get("report_configuration") or {}
    renderer = report.get("renderer") or {}
    result_features = sorted(
        list(result.get("run_features") or []),
        key=lambda row: str(row.get("run_id") or ""),
    )
    projected_features = [
        _stable_fields(
            item,
            (
                "run_feature_id",
                "run_id",
                "attempt_id",
                "feature_config_id",
                "outcome",
            ),
        )
        for item in result_features
    ]
    run_features_match = (
        len(projected_features) == len(runs) == 24
        and projected_features
        == sorted(
            [item["run_feature"] for item in runs],
            key=lambda row: str(row.get("run_id") or ""),
        )
    )
    run_authority = _ordinary_run_authority_verified(runs, context_id)
    pair_authority = _ordinary_reversal_pairs_verified(runs)
    dataset_authority = (
        dataset_ref.get("dataset_id") == dataset.get("dataset_id")
        and dataset_ref.get("scientific_purpose") == "PIPELINE_TEST"
        and dataset.get("purpose") == "PIPELINE_TEST"
        and dataset_config.get("id") == PIPELINE_TEST_DATASET_CONFIG_ID
        and dataset.get("campaign_context") == context_id
        and dataset.get("run_count") == 24
        and dataset.get("reversal_pair_count") == 12
        and dataset.get("completeness_status") == "complete_24_run_set"
        and dataset.get("scientific_authority") is False
        and dataset.get("production_eligible") is False
        and dataset.get("technical_validation_eligible") is False
        and dataset.get("main_slot_effect") == "none"
        and dataset.get("real_hardware") is False
        and dataset.get("accepted_inventory_ref") is None
        and dataset.get("dataset_statement")
        == "complete synthetic software-validation dataset; not accepted Main evidence"
        and _ordinary_dataset_matches_runs(dataset_entries, runs)
    )
    analysis_authority = (
        isinstance(analysis_ref.get("analysis_id"), str)
        and analysis_ref["analysis_id"].startswith("analysis_")
        and analysis.get("analysis_id") == analysis_ref.get("analysis_id")
        and analysis_ref.get("dataset_id") == dataset.get("dataset_id")
        and analysis_ref.get("scientific_purpose") == "PIPELINE_TEST"
        and analysis.get("purpose") == "PIPELINE_TEST"
        and analysis_dataset.get("dataset_id") == dataset.get("dataset_id")
        and isinstance(analysis_config.get("id"), str)
        and bool(analysis_config.get("id"))
        and analysis.get("execution_status") == "complete"
        and analysis_source.get("campaign_context") == context_id
        and analysis_source.get("scientific_authority") is False
        and analysis_source.get("production_eligible") is False
        and analysis_source.get("technical_validation_eligible") is False
        and analysis_source.get("main_slot_effect") == "none"
    )
    report_authority = (
        isinstance(report_ref.get("report_id"), str)
        and report_ref["report_id"].startswith("report_")
        and report.get("report_id") == report_ref.get("report_id")
        and report_ref.get("analysis_id") == analysis.get("analysis_id")
        and report_analysis.get("analysis_id") == analysis.get("analysis_id")
        and report_analysis.get("analysis_purpose") == "PIPELINE_TEST"
        and report_analysis.get("analysis_execution_status") == "complete"
        and isinstance(report_config.get("report_config_id"), str)
        and bool(report_config.get("report_config_id"))
        and isinstance(renderer.get("renderer_id"), str)
        and bool(renderer.get("renderer_id"))
        and report.get("execution_status") == "complete"
    )
    expectation_authority = (
        result.get("expectation_status") == "pass"
        and expectation.get("status") == "pass"
        and not expectation.get("failed_checks")
        and expectation.get("dataset_id") == dataset.get("dataset_id")
        and expectation.get("analysis_id") == analysis.get("analysis_id")
        and expectation.get("report_id") == report.get("report_id")
    )
    manifest = schedule["manifest"]
    checks = {
        "campaign_complete": state.get("status") == "complete",
        "profile_exact": state.get("workflow_profile")
        == "synthetic_full_campaign.v1",
        "purpose_pipeline_test": state.get("purpose") == "PIPELINE_TEST",
        "production_ineligible": state.get("production_eligibility") is False,
        "24_runs": (state.get("run_progress") or {})
        == {"completed": 24, "total": 24},
        "2304_epochs": (state.get("epoch_progress") or {})
        == {"completed": 2304, "total": 2304},
        "release_candidate_marked": (
            state.get("validation_scope")
            == "software release-candidate validation only"
            and state.get("release_candidate_validation") is True
        ),
        "frozen_24_slot_inventory": [item["run_number"] for item in runs]
        == list(range(1, 25))
        and all(item["allocation_slot_entry_digest"] for item in runs),
        "12_reversal_pairs": pair_authority,
        "ordinary_run_authority_verified": run_authority,
        "ordinary_testing_dataset_verified": dataset_authority,
        "ordinary_run_features_verified": run_features_match,
        "ordinary_analysis_verified": analysis_authority,
        "ordinary_report_verified": report_authority,
        "expectation_pass": expectation_authority,
        "ordinary_authority_chain_verified": (
            run_authority
            and dataset_authority
            and run_features_match
            and analysis_authority
            and report_authority
            and expectation_authority
        ),
        "exact_10000_schedule": schedule["schedule"].shape == (10_000, 24, 4),
        "schedule_cache_verified": schedule["outcome"]
        in {"reused_verified", "verified_read_only"},
        "scientific_results_not_cached": manifest.get(
            "scientific_results_cached"
        )
        is False,
        "technical_validation_firewall_unchanged": (
            (state.get("synthetic_authorization") or {}).get(
                "technical_validation_eligibility"
            )
            is False
            and dataset.get("technical_validation_eligible") is False
            and all(
                item["technical_validation_eligible"] is False
                for item in runs
            )
        ),
        "main_experiment_effect_none": (
            state.get("formal_slot_effect") == "none"
            and (state.get("synthetic_authorization") or {}).get(
                "formal_gate_effect"
            )
            == "none"
            and (state.get("synthetic_authorization") or {}).get(
                "main_experiment_eligibility"
            )
            is False
            and dataset.get("main_slot_effect") == "none"
        ),
    }
    failed = [key for key, passed in checks.items() if not passed]
    dataset_evidence = {
        "dataset_id": dataset.get("dataset_id"),
        "purpose": dataset.get("purpose"),
        "campaign_context": dataset.get("campaign_context"),
        "dataset_config_id": dataset_config.get("id"),
        "dataset_config_version": dataset_config.get("version"),
        "run_count": dataset.get("run_count"),
        "reversal_pair_count": dataset.get("reversal_pair_count"),
        "completeness_status": dataset.get("completeness_status"),
        "scientific_authority": dataset.get("scientific_authority"),
        "production_eligible": dataset.get("production_eligible"),
        "technical_validation_eligible": dataset.get(
            "technical_validation_eligible"
        ),
        "main_slot_effect": dataset.get("main_slot_effect"),
        "accepted_main_evidence": dataset.get("accepted_inventory_ref")
        is not None,
        "outcome": dataset_ref.get("outcome"),
    }
    analysis_evidence = {
        "analysis_id": analysis.get("analysis_id"),
        "dataset_id": analysis_dataset.get("dataset_id"),
        "purpose": analysis.get("purpose"),
        "analysis_config_id": analysis_config.get("id"),
        "analysis_config_version": analysis_config.get("version"),
        "execution_status": analysis.get("execution_status"),
        "outcome": analysis_ref.get("outcome"),
    }
    report_evidence = {
        "report_id": report.get("report_id"),
        "analysis_id": report_analysis.get("analysis_id"),
        "purpose": report_analysis.get("analysis_purpose"),
        "report_config_id": report_config.get("report_config_id"),
        "report_config_version": report_config.get("report_config_version"),
        "renderer_id": renderer.get("renderer_id"),
        "renderer_version": renderer.get("renderer_version"),
        "execution_status": report.get("execution_status"),
        "outcome": report_ref.get("outcome"),
    }
    return {
        "schema_version": "synthetic_milestone_evidence.v2",
        "evidence_shape": "ordinary_pipeline_test_campaign.v1",
        "milestone_policy": exact_milestone_permutation_policy(),
        "reduced_test_policy": reduced_test_permutation_policy(),
        "workspace_id": state.get("workspace_id"),
        "campaign_identity": {
            "workflow_profile": state.get("workflow_profile"),
            "purpose": state.get("purpose"),
            "validation_scope": state.get("validation_scope"),
            "release_candidate_validation": state.get(
                "release_candidate_validation"
            ),
            "run_progress": state.get("run_progress"),
            "epoch_progress": state.get("epoch_progress"),
            "expectation_policy_id": state.get("expectation_policy_id"),
            "expectation_policy_digest": state.get(
                "expectation_policy_digest"
            ),
            "production_eligibility": state.get("production_eligibility"),
            "formal_slot_effect": state.get("formal_slot_effect"),
        },
        "firewall_evidence": {
            "purpose": dataset.get("purpose"),
            "scientific_authority": dataset.get("scientific_authority"),
            "production_eligible": dataset.get("production_eligible"),
            "technical_validation_eligible": dataset.get(
                "technical_validation_eligible"
            ),
            "main_slot_effect": dataset.get("main_slot_effect"),
            "main_experiment_eligibility": (
                state.get("synthetic_authorization") or {}
            ).get("main_experiment_eligibility"),
            "accepted_main_evidence": dataset_evidence[
                "accepted_main_evidence"
            ],
        },
        "frozen_allocation_identity": canonical_json_sha256(
            allocation_evidence
        ),
        "frozen_allocation": allocation_evidence,
        "runs": runs,
        "experiment_dataset": dataset_evidence,
        "run_features": projected_features,
        "analysis": analysis_evidence,
        "report": report_evidence,
        "expectation_report_identities": {
            "dataset_id": expectation.get("dataset_id"),
            "analysis_id": expectation.get("analysis_id"),
            "report_id": expectation.get("report_id"),
        },
        "schedule_identity": {
            "cache_key_digest": manifest["cache_key_digest"],
            "schedule_digest": manifest["schedule_digest"],
            "shape": manifest["shape"],
            "dtype": manifest["dtype"],
            "scientific_results_cached": manifest[
                "scientific_results_cached"
            ],
        },
        "synthetic_expectation_result": {
            "status": expectation.get("status"),
            "failed_checks": expectation.get("failed_checks"),
            "checks": expectation.get("checks"),
            "dataset_id": expectation.get("dataset_id"),
            "analysis_id": expectation.get("analysis_id"),
            "report_id": expectation.get("report_id"),
        },
        "artifact_inventory": {
            "run_count": len(runs),
            "ordinary_acquisition_count": sum(
                bool(
                    item["ordinary_acquisition"].get(
                        "ordinary_acquisition_id"
                    )
                )
                for item in runs
            ),
            "run_extraction_count": sum(
                bool(item["run_extraction"].get("extraction_id"))
                for item in runs
            ),
            "run_feature_count": len(projected_features),
        },
        "checks": checks,
        "failed_checks": failed,
        "status": "pass" if not failed else "fail",
    }


def _canonical_milestone_evidence(
    workspace: str | Path,
    state: dict,
    schedule: dict,
) -> dict:
    """Dispatch current and retained historical milestone evidence by shape."""

    result = state.get("result") or {}
    if "experiment_dataset" in result:
        return _canonical_ordinary_milestone_evidence(workspace, state, schedule)
    return _canonical_historical_milestone_evidence(workspace, state, schedule)


def create_milestone_validation(workspace: str | Path, state: dict) -> dict:
    """Create/cache exact schedule evidence and return a deterministic v2 wrapper."""

    started = time.perf_counter()
    root = Path(workspace).resolve(strict=False)
    cache_root = root / "test_cache" / "permutation_schedules"
    policy = exact_milestone_permutation_policy()
    first = cached_permutation_schedule(cache_root, policy)
    second = cached_permutation_schedule(cache_root, policy)
    evidence = _canonical_milestone_evidence(root, state, second)
    relative_cache = Path(second["path"]).resolve(strict=False).relative_to(root)
    return {
        "schema_version": "synthetic_milestone_validation.v2",
        "canonical_evidence": evidence,
        "validation_digest": milestone_validation_digest(evidence),
        "metadata": {
            "elapsed_wall_time_s": round(time.perf_counter() - started, 6),
            "schedule_cache_relative_path": relative_cache.as_posix(),
            "schedule_cache_creation_outcome": first["outcome"],
            "schedule_cache_verification_outcome": second["outcome"],
        },
    }


def verify_milestone_workspace(
    workspace: str | Path,
    state: dict,
    wrapper_path: str | Path | None = None,
) -> dict:
    """Verify an existing milestone wrapper and schedule with no filesystem writes."""

    root = Path(workspace).resolve(strict=True)
    selected = Path(wrapper_path).resolve(strict=True) if wrapper_path else root / "milestone_validation.v2.json"
    if selected.parent != root:
        raise ValueError("Milestone wrapper escapes its workspace")
    wrapper = json.loads(selected.read_text(encoding="utf-8"))
    schedule = verify_cached_permutation_schedule(
        root / "test_cache" / "permutation_schedules",
        exact_milestone_permutation_policy(),
    )
    schema = wrapper.get("schema_version")
    if schema != "synthetic_milestone_validation.v2":
        raise ValueError("Milestone validation schema is unsupported")
    evidence = _canonical_milestone_evidence(root, state, schedule)
    digest = milestone_validation_digest(evidence)
    if wrapper.get("canonical_evidence") != evidence:
        raise ValueError("Milestone canonical evidence does not match workspace")
    if wrapper.get("validation_digest") != digest:
        raise ValueError("Milestone validation digest does not verify")
    return {
        "schema_version": "synthetic_milestone_read_only_verification.v1",
        "status": "pass",
        "no_write": True,
        "milestone_schema_version": schema,
        "validation_digest": digest,
        "schedule_digest": schedule["manifest"]["schedule_digest"],
    }


__all__ = [
    "TEST_TIERS",
    "create_milestone_validation",
    "milestone_validation_digest",
    "public_test_tier_catalog",
    "verify_milestone_workspace",
]
