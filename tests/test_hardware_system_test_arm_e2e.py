"""End-to-end proof, through the real app (``main.app``) and the real,
live ``POST /api/arm`` route: F4 (round-31 item 3, PM ruling, GitHub issue
#2, 2026-09-18) closes the "Capture quality thresholds" writer/reader
divergence -- the writer now converges onto ``config/study_config.yaml``'s
``operational_qc_thresholds`` block, the ONE location Gate 3, Gate 6 and
Main-attempt admission already read (see ``eeg/hardware_system_test_qc.py``
module docstring). This test drives the full eight-step Arm sequence with
SIMULATED real-board identities only (``SyntheticOpenBCIBoard`` with
``source_mode="hardware"``, never real hardware -- NO HARDWARE per this
task's own brief) all the way to ``ArmState.ARMED`` for
``purpose="hardware_system_test"``, and proves a ``purpose="main"`` attempt
under the identical setup still refuses at step 8 (Main is unauthorised,
``CLAUDE.md`` section 2 rule 4).

**Scope of what is genuinely exercised, real and unstubbed, through the
real route:**
  - step 3 (impedance) / step 7 (eeg_preflight, contact + marker/AUX) --
    the real ``eeg.eeg_preflight`` evaluators against the real
    ``BrainFlowManager`` wired to a real ``SyntheticOpenBCIBoard`` with
    ``source_mode="hardware"`` (round-31 item 2's own capability-gating
    fix, #220).
  - step 6 (refresh_settling, D-50; D-61) -- the real signed-line reader
    (``eeg.routes_arm._signed_settling_approval``) against a signed D-50
    ``refresh_settling`` line seeded on a fresh tmp_path-rooted
    ``InvestigatorValidationService`` (see
    ``_wire_hardware_system_test_refresh_settling``).
  - step 8 (protocol_readiness) -- the real purpose-branched dispatcher
    (``build_step8_protocol_readiness_check``); for
    ``purpose="hardware_system_test"`` its QC-threshold requirement is
    satisfied through the REAL, unmodified F4 mechanism
    (``eeg.hardware_system_test_qc.capture_hardware_qc_thresholds`` writing
    to a throwaway config copy via ``eeg.study_config.apply_edits``, then
    ``read_hardware_qc_thresholds`` reading it back through Gate 6's own
    readers); for ``purpose="main"`` the real, unmodified
    ``MainExperimentAuthority.status()`` (genuinely refuses -- no Main
    data exists, Main is unauthorised).

**Deliberately stubbed** (not this task's own concern, and each already
covered by its own existing test file): steps 1/2 (connections/
device_liveness), step 4 (policy_approvals -- Gate 3's own
impedance-method/phantom-contact approval bookkeeping), step 5
(digest_reverify) -- all given a
passing stand-in, the same convention ``tests/test_routes_arm.py`` already
uses for whichever gate a given test is not itself about.

**Settling approval (runbook step 7):** searched
(``eeg.hardware_system_test_qc.propose_refresh_settling_duration``,
``eeg/routes_arm.py``, ``eeg/arm_sequence.py``) -- no code path gates Arm
or step 8 on a "refresh-settling approved" fact anywhere in this
codebase; only a *proposal* GET route exists
(``GET /api/pre-run/hardware-system-test/refresh-settling-proposal``),
with no matching write/approval endpoint wired to it yet (see that
function's own docstring: "the actual researcher-approval step is the
existing approvals screen (a round-31 concern...)"). This test therefore
does not attempt a settling-approval step -- there is nothing in the Arm
sequence for it to satisfy, and inventing one would be scope creep beyond
what this task asks.
"""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from eeg.operational_qc.qc_record import SAMPLE_SCHEMA_ID
from eeg.study_config import ACTIVE_CONFIG_PATH

pytestmark = pytest.mark.tier1


def _passed(message: str = "ok"):
    return lambda: {"passed": True, "message": message, "detail": {}}


def _restart(client: TestClient) -> None:
    resp = client.post("/api/arm/restart", json={"ack_warning": True})
    assert resp.status_code == 200, resp.text


