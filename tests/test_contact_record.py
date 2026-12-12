"""RED/GREEN tests for ``eeg/operational_qc/contact_record.py`` -- the
durable CONTACT RECORD (round-33 item 2, PM ruling GitHub issue #2,
comment 5733437341).
"""

from __future__ import annotations

import json

import pytest

from eeg.operational_qc.contact_record import (
    ContactRecordError,
    channel_kohm_from_summary,
    evaluate_contact_record,
    find_latest_contact_record,
    find_latest_contact_record_by_identity,
    find_pre_scan_for,
    write_contact_record,
)

pytestmark = pytest.mark.tier1


class _FakeBoardManager:
    def __init__(self, *, connection_identity="conn-1", connection_generation=1, serial_port="/dev/ttyUSB0"):
        self.connection_identity = connection_identity
        self.connection_generation = connection_generation
        self.serial_port = serial_port

    def configuration_status(self):
        return {
            "connection_generation": self.connection_generation,
            "connection_identity": self.connection_identity,
            "firmware_identity": {"identity": "v3.0.0", "status": "established"},
        }


def _summary(values: dict[str, float | None]) -> dict:
    channels = {}
    for label, value in values.items():
        channels[label] = {
            "compatibility_estimate_kohm": value,
            "evaluable": value is not None,
            "status": "EVALUABLE ESTIMATE" if value is not None else "NOT EVALUABLE",
        }
    return {
        "schema_version": "experiment1_impedance_scan_summary.v2",
        "channel_count": len(values),
        "scan_status": "completed",
        "method_id": "cyton_lead_off_v1",
        "channels": channels,
    }


def test_RED_write_contact_record_refuses_when_no_connection_identity(tmp_path):
    manager = _FakeBoardManager(connection_identity=None)
    with pytest.raises(ContactRecordError):
        write_contact_record(
            manager,
            _summary({"CH01": 3.0}),
            data_root=tmp_path,
        )


def test_GREEN_write_then_find_latest_contact_record_round_trips(tmp_path):
    manager = _FakeBoardManager()

    record = write_contact_record(
        manager,
        _summary({"CH01": 3.5, "CH02": None}),
        data_root=tmp_path,
        phase="pre",
    )

    assert record["schema_version"] == "experiment1_contact_record.v1"
    assert record["board_identity"]["connection_identity"] == "conn-1"
    assert record["phase"] == "pre"
    assert "cutoff_kohm" not in record and "cutoff_provenance" not in record
    assert record["channels"]["CH01"]["z_kohm"] == 3.5
    assert record["channels"]["CH02"]["z_kohm"] is None

    latest = find_latest_contact_record("conn-1", data_root=tmp_path)
    assert latest == record


def test_GREEN_find_latest_contact_record_returns_none_when_absent(tmp_path):
    assert find_latest_contact_record("no-such-connection", data_root=tmp_path) is None
    assert find_latest_contact_record(None, data_root=tmp_path) is None


class _FakeAppState:
    """Minimal fake ``AppState`` for ``eeg.operational_qc.qc_record.
    live_device_identity`` -- fix-forward on eeg-review PR #276 finding F1
    (BLOCKER)."""

    def __init__(self, *, board_identity="board-1", quest_serial="quest-1", commit_sha="commit-1"):
        self.eeg_device = type("_D", (), {"state": type("_S", (), {"hardware_identifier": board_identity})()})()
        self.vr_device = type("_D", (), {"state": type("_S", (), {"hardware_identifier": quest_serial})()})()
        self.backend_boot_identity = type("_B", (), {"boot_source_commit": commit_sha, "boot_runtime_fingerprint": "fp-test-1"})()


