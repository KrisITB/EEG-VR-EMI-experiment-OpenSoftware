"""Shared test helpers for the M1 software-built freeze record (pm135 item 3).

``complete_freeze_facts`` is a complete, current set of live facts (what
``eeg.freeze_facts.collect_freeze_facts`` returns on a ready rig);
``frozen_record_refs`` is the record the software builds from them, for tests
that only need a valid PREREGISTRATION_FROZEN transition.
"""

from __future__ import annotations

from eeg.acquisition.study_state import build_freeze_record
from eeg.contracts.report_authority import DONGLE_FIRMWARE_NOT_AVAILABLE_REASON

FINGERPRINT = "a" * 64
#: pm148: the release version every fixture freeze carries (the committed root
#: VERSION file; the freeze requires one, MAJOR.MINOR.PATCH).
TEST_RELEASE_VERSION = "1.0.0"
QUEST_BROWSER_VERSION = "40.4.0.21.55.test"
#: pm154: the preregistration file's sha256 a fixture rig records (information only;
#: nothing compares it). ``preregistration_digest=None`` describes an absent file.
RECORDED_PREREG_DIGEST = "sha256:" + "c" * 64


def frozen_method_approval() -> dict:
    """D2: the approval facts a Main Run freezes with the method record (the Main
    attempt snapshot holds the whole record; the report binder reads these three)."""

    import json as _json

    from eeg.impedance_method_authority import ACTIVE_AUTHORITY_PATH

    # Read the file itself: some rigs monkeypatch the loader to a stand-in method.
    record = _json.loads(ACTIVE_AUTHORITY_PATH.read_text(encoding="utf-8"))
    return {
        "approval_basis": record["approval_basis"],
        "investigator_approval": dict(record["investigator_approval"]),
        "effective_timestamp": record["effective_timestamp"],
    }


def _digest(char: str) -> str:
    return "sha256:" + char * 64


def complete_freeze_facts(commit: str, **overrides) -> dict:
    facts = {
        "schema_version": "experiment1_freeze_facts.v1",
        "software_head": commit,
        "boot_source_commit": commit,
        "runtime_fingerprint": FINGERPRINT,
        "runtime_dirty": False,
        "boot_runtime_fingerprint": FINGERPRINT,
        "source_archive_digests": {
            "acquisition": _digest("3"), "extraction": _digest("4"),
            "analysis": _digest("5"), "reporting": _digest("6"),
        },
        "dependency_lock_digest": _digest("7"),
        "policy_and_schema_identities": ["experiment1_study_state.v1"],
        # F1 (eeg-review of #745): a current Main-scope hardware signature,
        # established firmware, a hardware headset.
        "signature": {"current": True, "reason": None, "signature_id": "signature:test",
                      "main_refusal": None},
        # pm154: recorded for information only.
        "preregistration_digest": RECORDED_PREREG_DIGEST,
        "preregistration_digest_reason": None,
        "technical_validation_set": {"current": True, "approval_record": "tv-approval:test"},
        "frozen_technical_thresholds": "data/qc/thresholds.json@" + _digest("8"),
        "impedance_contact": {
            "method_id": "method:test", "method_digest": _digest("9"),
            "phantom_id": "phantom:test", "phantom_digest": _digest("b"),
        },
        "hardware_identities": {
            "board_id": "board:test", "firmware": "v3.1.2", "dongle_usb_serial": "DQ00TEST",
            "quest_serial": "1WMHTEST", "quest_build": "oculus/hollywood/test-build",
            # pm137 (A), review F4.
            "quest_browser_version": QUEST_BROWSER_VERSION,
            "dongle_firmware": "not_available",
            "dongle_firmware_reason": DONGLE_FIRMWARE_NOT_AVAILABLE_REASON,
        },
        "firmware_status": "established",
        "live_hardware": {"board_id": "board:test", "quest_serial": "1WMHTEST", "quest_source": "hardware"},
        "problems": [],
        # pm148: the release version is the committed root VERSION file (the reader
        # eeg.freeze_facts.read_release_version is what a real rig reads); a fixture
        # rig's HEAD carries TEST_RELEASE_VERSION, committed. Pass release_version=None
        # (no file) or release_version_uncommitted=True to test the refusals.
        "release_version": TEST_RELEASE_VERSION,
        "release_version_uncommitted": False,
        # pm256 (F): a ready rig freezes on FINAL declared display rates, in real mode.
        "declared_display_rates": {
            "valid": True, "record_id": "experiment1_declared_display_rates.F", "status": "final",
            "record_digest": _digest("e"),
        },
        "main_test_mode": False,
    }
    live = overrides.pop("live_hardware", None)
    hardware = overrides.pop("hardware_identities", None)
    facts.update(overrides)
    if hardware is not None:
        # Merged over the default, so an override written before pm137 (A) (no
        # browser version, no dongle firmware) still describes a complete rig.
        facts["hardware_identities"] = {**facts["hardware_identities"], **hardware}
    if live is not None:
        # Merged over the default, so an override written before the F1 headset
        # source check (no ``quest_source``) still describes the hardware headset.
        facts["live_hardware"] = {**facts["live_hardware"], **live}
    return facts


