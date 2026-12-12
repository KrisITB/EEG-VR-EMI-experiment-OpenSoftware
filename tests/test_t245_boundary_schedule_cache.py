"""T-245: the D-47 boundary-contact schedule is parsed once per change.

``data/boundary_contact_schedule.json`` grows by roughly 1.7 MB per boundary
scan (52.6 MB measured on the rig, 2026-11-08). Every ``GET /api/campaign/
status`` poll used to parse it in full two or three times on the event loop.
These tests pin the cache contract: one parse per change, invalidation on a
write through the module's own writer and on an external replace or rewrite,
copies (never the shared cached state) handed to callers, thread safety, and
missing/empty/corrupt files behaving exactly as before.

D-175: the schedule is now an append-only log (``boundary_contact_schedule.v2.jsonl``);
the v1 fixtures here are converted on first read, and the writer brings the cache up to
date itself, so a read after a save through the module parses nothing.

The large fixture is generated under pytest's tmp dir, never in the repo and
never in the live ``data/`` directory.
"""

from __future__ import annotations

import asyncio
import json
import os
import random
import threading
import time
import types
from pathlib import Path

import pytest

import main
from eeg.protocol_execution import boundary_contact as bc


# --------------------------------------------------------------------------
# helpers


class _ParseCounter:
    """Stands in for the ``json`` module inside ``boundary_contact`` only."""

    def __init__(self) -> None:
        self.calls = 0
        self.on_loop: list[bool] = []

    def loads(self, *args, **kwargs):
        self.calls += 1
        try:
            asyncio.get_running_loop()
            self.on_loop.append(True)
        except RuntimeError:
            self.on_loop.append(False)
        return json.loads(*args, **kwargs)

    dumps = staticmethod(json.dumps)


def _clear_cache() -> None:
    with bc._CACHE_LOCK:
        bc._CACHE.clear()


@pytest.fixture(autouse=True)
def _fresh_cache():
    """Every test starts and ends with an empty cache, whatever ran before it
    (the 50 MB fixture is module-scoped, so its path is shared across tests)."""

    _clear_cache()
    yield
    _clear_cache()


@pytest.fixture
def counter(monkeypatch):
    proxy = _ParseCounter()
    monkeypatch.setattr(bc, "json", proxy)
    return proxy


def _block_args(run_id: str = "run_003", value: float = 41.0) -> dict:
    return dict(
        run_id=run_id,
        channels=["CH05"],
        values={"CH05": value},
        rule="postflight_policy (CH05 above limit)",
        next_action="regel",
        attempt_id="attempt_01",
        pair_generation=1,
        scientific_purpose="MAIN_EXPERIMENT",
        campaign_id="c-1",
    )


def _connection(purpose: str = "TECHNICAL_VALIDATION") -> dict:
    return {
        "hypothesis_name": "experiment1",
        "config_fingerprint": "f" * 16,
        "input_type": "watermelon_phantom",
        "scientific_purpose": purpose,
    }


def _big_record(rng: random.Random, run_number: int, floats_per_channel: int) -> dict:
    """A post-scan record shaped like the rig's (summary + roles.post.verdict)."""

    def channels():
        return {
            f"CH{c:02d}": {
                "blocking_reasons": [],
                "color": "green",
                "compatibility_estimate_kohm": rng.random() * 50,
                "evaluability_status": "evaluable",
                "evaluable": True,
                "layer_a": {
                    "active_sample_count": 2500,
                    "brainflow_output_units": "uV",
                    "channel": c,
                    "samples_uv": [rng.random() * 1000 for _ in range(floats_per_channel)],
                },
            }
            for c in range(1, 17)
        }

    run_id = f"run_{run_number:03d}"
    return {
        "scan_id": f"{run_id}-post-{1_700_000_000_000 + run_number}",
        "produced_by_run_id": run_id,
        "produced_by_attempt_id": "attempt_01",
        "connection": _connection(),
        "summary": {"all_channels_evaluable": True, "channel_count": 16, "channels": channels()},
        "roles": {
            "post": {
                "run_id": run_id,
                "rule": "postflight_policy",
                "verdict": {"passed": True, "input_type": "watermelon_phantom", "channels": channels()},
            },
            "pre": None,
        },
        "recorded_at": 1_700_000_000.0 + run_number,
    }