def test_GREEN_write_contact_record_with_state_captures_setup_identity(tmp_path):
    """F1: when ``state`` is supplied, the written record carries D-48's
    setup-identity facts (board/headset/software identity) and the live
    config fingerprint, alongside the existing per-connection
    ``board_identity.connection_identity``."""

    manager = _FakeBoardManager()
    record = write_contact_record(
        manager, _summary({"CH01": 3.5}), data_root=tmp_path,
        state=_FakeAppState(board_identity="board-A", quest_serial="quest-A", commit_sha="commit-A"),
    )
    assert record["setup_identity"] == {
        "board_identity": "board-A", "quest_serial": "quest-A", "commit_sha": "commit-A",
        "runtime_fingerprint": "fp-test-1",
    }
    # config_fingerprint is best-effort against the real study config; it
    # is either a real digest string or None (never an exception) -- this
    # test only asserts the key exists and round-trips through the digest.
    assert "config_fingerprint" in record


def test_GREEN_write_contact_record_without_state_leaves_setup_identity_empty(tmp_path):
    """Unit-level property of :func:`write_contact_record`'s own API: its
    ``state`` keyword is optional, and a caller that omits it (any caller
    at all -- a test double, a script, a future integration) still writes
    a valid record, simply not identity-eligible for
    :func:`find_latest_contact_record_by_identity`. This does NOT describe
    the two production callers any more (``eeg/routes_board.py``'s
    ``_write_contact_record_best_effort`` and ``eeg/testing/arm_gate.py``
    both now pass ``state`` -- fix-forward on eeg-review PR #276 finding F9,
    BLOCKER, second re-review); see
    ``tests/test_eeg_preflight.py::test_RED_D49_reconnect_does_not_invalidate_a_passing_setup_scan``
    (via ``_seed_contact_record_via_production_write``) and
    ``test_GREEN_F9_production_write_path_threads_state_and_survives_reconnect``
    below for the actual production call shape."""

    manager = _FakeBoardManager()
    record = write_contact_record(manager, _summary({"CH01": 3.5}), data_root=tmp_path)
    assert record["setup_identity"] == {
        "board_identity": None, "quest_serial": None, "commit_sha": None,
        "runtime_fingerprint": None,
    }


def test_RED_F1_find_latest_contact_record_by_identity_survives_a_reconnect(tmp_path):
    """The exact reviewer probe this fix closes: a record written under one
    ``connection_identity`` is still found by D-48 identity after a
    reconnect assigns a genuinely different ``connection_identity`` --
    board/headset/software identity and config fingerprint unchanged."""

    state = _FakeAppState(board_identity="board-1", quest_serial="quest-1", commit_sha="commit-1")
    before = _FakeBoardManager(connection_identity="connection-before")
    record = write_contact_record(
        before, _summary({"CH01": 3.5}), data_root=tmp_path, state=state,
    )

    live_identity = {"board_identity": "board-1", "quest_serial": "quest-1", "runtime_fingerprint": "fp-test-1"}
    found = find_latest_contact_record_by_identity(
        live_identity, config_fingerprint=record.get("config_fingerprint"), data_root=tmp_path,
    )
    assert found == record

    # A live identity that does NOT match is correctly refused, never a false
    # match. 2026-11-15 (PM 6903559737): the board identity (the serial port
    # path) is compared by kind only, so the board mismatch left is an
    # emulator board in place of a connected one.
    mismatched = find_latest_contact_record_by_identity(
        {"board_identity": "EMULATOR", "quest_serial": "quest-1", "runtime_fingerprint": "fp-test-1"},
        config_fingerprint=record.get("config_fingerprint"), data_root=tmp_path,
    )
    assert mismatched is None


