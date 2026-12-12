"""PM brief pm132 item 4: the Analysis page's path for a completed technical-validation campaign.

Two pure functions over a data root:

* :func:`list_eligible_campaigns` -- every technical-validation campaign found on disk under
  ``experiment1/technical_validation/<context>/`` (campaign ids read from the attempt manifests), whether
  it can be analysed now (the same read-only D-84 gate every pipeline-test stage passes first), its
  counted attempt per slot, its campaign-scoped attempt counts (S1), whether its one-way
  "analysis started" marker exists, and the pipeline-test datasets already built for it. Read-only:
  it writes nothing anywhere.
* :func:`build_dataset` -- the campaign's PIPELINE_TEST dataset through the SAME stage services Main's
  pipeline uses (:class:`eeg.pipeline_stages.IndependentPipelineStages`: ``extract_run`` x N,
  ``build_run_features`` x N, ``build_experiment_extraction``), each stage reading the previous stage's
  durable output from disk. Existing derived outputs are reused by the stage services themselves. It
  never runs the analysis or the report and never writes the analysis-started marker: Analyse and
  Report go through the existing provenance routes unchanged, and the first analysis writes the marker
  (``eeg.tv_rerecord.analysis_gate``).

Only the dataset builder differs from Main by purpose (pipeline test, the campaign's planned Run count,
stamped PIPELINE_TEST, D-84). No threshold, QC rule or analysis method is defined here.
"""

from __future__ import annotations

import json
import re
import time
from pathlib import Path
from typing import Any, Callable, Optional

from eeg.extraction import ExtractionError
from eeg.extraction.dataset import (
    EXPERIMENT_DATASET_FILENAME,
    PIPELINE_TEST_DATASET_CONFIG_ID,
    TV_DATASET_SOURCE_TYPE,
    _pipeline_test_attempt_counts,
)
from eeg.extraction.ordinary import ORDINARY_EXTRACTION_FILENAME
from eeg.extraction.tv_source import gate_technical_validation_campaign
from eeg.run_count import pair_count, study_run_count

SCHEMA_VERSION = "tv_analysis_campaigns.v1"
TV_SOURCE = "technical_validation"
EXTRACTION_CONFIG_ID = "experiment1_continuous_primary_v2"
FEATURE_CONFIG_ID = "experiment1_continuous_full_10s_features_v3"
DATASET_CONFIG_ID = PIPELINE_TEST_DATASET_CONFIG_ID
CAMPAIGN_ID_PATTERN = re.compile(r"^[0-9a-f]{32}$")
_SAFE_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_STILL_RECORDING = frozenset({"running", "stopping"})
_STILL_OPEN = frozenset({"paused"})

ProgressCallback = Callable[[dict], None]


class TvAnalysisRefused(RuntimeError):
    """A refused (``blocked``) or failed step; nothing is published as a dataset."""

    def __init__(
        self, message: str, *, stage: str, reason_code: str, campaign_id: Optional[str],
        slot: Optional[int] = None, status: str = "blocked", status_code: int = 409,
    ) -> None:
        super().__init__(message)
        self.stage = stage
        self.reason_code = reason_code
        self.campaign_id = campaign_id
        self.slot = slot
        self.status = status
        self.status_code = status_code

    def to_dict(self) -> dict:
        return {
            "status": self.status, "stage": self.stage, "slot": self.slot,
            "reason_code": self.reason_code, "message": str(self), "campaign_id": self.campaign_id,
        }


# ------------------------------------------------------------------------------------------- reading


def _read_json(path: Path) -> Optional[dict]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return value if isinstance(value, dict) else None


def _tv_root(data_root: str | Path) -> Path:
    return Path(data_root) / "experiment1" / TV_SOURCE


