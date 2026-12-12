"""Tier 4 small version, part (ii) (pm242 ruling 4): an 8-Run injection into saved features,
through the real ``prepare_scientific_inputs``, the real analysis publication and the
ordinary report.

    python -m eeg.testing.fp1_fp2_injection --base-workspace <synthetic Run workspace> \\
        --output local_review/fp1_fp2_injection/<new name>

BASE. One synthetic Run's saved, real feature publication and extraction (the part (i) Run
made with the fp1_fp2_only display profile), both verified by the real verifiers, read
only. Nothing is acquired.

HOW THE 8 RUNS ARE FORMED (the injection; in memory, at the feature-verification boundary,
so prepare_scientific_inputs and everything after it run unchanged):
1. The base Run already carries a 22-37 dB display effect on CH01/CH02. To make the check
   informative that effect is removed first: CH01 and CH02 of ``component_target_power_uv2``
   are replaced by the saved CH03 and CH04 values (channels that carry no display effect in
   that Run; part (i) checks every CH03-CH16 contrast within its 1.5 dB tolerance, R-a). After this step no
   channel carries a display effect.
2. Each of the 8 Runs multiplies every saved value by its own seeded log-normal epoch noise
   (sd ``EPOCH_NOISE_SD_LN`` in natural-log power) and one seeded Run gain (sd
   ``RUN_GAIN_SD_LN``), so the Runs differ as real Runs do.
3. The planted effect: +``PLANT_DB`` dB of power on CH01 and CH02 only, in the SD recording
   only, in the epochs at each H1 component's own active rate only, in every data form.
   That is the H1 family (SD) only. The same components on the wireless recording
   (family H2a.1) and every H2/H3 component carry nothing.
4. ``component_whole_head_power_db`` is recomputed from the injected channel powers.
Assumed: the 8 Runs reuse the base Run's condition order and epoch timing (allocation slots
1-8 are only labels here); the per-epoch noise model is log-normal and independent; the
spectra (epoch and Run PSDs) are NOT injected and still carry the base Run's large display
effect, so the maps, floor, MDA and spectral figures are outside the expectations.

EXPECTATIONS (fixed in code, below, before anything is analysed):
- H1 (SD), Fp1/Fp2, all 4 tests: decision ``reject_h0`` and mean difference within
  +/- ``FP_TOLERANCE_DB`` of +PLANT_DB.
- H1 (SD), whole head, all 4 tests: mean difference within +/- ``WH_TOLERANCE_DB`` of the
  diluted value predicted from the base channel powers before analysis, and below the
  Fp1/Fp2 mean difference. Its decision is reported, not required.
- H2a.1 (wireless, the same components, nothing planted), both regions, all 8 tests:
  ``fail_to_reject_h0``. (A true null: each family keeps a 5 % chance of a false rejection,
  so a fixed seed can fail this honestly; the seed is fixed and recorded.)
- The other four families are reported, not required.
- REPORT (``report_step``): the ordinary report entry point renders the analysis, and its
  outputs name the Fp1/Fp2 region results. While the report lane is still building the
  Fp1/Fp2 report, this assertion may be red; it is listed, never skipped.

WHAT THIS DOES NOT SHOW: campaign-scale acquisition; timing and markers at scale; the SD
card path at scale; storage; the 24-Run harness; real Quest 2 interference or its spatial
spread; power or false-positive rates (those are the calibration's); and that the data
were injected into saved features, not recorded.
"""

from __future__ import annotations

import argparse
import json
import math
import sys
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from unittest import mock

import numpy as np

SEED = 20261128
RUN_COUNT = 8
PLANT_DB = 3.0
EPOCH_NOISE_SD_LN = 0.25
RUN_GAIN_SD_LN = 0.10
FP_TOLERANCE_DB = 1.0
WH_TOLERANCE_DB = 0.5
PLANTED_FAMILY = "H1"
PLANTED_STREAM = "sd"
UNTARGETED_FAMILY = "H2a.1"
FEATURE_STREAM_INDEX = {"wireless": 0, "sd": 1}
FP_CHANNELS = (0, 1)
NEUTRAL_SOURCE_CHANNELS = (2, 3)
BASE_RUN_ID = "run_001"
BASE_ATTEMPT_ID = "attempt_01"
NOT_SHOWN = (
    "campaign-scale acquisition (one Run was acquired; the 8 Runs are formed from it)",
    "timing and markers at scale (all 8 Runs reuse one Run's condition order and timing)",
    "the SD card path at scale",
    "storage at campaign scale",
    "the 24-Run harness (this is 8 Runs, the decision minimum)",
    "real Quest 2 interference or its spatial spread",
    "power or false-positive rates (the calibration's job)",
    "the spectra: epoch and Run PSDs are not injected and keep the base Run's display effect,"
    " so maps, floor, MDA and spectral figures are outside the expectations",
    "that the effect was recorded: it was injected into saved features",
)