def test_GREEN_find_latest_contact_record_by_identity_ignores_identity_less_records(tmp_path):
    """A record with no captured ``setup_identity`` (written with no
    ``state`` -- a caller of :func:`write_contact_record` that omits the
    keyword, per the unit-level property above) is never a false match --
    it is simply invisible to the identity-keyed lookup. As of the F9
    fix-forward this is no longer the shape either production writer
    produces; it remains a real property of the module worth guarding,
    since a corrupt/legacy on-disk record (written before ``setup_identity``
    existed at all, or by a future caller that genuinely has no ``state``
    to hand) must still never accidentally satisfy this lookup."""

    manager = _FakeBoardManager(connection_identity="conn-no-identity")
    write_contact_record(manager, _summary({"CH01": 3.5}), data_root=tmp_path)

    found = find_latest_contact_record_by_identity(
        {"board_identity": "anything", "quest_serial": "anything", "runtime_fingerprint": "anything"},
        data_root=tmp_path,
    )
    assert found is None


def test_GREEN_F9_production_write_path_threads_state_and_survives_reconnect(tmp_path):
    """Fix-forward on eeg-review PR #276 finding F9 (BLOCKER, second
    re-review): the F1 fix built a correct identity-keyed lookup, but
    neither production writer -- ``eeg/routes_board.py``'s
    ``_write_contact_record_best_effort`` (called from both ``POST
    /api/impedance`` completion handlers) nor ``eeg/testing/arm_gate.py``
    -- ever passed ``state``, so every real record had an all-``None``
    ``setup_identity`` and was invisible to the identity-keyed lookup; a
    real reconnect still read "no_record". Reviewer probe, reproduced by
    the reviewer with the exact production call shape (no ``state``):
    ``PROBE-A after reconnect: False no_record``.

    This test calls the ACTUAL production entry point,
    ``eeg.routes_board._write_contact_record_best_effort``, with no
    shortcut -- the same function object ``register_board_routes``'s two
    impedance-completion closures call, with the same positional shape
    ``(bfm, summary, phase, state)`` -- and proves the record it writes
    (a) carries a populated ``setup_identity`` and (b) is found again by
    :func:`find_latest_contact_record_by_identity` after a genuine
    reconnect (a fresh ``connection_identity``, board/headset/software
    identity and config fingerprint unchanged)."""

    import eeg.routes_board as routes_board

    state = _FakeAppState(board_identity="board-prod", quest_serial="quest-prod", commit_sha="commit-prod")

    before = _FakeBoardManager(connection_identity="prod-conn-before")
    before.contact_record_root = tmp_path
    routes_board._write_contact_record_best_effort(before, _summary({"CH01": 3.5}), None, state)

    written = find_latest_contact_record("prod-conn-before", data_root=tmp_path)
    assert written is not None, "the production write path must actually write a record"
    assert written["setup_identity"] == {
        "board_identity": "board-prod", "quest_serial": "quest-prod", "commit_sha": "commit-prod",
        "runtime_fingerprint": "fp-test-1",
    }

    # Genuine reconnect: fresh connection_identity, same rig.
    after = _FakeBoardManager(connection_identity="prod-conn-after")
    assert after.connection_identity != before.connection_identity

    from eeg.operational_qc.qc_record import live_device_identity

    live_identity = live_device_identity(state, after)
    found = find_latest_contact_record_by_identity(
        {
            "board_identity": live_identity.get("board_identity"),
            "quest_serial": live_identity.get("quest_serial"),
            "runtime_fingerprint": live_identity.get("runtime_fingerprint"),
        },
        config_fingerprint=written.get("config_fingerprint"),
        data_root=tmp_path,
    )
    assert found == written, "a record written via the production path must survive a reconnect"