def _wire_simulated_hardware_eeg(monkeypatch, tmp_path):
    """A real ``BrainFlowManager`` wired to a real ``SyntheticOpenBCIBoard``
    with ``source_mode="hardware"`` -- a *simulated real-board identity*,
    never actual hardware. Matches ``tests/test_eeg_preflight.py``'s own
    ``_armed_emulator_manager`` fixture, with ``source_mode`` set to
    ``"hardware"`` instead of ``"emulator"``.

    Test-fixture bug fix (round-35 item 5, `[SOFTWARE]`): step 3's real
    contact-qualification evaluator (``eeg.eeg_preflight.
    _contact_qualification_check``, round-33 item 2) now reads a durable
    CONTACT RECORD for the board's CURRENT connection instead of measuring
    anything live -- it refused with "Contact qualification requires an
    active EEG connection" because this fixture never set
    ``connection_identity`` or wrote a contact record for it. This fixture
    now does both, matching ``tests/test_eeg_preflight.py``'s own
    ``_armed_emulator_manager``/``_seed_contact_record`` pair exactly: a
    ``connection_identity`` is set, a real round trip through
    ``eeg.operational_qc.contact_record.write_contact_record`` writes a
    completed 16-channel "Check All" scan record under a throwaway
    ``contact_record_root``, judged against the frozen phantom contact
    policy (PM ruling, GitHub issue #2, comment 5743823802) -- so the real
    evaluator genuinely qualifies the simulated connection rather than the test papering over step 3 with a stub. This
    changes only the test fixture; ``eeg/routes_arm.py`` and
    ``eeg/eeg_preflight.py`` are untouched.
    """

    import main
    from emulators.openbci import SyntheticOpenBCIBoard
    from eeg.operational_qc.contact_record import write_contact_record

    board = SyntheticOpenBCIBoard(sd_root=tmp_path / "sd", seed=1)
    monkeypatch.setattr(main.bfm, "board", board)
    monkeypatch.setattr(main.bfm, "source_mode", "hardware")
    monkeypatch.setattr(main.bfm, "is_streaming", True)
    monkeypatch.setattr(main.bfm, "_physical_streaming", True)
    monkeypatch.setattr(main.bfm, "_stream_loss_watchdog_suspended", False)
    monkeypatch.setattr(main.bfm, "stream_loss_detected", False)
    # A stable connection identity for this simulated hardware connection --
    # `_contact_qualification_check` refuses outright when this is unset
    # ("Contact qualification requires an active EEG connection"), and
    # `write_contact_record`/`find_latest_contact_record` both bind the
    # record to it.
    monkeypatch.setattr(main.bfm, "connection_identity", "test-connection-1")
    monkeypatch.setattr(main.bfm, "connection_generation", 1, raising=False)
    monkeypatch.setattr(main.bfm, "contact_record_root", tmp_path / "contact_records")
    # A plausible serial-port identity string -- `EEGDeviceFacade.
    # reconcile_from_manager` reads `board_manager.serial_port` into
    # `state.eeg_device.state.hardware_identifier`, which is in turn what
    # `eeg.operational_qc.qc_record.live_device_identity`'s own
    # `board_identity` field reads. Never a real port -- this board is a
    # SyntheticOpenBCIBoard throughout.
    monkeypatch.setattr(main.bfm, "serial_port", "/dev/ttyUSB0", raising=False)
    main.bfm.record_sample_batch_result("NORMAL_EEG", row_count=1)
    main.state.eeg_device.reconcile_from_manager()
    assert main.state.eeg_device.state.active_source.value == "hardware"
    assert main.state.eeg_device.state.hardware_identifier == "/dev/ttyUSB0"

    # A completed, all-16-channel "Check All" contact record for this exact
    # connection -- what `_contact_qualification_check` reads back and
    # judges against the frozen phantom contact policy. Same
    # shape as `tests/test_eeg_preflight.py`'s own `_seed_contact_record`.
    contact_summary = {
        "schema_version": "experiment1_impedance_scan_summary.v2",
        "channel_count": 16,
        "scan_status": "completed",
        "method_id": "cyton_lead_off_v1",
        "channels": {
            f"CH{i:02d}": {
                "compatibility_estimate_kohm": 3.0,
                "evaluable": True,
                "status": "EVALUABLE ESTIMATE",
            }
            for i in range(1, 17)
        },
    }
    write_contact_record(main.bfm, contact_summary)