#: The freeze time a fixture record carries (D4: the server sets it at the freeze;
#: a fixture built outside the freeze uses this fixed UTC instant).
FROZEN_AT = "2026-08-01T00:00:00Z"


def freeze_record_from_facts(facts: dict, *, frozen_at: str = FROZEN_AT) -> dict:
    """The record the software builds from ``facts`` (a valid, digest-checked record).

    D4 (pm143): the freeze takes no typed input; ``frozen_at`` stands in for the
    server's own UTC time at the freeze."""

    preview = build_freeze_record(facts, frozen_at=frozen_at)
    assert not preview["would_refuse"], preview["refusals"]
    return dict(preview["record_refs"])


def frozen_record_refs(
    commit: str,
    *,
    frozen_at: str = FROZEN_AT,
    facts: dict | None = None,
    **extra,
) -> dict:
    """``facts`` overrides individual top-level facts of :func:`complete_freeze_facts`;
    ``extra`` adds non-freeze keys (they are outside the freeze digest)."""

    record = freeze_record_from_facts(complete_freeze_facts(commit, **(facts or {})), frozen_at=frozen_at)
    return {**record, **extra}


def write_study_state_freeze(data_root, refs: dict, *, phase: str = "analysis_unlocked") -> None:
    """Freeze ``refs`` through the REAL study-state API and advance to ``phase``.

    PR #745 second stats-review F2: the report's finality gate reads the study phase
    and the append-only transition journal, so a fixture never hand-writes
    ``current.v1.json``. Each step is ``Experiment1StudyState.transition`` (the code
    the operator routes call), from development through technical validation, the
    PREREGISTRATION_FROZEN transition carrying ``refs`` (a record the software built,
    so its digest and fields validate), collection active and complete, to analysis
    unlocked; it stops at ``phase``. The journal (``transitions.v1.jsonl``) and the
    current state are therefore exactly what the real transitions write."""

    from eeg.acquisition.study_state import Experiment1StudyState
    from eeg.contracts.study_state import StudyPhase
    from eeg.run_count import slot_ids, study_run_count

    target = StudyPhase(phase)
    order = (
        StudyPhase.TECHNICAL_VALIDATION,
        StudyPhase.PREREGISTRATION_FROZEN,
        StudyPhase.COLLECTION_ACTIVE,
        StudyPhase.COLLECTION_COMPLETE,
        StudyPhase.ANALYSIS_UNLOCKED,
    )
    if target not in order[1:]:
        raise ValueError(f"a freeze fixture stops at preregistration_frozen or later (got {phase!r})")
    runs = slot_ids(study_run_count())
    slots = [f"experiment1.v1-run-{number:02d}" for number in range(1, len(runs) + 1)]
    completion = "test:collection-completion-record"
    step_refs = {
        StudyPhase.TECHNICAL_VALIDATION: {},
        StudyPhase.PREREGISTRATION_FROZEN: refs,
        StudyPhase.COLLECTION_ACTIVE: {"first_main_experiment_allocation_slot_ref": slots[0]},
        StudyPhase.COLLECTION_COMPLETE: {
            "accepted_main_experiment_slots": slots,
            "collection_completion_record": completion,
            "unresolved_current_slot_attempt": False,
            "accepted_main_experiment_attempt_records": [
                {"run_slot_id": slot, "run_id": run_id, "acceptance_evidence_digest": "sha256:" + "0" * 64}
                for slot, run_id in zip(slots, runs)
            ],
            "odd_even_reversal_verification": "test:odd-even-reversal-verification",
            "frozen_sequence_verification": "test:frozen-sequence-verification",
            "required_seal_verification": "test:required-seal-verification",
        },
    }
    study = Experiment1StudyState(data_root)
    for step in order:
        if step is StudyPhase.ANALYSIS_UNLOCKED:
            # pm144: the unlock record is the one the software builds (the real
            # pure builder) from synthetic live facts consistent with this freeze.
            study.transition(
                step,
                reason=f"test fixture: {step.value}",
                software_commit=refs["software_head"],
                record_refs=unlock_record_from_facts(complete_unlock_facts(study.current())),
            )
            return
        study.transition(
            step,
            reason=f"test fixture: {step.value}",
            software_commit=refs["software_head"],
            record_refs=step_refs[step],
        )
        if step is target:
            return