def test_RED_F12_find_latest_contact_record_by_identity_refuses_an_incomplete_live_identity(tmp_path):
    """Fix-forward on eeg-review PR #276 finding F12 (MINOR): the STORED
    side of the identity-keyed lookup is guarded (all three
    ``_SETUP_IDENTITY_KEYS`` must be present, above), but before this fix
    the LIVE side was not -- if the caller's own live identity had every
    key ``None`` (a degenerate live read), every per-key comparison was
    "nothing to compare" and the lookup would match the newest
    identity-eligible record from ANY rig. This is only reachable now that
    F9 makes production records identity-eligible at all. A live identity
    missing even one of the three facts now refuses the identity-keyed
    lookup outright rather than matching loosely."""

    manager = _FakeBoardManager(connection_identity="conn-real-identity")
    write_contact_record(
        manager, _summary({"CH01": 3.5}), data_root=tmp_path,
        state=_FakeAppState(board_identity="board-X", quest_serial="quest-X", commit_sha="commit-X"),
    )

    # Fully-unknown live identity: must refuse, never loosely match.
    assert find_latest_contact_record_by_identity(
        {"board_identity": None, "quest_serial": None, "runtime_fingerprint": None},
        data_root=tmp_path,
    ) is None

    # Partially-unknown live identity (one fact missing): also refuses --
    # the STORED-side guard requires ALL three, and this mirrors that on
    # the live side too.
    assert find_latest_contact_record_by_identity(
        {"board_identity": "board-X", "quest_serial": None, "runtime_fingerprint": "fp-test-1"},
        data_root=tmp_path,
    ) is None

    # Control: a fully-known, matching live identity still finds the record.
    assert find_latest_contact_record_by_identity(
        {"board_identity": "board-X", "quest_serial": "quest-X", "runtime_fingerprint": "fp-test-1"},
        data_root=tmp_path,
    ) is not None


def test_GREEN_find_latest_picks_the_most_recently_written_record(tmp_path):
    manager = _FakeBoardManager()
    first = write_contact_record(
        manager, _summary({"CH01": 10.0}), data_root=tmp_path,
        timestamp="2026-09-18T10:00:00+00:00",
    )
    second = write_contact_record(
        manager, _summary({"CH01": 2.0}), data_root=tmp_path,
        timestamp="2026-09-18T11:00:00+00:00",
    )

    latest = find_latest_contact_record("conn-1", data_root=tmp_path)
    assert latest["measured_at"] == second["measured_at"]
    assert latest["channels"]["CH01"]["z_kohm"] == 2.0
    assert first["measured_at"] != second["measured_at"]


def test_RED_find_latest_contact_record_refuses_a_hand_edited_record(tmp_path):
    manager = _FakeBoardManager()
    write_contact_record(
        manager, _summary({"CH01": 1.0}), data_root=tmp_path,
        timestamp="2026-09-18T10:00:00+00:00",
    )
    directory = tmp_path / "conn-1"
    path = next(directory.glob("*.json"))
    body = json.loads(path.read_text(encoding="utf-8"))
    body["channels"]["CH01"]["z_kohm"] = 999.0  # tampered, digest now stale
    path.write_text(json.dumps(body), encoding="utf-8")

    with pytest.raises(ContactRecordError):
        find_latest_contact_record("conn-1", data_root=tmp_path)


def test_channel_kohm_from_summary_reads_emulator_z_kohm_shape():
    summary = {
        "channels": {
            "CH01": {"z_kohm": 4.2, "status": "GOOD", "evaluable": True},
            "CH02": {"z_kohm": None, "status": "RAILED", "evaluable": False},
        }
    }
    channels = channel_kohm_from_summary(summary)
    assert channels["CH01"]["z_kohm"] == 4.2
    assert channels["CH01"]["evaluable"] is True
    assert channels["CH02"]["z_kohm"] is None
    assert channels["CH02"]["evaluable"] is False


# ---------------------------------------------------------------------
# Round-33 fix-forward (eeg-review PR #228, findings F2/F4).
# ---------------------------------------------------------------------


@pytest.mark.parametrize("bad_value", [float("nan"), float("inf"), float("-inf")])
def test_RED_channel_kohm_from_summary_stores_non_finite_values_as_none(bad_value):
    """F2 (BLOCKER), writer half: a NaN/inf reading must never round-trip
    through the record as itself -- it is stored as None, exactly like a
    genuinely absent reading. (Negative values are NOT filtered here --
    the reader is responsible for rejecting those; see
    tests/test_eeg_preflight.py.)"""

    summary = {"channels": {"CH01": {"z_kohm": bad_value, "status": "OK", "evaluable": True}}}
    channels = channel_kohm_from_summary(summary)
    assert channels["CH01"]["z_kohm"] is None