# --- base -------------------------------------------------------------------------------


def _base_paths(base_workspace: Path) -> tuple[Path, Path]:
    data = Path(base_workspace) / "data"
    features = sorted({p.parent for p in data.rglob("run_features_manifest.json")})
    extractions = sorted({p.parent for p in data.rglob("extraction_manifest.json")})
    if len(features) != 1 or len(extractions) != 1:
        raise SystemExit(
            f"expected one feature and one extraction publication under {data}, "
            f"found {len(features)} and {len(extractions)}"
        )
    return features[0], extractions[0]


def load_base(base_workspace: Path) -> dict[str, Any]:
    """The base Run, verified by the real verifiers (read only)."""

    from eeg.analysis.run_features import verify_ordinary_run_features
    from eeg.extraction.ordinary import verify_ordinary_run_extraction

    from .fp1_fp2_feature_check import recorded_profiles

    feature_root, extraction_root = _base_paths(base_workspace)
    profiles = recorded_profiles(Path(base_workspace))
    extraction = verify_ordinary_run_extraction(
        extraction_root, expected_run_id=BASE_RUN_ID, expected_attempt_id=BASE_ATTEMPT_ID,
    )
    manifest = json.loads((feature_root / "run_features_manifest.json").read_text(encoding="utf-8"))
    verified = verify_ordinary_run_features(
        feature_root, expected_run_id=BASE_RUN_ID, expected_attempt_id=BASE_ATTEMPT_ID,
        expected_config_id=(manifest.get("feature_configuration") or {}).get("id"),
    )
    return {
        "feature_root": feature_root, "extraction_root": extraction_root,
        "extraction": extraction, "verified": verified, "recorded_profiles": profiles,
    }


# --- injection --------------------------------------------------------------------------


def _component_ids() -> list[dict]:
    from eeg.analysis.components import build_component_registry

    return build_component_registry()["components"]


def _planted_component_indices() -> list[int]:
    from eeg.analysis.confirmatory_families import CONFIRMATORY_FAMILIES

    family = next(row for row in CONFIRMATORY_FAMILIES if row["family_id"] == PLANTED_FAMILY)
    ids = [row["component_id"] for row in _component_ids()]
    return [ids.index(component_id) for component_id in family["member_component_ids"]]


def neutral_base(power: np.ndarray) -> np.ndarray:
    """Step 1: CH01/CH02 replaced by the saved CH03/CH04 values (no display effect left)."""

    out = np.array(power, dtype="<f8", copy=True)
    for target, source in zip(FP_CHANNELS, NEUTRAL_SOURCE_CHANNELS):
        out[..., target] = power[..., source]
    return out


def injected_run(base_power: np.ndarray, conditions: list[int], run_number: int, *, seed: int = SEED) -> np.ndarray:
    """Steps 1-3 for one Run: neutral base, the Run's own noise, the planted effect."""

    rng = np.random.default_rng([int(seed), int(run_number)])
    power = neutral_base(base_power)
    # Each Run reassigns the base epochs to epoch positions at random (per recording and
    # component, the same for every channel and data form), so the base Run's own epoch
    # noise is not a bias shared by all 8 Runs (amendment after the first run, see the note).
    for stream_index in range(power.shape[1]):
        for component_index in range(power.shape[3]):
            order = rng.permutation(power.shape[0])
            power[:, stream_index, :, component_index, :] = power[order, stream_index, :, component_index, :]
    power = power * np.exp(rng.normal(0.0, EPOCH_NOISE_SD_LN, power.shape))
    power = power * math.exp(rng.normal(0.0, RUN_GAIN_SD_LN))
    gain = 10.0 ** (PLANT_DB / 10.0)
    components = _component_ids()
    active = np.asarray(conditions)
    stream = FEATURE_STREAM_INDEX[PLANTED_STREAM]
    for index in _planted_component_indices():
        epochs = np.flatnonzero(active == int(components[index]["active_condition_hz"]))
        for channel in FP_CHANNELS:
            power[epochs, stream, :, index, channel] *= gain
    return power