def _discover(data_root: str | Path) -> list[tuple[str, str, str]]:
    """``(context_id, campaign_id, newest started_at)`` for every campaign with an attempt on disk,
    newest campaign first. An unreadable manifest names no campaign and is skipped here (the gate then
    reports its slot as unreadable for the campaigns of that context)."""

    from eeg.tv_rerecord import _manifest_campaign_id

    root = _tv_root(data_root)
    found: dict[tuple[str, str], str] = {}
    if not root.is_dir():
        return []
    for context_dir in sorted(root.iterdir()):
        if not context_dir.is_dir() or not _SAFE_NAME.match(context_dir.name):
            continue
        for manifest_path in sorted(context_dir.glob("run_*/attempt_*/run_manifest.json")):
            manifest = _read_json(manifest_path)
            if manifest is None:
                continue
            campaign_id = _manifest_campaign_id(manifest)
            if not campaign_id:
                continue
            started = str((manifest.get("operational_metadata") or {}).get("started_at") or "")
            key = (context_dir.name, campaign_id)
            found[key] = max(found.get(key, ""), started)
    ordered = sorted(found.items(), key=lambda item: (item[1], item[0][1]), reverse=True)
    return [(context, campaign, started) for (context, campaign), started in ordered]


def _campaign_state(data_root: str | Path) -> dict:
    from eeg.campaign import CAMPAIGN_STATE_FILENAME

    return _read_json(Path(data_root) / CAMPAIGN_STATE_FILENAME) or {}


def _datasets_for(data_root: str | Path, campaign_id: str, *, will_close: bool) -> list[dict]:
    """The pipeline-test datasets already built for this campaign, newest first (manifests read only)."""

    root = Path(data_root) / "derived" / "experiment1" / "datasets"
    rows = []
    for manifest_path in sorted(root.glob(f"dataset_*/{EXPERIMENT_DATASET_FILENAME}")) if root.is_dir() else []:
        manifest = _read_json(manifest_path)
        if (
            manifest is None
            or manifest.get("purpose") != "PIPELINE_TEST"
            or manifest.get("source_type") != TV_DATASET_SOURCE_TYPE
            or (manifest.get("pipeline_test_mode") or {}).get("campaign_id") != campaign_id
        ):
            continue
        rows.append(_dataset_row(manifest, manifest_path.parent, will_close=will_close))
    return sorted(rows, key=lambda row: (str(row["created_at"] or ""), row["dataset_id"]), reverse=True)


def _dataset_row(manifest: dict, path: Path, *, will_close: bool) -> dict:
    return {
        "dataset_id": manifest.get("dataset_id") or path.name,
        "path": str(path),
        "created_at": manifest.get("created_at"),
        "campaign_id": (manifest.get("pipeline_test_mode") or {}).get("campaign_id"),
        "context_id": manifest.get("campaign_context"),
        "run_count": manifest.get("run_count"),
        "dataset_config_id": (manifest.get("dataset_configuration") or {}).get("id"),
        "counts": {
            "attempted": manifest.get("attempted_count"),
            "repeated": manifest.get("repeated_attempt_count"),
            "not_used": manifest.get("excluded_count"),
        },
        # the first statistical analysis of any of this campaign's datasets ends re-recording for good
        "analysis_will_close_rerecording": will_close,
    }


def _planned_run_count(data_root: str | Path, campaign_id: str, datasets: list[dict]) -> Optional[int]:
    """The campaign's planned Run count: ``campaign_state.json`` while it is this campaign's, else the one
    recorded in the newest dataset already built for it; ``None`` when neither records it (never guessed
    from the slots on disk: a stopped campaign must not pass for a complete shorter one)."""

    from eeg.campaign import recorded_run_count

    recorded = recorded_run_count(data_root, campaign_id)
    if recorded is not None:
        return recorded
    for row in datasets:
        count = row.get("run_count")
        if isinstance(count, int) and not isinstance(count, bool):
            return count
    return None