def test_RED_find_latest_contact_record_refuses_an_identity_mismatch(tmp_path):
    """F4: a record found under connection E's directory but whose own
    board_identity.connection_identity names a different connection (for
    example, copied or symlinked in) must be refused, never accepted
    because the directory name alone matched."""

    manager_e = _FakeBoardManager(connection_identity="conn-E")
    record = write_contact_record(
        manager_e, _summary({"CH01": 3.0}), data_root=tmp_path,
        timestamp="2026-09-19T10:00:00+00:00",
    )
    # Copy E's record verbatim (digest still valid) into H's own directory.
    h_dir = tmp_path / "conn-H"
    h_dir.mkdir()
    (h_dir / "2026-09-19T100000Z.json").write_text(
        json.dumps(record, sort_keys=True, indent=2), encoding="utf-8"
    )

    with pytest.raises(ContactRecordError):
        find_latest_contact_record("conn-H", data_root=tmp_path)


def test_RED_find_latest_contact_record_refuses_a_schema_version_mismatch(tmp_path):
    manager = _FakeBoardManager()
    record = write_contact_record(
        manager, _summary({"CH01": 3.0}), data_root=tmp_path,
        timestamp="2026-09-19T10:00:00+00:00",
    )
    directory = tmp_path / "conn-1"
    path = next(directory.glob("*.json"))
    body = json.loads(path.read_text(encoding="utf-8"))
    body["schema_version"] = "experiment1_contact_record.v0"
    # Re-digest so this failure is specifically the schema check, not the
    # (already-covered) digest check.
    from eeg.operational_qc.contact_record import _canonical_json_sha256

    digested = {k: v for k, v in body.items() if k != "record_digest"}
    body["record_digest"] = _canonical_json_sha256(digested)
    path.write_text(json.dumps(body), encoding="utf-8")

    with pytest.raises(ContactRecordError):
        find_latest_contact_record("conn-1", data_root=tmp_path)


# ---------------------------------------------------------------------
# PM ruling, GitHub issue #2, comment 5743823802: the record carries the
# scan's phase (so a post-scan can be paired with its pre-scan) and is
# judged against the frozen phantom contact policy by
# evaluate_contact_record -- limits read from eeg.phantom_impedance_policy.
# ---------------------------------------------------------------------


def test_RED_write_contact_record_refuses_an_unknown_phase(tmp_path):
    with pytest.raises(ContactRecordError):
        write_contact_record(
            _FakeBoardManager(), _summary({"CH01": 3.0}), data_root=tmp_path, phase="during",
        )


def _full(value, **overrides):
    values = {f"CH{i:02d}": value for i in range(1, 17)}
    values.update(overrides)
    return values


def test_GREEN_find_pre_scan_for_returns_the_latest_earlier_passing_pre_scan(tmp_path):
    manager = _FakeBoardManager()
    write_contact_record(
        manager, _summary(_full(3.0)), data_root=tmp_path, phase="pre",
        timestamp="2026-09-19T09:00:00+00:00",
    )
    wanted = write_contact_record(
        manager, _summary(_full(4.0)), data_root=tmp_path, phase="pre",
        timestamp="2026-09-19T10:00:00+00:00",
    )
    write_contact_record(
        manager, _summary(_full(4.5)), data_root=tmp_path,
        timestamp="2026-09-19T10:30:00+00:00",
    )
    post = write_contact_record(
        manager, _summary(_full(5.0)), data_root=tmp_path, phase="post",
        timestamp="2026-09-19T11:00:00+00:00",
    )

    assert find_pre_scan_for(post, data_root=tmp_path) == wanted
    assert find_pre_scan_for(wanted, data_root=tmp_path) is None


