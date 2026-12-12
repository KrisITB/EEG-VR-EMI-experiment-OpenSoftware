"""minimum-detectable-amplitude table, rendered for the report.

part 2 (c); S2 formula fix, (a)+(b); noise floor
 (operator, closes FR-03). Pure presentation:
this module fits no model, runs no test, and recomputes no gain, floor, or
amplitude. It reads the saved analysis artifact
``outputs/reporting_support/d44_noise_floor_sensitivity.v1.json`` (built after
collection by :mod:`eeg.analysis.noise_floor`), checks its own saved digest,
and formats it. A missing, unverifiable or unevaluable artifact prints
"not evaluable" with the reason in every amplitude cell -- never a silent
zero and never a gains-only figure.
"""

from __future__ import annotations

from typing import Final

from ..analysis.components import build_component_registry
from ..analysis.noise_floor import verify_noise_floor_sensitivity
from ..analysis.sensitivity_table import DETECTION_CRITERION_DB
from .formatting import format_fixed


SENSITIVITY_TABLE_CITATION_ID: Final[str] = "sensitivity-table-d44"

SENSITIVITY_TABLE_METHODS_PARAGRAPH: Final[str] = (
    "Sensitivity is qualified by the documented transfer model, not by an "
    "injected-tone measurement (D-44): the SD-card recording (250 samples per "
    "second) applies the ADS1299 sinc³ decimation filter, direct from the "
    "converter; the live stream (125 samples per second) applies the same sinc³ "
    "decimation (the Daisy board's own ADS1299 converter) plus its "
    "adjacent-sample-averaging loss on top. The table gives, per recording and "
    "component, the modelled chain gain |G(f)| (dB), the observed noise floor, "
    "and the resulting minimum detectable amplitude A_min (equation below): the "
    "electrode-referred line amplitude that would raise the ±0.5-Hz target "
    f"band's power by +{DETECTION_CRITERION_DB:.0f} dB above the observed noise "
    "floor. Per D-54 the noise floor is computed after collection, from the "
    "collected data, and no pre-experiment measurement is used: for each "
    "recording and target position it is the median power spectral density over "
    "the 1 to 4 Hz neighbourhood on either side of the target (excluding ±1 Hz), "
    "over all retained epochs of all accepted Runs with both conditions "
    "pooled, using the same Welch settings as the primary analysis, and "
    "P_floor,band is that median density times the 1 Hz target-band width. "
    "A physical positive control is listed as future work (D-44); the "
    "session-5 visibility tests are reported separately as pilots, not as "
    "this sensitivity qualification."
)

SENSITIVITY_TABLE_LIMITATIONS_CITATION: Final[str] = (
    "Sensitivity is qualified by a modelled minimum-detectable-amplitude "
    "table (Appendix A), with the noise floor computed after collection per "
    "D-54, not by a physical injected-tone measurement; a physical positive "
    "control remains future work (D-44)."
)

NOT_EVALUABLE: Final[str] = "not evaluable"
MISSING_ARTIFACT_REASON: Final[str] = (
    "no saved D-54 noise-floor artifact accompanies this analysis output"
)
MANIFEST_MISMATCH_REASON: Final[str] = "digest does not match analysis manifest"


def _fmt_db(value: object) -> str:
    if not isinstance(value, (int, float)):
        return "not available"
    return f"{format_fixed(value, 2, signed=True)} dB"


def _fmt_uv(value: object) -> str:
    if not isinstance(value, (int, float)):
        return "not available"
    return f"{value:.4g} µV"


def _fmt_psd(value: object, target: object) -> str:
    if not isinstance(value, (int, float)):
        return NOT_EVALUABLE
    at = f" (at {target:g} Hz)" if isinstance(target, (int, float)) else ""
    return f"{value:.4g} µV²/Hz{at}"


def _fmt_amplitude(cell: dict) -> str:
    value = cell.get("minimum_detectable_amplitude_uv")
    if cell.get("status") == "evaluable" and isinstance(value, (int, float)):
        return _fmt_uv(value)
    return NOT_EVALUABLE


def _matches_manifest(artifact: dict, manifest: dict | None) -> bool:
    """The artifact's digest and dataset id must equal those the analysis
    manifest recorded when it saved the artifact; a self-consistent but
    foreign or re-digested artifact fails here."""

    manifest = manifest if isinstance(manifest, dict) else {}
    block = manifest.get("d44_noise_floor")
    block = block if isinstance(block, dict) else {}
    dataset = manifest.get("experiment_dataset")
    manifest_dataset_id = dataset.get("dataset_id") if isinstance(dataset, dict) else None
    identity = artifact.get("input_identity")
    artifact_dataset_id = identity.get("dataset_id") if isinstance(identity, dict) else None
    return (
        block.get("digest") is not None
        and artifact.get("digest") == block.get("digest")
        and manifest_dataset_id is not None
        and artifact_dataset_id == manifest_dataset_id
    )