def _set_aside(data_root: str | Path, campaign_id: str) -> list[dict]:
    from eeg.extraction.library import campaign_attempt_selection

    try:
        marks = campaign_attempt_selection(data_root, campaign_id)
    except Exception:  # noqa: BLE001 - no selection can be read: nothing is shown as set aside
        return []
    return [
        {"run_id": run_id, "attempt_id": attempt_id, "reason_code": mark.get("reason_code"), "reason": mark.get("reason")}
        for (run_id, attempt_id), mark in sorted(marks.items())
        if mark.get("selection") == "set_aside"
    ]


def _refusal_for_state(state: dict, campaign_id: str) -> Optional[tuple[str, str]]:
    """The current campaign's own state, when it is this campaign: still recording, still open, or a pair
    waiting to be re-recorded."""

    if state.get("campaign_id") != campaign_id:
        return None
    if state.get("rerecord_slots"):
        slots = ", ".join(str(slot) for slot in state["rerecord_slots"])
        return (
            "pair_rerecord_pending",
            f"A pair is waiting to be recorded again (Runs {slots}). The campaign can be analysed once it is recorded.",
        )
    current = str(state.get("state") or "")
    if current in _STILL_RECORDING:
        return (
            "campaign_still_recording",
            f"The campaign is still recording (state: {current}). It can be analysed when it is complete.",
        )
    if current in _STILL_OPEN:
        return (
            "campaign_still_open",
            f"The campaign is {current} and may still record Runs. It can be analysed when it is complete.",
        )
    return None


def _evaluate(data_root: str | Path, context_id: str, campaign_id: str) -> tuple[dict, Optional[dict]]:
    """``(listing row, gate result or None)`` for one campaign. Never raises: a broken campaign is
    reported as not eligible with the reason."""

    from eeg.tv_rerecord import guard_for

    started = guard_for(data_root, context_id, campaign_id).started()
    datasets = _datasets_for(data_root, campaign_id, will_close=not started)
    run_count = _planned_run_count(data_root, campaign_id, datasets)
    gate: dict = {"passed": False, "reason_code": None, "message": None}
    gated = None
    refusal = _refusal_for_state(_campaign_state(data_root), campaign_id)
    if refusal is None and run_count is None:
        refusal = (
            "planned_run_count_unknown",
            "The campaign's planned number of Runs is no longer recorded (another campaign has started since "
            "and no dataset of this campaign records it), so it cannot be checked for completeness.",
        )
    if refusal is None:
        try:
            gated = gate_technical_validation_campaign(data_root, context_id, campaign_id=campaign_id, slot_count=run_count)
        except ExtractionError as exc:
            refusal = (exc.code, str(exc))
        except Exception as exc:  # noqa: BLE001 - one broken campaign never breaks the listing
            refusal = ("campaign_unreadable", f"The campaign's records could not be read: {exc}")
    if refusal is None:
        gate = {"passed": True, "reason_code": None, "message": None}
    else:
        gate["reason_code"], gate["message"] = refusal
    counted = []
    if gated is not None:
        for slot, entry in sorted(gated["assessment"]["accepted_by_slot"].items()):
            counted.append({
                "slot": int(slot), "run_id": f"run_{int(slot):03d}",
                "attempt_id": entry["attempt_id"], "disposition": entry.get("disposition"),
            })
    try:
        counts = _pipeline_test_attempt_counts(
            data_root, context_id, len(counted), source_tree=TV_SOURCE,
            run_count=run_count or study_run_count(), campaign_id=campaign_id,
        )
    except Exception:  # noqa: BLE001
        counts = {"attempted_count": None, "repeated_attempt_count": None, "excluded_count": None}
    row = {
        "campaign_id": campaign_id,
        "context_id": context_id,
        "run_count": run_count,
        "pair_count": pair_count(run_count) if run_count else None,
        "eligible": gate["passed"],
        "gate": gate,
        "counted": counted,
        "set_aside": _set_aside(data_root, campaign_id),
        "attempted": counts["attempted_count"],
        "repeated": counts["repeated_attempt_count"],
        "not_used": counts["excluded_count"],
        "analysis_started": started,
        "analysis_will_close_rerecording": not started,
        "datasets": datasets,
    }
    return row, gated