def test_RED_F3_find_pre_scan_for_skips_a_failing_or_incomplete_pre_scan(tmp_path):
    # F3 ruling (human researcher, 2026-09-19): only a PASSING pre-scan on
    # the same connection is compared against.
    manager = _FakeBoardManager()
    passing = write_contact_record(
        manager, _summary(_full(20.0)), data_root=tmp_path, phase="pre",
        timestamp="2026-09-19T09:00:00+00:00",
    )
    write_contact_record(  # fails: CH03 over 500 kOhm
        manager, _summary(_full(20.0, CH03=600.0)), data_root=tmp_path, phase="pre",
        timestamp="2026-09-19T10:00:00+00:00",
    )
    write_contact_record(  # fails: CH05 at 0 kOhm is not evaluable
        manager, _summary(_full(20.0, CH05=0.0)), data_root=tmp_path, phase="pre",
        timestamp="2026-09-19T10:15:00+00:00",
    )
    write_contact_record(  # incomplete: 15 channels
        manager, _summary({f"CH{i:02d}": 20.0 for i in range(1, 16)}), data_root=tmp_path,
        phase="pre", timestamp="2026-09-19T10:30:00+00:00",
    )
    post = write_contact_record(
        manager, _summary(_full(25.0)), data_root=tmp_path, phase="post",
        timestamp="2026-09-19T11:00:00+00:00",
    )

    assert find_pre_scan_for(post, data_root=tmp_path) == passing


def test_RED_F3_find_pre_scan_for_returns_none_when_no_pre_scan_passes(tmp_path):
    manager = _FakeBoardManager()
    write_contact_record(
        manager, _summary(_full(20.0, CH03=600.0)), data_root=tmp_path, phase="pre",
        timestamp="2026-09-19T10:00:00+00:00",
    )
    post = write_contact_record(
        manager, _summary(_full(20.0)), data_root=tmp_path, phase="post",
        timestamp="2026-09-19T11:00:00+00:00",
    )

    assert find_pre_scan_for(post, data_root=tmp_path) is None


def _record(values, phase=None):
    return {
        "phase": phase,
        "channels": {
            label: {"z_kohm": value, "evaluable": value is not None, "status": "EVALUABLE ESTIMATE"}
            for label, value in values.items()
        },
    }


def test_evaluate_contact_record_reads_its_limits_from_the_policy_module():
    from eeg.phantom_impedance_policy import (
        phase_absolute_max_kohm,
        policy_limit,
        within_scan_max_to_median_ratio,
    )

    verdict = evaluate_contact_record(_record({f"CH{i:02d}": 10.0 for i in range(1, 17)}))

    assert verdict["passed"] is True
    assert verdict["policy"]["absolute_max_kohm"] == phase_absolute_max_kohm("pre")
    assert verdict["policy"]["within_scan_max_to_median_ratio"] == within_scan_max_to_median_ratio()
    assert verdict["policy"]["postflight_to_preflight_max_ratio"] == policy_limit(
        "postflight_to_preflight_max_ratio"
    )


def test_evaluate_contact_record_ratio_exactly_at_the_limit_passes():
    # Same `>` semantics as eeg.phantom_impedance_qc: 3.0x is within a 3x limit.
    values = {f"CH{i:02d}": 10.0 for i in range(1, 17)}
    values["CH16"] = 30.0
    verdict = evaluate_contact_record(_record(values))
    assert verdict["passed"] is True


def test_evaluate_contact_record_not_evaluable_channel_fails_and_skips_ratios():
    values = {f"CH{i:02d}": 10.0 for i in range(1, 17)}
    values["CH02"] = None
    values["CH16"] = 90.0
    verdict = evaluate_contact_record(_record(values))

    assert verdict["passed"] is False
    assert verdict["failed_channels"] == ["CH02"]
    assert verdict["failures"][0]["text"] == "CH02 not evaluable"
    assert verdict["median_kohm"] is None