@pytest.fixture(scope="module")
def big_schedule_dir(tmp_path_factory) -> Path:
    """~50 MB schedule written with indent=2: 31 post-scans of ~0.9 MB each when
    compact (~1.6 MB indented), like the rig file (52.6 MB, 2026-11-08)."""

    rng = random.Random(245)
    post_scans = {}
    for number in range(1, 32):
        record = _big_record(rng, number, floats_per_channel=1320)
        post_scans[f"run_{number:03d}::attempt_01::TECHNICAL_VALIDATION"] = record
    last = post_scans["run_031::attempt_01::TECHNICAL_VALIDATION"]
    state = {
        "schema_version": bc.BOUNDARY_SCHEDULE_SCHEMA,
        "pending": last,
        "block": None,
        "history": [r["scan_id"] for r in post_scans.values()],
        "post_scans": post_scans,
    }
    base = tmp_path_factory.mktemp("t245_big")
    (base / bc.BOUNDARY_STATE_FILENAME).write_text(json.dumps(state, indent=2, sort_keys=True))
    return base


# --------------------------------------------------------------------------
# (a) one parse per change


def test_repeated_reads_parse_the_file_once(tmp_path, counter):
    bc.record_block(tmp_path, **_block_args())
    counter.calls = 0
    for _ in range(20):
        assert bc.active_block(tmp_path)["blocked_after_run_id"] == "run_003"
        bc.latest_post_verdict(tmp_path)
        bc.has_pending_scan(tmp_path)
        bc.find_block_history_for_run(tmp_path, run_id="run_003")
    # D-175: the writer already brought the cached replay up to date (it parsed
    # its own appended line), so the reads parse nothing at all.
    assert counter.calls == 0


def test_campaign_status_polls_parse_the_file_once(big_schedule_dir, counter, monkeypatch):
    from fastapi.testclient import TestClient

    monkeypatch.setattr(main.state.protocols, "base_dir", big_schedule_dir)
    client = TestClient(main.app)
    assert client.get("/api/campaign/status?purpose=main").status_code == 200
    after_first = counter.calls  # the one-time conversion + replay of the v1 fixture
    assert after_first >= 1
    for purpose in ["hardware_system_test", "main"] * 10:
        response = client.get(f"/api/campaign/status?purpose={purpose}")
        assert response.status_code == 200, response.text
    assert counter.calls == after_first


# --------------------------------------------------------------------------
# (b) invalidation


def test_a_write_through_the_writer_is_seen_by_the_next_read(tmp_path, counter):
    bc.record_block(tmp_path, **_block_args(value=41.0))
    assert bc.active_block(tmp_path)["values"] == {"CH05": 41.0}
    bc.record_block(tmp_path, **_block_args(value=99.0))
    assert bc.active_block(tmp_path)["values"] == {"CH05": 99.0}
    bc.resolve_block_with_scan(tmp_path, passed=True)
    assert bc.active_block(tmp_path) is None
    assert bc.find_block_history_for_run(tmp_path, run_id="run_003")["resolved_at"] is not None


def test_an_external_replace_with_a_new_inode_is_seen(tmp_path, counter):
    bc.record_block(tmp_path, **_block_args(value=41.0))
    assert bc.active_block(tmp_path)["values"] == {"CH05": 41.0}
    path = tmp_path / bc.BOUNDARY_LOG_FILENAME
    other = tmp_path / "replacement.jsonl"
    other.write_text(path.read_text().replace('"CH05":41.0', '"CH05":77.0'))
    os.replace(other, path)
    assert bc.active_block(tmp_path)["values"] == {"CH05": 77.0}


def test_a_same_size_in_place_rewrite_is_seen_even_with_mtime_restored(tmp_path, counter):
    bc.record_block(tmp_path, **_block_args(value=41.0))
    assert bc.active_block(tmp_path)["values"] == {"CH05": 41.0}
    path = tmp_path / bc.BOUNDARY_LOG_FILENAME
    before = os.stat(path)
    text = path.read_text()
    rewritten = text.replace('"CH05":41.0', '"CH05":52.0')
    assert len(rewritten) == len(text) and rewritten != text
    time.sleep(0.05)  # past the filesystem's timestamp tick
    with open(path, "r+") as fh:
        fh.write(rewritten)
    os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
    assert os.stat(path).st_ino == before.st_ino and os.stat(path).st_size == before.st_size
    assert bc.active_block(tmp_path)["values"] == {"CH05": 52.0}


