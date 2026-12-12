"""Mandatory purpose marking selection and placement contracts."""

from __future__ import annotations

from .contracts import ORDINARY_REPORT_POLICY_ID, ReportError
from .policies import policy_artifact_name, report_policy


PURPOSE_MARKING = {
    "PIPELINE_TEST": "pipeline_test_non_scientific_v1",
}
TECHNICAL_VALIDATION_MARKING = "pipeline_test_technical_validation_d84_v1"
MANDATORY_PLACEMENTS = {
    "html": ["top_level_banner", "cover", "print_fixed_header"],
    "markdown": ["title_page_warning"],
    "tex": ["title_page_warning", "repeated_page_header"],
    "browser": ["outside_iframe", "inside_report"],
}

TEX_MARKING_COMMENT_PREFIX = "% REPORT-MARKING:"


def tex_marking_comment(
    directive_id: str,
    placement: str,
    *,
    section_id: str | None = None,
) -> str:
    """Return the stable TeX semantic marker for one required placement."""
    if placement in {"cover", "header"}:
        if section_id is not None:
            raise ValueError("TeX cover/header marking cannot have a section identity")
        identity = placement.upper()
    else:
        raise ValueError(f"Unknown TeX marking placement: {placement}")
    return f"{TEX_MARKING_COMMENT_PREFIX}{directive_id}:{identity}"


def technical_validation_variant(dataset_manifest: dict | None) -> dict | None:
    """the marking variant for a dataset built from a technical-validation campaign.

    Read from the saved dataset manifest only; ``None`` for every other dataset (synthetic
    runs keep their stamp).
    """

    manifest = dataset_manifest if isinstance(dataset_manifest, dict) else {}
    mode = manifest.get("pipeline_test_mode")
    if (
        isinstance(mode, dict)
        and manifest.get("purpose") == "PIPELINE_TEST"
        and manifest.get("source_type") == "technical_validation_campaign"
        and mode.get("mode") == "PIPELINE_TEST"
        and mode.get("decision") == "D-84"
    ):
        statement = mode.get("headset_placement_statement")
        return {
            "placement_statement": str(statement or "Headset placement (D-84): not recorded.")
        }
    return None


def d84_outcome_counts(dataset_manifest: dict | None) -> dict | None:
    """only: counts of counted slots by QC outcome, from the saved mode record.

    ``None`` for every other dataset, so other output never changes.
    """

    if technical_validation_variant(dataset_manifest) is None:
        return None
    rows = [
        row for row in (dataset_manifest["pipeline_test_mode"].get("slot_attempts") or [])
        if isinstance(row, dict)
    ]
    accepted = sum(1 for row in rows if row.get("qc_outcome") == "accepted")
    failed = sum(1 for row in rows if row.get("qc_outcome") == "failed QC")
    return {"counted": len(rows), "accepted": accepted, "failed_qc": failed,
            "no_verdict": len(rows) - accepted - failed}


def resolve_markings(
    scientific_purpose: str,
    required: list[str],
    report_policy_id: str = ORDINARY_REPORT_POLICY_ID,
    variant: dict | None = None,
) -> list[dict]:
    required = list(required or [])
    policy = report_policy(report_policy_id)["marking_policy"]
    if len(required) != len(set(required)):
        raise ReportError("mandatory_marking_conflict", "Duplicate mandatory report marking directives")
    unknown = [item for item in required if item not in policy or item == "policy_id"]
    if unknown:
        raise ReportError("unknown_mandatory_marking", "Unknown mandatory report marking", details={"directives": unknown})
    expected = PURPOSE_MARKING.get(scientific_purpose)
    if expected and required != [expected]:
        raise ReportError("mandatory_marking_missing", f"{scientific_purpose} requires exactly {expected}")
    if not expected and required:
        raise ReportError("mandatory_marking_conflict", "Purpose and mandatory marking directives disagree")
    if variant is not None and expected and required == [expected]:
        # same purpose, technical-validation wording + one placement line.
        statement = str(variant["placement_statement"])
        entry = policy[TECHNICAL_VALIDATION_MARKING]
        return [
            {
                "directive_id": TECHNICAL_VALIDATION_MARKING,
                **entry,
                "full_text": entry["full_text"] + "\n\n" + statement,
                "placement_statement": statement,
                "verified_placement_records": MANDATORY_PLACEMENTS,
                "policy_source": {
                    "source_artifact_key": policy_artifact_name(report_policy_id),
                    "source_field_or_json_pointer": f"/marking_policy/{TECHNICAL_VALIDATION_MARKING}",
                },
            }
        ]
    return [
        {
            "directive_id": directive,
            **policy[directive],
            "verified_placement_records": MANDATORY_PLACEMENTS,
            "policy_source": {
                "source_artifact_key": policy_artifact_name(report_policy_id),
                "source_field_or_json_pointer": f"/marking_policy/{directive}",
            },
        }
        for directive in required
    ]