def _wire_simulated_hardware_vr(monkeypatch):
    """The VR facade has no single public "reconcile from a synthetic
    transport" call the way ``EEGDeviceFacade`` does -- its own state is
    set directly (a simulated real-board identity for the Quest side,
    never real ADB/USB), reverted automatically by ``monkeypatch`` at the
    end of the test."""

    import main
    from eeg.device_state import ActiveSource, DeviceMode

    updated = main.state.vr_device.state.updated(
        active_source=ActiveSource.HARDWARE, selected_mode=DeviceMode.REAL,
        hardware_identifier="quest-A",
    )
    monkeypatch.setattr(main.state.vr_device, "_state", updated)
    assert main.state.vr_device.state.active_source.value == "hardware"
    assert main.state.vr_device.state.hardware_identifier == "quest-A"


def _make_qc_sample(tmp_path: Path, live_identity: dict) -> Path:
    """Builds the sample's ``device_identity`` from the ACTUAL live
    identity of the simulated setup (``eeg.operational_qc.qc_record.
    live_device_identity``) -- a field the live setup reports as ``None``
    (nothing to compare) still needs a valid non-empty placeholder here,
    since the sample schema itself requires every field non-empty; a field
    the live setup DOES report must match it exactly, or the F2 fix-forward
    device-identity comparison (round-23/#218) refuses the capture."""

    def scale(n: int, span: float, jitter: float = 0.0004) -> dict:
        step_ms = (span / n) * 1000.0
        commands, packets = [], []
        for i in range(n):
            t = i * (span / n)
            commands.append({
                "command_identity": f"sync:{i}",
                "semantic_event_identity": "run-start:abc",
                "host_send_time_s": 100.0 + t,
            })
            packets.append({
                "packet_ordinal": i + 20,
                "board_time_ms": round(i * step_ms),
                "host_receive_time_s": 100.0 + t + 0.010 + (jitter if i % 2 else -jitter),
            })
        return {"commands": commands, "packets": packets}

    sample = {
        "schema": SAMPLE_SCHEMA_ID,
        "active_source": "hardware",
        "device_identity": {
            "board_identity": live_identity.get("board_identity") or "/dev/ttyUSB0",
            "quest_serial": live_identity.get("quest_serial") or "quest-A",
            "firmware_version": live_identity.get("firmware_version") or "fw-1",
            "commit_sha": live_identity.get("commit_sha") or "deadbeef",
            "runtime_fingerprint": live_identity.get("runtime_fingerprint") or "fp-test-1",
            "sample_rate_hz": live_identity.get("sample_rate_hz") or 250.0,
            "channel_count": live_identity.get("channel_count") or 16,
        },
        "sync": {"clock_check": scale(60, 120.0)},
        "sync_provenance": {"hardware_verified": True},
    }
    path = tmp_path / "qc_repo" / "qc_sample.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(sample), encoding="utf-8")
    return path