def test_file_removed_after_a_cached_read_reads_as_empty(tmp_path, counter):
    bc.record_block(tmp_path, **_block_args())
    assert bc.active_block(tmp_path) is not None
    (tmp_path / bc.BOUNDARY_LOG_FILENAME).unlink()
    assert bc.active_block(tmp_path) is None
    assert bc.has_pending_scan(tmp_path) is False


def test_two_paths_to_one_file_share_one_cache_entry_and_one_parse(tmp_path, counter):
    real = tmp_path / "real"
    real.mkdir()
    bc.record_block(real, **_block_args())
    link = tmp_path / "link"
    link.symlink_to(real, target_is_directory=True)
    dotted = tmp_path / "real" / ".." / "real"
    counter.calls = 0
    for base in (real, link, dotted, real, link):
        assert bc.active_block(base)["blocked_after_run_id"] == "run_003"
    assert counter.calls == 0  # the writer's own refresh; no reader parses
    assert len(bc._CACHE) == 1
    bc.record_block(link, **_block_args(value=99.0))
    assert bc.active_block(real)["values"] == {"CH05": 99.0}


# --------------------------------------------------------------------------
# (c) speed on a ~50 MB fixture, and the first parse is off the event loop


def test_campaign_status_is_fast_after_the_first_call_on_a_50mb_schedule(big_schedule_dir, monkeypatch, capsys):
    from fastapi.testclient import TestClient

    size_mb = (big_schedule_dir / bc.BOUNDARY_STATE_FILENAME).stat().st_size / 1e6
    assert 45 <= size_mb <= 60, size_mb
    monkeypatch.setattr(main.state.protocols, "base_dir", big_schedule_dir)
    client = TestClient(main.app)
    timings = {}
    for purpose in ("hardware_system_test", "main"):
        # Touch the file so this purpose's first call sees a changed file.
        os.utime(big_schedule_dir / bc.BOUNDARY_STATE_FILENAME)
        start = time.perf_counter()
        assert client.get(f"/api/campaign/status?purpose={purpose}").status_code == 200
        first = time.perf_counter() - start
        cached = []
        for _ in range(10):
            start = time.perf_counter()
            assert client.get(f"/api/campaign/status?purpose={purpose}").status_code == 200
            cached.append(time.perf_counter() - start)
        timings[purpose] = (first, max(cached), sorted(cached)[len(cached) // 2])
    with capsys.disabled():
        for purpose, (first, worst, median) in timings.items():
            print(
                f"\n[T-245] {size_mb:.1f} MB schedule, {purpose}: first {first * 1000:.0f} ms, "
                f"cached median {median * 1000:.1f} ms, cached worst {worst * 1000:.1f} ms"
            )
    for purpose, (_first, worst, _median) in timings.items():
        # Bound loosened (review S3): the measured figures are printed above;
        # an uncached parse of this file takes seconds, so 150 ms still proves the cache.
        assert worst < 0.150, (purpose, worst)


def test_campaign_status_parses_the_schedule_off_the_event_loop(tmp_path, counter, monkeypatch):
    from fastapi.testclient import TestClient

    bc.record_block(tmp_path, **_block_args())
    monkeypatch.setattr(main.state.protocols, "base_dir", tmp_path)
    client = TestClient(main.app)
    counter.on_loop.clear()
    for purpose in ("hardware_system_test", "main"):
        os.utime(tmp_path / bc.BOUNDARY_LOG_FILENAME, ns=(1, time.time_ns()))
        assert client.get(f"/api/campaign/status?purpose={purpose}").status_code == 200
    assert counter.on_loop, "the status route never parsed the schedule"
    assert not any(counter.on_loop), counter.on_loop


# --------------------------------------------------------------------------
# (d) callers cannot corrupt the cache


def test_mutating_returned_views_does_not_change_the_next_read(tmp_path):
    bc.record_post_scan(
        tmp_path,
        run_id="run_001",
        connection=_connection(),
        summary={"channels": {"CH01": {"kohm": 3.0}}},
        post_role_verdict={"passed": True, "channels": {"CH01": {"kohm": 3.0}}},
        attempt_id="attempt_01",
    )
    bc.record_block(tmp_path, **_block_args())

    block = bc.active_block(tmp_path)
    block["values"]["CH05"] = -1
    block["channels"].append("CH99")
    block["rule"] = "tampered"
    verdict = bc.latest_post_verdict(tmp_path)
    verdict["channels"]["CH01"]["kohm"] = -1
    verdict["passed"] = False
    scan = bc.latest_post_scan(tmp_path)
    scan["summary"]["channels"]["CH01"]["kohm"] = -1
    shared = bc.pending_shared_scan(tmp_path, connection=_connection())
    shared["roles"]["post"]["verdict"]["passed"] = False
    stored = bc.post_scan_for_attempt(
        tmp_path, run_id="run_001", attempt_id="attempt_01", scientific_purpose="TECHNICAL_VALIDATION"
    )
    stored["summary"]["channels"]["CH01"]["kohm"] = -1
    history = bc.find_block_history_for_run(tmp_path, run_id="run_003")
    history["channels"].append("CH77")

    again = bc.active_block(tmp_path)
    assert again["values"] == {"CH05": 41.0} and again["channels"] == ["CH05"]
    assert again["rule"] == "postflight_policy (CH05 above limit)"
    assert bc.latest_post_verdict(tmp_path) == {"passed": True, "channels": {"CH01": {"kohm": 3.0}}}
    assert bc.latest_post_scan(tmp_path)["summary"]["channels"]["CH01"]["kohm"] == 3.0
    assert bc.pending_shared_scan(tmp_path, connection=_connection())["roles"]["post"]["verdict"]["passed"] is True
    assert bc.post_scan_for_attempt(
        tmp_path, run_id="run_001", attempt_id="attempt_01", scientific_purpose="TECHNICAL_VALIDATION"
    )["summary"]["channels"]["CH01"]["kohm"] == 3.0
    assert bc.find_block_history_for_run(tmp_path, run_id="run_003")["channels"] == ["CH05"]


def test_writers_do_not_mutate_state_a_reader_already_holds(tmp_path):
    bc.record_block(tmp_path, **_block_args())
    held = bc.active_block(tmp_path)
    bc.archive_block(tmp_path, campaign_id="c-1", reason="campaign_ended")
    assert held["blocked_after_run_id"] == "run_003"
    assert bc.active_block(tmp_path) is None


def test_each_save_appends_one_line_and_never_rewrites_earlier_bytes(tmp_path):
    """D-175 (replaces the v1 byte-identity test): the log only grows."""

    bc.record_block(tmp_path, **_block_args())
    path = tmp_path / bc.BOUNDARY_LOG_FILENAME
    first = path.read_bytes()
    bc.active_block(tmp_path)  # populate the cache
    bc.archive_block(tmp_path, campaign_id="c-1", reason="campaign_ended")
    second = path.read_bytes()
    assert second.startswith(first) and len(second.splitlines()) == len(first.splitlines()) + 1
    lines = [json.loads(line) for line in second.splitlines()]
    assert lines[0]["op"] == "header" and lines[0]["converted_from"] is None
    assert lines[1]["set"]["block"]["values"] == {"CH05": 41.0}
    assert lines[2]["set"]["block"] is None and lines[2]["history_append"][0]["block_archived"] == "run_003"
    assert bc.read_view(tmp_path, "block", "pending") == {"block": None, "pending": None}


# --------------------------------------------------------------------------
# (e) concurrent readers and a writer


def test_concurrent_readers_never_see_stale_or_torn_state(tmp_path):
    bc.record_block(tmp_path, **_block_args(value=0.0))
    errors: list[BaseException] = []
    done = threading.Event()
    last_written = {"value": 0.0}

    def writer():
        try:
            for i in range(1, 60):
                bc.record_block(tmp_path, **_block_args(value=float(i)))
                last_written["value"] = float(i)
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)
        finally:
            done.set()

    def reader():
        seen = -1.0
        try:
            while not done.is_set():
                block = bc.active_block(tmp_path)
                value = block["values"]["CH05"]
                assert value >= seen, (value, seen)  # never goes back to an older write
                seen = value
                block["values"]["CH05"] = -5.0  # must not leak into other readers
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=reader) for _ in range(4)] + [threading.Thread(target=writer)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)
    assert not errors, errors
    assert bc.active_block(tmp_path)["values"]["CH05"] == last_written["value"] == 59.0