def spectra_with_run_noise(arrays: dict, run_number: int, *, seed: int = SEED) -> dict[str, np.ndarray]:
    """Step 2 for the spectra: the Run's own seeded log-normal noise only (no plant, and
    the base Run's display effect stays in them), so the 8 Runs' spectra are not identical
    copies (the spectral maps need between-Run variance)."""

    rng = np.random.default_rng([int(seed), int(run_number), 1])
    out = {}
    epoch = np.asarray(arrays["epoch_psd_uv2_per_hz"], dtype="<f8")
    out["epoch_psd_uv2_per_hz"] = epoch * np.exp(rng.normal(0.0, EPOCH_NOISE_SD_LN, epoch.shape))
    linear = np.asarray(arrays["run_psd_linear_uv2_per_hz"], dtype="<f8")
    noisy = linear * np.exp(rng.normal(0.0, EPOCH_NOISE_SD_LN / 4.0, linear.shape))
    out["run_psd_linear_uv2_per_hz"] = noisy
    base_db = np.asarray(arrays["run_psd_db"], dtype="<f8")
    with np.errstate(divide="ignore", invalid="ignore"):
        out["run_psd_db"] = np.where(noisy > 0.0, 10.0 * np.log10(noisy), base_db)
    return out


def predicted_whole_head_db(base_power: np.ndarray, conditions: list[int]) -> dict[str, float]:
    """The whole-head (16-channel linear mean) rise the plant predicts, from the neutral
    base channel powers (mean over all 96 epochs, since each Run reassigns epochs at
    random), before anything is analysed."""

    from eeg.analysis.processing import PIPELINES
    from eeg.analysis.scientific_policy import PRIMARY_PIPELINE

    neutral = neutral_base(base_power)
    gain = 10.0 ** (PLANT_DB / 10.0)
    components = _component_ids()
    stream = FEATURE_STREAM_INDEX[PLANTED_STREAM]
    pipeline = list(PIPELINES).index(PRIMARY_PIPELINE)
    out = {}
    for index in _planted_component_indices():
        channels = neutral[:, stream, pipeline, index, :].mean(axis=0)
        total = channels.sum()
        target = channels[list(FP_CHANNELS)].sum()
        out[components[index]["component_id"]] = float(10.0 * math.log10((total + (gain - 1.0) * target) / total))
    return out


@contextmanager
def injection(base: dict[str, Any], *, seed: int = SEED):
    """Feature verification returns the base Run's verified publication, relabelled per Run
    and with the injected ``component_target_power_uv2`` (the one injection point)."""

    import eeg.analysis.scientific_inputs as inputs_module

    real_verify = inputs_module.verify_ordinary_run_features
    real_time = inputs_module._time_by_epoch
    current = {"run_id": BASE_RUN_ID}
    conditions = [int(row["condition_hz"]) for row in sorted(
        base["extraction"]["epochs"], key=lambda row: int(row["sequence_index"])
    )]
    base_arrays = base["verified"]["arrays"]

    def verify(root, *, expected_run_id, **kwargs):
        verified = real_verify(
            root, expected_run_id=BASE_RUN_ID,
            **{k: v for k, v in kwargs.items() if k != "expected_attempt_id"},
            expected_attempt_id=BASE_ATTEMPT_ID,
        )
        number = int(str(expected_run_id)[-3:])
        current["run_id"] = str(expected_run_id)
        arrays = dict(verified["arrays"])
        power = injected_run(np.asarray(base_arrays["component_target_power_uv2"]), conditions, number, seed=seed)
        arrays["component_target_power_uv2"] = power
        arrays["component_whole_head_power_db"] = 10.0 * np.log10(power.mean(axis=-1))
        arrays.update(spectra_with_run_noise(verified["arrays"], number, seed=seed))
        manifest = dict(verified["manifest"])
        manifest.update(run_id=expected_run_id, allocation_slot_ref=f"experiment1.v1-run-{number:02d}")
        return {**verified, "manifest": manifest, "arrays": arrays}

    def time_by_epoch(root, source_epochs):
        # the base Run's own saved timing, relabelled with the Run being formed (it is
        # called right after that Run's verification)
        values, centered = real_time(root, source_epochs)
        prefix_old, prefix_new = f"{BASE_RUN_ID}:", f"{current['run_id']}:"

        def relabel(value):
            return prefix_new + value[len(prefix_old):] if str(value).startswith(prefix_old) else value

        values = {relabel(key): value for key, value in values.items()}
        centered = {**centered, "included_epoch_identities": [
            relabel(value) for value in centered["included_epoch_identities"]
        ]}
        return values, centered

    with mock.patch.object(inputs_module, "verify_ordinary_run_features", verify), \
            mock.patch.object(inputs_module, "_time_by_epoch", time_by_epoch):
        yield conditions