#: The unlock time a fixture unlock carries (the server sets it at the unlock).
UNLOCKED_AT = "2026-08-02T00:00:00Z"
#: A fixture analysis policy (the real one is eeg.unlock_facts.analysis_policy_identity()).
TEST_ANALYSIS_POLICY = {
    "policy_id": "experiment1_run_level_primary_analysis.test", "policy_digest": "sha256:" + "c" * 64,
}


def synthetic_extraction_facts() -> dict:
    """A complete extraction fact set (what ``eeg.unlock_facts.completed_extraction_facts``
    returns when every accepted Run is extracted), with synthetic identities."""

    from eeg.acquisition.study_state import UNLOCK_EXTRACTION_CONFIG_ID
    from eeg.run_count import slot_ids, study_run_count

    return {
        "extraction_config_id": UNLOCK_EXTRACTION_CONFIG_ID,
        "runs": [
            {
                "run_id": run_id,
                "attempt_id": "attempt_01",
                "extraction_id": f"{run_id}_attempt_01_{UNLOCK_EXTRACTION_CONFIG_ID}",
                "extraction_manifest_ref": (
                    f"experiment1/main/{run_id}/attempt_01/derived/extraction/"
                    f"{UNLOCK_EXTRACTION_CONFIG_ID}/extraction_manifest.json"
                ),
                "extraction_manifest_sha256": "sha256:" + "d" * 64,
            }
            for run_id in slot_ids(study_run_count())
        ],
        "missing": [],
    }


def complete_unlock_facts(current: dict, **overrides) -> dict:
    """Live unlock facts (``eeg.unlock_facts.collect_unlock_facts`` on a ready rig)
    consistent with the freeze in ``current`` (the study state), plus the study
    phase and record_refs the builder reads."""

    import copy

    frozen = current.get("record_refs", {})
    facts = {
        "schema_version": "experiment1_unlock_facts.v1",
        "software_head": frozen.get("software_head"),
        "boot_source_commit": frozen.get("software_head"),
        "runtime_fingerprint": frozen.get("runtime_fingerprint"),
        "runtime_dirty": False,
        "boot_runtime_fingerprint": frozen.get("runtime_fingerprint"),
        "dependency_lock_digest": frozen.get("dependency_lock_digest"),
        "analysis_policy": dict(TEST_ANALYSIS_POLICY),
        "extraction": synthetic_extraction_facts(),
        "study_phase": current.get("study_phase"),
        "record_refs": copy.deepcopy(frozen),
    }
    facts.update(overrides)
    return facts


def unlock_record_from_facts(facts: dict, *, unlocked_at: str = UNLOCKED_AT) -> dict:
    """The unlock record the software builds from ``facts`` (asserted not refused)."""

    from eeg.acquisition.study_state import build_unlock_record

    built = build_unlock_record(facts, unlocked_at=unlocked_at)
    assert not built["would_refuse"], built["refusals"]
    return dict(built["record_refs"])


def write_accepted_index(data_root, accepted: list[dict]) -> None:
    """A MINIMAL ``experiment1/main/accepted_attempts.json`` naming each entry's attempt
    as the accepted one (the field the finality gate reads: ``accepted[run_id].attempt_id``),
    for gate-level tests that generate no report (a generated Main report validates the
    index through the store: use :func:`seed_main_report_authority` there). An index
    already on file (e.g. a real one) is left as it is."""

    import json
    from pathlib import Path

    from eeg.research_provenance import ACCEPTED_ATTEMPTS_SCHEMA

    path = Path(data_root) / "experiment1" / "main" / "accepted_attempts.json"
    if path.is_file():
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({
        "schema_version": ACCEPTED_ATTEMPTS_SCHEMA,
        "experiment_id": "experiment1",
        "accepted": {
            str(entry["run_id"]): {"run_id": str(entry["run_id"]), "attempt_id": str(entry["attempt_id"])}
            for entry in accepted
        },
    }), encoding="utf-8")