def test_a_write_in_one_thread_is_seen_immediately_by_another(tmp_path):
    bc.record_block(tmp_path, **_block_args(value=1.0))
    assert bc.active_block(tmp_path)["values"]["CH05"] == 1.0
    worker = threading.Thread(target=lambda: bc.record_block(tmp_path, **_block_args(value=2.0)))
    worker.start()
    worker.join()
    assert bc.active_block(tmp_path)["values"]["CH05"] == 2.0


# --------------------------------------------------------------------------
# (f) missing / empty / corrupt behave exactly as before


def test_missing_file_reads_as_empty(tmp_path):
    assert bc.active_block(tmp_path) is None
    assert bc.latest_post_verdict(tmp_path) is None
    assert bc.latest_post_scan(tmp_path) is None
    assert bc.has_pending_scan(tmp_path) is False
    assert bc.find_block_history_for_run(tmp_path, run_id="run_001") is None
    assert bc.post_scan_for_attempt(tmp_path, run_id="run_001", attempt_id=None) is None
    assert bc.pending_shared_scan(tmp_path, connection=_connection()) is None


@pytest.mark.parametrize("content", ["", "{not json", "[1, 2]", '"text"'])
def test_empty_or_corrupt_file_fails_closed_every_time(tmp_path, content):
    (tmp_path / bc.BOUNDARY_STATE_FILENAME).write_text(content)
    for _ in range(2):
        with pytest.raises(bc.BoundaryContactStateError):
            bc.active_block(tmp_path)
        with pytest.raises(bc.BoundaryContactStateError):
            bc.has_pending_scan(tmp_path)
        with pytest.raises(bc.BoundaryContactStateError):
            bc.record_block(tmp_path, **_block_args())