def _config_id(manifest: dict) -> str:
    return str((manifest.get("feature_configuration") or {}).get("id"))


def feature_rows(base: dict[str, Any]) -> list[dict]:
    """The 8 feature requests, as ``analyze_ordinary_experiment`` builds them."""

    from . import synthetic_report_fixture as fixture

    manifest = base["verified"]["manifest"]
    rows = []
    for number in range(1, RUN_COUNT + 1):
        run_id = f"run_{number:03d}"
        rows.append({
            "run_feature_id": f"{manifest.get('run_feature_id', 'base')}_inj{number:02d}",
            "path": base["feature_root"],
            "manifest": {**manifest, "run_id": run_id, "attempt_id": BASE_ATTEMPT_ID,
                         "allocation_slot_ref": f"experiment1.v1-run-{number:02d}"},
            "source_epochs": base["extraction"]["epochs"],
            "source_extraction": base["extraction"],
            # where the report-authority writer saves this Run's feature manifest
            "feature_manifest_ref": (
                f"experiment1/pipeline_test/{fixture.CAMPAIGN_CONTEXT}/{run_id}/{BASE_ATTEMPT_ID}/"
                f"derived/run_features/{_config_id(manifest)}/run_features_manifest.json"
            ),
        })
    return rows


# --- analysis and report ------------------------------------------------------------------


def _dataset(data_root: Path, inputs: dict, *, seed: int = SEED) -> dict:
    from eeg.extraction.dataset import EXPERIMENT_DATASET_FILENAME

    from . import synthetic_report_fixture as fixture

    _, allocation_runs = fixture._allocation()
    dataset = fixture._write_report_authority_inputs(
        data_root, inputs, allocation_runs[:RUN_COUNT], np.random.default_rng(int(seed) + 1),
    )
    # The report reads each Run's feature manifest at the path its authority names (the
    # real feature configuration id); the fixture writer saves it under its own id.
    import shutil

    for authority in inputs["ordered_authority"]:
        runs = data_root / "experiment1" / "pipeline_test" / fixture.CAMPAIGN_CONTEXT / authority["run_id"] / authority["attempt_id"] / "derived" / "run_features"
        target = runs / authority["feature_config_id"]
        if not target.exists():
            shutil.copytree(runs / fixture.FEATURE_CONFIG_ID, target)
            manifest_path = target / "run_features_manifest.json"
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            manifest["feature_configuration"] = {**manifest["feature_configuration"], "id": authority["feature_config_id"]}
            fixture._json_write(manifest_path, manifest)
    mains_path = data_root / "derived" / "experiment1" / "datasets" / fixture.DATASET_ID / "mains_frequency_context.v1.json"
    fixture._json_write(mains_path, _eight_run_mains_context(json.loads(mains_path.read_text(encoding="utf-8"))))
    dataset.update(
        run_count=RUN_COUNT, reversal_pair_count=RUN_COUNT // 2,
        completeness_status=f"complete_{RUN_COUNT}_run_set",
        tier4_injection={
            "scope": "Tier 4 small check part (ii): injection into saved features",
            "seed": int(seed), "plant_db": PLANT_DB, "planted_family": PLANTED_FAMILY,
        },
    )
    fixture._json_write(
        data_root / "derived" / "experiment1" / "datasets" / fixture.DATASET_ID / EXPERIMENT_DATASET_FILENAME,
        dataset,
    )
    return dataset


def _eight_run_mains_context(context: dict) -> dict:
    """The borrowed fixture writer builds the mains context for the first RUN_COUNT
    allocation Runs but labels it 24-Run; state the true accepted count (8)."""

    out = dict(context)
    out["accepted_run_count"] = RUN_COUNT
    plot = dict(out.get("plot_data") or {})
    if plot:
        plot["accepted_run_count"] = RUN_COUNT
        out["plot_data"] = plot
    if len(out.get("runs") or []) != RUN_COUNT or len(plot.get("runs") or []) != RUN_COUNT:
        raise ValueError("mains context does not hold exactly the 8 Runs")
    return out