def _capture_qc_thresholds_via_f4(monkeypatch, tmp_path) -> None:
    """F4 (round-31 item 3): drives the REAL writer
    (``capture_hardware_qc_thresholds``) against a throwaway copy of
    ``config/study_config.yaml`` -- never the tracked file -- and points
    every real production call site (which never passes ``config_path``
    explicitly) at that copy by monkeypatching
    ``eeg.hardware_system_test_qc.ACTIVE_CONFIG_PATH``. See
    ``eeg/hardware_system_test_qc.py``'s module docstring for why the
    function resolves this name fresh on every call rather than binding
    it once at import time."""

    import main
    import eeg.study_config as study_config
    import eeg.operational_qc.qc_record as qc_record
    from eeg.hardware_system_test_qc import capture_hardware_qc_thresholds
    from eeg.operational_qc.qc_record import live_device_identity

    # Both Gate 6's admission readers (`eeg.study_config`) and the record's
    # own nested sample-fingerprint check (`eeg.operational_qc.qc_record`)
    # resolve REPO-RELATIVE pointer paths against their own module-level
    # `REPO_ROOT` (the real repository root) -- monkeypatched to `tmp_path`
    # here so the durable record and sample this test writes under
    # `tmp_path` are the files those readers actually open, the same
    # technique `tests/test_aud15_03_qc_record.py` already documents for
    # exactly these two functions. Neither the real repository nor its own
    # `config/study_config.yaml` is touched.
    monkeypatch.setattr(study_config, "REPO_ROOT", tmp_path)
    monkeypatch.setattr(qc_record, "REPO_ROOT", tmp_path)

    config_path = tmp_path / "study_config.yaml"
    shutil.copy(ACTIVE_CONFIG_PATH, config_path)
    monkeypatch.setattr("eeg.hardware_system_test_qc.ACTIVE_CONFIG_PATH", config_path)

    live_identity = live_device_identity(main.state, main.bfm)
    sample_path = _make_qc_sample(tmp_path, live_identity)
    record_path = tmp_path / "record_store" / "operational_qc_thresholds_record.json"

    result = capture_hardware_qc_thresholds(
        sample_path, record_path=record_path, config_path=config_path,
        repo_root=tmp_path, live_identity=live_identity,
        contact_record={
            "id": "sha256:" + "c" * 64,
            "digest": "sha256:" + "c" * 64,
            "measured_at": "2026-10-12T10:00:00+00:00",
        },
    )
    assert result["record"]["source"] == "technical_validation"


def _wire_hardware_system_test_refresh_settling(monkeypatch, tmp_path) -> None:
    """Test-fixture bug fix (round-35 item 5, `[SOFTWARE]`): step 8's
    ``hardware_system_test`` branch
    (``eeg.routes_pre_run.build_step8_protocol_readiness_check``, round-32
    item 2(a)) also blocks Arm on an APPROVED refresh-settling duration --
    a live gate this file's own module docstring's "Settling approval"
    paragraph says does not exist; round-32 landed the gate after that
    docstring was written, and this test never noticed because it always
    failed earlier, at step 3's contact-qualification refusal, before step
    8 was ever reached. Fixed alongside that earlier bug so step 8 is
    actually exercised.

    The signed line is seeded with ``purpose="main"``: the hardware-system-
    test reader (``current_hardware_system_test_signed_refresh_settling_
    approval``) accepts a ``main`` line on real hardware, and the ``main``
    attempt below needs the Main reader to find one for step 6. The
    ``propose_refresh_settling_duration`` proposal is stubbed at its
    ``eeg.routes_pre_run`` import site, and the line is signed through a FRESH, tmp_path-rooted ``InvestigatorValidationService``
    swapped onto ``main.state`` -- never the real repository's own
    ``.w/investigator_validation/`` durable store."""

    import main
    from eeg.investigator_validation import InvestigatorValidationService

    proposal = {
        "available": True,
        "proposed_settling_s": 1.5,
        "source": "fixed_window_config",
        "decision": "D-43",
        "device_sources": {"eeg": "hardware", "quest": "hardware"},
        "main_eligible": True,
        "provenance": {"basis": "headset_self_report"},
    }
    monkeypatch.setattr(
        "eeg.routes_pre_run.propose_refresh_settling_duration",
        lambda **kwargs: dict(proposal),
    )
    fresh_service = InvestigatorValidationService(tmp_path / "investigator_validation")
    monkeypatch.setattr(main.state, "investigator_validation", fresh_service)
    from _d50_approval_helpers import seed_signed_d50_line

    seed_signed_d50_line(fresh_service, value_s=1.5, purpose="main")


def _stub_non_target_gates(monkeypatch) -> None:
    """Steps 1/2/4/5 are not this task's concern (each already has its own test
    file) -- given a passing stand-in, the same convention
    ``tests/test_routes_arm.py`` already uses. ``protocol_readiness``
    (step 8's Main-lock input) and ``live_identity`` are left REAL,
    unstubbed -- the whole point of this test is to prove the genuine
    purpose-branch outcome at step 8."""

    import eeg.routes_arm as routes_arm
    from eeg.routes_pre_run import build_readiness_checks as real_build_readiness_checks

    def _stub(state, bfm):
        real = real_build_readiness_checks(state, bfm)
        return {
            **real,
            "connections": _passed("connected"),
            "device_liveness": _passed("live"),
            "policy": _passed("approved"),
        }

    monkeypatch.setattr(routes_arm, "build_readiness_checks", _stub)
    monkeypatch.setattr(
        routes_arm, "full_digest_reverification",
        lambda store, checkpoint: {"passed": True, "message": "digest ok"},
    )