def test_a_corrupt_parse_is_not_cached_and_a_good_cache_is_not_served_over_corruption(tmp_path):
    bc.record_block(tmp_path, **_block_args())
    assert bc.active_block(tmp_path) is not None
    path = tmp_path / bc.BOUNDARY_LOG_FILENAME
    good = path.read_text()
    broken = tmp_path / "broken.json"
    broken.write_text("{truncated")
    os.replace(broken, path)
    with pytest.raises(bc.BoundaryContactStateError):
        bc.active_block(tmp_path)
    repaired = tmp_path / "repaired.json"
    repaired.write_text(good)
    os.replace(repaired, path)
    assert bc.active_block(tmp_path)["blocked_after_run_id"] == "run_003"


def test_campaign_attempt_table_and_preflight_read_through_the_module(tmp_path, counter, monkeypatch):
    """The two modules that used to parse the file themselves now use the accessor."""

    from eeg import campaign_attempt_table, eeg_preflight

    bc.record_post_scan(
        tmp_path,
        run_id="run_001",
        connection=_connection(),
        summary={"channels": {}},
        post_role_verdict={"passed": True},
        attempt_id="attempt_01",
    )
    bc.record_block(tmp_path, **_block_args())
    counter.calls = 0
    bc.active_block(tmp_path)

    def _no_private_parse(*_a, **_k):
        raise AssertionError("parsed the schedule itself instead of using boundary_contact")

    strict = types.SimpleNamespace(loads=_no_private_parse, dumps=json.dumps)
    monkeypatch.setattr(campaign_attempt_table, "json", strict)
    monkeypatch.setattr(eeg_preflight, "json", strict)
    blocks = campaign_attempt_table._block_records(tmp_path)
    assert [b["blocked_after_run_id"] for b in blocks] == ["run_003"]
    blocks[0]["channels"].append("CH99")
    pending = eeg_preflight._pending_boundary_scan_for(
        tmp_path,
        hypothesis_name="experiment1",
        config_fingerprint="f" * 16,
        input_type="watermelon_phantom",
        scientific_purpose="TECHNICAL_VALIDATION",
    )
    assert pending is not None and pending["produced_by_run_id"] == "run_001"
    pending["roles"]["post"]["verdict"]["passed"] = False
    assert counter.calls == 0  # nothing re-parsed: both read the module's cached replay
    assert bc.active_block(tmp_path)["channels"] == ["CH05"]
    assert bc.latest_post_verdict(tmp_path) == {"passed": True}


def test_attempt_table_still_treats_an_unreadable_schedule_as_no_blocks(tmp_path):
    from eeg import campaign_attempt_table

    (tmp_path / bc.BOUNDARY_STATE_FILENAME).write_text("{corrupt")
    assert campaign_attempt_table._block_records(tmp_path) == []


def test_unreadable_schedule_still_counts_as_block_active_for_the_campaign(tmp_path):
    from eeg.campaign import CampaignOrchestrator

    def boundary_block():
        return bc.active_block(tmp_path)

    (tmp_path / bc.BOUNDARY_STATE_FILENAME).write_text("{corrupt")
    fake = types.SimpleNamespace(_executor=types.SimpleNamespace(boundary_block=boundary_block))
    assert CampaignOrchestrator._boundary_block_active(fake) is True