def run_analysis(base: dict[str, Any], data_root: Path, *, seed: int = SEED) -> tuple[Any, dict, list[int]]:
    from eeg.analysis.scientific_inputs import prepare_scientific_inputs
    from eeg.analysis.scientific_service import _write_ordinary_analysis

    from .synthetic_report_fixture import ANALYSIS_CONFIG_ID

    with injection(base, seed=seed) as conditions:
        inputs = prepare_scientific_inputs(feature_rows(base), run_count=RUN_COUNT)
    dataset = _dataset(data_root, inputs, seed=seed)
    analysis = _write_ordinary_analysis(
        inputs=inputs, dataset=dataset, data_root=data_root,
        analysis_config_id=ANALYSIS_CONFIG_ID, progress=None, repeats_analysis_id=None,
        include_publication_visualizations=False, permutation_count=256,
    )
    return analysis, inputs, conditions


def _deciding_form(confirmatory: dict) -> tuple[str, dict]:
    forms = confirmatory.get("by_form") or {}
    for form_id, result in forms.items():
        if result.get("role") == "deciding":
            return form_id, result
    raise AssertionError(f"no deciding data form in {sorted(forms)}")


def evaluate(confirmatory: dict, predicted_wh: dict[str, float]) -> dict[str, Any]:
    form_id, result = _deciding_form(confirmatory)
    families, tests = result["families"], result["tests"]
    rows, failures = [], []
    for family_id in (PLANTED_FAMILY, UNTARGETED_FAMILY):
        decisions = families[family_id]["decisions"]
        for test_id in families[family_id]["member_test_ids"]:
            test = tests[family_id][test_id]
            component_id, region = test["component_id"], test["region_id"]
            mean = test.get("mean_difference_db")
            row = {
                "family": family_id, "test_id": test_id, "region": region,
                "mean_difference_db": mean, "p": test.get("p_value"),
                "holm_p": families[family_id]["adjusted_p_values"].get(test_id),
                "decision": decisions.get(test_id),
            }
            if family_id == PLANTED_FAMILY and region == "fp1_fp2":
                row["expected"] = f"reject_h0, {PLANT_DB:+.2f} +/- {FP_TOLERANCE_DB} dB"
                ok = row["decision"] == "reject_h0" and mean is not None and abs(mean - PLANT_DB) <= FP_TOLERANCE_DB
            elif family_id == PLANTED_FAMILY:
                fp_mean = tests[family_id][test_id.replace("@whole_head", "@fp1_fp2")].get("mean_difference_db")
                target = predicted_wh[component_id]
                row["expected"] = f"{target:+.2f} +/- {WH_TOLERANCE_DB} dB, below Fp1/Fp2 (decision reported)"
                ok = mean is not None and abs(mean - target) <= WH_TOLERANCE_DB and fp_mean is not None and mean < fp_mean
            else:
                row["expected"] = "fail_to_reject_h0"
                ok = row["decision"] == "fail_to_reject_h0"
            row["met"] = bool(ok)
            if not ok:
                failures.append(f"{family_id} {test_id}: expected {row['expected']}, got {row['decision']} {mean}")
            rows.append(row)
    others = {
        family_id: sorted(k for k, v in family["decisions"].items() if v == "reject_h0")
        for family_id, family in families.items()
        if family_id not in (PLANTED_FAMILY, UNTARGETED_FAMILY)
    }
    return {"form_id": form_id, "rows": rows, "failures": failures, "passed": not failures,
            "other_families_rejected_tests_reported_not_required": others}


def report_step(analysis_id: str, data_root: Path) -> dict[str, Any]:
    """REPORT STEP (expected red while the report lane builds the Fp1/Fp2 report): render
    through the ordinary report entry point and assert the Fp1/Fp2 results appear."""

    from eeg.reports import OrdinaryReportConfig, generate_ordinary_report

    try:
        report = generate_ordinary_report(analysis_id, OrdinaryReportConfig(data_root=data_root))
    except Exception as exc:  # reported, never hidden
        return {"rendered": False, "error": f"{type(exc).__name__}: {exc}", "fp1_fp2_shown": False}
    root = Path(report.path)
    shown = {}
    for name in ("report.md", "report.html", "report_summary.v4.json"):
        path = root / name
        text = path.read_text(encoding="utf-8") if path.is_file() else ""
        shown[name] = any(token in text for token in ("fp1_fp2", "Fp1/Fp2", "Fp1 and Fp2"))
    from eeg.reports.calibration_figures import PENDING_ACROSS_FAMILY, calibration_pending

    markdown = (root / "report.md").read_text(encoding="utf-8") if (root / "report.md").is_file() else ""
    pending_phrases = (PENDING_ACROSS_FAMILY, "those figures are pending")
    calibration = {
        "calibration_pending_in_code": calibration_pending(),
        "pending_shown_in_report_md": any(phrase in markdown for phrase in pending_phrases),
    }
    return {"rendered": True, "report_path": str(root), "fp1_fp2_shown_by_file": shown,
            "fp1_fp2_shown": all(shown.values()), "calibration": calibration,
            "calibration_shown_as_pending": calibration["pending_shown_in_report_md"]
            if calibration["calibration_pending_in_code"] else None}