def list_eligible_campaigns(data_root: str | Path) -> list[dict]:
    """Every technical-validation campaign on disk, newest first, with whether it can be analysed now.
    Read-only."""

    rows = []
    for context_id, campaign_id, _started in _discover(data_root):
        try:
            rows.append(_evaluate(data_root, context_id, campaign_id)[0])
        except Exception as exc:  # noqa: BLE001 - defensive: never raise for one campaign
            rows.append({
                "campaign_id": campaign_id, "context_id": context_id, "run_count": None, "pair_count": None,
                "eligible": False,
                "gate": {"passed": False, "reason_code": "campaign_unreadable", "message": str(exc)},
                "counted": [], "set_aside": [], "attempted": None, "repeated": None, "not_used": None,
                "analysis_started": False, "analysis_will_close_rerecording": True, "datasets": [],
            })
    return rows


# ------------------------------------------------------------------------------------------- building


def build_dataset(data_root: str | Path, campaign_id: str, progress: Optional[ProgressCallback] = None) -> dict:
    """Build the campaign's PIPELINE_TEST dataset through the stage services; return the dataset dict.

    Re-checks the gate first. Raises :class:`TvAnalysisRefused` at the first refused or failed step; the
    dataset is the last step and is published atomically by its own service, so a refusal publishes none
    (Run extractions and features made before the refusal are ordinary derived outputs, reused next time).
    Never runs the analysis or the report and never writes the analysis-started marker."""

    from eeg.pipeline_stages import IndependentPipelineStages
    from eeg.tv_rerecord import guard_for

    campaign_id = str(campaign_id)
    contexts = sorted({context for context, campaign, _ in _discover(data_root) if campaign == campaign_id})
    if not contexts:
        raise TvAnalysisRefused(
            f"No technical-validation campaign {campaign_id} was found.",
            stage="gate", reason_code="campaign_not_found", campaign_id=campaign_id, status_code=404,
        )
    if len(contexts) > 1:
        raise TvAnalysisRefused(
            f"Campaign {campaign_id} has Runs in more than one campaign folder ({', '.join(contexts)}).",
            stage="gate", reason_code="campaign_context_ambiguous", campaign_id=campaign_id,
        )
    context_id = contexts[0]
    row, gated = _evaluate(data_root, context_id, campaign_id)
    if gated is None:
        raise TvAnalysisRefused(
            row["gate"]["message"], stage="gate", reason_code=row["gate"]["reason_code"], campaign_id=campaign_id,
        )
    run_count = int(row["run_count"])
    attempts = {int(slot): entry["attempt_id"] for slot, entry in sorted(gated["assessment"]["accepted_by_slot"].items())}
    stages = IndependentPipelineStages(data_root)
    total = 2 * len(attempts) + 1
    step = 0

    def emit(event: dict) -> None:
        if progress is None:
            return
        try:
            progress({"campaign_id": campaign_id, **event})
        except Exception:  # noqa: BLE001 - a progress listener never breaks the build
            pass

    def run(stage: str, slot: Optional[int], upstream: dict, options: dict) -> dict:
        nonlocal step
        step += 1
        emit({"stage": stage, "slot": slot, "step": step, "of": total, "n_of": f"{step}/{total}", "status": "started", "seconds": 0.0})
        started = time.monotonic()
        result = stages.execute(stage, upstream, options).to_dict()
        seconds = round(time.monotonic() - started, 3)
        if result["status"] != "completed":
            emit({"stage": stage, "slot": slot, "step": step, "of": total, "n_of": f"{step}/{total}", "status": result["status"], "seconds": seconds})
            raise TvAnalysisRefused(
                result.get("message") or f"The {stage} step did not complete.",
                stage=stage, slot=slot, campaign_id=campaign_id,
                reason_code=result.get("reason_code") or "stage_not_completed",
                status=result["status"], status_code=409 if result["status"] == "blocked" else 500,
            )
        emit({"stage": stage, "slot": slot, "step": step, "of": total, "n_of": f"{step}/{total}", "status": "completed", "seconds": seconds})
        return result

    def derived(slot: int, attempt_id: str) -> Path:
        return Path(data_root) / "experiment1" / "pipeline_test" / context_id / f"run_{slot:03d}" / attempt_id / "derived"

    def extraction_ref(slot: int, attempt_id: str) -> dict:
        path = derived(slot, attempt_id) / "extraction" / EXTRACTION_CONFIG_ID
        manifest = _read_json(path / ORDINARY_EXTRACTION_FILENAME) or {}
        return {
            "extraction_id": manifest.get("extraction_id"), "run_id": f"run_{slot:03d}", "attempt_id": attempt_id,
            "path": str(path), "extraction_config_id": EXTRACTION_CONFIG_ID, "scientific_purpose": "PIPELINE_TEST",
        }

    for slot, attempt_id in attempts.items():
        run("extract_run", slot, {
            "run_id": f"run_{slot:03d}", "attempt_id": attempt_id, "purpose": "PIPELINE_TEST",
            "source": TV_SOURCE, "campaign_context": context_id, "campaign_id": campaign_id,
            "extraction_config_id": EXTRACTION_CONFIG_ID, "slot_count": run_count,
        }, {"campaign_id": campaign_id})
    for slot, attempt_id in attempts.items():
        # each stage reads the previous stage's durable output from disk, never the live result
        run("build_run_features", slot, {
            **extraction_ref(slot, attempt_id), "campaign_context": context_id,
            "campaign_id": campaign_id, "slot_count": run_count,
        }, {"campaign_id": campaign_id, "feature_config_id": FEATURE_CONFIG_ID})
    rows = []
    for slot, attempt_id in attempts.items():
        ext = extraction_ref(slot, attempt_id)
        feature_dir = derived(slot, attempt_id) / "run_features" / FEATURE_CONFIG_ID
        feature = _read_json(feature_dir / "run_features_manifest.json") or {}
        rows.append({
            "run_id": f"run_{slot:03d}", "attempt_id": attempt_id, "run_number": slot,
            "purpose": "PIPELINE_TEST", "campaign_context": context_id,
            "run_extraction": {k: ext[k] for k in ("extraction_id", "run_id", "attempt_id", "path", "extraction_config_id")},
            "run_features": {
                "run_feature_id": feature.get("run_feature_id"), "run_id": f"run_{slot:03d}",
                "attempt_id": attempt_id, "path": str(feature_dir), "feature_config_id": FEATURE_CONFIG_ID,
            },
        })
    result = run("build_experiment_extraction", None, {
        "purpose": "PIPELINE_TEST", "source": TV_SOURCE, "campaign_context": context_id,
        "campaign_id": campaign_id, "run_results": rows, "dataset_config_id": DATASET_CONFIG_ID,
        "slot_count": run_count,
    }, {"campaign_id": campaign_id})
    output = result.get("output_ref") or {}
    path = Path(str(output.get("path")))
    manifest = _read_json(path / EXPERIMENT_DATASET_FILENAME) or {}
    started = guard_for(data_root, context_id, campaign_id).started()
    dataset = _dataset_row(manifest, path, will_close=not started)
    return {
        **dataset,
        "dataset_id": output.get("dataset_id") or dataset["dataset_id"],
        "outcome": output.get("outcome"),
        "scientific_purpose": output.get("scientific_purpose"),
        "analysis_started": started,
        "feature_config_id": FEATURE_CONFIG_ID,
    }


__all__ = [
    "CAMPAIGN_ID_PATTERN", "DATASET_CONFIG_ID", "EXTRACTION_CONFIG_ID", "FEATURE_CONFIG_ID", "SCHEMA_VERSION",
    "TvAnalysisRefused", "build_dataset", "list_eligible_campaigns",
]
