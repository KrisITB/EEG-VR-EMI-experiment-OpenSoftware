"""D-16 tranche 2, item 60b: the ``operator_mode`` design-authority contract
(``eeg/contracts/operator_mode.py``) and its wiring into
``ProtocolRunManager.start()`` (``eeg/protocols.py``).

Item 60a wired ``PairStateMachine``/D-19 digest re-verification into the live
watchdog path (``eeg/app_runtime.py``, PR #98). 60b is the headless
campaign/testing side: a synthetic campaign has no human operator to supply
an acknowledgement, so ``operator_mode=synthetic`` makes that auto-ack
explicit and stamps every manifest it produces with an unmistakable
emulated-data marker (D-18/D-20). Live mode is unchanged and is the default.

TDD fixtures reused: the plain ``ProtocolRunManager(...).start(...)`` pattern
and ``FakeBoardManager``/``InlineSDIngest`` shape already used by
``tests/test_pair_state_wiring.py`` (PR #98) and
``tests/test_aliasing_protocols.py``.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from eeg.contracts.operator_mode import (
    EMULATED_DATA_MARKER,
    OPERATOR_MODE_SCHEMA_VERSION,
    OperatorMode,
    OperatorModeError,
    OperatorModeRecord,
    operator_mode_record,
)
from eeg.protocols import ProtocolRunManager

pytestmark = pytest.mark.tier1


# --------------------------------------------------------------------------
# Fixtures shared with tests/test_pair_state_wiring.py (PR #98)
# --------------------------------------------------------------------------


class FakeBoardManager:
    """Minimal board-manager stand-in for ProtocolRunManager.start()/stop().

    Same shape as tests/test_aliasing_protocols.py's FakeBoardManager --
    `source_mode = "test"` keeps this off the physical Main path, so
    ProtocolRunManager.stop() takes the plain sd_ingest branch rather than
    the phase7a1 acquisition-core-sealing branch.
    """

    is_streaming = True
    is_emulator = False
    sample_rate = 125
    sd_sample_rate = 250
    source_mode = "test"
    mains_freq = 60
    board_id = "CYTON_DAISY_BOARD"
    serial_port = "COM9"

    def __init__(self):
        self.board = self
        self.commands = []


class InlineSDIngest:
    def start_job(self, *, run_dir, run_id, board_manager, manifest_callback):
        manifest_callback({"status": "manual_upload_required", "phase": "transfer"})
        return {"status": "manual_upload_required", "phase": "transfer"}


def _manager(tmp_path: Path) -> ProtocolRunManager:
    return ProtocolRunManager(base_dir=tmp_path, sd_ingest=InlineSDIngest())


def _manifest_on_disk(run_dir: str) -> dict:
    return json.loads((Path(run_dir) / "run_manifest.json").read_text(encoding="utf-8"))


# --------------------------------------------------------------------------
# Unit level: the design-authority contract itself
# --------------------------------------------------------------------------


def test_operator_mode_record_defaults_to_live_and_none_resolves_to_live():
    for mode in (None, "live", OperatorMode.LIVE):
        record = operator_mode_record(mode)
        assert record.operator_mode == "live"
        assert record.auto_operator_ack is False
        assert record.emulated_data is False
        assert record.emulated_data_marker == ""
        assert record.schema_version == OPERATOR_MODE_SCHEMA_VERSION


def test_operator_mode_record_synthetic_auto_satisfies_ack_and_marks_emulated():
    for mode in ("synthetic", OperatorMode.SYNTHETIC):
        record = operator_mode_record(mode)
        assert record.operator_mode == "synthetic"
        assert record.auto_operator_ack is True
        assert record.emulated_data is True
        assert record.emulated_data_marker == EMULATED_DATA_MARKER


def test_operator_mode_record_rejects_an_unknown_mode_string():
    with pytest.raises(OperatorModeError):
        operator_mode_record("headless")


def test_operator_mode_record_validate_rejects_live_with_auto_ack():
    """An operator cannot accidentally get synthetic auto-ack behavior in
    live mode: the sanctioned constructor never produces this combination,
    and a hand-built record carrying it fails validate() -- defense in depth
    for a record read back from a manifest, not just one built fresh."""

    mismatched = OperatorModeRecord(
        operator_mode="live", auto_operator_ack=True, emulated_data=False, emulated_data_marker=""
    )
    with pytest.raises(OperatorModeError):
        mismatched.validate()
    with pytest.raises(OperatorModeError):
        mismatched.to_dict()


def test_operator_mode_record_validate_rejects_live_with_emulated_marker():
    mismatched = OperatorModeRecord(
        operator_mode="live",
        auto_operator_ack=False,
        emulated_data=True,
        emulated_data_marker=EMULATED_DATA_MARKER,
    )
    with pytest.raises(OperatorModeError):
        mismatched.validate()


def test_operator_mode_record_validate_rejects_synthetic_without_ack():
    mismatched = OperatorModeRecord(
        operator_mode="synthetic",
        auto_operator_ack=False,
        emulated_data=True,
        emulated_data_marker=EMULATED_DATA_MARKER,
    )
    with pytest.raises(OperatorModeError):
        mismatched.validate()


def test_operator_mode_record_validate_rejects_synthetic_without_marker():
    mismatched = OperatorModeRecord(
        operator_mode="synthetic",
        auto_operator_ack=True,
        emulated_data=True,
        emulated_data_marker="",
    )
    with pytest.raises(OperatorModeError):
        mismatched.validate()


# --------------------------------------------------------------------------
# ProtocolRunManager wiring: live is unchanged (default), synthetic stamps
# every manifest it produces, Main can never combine with synthetic.
# --------------------------------------------------------------------------


def test_start_with_no_operator_mode_config_is_unchanged_live_behavior(tmp_path):
    """Regression/snapshot: a run started the way every pre-60b caller
    already starts one (no operator_mode key in config at all) gets the
    live record, matching the system's pre-existing behavior -- a human
    operator supplies every ack, and no manifest carries an emulated-data
    marker."""

    manager = _manager(tmp_path)
    started = manager.start(
        "aliasing_nyquist_proof",
        board_manager=FakeBoardManager(),
        config={"block_duration_s": 10},
    )
    expected = {
        "schema_version": OPERATOR_MODE_SCHEMA_VERSION,
        "operator_mode": "live",
        "auto_operator_ack": False,
        "emulated_data": False,
        "emulated_data_marker": "",
    }
    assert manager._manifest["operator_mode"] == expected
    assert manager._manifest["config"]["operator_mode"] == expected

    on_disk = _manifest_on_disk(started["run_dir"])
    assert on_disk["operator_mode"] == expected
    assert on_disk["config"]["operator_mode"] == expected


def test_start_with_explicit_live_operator_mode_matches_the_default(tmp_path):
    manager = _manager(tmp_path)
    started = manager.start(
        "aliasing_nyquist_proof",
        board_manager=FakeBoardManager(),
        config={"block_duration_s": 10, "operator_mode": "live"},
    )
    assert manager._manifest["operator_mode"]["auto_operator_ack"] is False
    assert manager._manifest["operator_mode"]["emulated_data"] is False


def test_start_with_synthetic_operator_mode_stamps_manifest_with_emulated_marker(tmp_path):
    manager = _manager(tmp_path)
    started = manager.start(
        "aliasing_nyquist_proof",
        board_manager=FakeBoardManager(),
        config={
            "block_duration_s": 10,
            "operator_mode": "synthetic",
            "scientific_purpose": "PIPELINE_TEST",
        },
    )
    expected = {
        "schema_version": OPERATOR_MODE_SCHEMA_VERSION,
        "operator_mode": "synthetic",
        "auto_operator_ack": True,
        "emulated_data": True,
        "emulated_data_marker": EMULATED_DATA_MARKER,
    }
    assert manager._manifest["operator_mode"] == expected
    assert manager._manifest["config"]["operator_mode"] == expected

    on_disk = _manifest_on_disk(started["run_dir"])
    assert on_disk["operator_mode"] == expected
    assert on_disk["config"]["operator_mode"] == expected
    # D-18/D-20: unmistakable at a glance, at the top level of the manifest,
    # not only nested inside "config".
    assert on_disk["operator_mode"]["emulated_data_marker"] == EMULATED_DATA_MARKER


def test_start_rejects_an_unknown_operator_mode_string_before_any_run_is_created(tmp_path):
    manager = _manager(tmp_path)
    with pytest.raises(ValueError, match="Invalid operator_mode"):
        manager.start(
            "aliasing_nyquist_proof",
            board_manager=FakeBoardManager(),
            config={"block_duration_s": 10, "operator_mode": "headless"},
        )
    assert manager.active_run is None


def test_start_hard_stops_synthetic_operator_mode_combined_with_main_experiment(tmp_path):
    """An operator cannot accidentally get synthetic auto-ack behavior for a
    Main-purpose run: operator_mode=synthetic is refused outright when
    scientific_purpose=MAIN_EXPERIMENT, before any run directory or manifest
    is created. (Main collection is unauthorised in any case, CLAUDE.md Sec 2
    rule 4 -- this is a second, independent guard specific to this
    contract.)"""

    manager = _manager(tmp_path)
    with pytest.raises(RuntimeError, match="MAIN_EXPERIMENT"):
        manager.start(
            "aliasing_nyquist_proof",
            board_manager=FakeBoardManager(),
            config={
                "block_duration_s": 10,
                "operator_mode": "synthetic",
                "scientific_purpose": "MAIN_EXPERIMENT",
            },
        )
    assert manager.active_run is None


def test_start_hard_stop_is_specific_to_synthetic_not_every_main_experiment_run(tmp_path):
    """The operator_mode hard-stop fires only for the synthetic+Main
    combination -- a live-mode run tagged scientific_purpose=MAIN_EXPERIMENT
    fails for a *different*, pre-existing reason (the aliasing hypothesis's
    own refresh-settling approval gate, unrelated to this contract), proving
    this contract is not itself blocking every MAIN_EXPERIMENT run."""

    manager = _manager(tmp_path)
    with pytest.raises(RuntimeError, match="refresh-settling approval is absent"):
        manager.start(
            "aliasing_nyquist_proof",
            board_manager=FakeBoardManager(),
            config={
                "block_duration_s": 10,
                "scientific_purpose": "MAIN_EXPERIMENT",
            },
        )