def run_manifest_matching(refs: dict, run_id: str, attempt_id: str, *, settling_s: float = 2.25) -> dict:
    """A Main ``run_manifest.json`` whose recorded identities match the freeze ``refs``
    (what eeg.extraction.report_authority reads), so every slot binds."""

    hardware = refs["hardware_identities"]
    impedance = refs["impedance_contact"]
    return {
        "schema_version": "experiment1_run_manifest.v1",
        "runtime_fingerprint": refs["runtime_fingerprint"],
        "methodology_digest": RECORDED_PREREG_DIGEST,
        "scientific_identity": {"run_id": run_id, "attempt_id": attempt_id, "purpose": "MAIN_EXPERIMENT"},
        "operational_metadata": {
            "devices": {
                "eeg": {
                    "firmware_version": hardware["firmware"],
                    "dongle_usb_serial": hardware["dongle_usb_serial"],
                    "serial_port": hardware["board_id"],
                },
                "headset": {
                    "quest_serial": hardware["quest_serial"], "quest_build": hardware["quest_build"],
                    "quest_browser_version": hardware["quest_browser_version"],
                },
            },
            "raw_files": [{"relative_path": "raw/sd/original.csv", "byte_size": 10, "sha256": "0" * 64}],
            "purpose_snapshot": {
                "purpose": "MAIN_EXPERIMENT",
                "operational_authorities": {
                    "impedance_measurement_method": {
                        "method_id": impedance["method_id"], "digest": impedance["method_digest"],
                        **frozen_method_approval(),
                    },
                    "phantom_contact_policy": {
                        "policy_id": impedance["phantom_id"], "digest": impedance["phantom_digest"],
                    },
                    "approved_refresh_stabilization_s": settling_s,
                },
            },
        },
    }


def seed_main_report_authority(data_root, accepted: list[dict], *, commit: str = "e" * 40) -> dict:
    """Put a REAL freeze record on file (through the real study-state transitions), a
    REAL accepted Main attempt for every accepted entry, and return the dataset fields
    the Main binder saves: ``report_authority_freeze_record_digest`` and
    ``report_authority_slots`` (built by the binder itself, all six FROZEN).

    Each attempt is allocated by the real ``ResearchProvenanceStore`` (so its
    ``run_manifest.json`` validates), its raw files are recorded, and the identities
    the freeze names are merged in (as a Main Run records them at the sitting); the
    accepted-attempt index is written in the shape acceptance writes, with each
    manifest's sha256 and evidence digest (second stats-review of #745, F1: the report
    reads ``accepted[run_id].attempt_id``, and the report's own trace validates the
    index). Each entry's ``run_manifest_ref`` is added in place."""

    from pathlib import Path

    from eeg.acquisition import FrozenAllocationRuntime
    from eeg.acquisition.io import atomic_write_json
    from eeg.contracts.canonical_json import canonical_json_sha256, file_sha256
    from eeg.contracts.purpose import AcquisitionPurpose
    from eeg.extraction.report_authority import build_report_authority_slots
    from eeg.research_provenance import ACCEPTED_ATTEMPTS_SCHEMA, ResearchProvenanceStore

    root = Path(data_root)
    refs = frozen_record_refs(commit)
    write_study_state_freeze(root, refs)
    store = ResearchProvenanceStore(root)
    index = {}
    for entry in accepted:
        run_id = str(entry["run_id"])
        number = int(entry.get("formal_run_number") or int(run_id.split("_")[-1]))
        allocation = FrozenAllocationRuntime().execution_snapshot(number, AcquisitionPurpose.MAIN_EXPERIMENT)
        state = store.allocate(allocation, {
            "purpose": "MAIN_EXPERIMENT", "operator_id": "report-fixture", "context_id": None,
        })
        attempt = Path(state["run_dir"])
        assert (state["run_id"], state["attempt_id"]) == (run_id, str(entry["attempt_id"])), state
        attempt_id = state["attempt_id"]
        wireless = attempt / "raw" / "wireless" / "continuous_eeg.csv"
        sd = attempt / "raw" / "sd" / "original.csv"
        wireless.write_text("lsl_timestamp,CH1\n", encoding="utf-8")
        sd.write_text("sample_index,CH1\n", encoding="utf-8")
        raw = store.record_raw_files(attempt, [("wireless", wireless), ("sd", sd)])
        matching = run_manifest_matching(refs, run_id, attempt_id)
        devices = matching["operational_metadata"]["devices"]
        devices["headset"]["source"] = "hardware"
        manifest_path = attempt / "run_manifest.json"
        merge_into_run_manifest(manifest_path, {
            "runtime_fingerprint": matching["runtime_fingerprint"],
            "methodology_digest": matching["methodology_digest"],
            "operational_metadata": {
                "devices": devices,
                "purpose_snapshot": {
                    "operational_authorities": matching["operational_metadata"]["purpose_snapshot"][
                        "operational_authorities"
                    ],
                },
            },
        })
        store.load(attempt)  # the merged manifest is still a valid Run manifest
        row = {
            "attempt_id": attempt_id,
            "accepted_at": "2026-08-08T00:00:00+00:00",
            "qc_ref": f"{run_id}/{attempt_id}/qc.json",
            "run_manifest_ref": f"{run_id}/{attempt_id}/run_manifest.json",
            "run_manifest_sha256": file_sha256(manifest_path),
            "raw_checksums": [
                {"relative_path": item["relative_path"], "byte_size": item["byte_size"], "sha256": item["sha256"]}
                for item in raw
            ],
            "operator_identity": "report-fixture",
            "reason": "report fixture inventory",
            "required_authorities": {"test": "approved"},
        }
        row["acceptance_evidence_digest"] = canonical_json_sha256(row)
        index[run_id] = row
        entry["run_manifest_ref"] = f"experiment1/main/{run_id}/{attempt_id}/run_manifest.json"
    atomic_write_json(store.accepted_path, {
        "schema_version": ACCEPTED_ATTEMPTS_SCHEMA, "experiment_id": "experiment1",
        "updated_at": "2026-08-08T00:00:00+00:00", "accepted": index,
    })
    store.accepted_index()  # fail here, in the seed, rather than inside a report
    slots = build_report_authority_slots(root, accepted)
    assert {row["state"] for row in slots.values()} == {"FROZEN"}, slots
    return {
        "report_authority_freeze_record_digest": refs["freeze_record_digest"],
        "report_authority_slots": slots,
    }