# ---------------------------------------------------------------------
# Fix-forward on eeg-review PR #247 (comment 5744246005): evaluate_contact_record
# must judge exactly as eeg.phantom_impedance_qc does.
# ---------------------------------------------------------------------


def _all(value):
    return {f"CH{i:02d}": value for i in range(1, 17)}


def test_RED_F1_a_zero_kohm_channel_is_not_evaluable():
    # phantom_impedance_qc.py:330-335 requires an estimate > 0.
    values = _all(10.0)
    values["CH05"] = 0.0
    verdict = evaluate_contact_record(_record(values))

    assert verdict["passed"] is False
    assert verdict["failed_channels"] == ["CH05"]
    assert verdict["failures"][0]["rule"] == "not_evaluable"
    assert verdict["median_kohm"] is None


def test_RED_F1_nine_zero_channels_and_seven_at_450_fails():
    # Previously: median 0.0, the 3x rule silently skipped, passed=True.
    values = {f"CH{i:02d}": (0.0 if i <= 9 else 450.0) for i in range(1, 17)}
    verdict = evaluate_contact_record(_record(values))

    assert verdict["passed"] is False
    assert verdict["failed_channels"] == [f"CH{i:02d}" for i in range(1, 10)]
    assert all(f["rule"] == "not_evaluable" for f in verdict["failures"])


def _pre(values, **extra):
    record = _record(values, phase="pre")
    record["measured_at"] = "2026-09-19T14:00:00+00:00"
    record["scan_status"] = "completed"
    record.update(extra)
    return record


@pytest.mark.parametrize("bad_pre_value", [None, 0.0])
def test_RED_F2_a_post_scan_against_a_non_evaluable_pre_scan_fails(bad_pre_value):
    # Probe from the review: CH03 at 50 kOhm is 2.5x a 20 kOhm baseline, but
    # the pre-scan's CH03 is non-evaluable (or 0.0), so post/pre cannot be
    # judged -- the frozen pair QC fails that case (phantom_impedance_qc.py:
    # 447-451, 483-484); it must never fall through to a pass.
    pre_values = _all(20.0)
    pre_values["CH03"] = bad_pre_value
    post_values = _all(20.0)
    post_values["CH03"] = 50.0
    verdict = evaluate_contact_record(
        _record(post_values, phase="post"), pre_record=_pre(pre_values)
    )

    assert verdict["passed"] is False
    assert verdict["policy"]["pair_checked"] is False
    failure = verdict["failures"][-1]
    assert failure["rule"] == "pre_scan_not_evaluable"
    assert failure["channel"] == "CH03"
    assert "pre-scan 2026-09-19T14:00:00+00:00 is not evaluable on CH03" in failure["text"]
    assert "post/pre cannot be judged" in failure["text"]


def test_RED_F2_a_pre_scan_with_a_different_channel_set_fails():
    pre_values = _all(20.0)
    del pre_values["CH16"]
    verdict = evaluate_contact_record(
        _record(_all(20.0), phase="post"), pre_record=_pre(pre_values)
    )

    assert verdict["passed"] is False
    assert verdict["policy"]["pair_checked"] is False
    assert verdict["failures"][-1]["rule"] == "pre_scan_not_evaluable"
    assert "CH16" in verdict["failures"][-1]["text"]
    assert "post/pre cannot be judged" in verdict["failures"][-1]["text"]


def test_RED_F2_a_pre_scan_that_did_not_complete_fails():
    verdict = evaluate_contact_record(
        _record(_all(20.0), phase="post"),
        pre_record=_pre(_all(20.0), scan_status="recovery_required"),
    )

    assert verdict["passed"] is False
    assert verdict["failures"][-1]["rule"] == "pre_scan_not_evaluable"
    assert "did not complete" in verdict["failures"][-1]["text"]