def sensitivity_rows_for_report(artifact: dict | None, manifest: dict | None = None) -> dict:
    """Render-ready table from the SAVED analysis artifact.

    Returns ``{"rows", "status", "reason", "cell_reasons", "identity",
    "digest"}``. ``rows`` always has one row per registry component (twelve).
    When the artifact is absent, fails its own digest check, or does not match
    the digest and dataset id recorded in the analysis ``manifest``, every gain,
    floor and amplitude cell reads "not evaluable" and ``reason`` says why --
    nothing gains-only is printed.
    """

    verified, reason = (
        (False, MISSING_ARTIFACT_REASON)
        if artifact is None
        else verify_noise_floor_sensitivity(artifact)
    )
    if verified and not _matches_manifest(artifact, manifest):
        verified, reason = False, MANIFEST_MISMATCH_REASON
    if not verified:
        rows = []
        for component in build_component_registry()["components"]:
            rows.append(
                {
                    "component_id": str(component["component_id"]),
                    "component_label": (
                        f"{component['active_condition_hz']} Hz, H{component['harmonic']}"
                    ),
                    "physical_frequency_hz": float(component["physical_frequency_hz"]),
                    "sd_gain_db_display": NOT_EVALUABLE,
                    "wireless_gain_db_display": NOT_EVALUABLE,
                    "sd_noise_floor_display": NOT_EVALUABLE,
                    "wireless_noise_floor_display": NOT_EVALUABLE,
                    "sd_minimum_detectable_amplitude_display": NOT_EVALUABLE,
                    "wireless_minimum_detectable_amplitude_display": NOT_EVALUABLE,
                    "status": "not_evaluable",
                }
            )
        return {
            "rows": rows,
            "status": "not_evaluable",
            "reason": reason,
            "cell_reasons": [],
            "identity": None,
            "digest": None,
        }
    rows = []
    cell_reasons = []
    region_rows: dict[str, list[dict]] = {}
    # D-149: the Fp1/Fp2 floor rows (``rows_by_region``) sit beside the unchanged whole-head
    # ``rows``; an artifact saved before D-149 has none and renders as before.
    by_region = artifact.get("rows_by_region") if isinstance(artifact.get("rows_by_region"), dict) else {}
    for row in artifact["rows"]:
        rows.append(_render_row(row, "", cell_reasons))
    if isinstance(by_region.get("fp1_fp2"), list):
        region_rows["fp1_fp2"] = [_render_row(row, "Fp1 and Fp2, ", cell_reasons) for row in by_region["fp1_fp2"]]
    result = {
        "rows": rows,
        "status": artifact["status"],
        "reason": artifact.get("reason"),
        "cell_reasons": cell_reasons,
        "identity": artifact["input_identity"],
        "digest": artifact["digest"],
        "assumptions": artifact["assumptions"],
    }
    if region_rows:
        result["region_rows"] = region_rows
        result["status_by_region"] = dict(artifact.get("status_by_region") or {})
    return result


def _render_row(row: dict, region_label: str, cell_reasons: list[str]) -> dict:
    sd = row["rails"]["sd"]
    wireless = row["rails"]["wireless"]
    for rail_label, cell in (("SD-card", sd), ("Wireless", wireless)):
        if cell["status"] != "evaluable":
            cell_reasons.append(
                f"{region_label}{row['active_condition_hz']} Hz H{row['harmonic']} "
                f"{rail_label}: {cell.get('reason') or 'no reason recorded'}"
            )
    return {
        "component_id": row["component_id"],
        "component_label": f"{row['active_condition_hz']} Hz, H{row['harmonic']}",
        "physical_frequency_hz": row["physical_frequency_hz"],
        "sd_gain_db_display": _fmt_db(sd["modelled_gain_db"]),
        "wireless_gain_db_display": _fmt_db(wireless["modelled_gain_db"]),
        "sd_noise_floor_display": _fmt_psd(
            sd["observed_noise_floor_psd_uv2_per_hz"], sd["target_hz"]
        ),
        "wireless_noise_floor_display": _fmt_psd(
            wireless["observed_noise_floor_psd_uv2_per_hz"], wireless["target_hz"]
        ),
        "sd_minimum_detectable_amplitude_display": _fmt_amplitude(sd),
        "wireless_minimum_detectable_amplitude_display": _fmt_amplitude(wireless),
        "status": row["status"],
    }


__all__ = [
    "SENSITIVITY_TABLE_CITATION_ID",
    "SENSITIVITY_TABLE_METHODS_PARAGRAPH",
    "SENSITIVITY_TABLE_LIMITATIONS_CITATION",
    "sensitivity_rows_for_report",
    "NOT_EVALUABLE",
    "MISSING_ARTIFACT_REASON",
    "MANIFEST_MISMATCH_REASON",
]
