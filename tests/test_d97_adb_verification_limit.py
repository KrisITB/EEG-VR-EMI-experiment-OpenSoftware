"""D-97: the ADB headset-verification time and its limit (quality-limit row 12).

Decision D-97 (human researcher, 2026-11-04): at a boundary where the refresh
rate changes, the recorded headset-verification time includes the time spent
re-checking until the headset reports the new rate, as it already does where
the rate stays the same. The headset may take up to 10 s to confirm the new
rate: the verification timeout and the row 12 limit are both 10.0 s (previously
8.0 s).

Three things are pinned here:

* the recorded time (``maximum_adb_verification_s``, judged by row 12) now
  contains the ADB re-read at changed-rate boundaries (it used to start the
  clock after the re-read, so it recorded about zero);
* the runtime timeout and the row 12 limit cannot diverge -- one constant feeds
  every policy, and every copy of the limit in the study configuration equals it;
* the conductor's ``adb_mode_verified`` step carries the re-read evidence.

Everything runs on a fake monotonic clock; nothing sleeps.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from eeg.acquisition.compact_boundary import (
    ADB_VERIFICATION_TIMEOUT_S,
    PRODUCTION_COMPACT_BOUNDARY_POLICY,
    NONFORMAL_COMPACT_BOUNDARY_POLICY,
    main_refresh_adherence_boundary_policy,
)
from eeg.operational_qc.automation import boundary_timing_values
from eeg.protocol_execution import ProtocolBlock, ProtocolConductor, ProtocolExecutionPlan

pytestmark = pytest.mark.tier1

REPO = Path(__file__).resolve().parents[1]
D97_LIMIT_S = 10.0


# ------------------------------------------------------------ one limit, no drift


def test_the_one_constant_is_the_d97_limit():
    assert ADB_VERIFICATION_TIMEOUT_S == D97_LIMIT_S


def test_every_boundary_policy_takes_the_one_constant():
    for policy in (
        PRODUCTION_COMPACT_BOUNDARY_POLICY,
        NONFORMAL_COMPACT_BOUNDARY_POLICY,
        main_refresh_adherence_boundary_policy(2.25),
    ):
        assert policy.adb_verification_timeout_s == ADB_VERIFICATION_TIMEOUT_S


def test_runtime_timeout_and_row_12_limit_cannot_diverge():
    from eeg.app_runtime.protocol_bridge import ADB_ACTIVE_MODE_VERIFICATION_LIMIT_S

    assert ADB_ACTIVE_MODE_VERIFICATION_LIMIT_S == ADB_VERIFICATION_TIMEOUT_S
    # The limits the records are built from (row 12) read the same policy value.
    source = (REPO / "eeg" / "operational_qc" / "qc_record.py").read_text(encoding="utf-8")
    assert "float(policy.adb_verification_timeout_s)" in source


def _all_values(node, key):
    if isinstance(node, dict):
        for name, value in node.items():
            if name == key:
                yield value
            yield from _all_values(value, key)
    elif isinstance(node, list):
        for item in node:
            yield from _all_values(item, key)


def test_every_copy_of_the_limit_in_the_study_configuration_equals_the_runtime_timeout():
    config = yaml.safe_load((REPO / "config" / "study_config.yaml").read_text(encoding="utf-8"))
    values = list(_all_values(config, "adb_verification_timeout_max_s"))
    assert len(values) >= 2, "expected the rehearsal set and the technical-validation set"
    assert all(float(value) == ADB_VERIFICATION_TIMEOUT_S for value in values), values


def test_the_sd_span_adb_allowance_follows_the_same_limit():
    from eeg.protocols import sd_span

    assert sd_span.ADB_STEP_ALLOWANCE_S == ADB_VERIFICATION_TIMEOUT_S


# ------------------------------------------------- the recorded time (row 12)


class _Clock:
    def __init__(self) -> None:
        self.now = 5000.0

    def __call__(self) -> float:
        return self.now


class _Runtime:
    """A runtime whose refresh preparation takes ``prepare_s`` of fake time,
    standing for the refresh command plus the ADB re-read until the new rate
    shows (or, at a same-rate boundary, the single matching read)."""

    def __init__(self, clock: _Clock, *, prepare_s: float, time_to_match_s, read_count) -> None:
        self.clock = clock
        self.prepare_s = prepare_s
        self.time_to_match_s = time_to_match_s
        self.read_count = read_count

    async def sleep(self, seconds: float) -> None:
        self.clock.now += float(seconds)

    async def prepare_phase6b_refresh(self, run_id, block, *, same_rate, policy_name=None):
        self.clock.now += self.prepare_s
        return {
            "condition_id": block.condition_id,
            "refresh_revision": 8,
            "requested_target_rate_hz": block.rate_hz,
            "adb_active_mode_hz": block.rate_hz,
            "verified_active_rate_hz": block.rate_hz,
            "verification_status": "verified",
            "adb_active_mode_time_to_match_s": self.time_to_match_s,
            "adb_active_mode_read_count": self.read_count,
        }

    async def capture_screenshot(self):
        self.clock.now += 0.05
        return {"status": "error", "message": "synthetic fixture failure", "synthetic": True}

    async def attach_phase6b_screenshot(self, revision, screenshot):
        return screenshot


class _Manager:
    def __init__(self, run_dir: Path) -> None:
        self.active_run = SimpleNamespace(run_dir=run_dir)
        self.events: list[tuple[str, dict]] = []

    def record_manifest_event(self, kind, payload):
        self.events.append((kind, payload))


def _blocks(previous_rate: int, upcoming_rate: int):
    previous = ProtocolBlock(
        index=0, condition_id="c0", condition=f"WHITE_{previous_rate}HZ",
        visual_state="WHITE", rate_hz=previous_rate, duration_s=10, requires_vr_ack=False,
    )
    upcoming = ProtocolBlock(
        index=1, condition_id="c1", condition=f"WHITE_{upcoming_rate}HZ",
        visual_state="WHITE", rate_hz=upcoming_rate, duration_s=10, requires_vr_ack=False,
    )
    plan = ProtocolExecutionPlan(
        run_id="run-1", hypothesis_name="aliasing_nyquist_proof", blocks=(previous, upcoming),
        design={"phase6b_nonformal_enabled": True, "acquisition_mode": "nonformal"},
    )
    return plan, previous, upcoming


async def _boundary(tmp_path: Path, *, previous_rate, upcoming_rate, prepare_s, time_to_match_s, read_count):
    clock = _Clock()
    runtime = _Runtime(clock, prepare_s=prepare_s, time_to_match_s=time_to_match_s, read_count=read_count)
    manager = _Manager(tmp_path)
    conductor = ProtocolConductor(manager, SimpleNamespace(), runtime, None, monotonic_clock=clock)
    plan, previous, upcoming = _blocks(previous_rate, upcoming_rate)
    await conductor._prepare_phase6b_upcoming_epoch(plan, upcoming, previous_block=previous)
    ready = [payload for kind, payload in manager.events if kind == "quest_refresh_upcoming_epoch_ready"]
    assert len(ready) == 1
    return ready[0]["compact_boundary"]


def _row_12_time(compact_boundary: dict) -> float:
    """The number row 12 judges, computed by the operational-QC code itself."""

    # Q-07: the Run-level row needs all 96 boundaries; one boundary's value is read directly.
    return boundary_timing_values(compact_boundary)["adb_verification_s"]


def _step(compact_boundary: dict, name: str) -> dict:
    return next(event for event in compact_boundary["events"] if event["step"] == name)


async def test_changed_rate_boundary_records_the_time_including_the_adb_reread(tmp_path):
    compact = await _boundary(
        tmp_path, previous_rate=72, upcoming_rate=90,
        prepare_s=1.064, time_to_match_s=0.9, read_count=10,
    )
    assert compact["rate_changed"] is True
    recorded = _row_12_time(compact)
    # Before D-97 this was about 0: the clock started after the re-read.
    assert recorded >= 1.064 - 1e-6
    assert recorded < D97_LIMIT_S


async def test_a_slow_confirmation_inside_ten_seconds_is_recorded_in_full(tmp_path):
    compact = await _boundary(
        tmp_path, previous_rate=72, upcoming_rate=90,
        prepare_s=9.5, time_to_match_s=9.4, read_count=95,
    )
    recorded = _row_12_time(compact)
    assert 9.5 - 1e-6 <= recorded <= D97_LIMIT_S


async def test_same_rate_boundary_time_is_unchanged(tmp_path):
    compact = await _boundary(
        tmp_path, previous_rate=90, upcoming_rate=90,
        prepare_s=0.04, time_to_match_s=0.04, read_count=1,
    )
    assert compact["rate_changed"] is False
    assert not any(event["step"] == "refresh_request_completed" for event in compact["events"])
    first = compact["events"][0]["monotonic_s"]
    adb = _step(compact, "adb_mode_verified")["monotonic_s"]
    assert _row_12_time(compact) == pytest.approx(adb - first)
    assert _row_12_time(compact) >= 0.04 - 1e-6


async def test_request_event_clock_is_not_after_the_reread(tmp_path):
    compact = await _boundary(
        tmp_path, previous_rate=72, upcoming_rate=120,
        prepare_s=2.0, time_to_match_s=1.9, read_count=19,
    )
    request = _step(compact, "refresh_request_completed")
    webxr = _step(compact, "webxr_completion_observed")
    adb = _step(compact, "adb_mode_verified")
    assert request["monotonic_s"] <= webxr["monotonic_s"] <= adb["monotonic_s"]
    assert adb["monotonic_s"] - request["monotonic_s"] >= 2.0 - 1e-6
    steps = [event["step"] for event in compact["events"]]
    assert steps.index("refresh_request_completed") < steps.index("webxr_completion_observed")


# ------------------------------------------- the conductor's adb_mode_verified


async def test_adb_mode_verified_step_carries_the_reread_evidence(tmp_path):
    compact = await _boundary(
        tmp_path, previous_rate=72, upcoming_rate=90,
        prepare_s=1.1, time_to_match_s=0.97, read_count=11,
    )
    evidence = _step(compact, "adb_mode_verified")["evidence"]
    assert evidence["adb_active_mode_hz"] == 90
    assert evidence["requested_target_rate_hz"] == 90
    assert evidence["adb_active_mode_time_to_match_s"] == 0.97
    assert evidence["adb_active_mode_read_count"] == 11


async def test_adb_mode_verified_step_keeps_the_keys_when_there_was_no_match(tmp_path):
    compact = await _boundary(
        tmp_path, previous_rate=90, upcoming_rate=90,
        prepare_s=0.04, time_to_match_s=None, read_count=1,
    )
    evidence = _step(compact, "adb_mode_verified")["evidence"]
    assert "adb_active_mode_time_to_match_s" in evidence
    assert evidence["adb_active_mode_time_to_match_s"] is None
    assert evidence["adb_active_mode_read_count"] == 1


# ------------------------------------------------- the explicit step stamp


def test_explicit_step_stamp_must_lie_between_previous_step_and_now():
    from eeg.acquisition.compact_boundary import BoundaryStep, CompactEvidenceBoundary

    clock = _Clock()
    boundary = CompactEvidenceBoundary(
        boundary_identity="b", run_id="r", sequence_index=1, rate_changed=True,
        policy=NONFORMAL_COMPACT_BOUNDARY_POLICY, monotonic_clock=clock,
    )
    boundary.complete(BoundaryStep.PREVIOUS_EPOCH_FINALIZED)
    clock.now += 2.0
    with pytest.raises(ValueError):
        boundary.complete(BoundaryStep.REFRESH_REQUEST_COMPLETED, monotonic_s=clock.now + 1.0)
    with pytest.raises(ValueError):
        boundary.complete(BoundaryStep.REFRESH_REQUEST_COMPLETED, monotonic_s=4999.0)
    event = boundary.complete(BoundaryStep.REFRESH_REQUEST_COMPLETED, monotonic_s=5000.5)
    assert event.monotonic_s == 5000.5


def test_explicit_step_stamp_does_not_hide_a_boundary_timeout():
    from eeg.acquisition.compact_boundary import BoundaryStep, CompactEvidenceBoundary

    clock = _Clock()
    boundary = CompactEvidenceBoundary(
        boundary_identity="b", run_id="r", sequence_index=1, rate_changed=True,
        policy=NONFORMAL_COMPACT_BOUNDARY_POLICY, monotonic_clock=clock,
    )
    boundary.complete(BoundaryStep.PREVIOUS_EPOCH_FINALIZED)
    clock.now += NONFORMAL_COMPACT_BOUNDARY_POLICY.changed_rate_timeout_s + 1.0
    with pytest.raises(TimeoutError):
        boundary.complete(BoundaryStep.REFRESH_REQUEST_COMPLETED, monotonic_s=5000.0)