def merge_into_run_manifest(path, extra: dict, *, drop: tuple[str, ...] = ()) -> None:
    """Write ``extra`` into a Run manifest, deep-merged over what is already on file
    (a seeded Main manifest keeps the identities its slots were bound from); ``drop``
    removes top-level keys (e.g. ``schema_version`` for a legacy-shaped manifest)."""

    import json
    from pathlib import Path

    def merge(base: dict, more: dict) -> dict:
        for key, value in more.items():
            if isinstance(value, dict) and isinstance(base.get(key), dict):
                merge(base[key], value)
            else:
                base[key] = value
        return base

    target = Path(path)
    existing = json.loads(target.read_text(encoding="utf-8")) if target.is_file() else {}
    merged = merge(existing, json.loads(json.dumps(extra)))
    for key in drop:
        merged.pop(key, None)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(merged), encoding="utf-8")
    resign_accepted_entry(target)


def resign_accepted_entry(manifest_path) -> None:
    """When ``manifest_path`` is an accepted Main attempt's ``run_manifest.json`` (an
    accepted-attempt index is on file and names that attempt), re-derive the index
    entry's manifest sha256 and evidence digest over the changed manifest, exactly as
    acceptance computes them, so a test that edits a seeded accepted manifest leaves an
    index that still agrees with it (second stats-review of #745: the Main seed now
    writes a real index). Anything else is left as it is."""

    import json
    from pathlib import Path

    from eeg.acquisition.io import atomic_write_json
    from eeg.contracts.canonical_json import canonical_json_sha256, file_sha256

    target = Path(manifest_path)
    if len(target.parents) < 5 or target.name != "run_manifest.json":
        return
    attempt_dir = target.parent
    run_id, attempt_id = attempt_dir.parent.name, attempt_dir.name
    index_path = attempt_dir.parent.parent / "accepted_attempts.json"
    if attempt_dir.parent.parent.name != "main" or not index_path.is_file():
        return
    index = json.loads(index_path.read_text(encoding="utf-8"))
    entry = (index.get("accepted") or {}).get(run_id)
    if not isinstance(entry, dict) or str(entry.get("attempt_id")) != attempt_id:
        return
    entry["run_manifest_sha256"] = file_sha256(target)
    excluded = {"acceptance_evidence_digest"} | ({"accepted_at"} if "pair_acceptance_key" in entry else set())
    entry["acceptance_evidence_digest"] = canonical_json_sha256(
        {key: value for key, value in entry.items() if key not in excluded}
    )
    atomic_write_json(index_path, index)
