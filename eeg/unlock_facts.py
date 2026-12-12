"""Live facts for the Experiment 1 analysis unlock record (audit A row 2; PM pm144).

:func:`collect_unlock_facts` reads, without writing anything, every live value
the ANALYSIS_UNLOCKED record computes (``eeg.acquisition.study_state.
build_unlock_record``): the git HEAD, the runtime fingerprint (on disk and at
server boot), the dependency-lock digest, the current analysis policy id and
digest, and the completed extraction of the planned accepted Main Runs (24 by default).

The extraction is read from disk, the durable output of the extraction stage
(CLAUDE.md section 1): for each accepted Run, the ordinary extraction under
``UNLOCK_EXTRACTION_CONFIG_ID`` at ``<attempt>/derived/extraction/<id>/``,
verified by ``eeg.extraction.ordinary.verify_ordinary_run_extraction`` and bound
to the accepted attempt's raw checksums exactly as dataset creation binds it.
A Run without a verified extraction is listed in ``missing`` with the reason;
the builder then refuses and names it. Nothing here writes anything.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from eeg.acquisition.study_state import UNLOCK_EXTRACTION_CONFIG_ID
from eeg.contracts.canonical_json import file_sha256
from eeg.freeze_facts import REPOSITORY_ROOT, dependency_lock_digest, git_head
from eeg.run_count import recorded_main_planned_run_count, slot_ids, study_run_count
from eeg.runtime_fingerprint import read_runtime_fingerprint

EXTRACTION_MANIFEST_FILENAME = "extraction_manifest.json"


def live_software_facts(state: Any, repository: Path = REPOSITORY_ROOT) -> dict:
    """The running software's identity: HEAD, runtime fingerprint (disk and boot),
    and the dependency-lock digest, read as the freeze reads them."""

    runtime = read_runtime_fingerprint(Path(repository))
    boot = getattr(state, "backend_boot_identity", None)
    return {
        "software_head": git_head(Path(repository)),
        "boot_source_commit": getattr(boot, "boot_source_commit", None),
        "runtime_fingerprint": runtime.fingerprint,
        "runtime_dirty": runtime.dirty,
        "boot_runtime_fingerprint": getattr(boot, "boot_runtime_fingerprint", None),
        "dependency_lock_digest": dependency_lock_digest(Path(repository)),
    }


def analysis_policy_identity() -> dict:
    """The analysis policy the Main analysis runs (``ordinary_scientific_analysis_policy``):
    its id and its own ``policy_digest``."""

    from eeg.analysis.scientific_policy import (
        SCIENTIFIC_ANALYSIS_POLICY_ID,
        ordinary_scientific_analysis_policy,
    )

    try:
        digest = ordinary_scientific_analysis_policy().get("policy_digest")
    except Exception:  # noqa: BLE001 - a policy that cannot be built is reported missing
        digest = None
    return {"policy_id": str(SCIENTIFIC_ANALYSIS_POLICY_ID), "policy_digest": digest}


def completed_extraction_facts(
    data_root: str | Path, config_id: str = UNLOCK_EXTRACTION_CONFIG_ID, *, planned: int | None = None,
    trust_unchanged_files: bool = False,
) -> dict:
    """Each accepted Main Run's verified extraction under ``config_id``, or why not.

    ``planned``: the Main planned Run count (PM pm162); ``None`` reads the count recorded
    at the first Main booking under ``data_root`` (24 by default)."""

    import eeg.extraction.ordinary as ordinary
    from eeg.extraction.contracts import ExtractionError
    from eeg.research_provenance import ResearchProvenanceError, ResearchProvenanceStore

    root = Path(data_root)
    if planned is None:
        try:
            planned = recorded_main_planned_run_count(root) or study_run_count()
        except Exception:  # noqa: BLE001 -- an unreadable record: the unlock refuses on its own checks
            planned = study_run_count()
    expected = slot_ids(planned)
    runs: list[dict] = []
    missing: list[dict] = []
    store = ResearchProvenanceStore(root)
    try:
        accepted = store.accepted_index(trust_unchanged_files=trust_unchanged_files)["accepted"]
    except (ResearchProvenanceError, OSError, KeyError) as exc:
        return {
            "extraction_config_id": config_id,
            "runs": [],
            "missing": [{"run_id": run_id, "reason": f"accepted-Run index unreadable ({exc})"} for run_id in expected],
        }
    for run_id in expected:
        entry = accepted.get(run_id)
        if not isinstance(entry, dict) or not entry.get("attempt_id"):
            missing.append({"run_id": run_id, "reason": "not accepted"})
            continue
        attempt_id = str(entry["attempt_id"])
        publication = store.root / "main" / run_id / attempt_id / "derived" / "extraction" / config_id
        manifest_path = publication / EXTRACTION_MANIFEST_FILENAME
        if not manifest_path.is_file():
            missing.append({"run_id": run_id, "reason": "not extracted"})
            continue
        try:
            # Looked up on the module at call time, as dataset creation does.
            verified = ordinary.verify_ordinary_run_extraction(
                publication,
                expected_run_id=run_id,
                expected_attempt_id=attempt_id,
                expected_config_id=config_id,
            )
        except ExtractionError as exc:
            missing.append({"run_id": run_id, "reason": f"extraction does not verify ({exc.code})"})
            continue
        except (OSError, ValueError) as exc:
            missing.append({"run_id": run_id, "reason": f"extraction unreadable ({type(exc).__name__})"})
            continue
        manifest = verified.get("manifest") or {}
        if (manifest.get("source") or {}).get("raw_checksums") != entry.get("raw_checksums"):
            missing.append({"run_id": run_id, "reason": "extraction does not bind the accepted raw files"})
            continue
        runs.append({
            "run_id": run_id,
            "attempt_id": attempt_id,
            "extraction_id": str(manifest.get("extraction_id") or ""),
            "extraction_manifest_ref": manifest_path.relative_to(root).as_posix(),
            "extraction_manifest_sha256": file_sha256(manifest_path),
        })
    return {"extraction_config_id": config_id, "runs": runs, "missing": missing}


def collect_unlock_facts(
    state: Any, repository: Path = REPOSITORY_ROOT, *, trust_unchanged_files: bool = False
) -> dict:
    """Read every live fact the unlock record needs. Writes nothing.

    ``trust_unchanged_files`` (D-19): only the display-only preview ("Check the unlock") passes True; the unlock
    transition keeps the default, a full re-hash of every accepted Run's files."""

    registry = getattr(state, "attempt_registry", None)
    data_root = getattr(registry, "data_root", None)
    facts = {"schema_version": "experiment1_unlock_facts.v1", **live_software_facts(state, repository)}
    facts["analysis_policy"] = analysis_policy_identity()
    facts["extraction"] = (
        completed_extraction_facts(data_root, trust_unchanged_files=trust_unchanged_files)
        if data_root is not None
        else {"extraction_config_id": UNLOCK_EXTRACTION_CONFIG_ID, "runs": [],
              "missing": [{"run_id": "*", "reason": "the data root is not configured"}]}
    )
    return facts


__all__ = [
    "analysis_policy_identity", "collect_unlock_facts", "completed_extraction_facts", "live_software_facts",
]