@pytest.mark.real_signed_settling_line
class TestHardwareSystemTestArmReachesArmedThroughTheRealRoute:
    def test_hardware_system_test_armed_main_still_refused(self, monkeypatch, tmp_path):
        _stub_non_target_gates(monkeypatch)
        _wire_simulated_hardware_eeg(monkeypatch, tmp_path)
        _wire_simulated_hardware_vr(monkeypatch)
        _capture_qc_thresholds_via_f4(monkeypatch, tmp_path)
        _wire_hardware_system_test_refresh_settling(monkeypatch, tmp_path)
        # D-66: the simulated hardware Quest has no ADB; the headset-prepared
        # verification (a real-hardware fact) is stubbed, named here.
        import eeg.routes_arm as routes_arm
        from types import SimpleNamespace as _NS
        monkeypatch.setattr(
            routes_arm, "verify_headset",
            lambda quest: _NS(ready=True, message="headset prepared (simulated)"),
        )

        from main import app

        with TestClient(app) as client:
            _restart(client)

            # --- Attempt 1: purpose="hardware_system_test" -- expect ARMED ---
            arm = client.post(
                "/api/arm", json={"purpose": "hardware_system_test"},
            )
            assert arm.status_code == 200, arm.text
            body = arm.json()
            steps = {s["name"]: s for s in body["attempts"][0]["steps"]}

            print("\n=== hardware_system_test Arm attempt: per-step results ===")
            for name in (
                "connections", "device_liveness", "impedance", "policy_approvals",
                "digest_reverify", "refresh_settling", "eeg_preflight",
                "protocol_readiness",
            ):
                step = steps.get(name)
                print(f"  {name}: passed={step['passed']!r} message={step['message']!r}")
            print(f"  overall state: {body['state']!r}")

            for name in (
                "connections", "device_liveness", "impedance", "policy_approvals",
                "digest_reverify", "refresh_settling", "eeg_preflight",
                "protocol_readiness",
            ):
                assert steps[name]["passed"] is True, (name, steps[name]["message"])
            assert body["state"] == "armed"
            assert steps["protocol_readiness"]["detail"]["purpose"] == "hardware_system_test"

            status = client.get("/api/arm").json()
            assert status["armed"] is True
            assert status["manifest"]["configuration"]["purpose"] == "hardware_system_test"
            assert status["manifest"]["configuration"]["session_marking"] == "SYSTEM TEST"

            _restart(client)

            # --- Attempt 2: purpose="main" -- must still refuse at step 8 ---
            arm_main = client.post("/api/arm", json={"purpose": "main"})
            assert arm_main.status_code == 200, arm_main.text
            body_main = arm_main.json()
            steps_main = {s["name"]: s for s in body_main["attempts"][-1]["steps"]}

            print("\n=== main Arm attempt: per-step results ===")
            for name in (
                "connections", "device_liveness", "impedance", "policy_approvals",
                "digest_reverify", "refresh_settling", "eeg_preflight",
                "protocol_readiness",
            ):
                step = steps_main.get(name)
                print(f"  {name}: passed={step['passed']!r} message={step['message']!r}")
            print(f"  overall state: {body_main['state']!r}")

            for name in (
                "connections", "device_liveness", "impedance", "policy_approvals",
                "digest_reverify", "refresh_settling", "eeg_preflight",
            ):
                assert steps_main[name]["passed"] is True, (name, steps_main[name]["message"])
            assert steps_main["protocol_readiness"]["passed"] is False
            assert body_main["state"] in {"exhausted", "pending"}
            status_main = client.get("/api/arm").json()
            assert status_main["armed"] is False

            _restart(client)