def test_GREEN_F2_a_pairable_pre_scan_is_still_paired():
    verdict = evaluate_contact_record(
        _record(_all(30.0), phase="post"),
        pre_record=_pre(_all(20.0), scan_status="completed"),
    )

    assert verdict["passed"] is True
    assert verdict["policy"]["pair_checked"] is True


def _policy_with_status(status):
    from eeg.contracts.canonical_json import canonical_json_sha256
    from eeg.phantom_impedance_policy import load_active_phantom_impedance_policy

    policy = dict(load_active_phantom_impedance_policy())
    policy["status"] = status
    policy["investigator_approval"] = {"approved": False, "approved_by": None, "approved_at": None}
    unsigned = {k: v for k, v in policy.items() if k != "digest"}
    policy["digest"] = canonical_json_sha256(unsigned)
    return policy


@pytest.mark.parametrize("status", ["rejected", "superseded"])
def test_RED_F4_a_rejected_or_superseded_policy_is_refused(status):
    # phantom_impedance_qc.py:292-295.
    from eeg.phantom_impedance_policy import PhantomImpedancePolicyError

    with pytest.raises(PhantomImpedancePolicyError, match="Rejected or superseded"):
        evaluate_contact_record(_record(_all(10.0)), policy=_policy_with_status(status))


def test_GREEN_F4_a_candidate_policy_is_evaluable():
    verdict = evaluate_contact_record(_record(_all(10.0)), policy=_policy_with_status("candidate"))
    assert verdict["passed"] is True


def test_RED_F4_an_investigator_approved_override_is_applied():
    # The run manager's path (applied_phantom_limit, run_manager.py:1462-1466)
    # and phantom_impedance_qc.py:352-363 / 459-464 apply the investigator's
    # approved_values over the record's values. The numbers here are test
    # fixtures only -- no real limit changes.
    approval = {"approved_values": {
        "preflight_absolute_max": 100.0,
        "within_scan_max_to_median_ratio": 3.0,
        "postflight_to_preflight_max_ratio": 1.5,
    }}
    values = _all(80.0)
    values["CH07"] = 150.0  # 1.875x the median: only the 100 kOhm override fails it
    verdict = evaluate_contact_record(_record(values), investigator_approval=approval)

    assert verdict["passed"] is False
    assert verdict["failed_channels"] == ["CH07"]
    assert verdict["policy"]["absolute_max_kohm"] == 100.0
    assert verdict["policy"]["limit_sources"]["absolute_max_kohm"] == "investigator_approval"

    paired = evaluate_contact_record(
        _record(_all(35.0), phase="post"), pre_record=_pre(_all(20.0)),
        investigator_approval=approval,
    )
    assert paired["passed"] is False  # 1.75x > the 1.5x override
    assert paired["policy"]["postflight_to_preflight_max_ratio"] == 1.5


def test_RED_F3_a_post_scan_with_no_passing_pre_scan_fails():
    # F3 ruling (human researcher, 2026-09-19): "if there is none, step 7
    # fails with 'no passing pre-scan to compare against'".
    verdict = evaluate_contact_record(_record(_all(20.0), phase="post"))

    assert verdict["passed"] is False
    assert verdict["policy"]["pair_checked"] is False
    assert verdict["failures"] == [{
        "channel": None, "rule": "no_passing_pre_scan", "value_kohm": None,
        "text": "no passing pre-scan to compare against",
    }]
    # A standalone (non-post) scan is judged on its own, as before.
    assert evaluate_contact_record(_record(_all(20.0)))["passed"] is True
    assert evaluate_contact_record(_record(_all(20.0), phase="pre"))["passed"] is True


def test_GREEN_F4_no_approval_uses_the_policy_record_values():
    verdict = evaluate_contact_record(_record(_all(10.0)))
    assert set(verdict["policy"]["limit_sources"].values()) == {"policy_record"}
    assert verdict["policy"]["policy_status"] in {"candidate", "approved"}