def run(base_workspace: Path, output: Path, *, seed: int = SEED) -> dict[str, Any]:
    from .synthetic_report_fixture import PRIVATE_WORKSPACE_DIRECTORY, _safe_output_root

    started = time.perf_counter()
    root = _safe_output_root(output)  # under local_review/, new, never the live data
    root.mkdir(parents=True, exist_ok=False)
    base = load_base(Path(base_workspace))
    conditions = [int(row["condition_hz"]) for row in sorted(
        base["extraction"]["epochs"], key=lambda row: int(row["sequence_index"]))]
    predicted = predicted_whole_head_db(np.asarray(base["verified"]["arrays"]["component_target_power_uv2"]), conditions)
    data_root = root / PRIVATE_WORKSPACE_DIRECTORY
    analysis, _inputs, _ = run_analysis(base, data_root, seed=seed)
    confirmatory = json.loads(
        (Path(analysis.path) / "outputs" / "multiplicity" / "confirmatory_families.v4.json").read_text(encoding="utf-8")
    )
    result = evaluate(confirmatory, predicted)
    report = report_step(analysis.analysis_id, data_root)
    summary = {
        "schema_version": "experiment1_tier4_fp1_fp2_injection.v1",
        "base_feature_publication": str(base["feature_root"]),
        "base_recorded_profiles": base["recorded_profiles"],
        "parameters": {"seed": int(seed), "runs": RUN_COUNT, "plant_db": PLANT_DB,
                       "epoch_noise_sd_ln": EPOCH_NOISE_SD_LN, "run_gain_sd_ln": RUN_GAIN_SD_LN,
                       "planted": f"{PLANTED_FAMILY} ({PLANTED_STREAM}), CH01/CH02, active-rate epochs"},
        "predicted_whole_head_db": predicted,
        "analysis_path": str(analysis.path),
        **result,
        "report": report,
        "red_items": (
            ([] if report["fp1_fp2_shown"] else ["report_step: Fp1/Fp2 results not shown by the report"])
            + ([] if report.get("calibration_shown_as_pending") is not False
               else ["report_step: calibration figures pending in code but not shown as pending"])
        ),
        "not_shown": list(NOT_SHOWN),
        "injected_into_saved_features": True,
        "elapsed_s": round(time.perf_counter() - started, 1),
    }
    (root / "tier4_injection_summary.json").write_text(json.dumps(summary, indent=1, sort_keys=True), encoding="utf-8")
    return summary


def _table(summary: dict) -> str:
    lines = [f"form {summary['form_id']}", "family  test                         mean dB   holm p   decision            met  expected"]
    for row in summary["rows"]:
        mean = row["mean_difference_db"]
        hp = row["holm_p"]
        lines.append(
            f"{row['family']:<7} {row['test_id']:<28} {mean if mean is None else f'{mean:+7.2f}':>7}  "
            f"{'-' if hp is None else f'{hp:.4f}':>7}   {str(row['decision']):<19} {'yes' if row['met'] else 'NO ':<4} {row['expected']}"
        )
    return "\n".join(lines)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m eeg.testing.fp1_fp2_injection")
    parser.add_argument("--base-workspace", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--seed", type=int, default=SEED)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    summary = run(args.base_workspace, args.output, seed=args.seed)
    print(_table(summary))
    print("report:", json.dumps(summary["report"], sort_keys=True))
    print("red items:", summary["red_items"])
    print("NOT SHOWN:\n- " + "\n- ".join(summary["not_shown"]))
    print("INJECTED INTO SAVED FEATURES; NOT RECORDED DATA")
    print("EXPECTATIONS:", "PASS" if summary["passed"] else "FAIL " + json.dumps(summary["failures"]))
    return 0 if summary["passed"] else 1


if __name__ == "__main__":
    sys.exit(main())
