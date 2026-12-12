"""The harness's own ``campaign_state.json`` declaration (PR #672 review S3/S4).

``eeg.testing.synthetic_runtime._declare_harness_campaign_state`` writes the isolated harness workspace's
campaign state for its own scope (``harness-workspace-<id>``, D-106) so the STRICT closure rule
(``eeg.protocols.sd_campaign_closure``) lets the harness's own handoff scan attach. It must:

* write only for a harness scope id, and exactly that id (S4);
* never overwrite an existing state file -- by an exclusive create, not check-then-write (S4);
* never write into the live data root, even when the request-supplied workspace path points at it (S3).

Pure file-system unit tests; no hardware, no server.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from eeg.protocols.sd_campaign_closure import CampaignClosureReader
from eeg.testing import synthetic_runtime
from eeg.testing.synthetic_runtime import (
    HARNESS_CAMPAIGN_SCOPE_PREFIX,
    _declare_harness_campaign_state,
    finalize_synthetic_acquisition,
)

pytestmark = pytest.mark.tier1

HARNESS_ID = f"{HARNESS_CAMPAIGN_SCOPE_PREFIX}ws-0001"


def _tree(root: Path) -> dict:
    if not root.exists():
        return {}
    return {
        path.relative_to(root).as_posix(): (path.read_bytes() if path.is_file() else None)
        for path in sorted(root.rglob("*"))
    }


@pytest.mark.parametrize("campaign_id", [None, "", "   ", "single-run-abc", "a" * 32, "harness-workspace"])
def test_a_non_harness_id_writes_nothing(tmp_path, campaign_id):
    data = tmp_path / "ws" / "data"
    data.mkdir(parents=True)
    _declare_harness_campaign_state(data, campaign_id)
    assert _tree(data) == {}


def test_a_harness_id_writes_exactly_that_id_and_the_scan_reads_it_open(tmp_path):
    data = tmp_path / "ws" / "data"
    data.mkdir(parents=True)
    _declare_harness_campaign_state(data, f"  {HARNESS_ID}  ")
    value = json.loads((data / "campaign_state.json").read_text(encoding="utf-8"))
    assert value["campaign_id"] == HARNESS_ID
    assert value["state"] != "ended"
    assert list(_tree(data)) == ["campaign_state.json"]  # no temporary file left behind
    reader = CampaignClosureReader(data)
    assert reader.closure_for(purpose="PIPELINE_TEST", campaign_id=HARNESS_ID, run_id="run_001") is None


@pytest.mark.parametrize(
    "existing",
    [
        json.dumps({"campaign_id": "another-campaign", "state": "ended"}).encode("utf-8"),
        json.dumps({"campaign_id": HARNESS_ID, "state": "complete", "extra": 1}).encode("utf-8"),
        b"{not json",
    ],
    ids=["another_campaign", "same_campaign", "unreadable"],
)
def test_an_existing_state_file_is_left_byte_identical(tmp_path, existing):
    data = tmp_path / "ws" / "data"
    data.mkdir(parents=True)
    path = data / "campaign_state.json"
    path.write_bytes(existing)
    mtime = path.stat().st_mtime_ns
    _declare_harness_campaign_state(data, HARNESS_ID)
    assert path.read_bytes() == existing
    assert path.stat().st_mtime_ns == mtime
    assert list(_tree(data)) == ["campaign_state.json"]


def test_a_state_file_appearing_after_any_check_is_still_not_overwritten(tmp_path, monkeypatch):
    """S4: the write is an exclusive create, so a file created by someone else first always wins."""

    data = tmp_path / "ws" / "data"
    data.mkdir(parents=True)
    path = data / "campaign_state.json"
    racing = b'{"campaign_id": "raced-in", "state": "complete"}'
    real_exists = Path.exists
    raced = []

    def exists_then_race(self, *args, **kwargs):
        result = real_exists(self, *args, **kwargs)
        if self == path and not result:
            path.write_bytes(racing)  # another writer gets in between a check and the write
            raced.append(True)
        return result

    monkeypatch.setattr(Path, "exists", exists_then_race)
    _declare_harness_campaign_state(data, HARNESS_ID)
    monkeypatch.setattr(Path, "exists", real_exists)
    if raced:
        # A check was made and another writer got in after it: its file must survive untouched.
        assert path.read_bytes() == racing
    else:
        # No exists() check at all (a pure exclusive create): the harness file was written first.
        assert json.loads(path.read_text(encoding="utf-8"))["campaign_id"] == HARNESS_ID
    assert list(_tree(data)) == ["campaign_state.json"]


@pytest.mark.parametrize("where", ["equal", "inside", "contains"])
def test_the_live_data_root_is_never_written(tmp_path, where):
    live = tmp_path / "live" / "data"
    live.mkdir(parents=True)
    target = {"equal": live, "inside": live / "nested", "contains": tmp_path / "live"}[where]
    target.mkdir(parents=True, exist_ok=True)
    before = _tree(tmp_path / "live")
    with pytest.raises(ValueError, match="live data root"):
        _declare_harness_campaign_state(target, HARNESS_ID, live_data_root=live)
    assert _tree(tmp_path / "live") == before


def test_finalize_refuses_a_workspace_whose_data_root_is_the_live_root_before_anything(tmp_path):
    """S3: the independent-stage route passes a request-supplied ``workspace_path``; when its data root is
    the live data root, finalisation refuses before it reads or writes anything."""

    workspace = tmp_path / "live"
    live = workspace / "data"
    live.mkdir(parents=True)
    before = _tree(workspace)
    acquisition = {"run_id": "run_001", "run_dir": str(live / "experiment1" / "pipeline_test" / "x" / "run_001")}
    with pytest.raises(ValueError, match="live data root"):
        finalize_synthetic_acquisition(workspace, acquisition, {}, live_data_root=live)
    assert _tree(workspace) == before
    assert not (live / "campaign_state.json").exists()


def test_the_independent_stage_route_passes_the_live_data_root():
    """The route that takes ``workspace_path`` from the request hands the live data root to the finalizer."""

    import inspect

    import eeg.routes_data as routes_data

    source = inspect.getsource(routes_data)
    start = source.index("finalize_synthetic_acquisition,\n")
    call = source[start:start + 1500]
    assert "live_data_root=" in call, call
    assert "live_data_root" in inspect.signature(finalize_synthetic_acquisition).parameters
    assert synthetic_runtime._declare_harness_campaign_state is _declare_harness_campaign_state


def test_the_independent_stage_route_falls_back_to_the_protocols_base_dir_for_the_live_root():
    """F-1: a registry without ``data_root`` must not turn the S3 guard off (None returns silently)."""

    import inspect

    import eeg.routes_data as routes_data

    source = inspect.getsource(routes_data)
    start = source.index("finalize_synthetic_acquisition,\n")
    call = source[start:start + 800]
    assert "live_data_root_for(state)" in call, call
    assert "protocols.base_dir" in inspect.getsource(routes_data.live_data_root_for)


def test_the_live_root_fallback_is_behavioural_for_a_registry_without_data_root(tmp_path):
    """F-1 (behavioural): with no ``data_root`` on the registry the guard still has a live root (the
    protocols base dir): a workspace outside it passes the guard, one inside it is refused."""

    from types import SimpleNamespace

    from eeg.routes_data import live_data_root_for

    base = tmp_path / "data"
    base.mkdir()
    state = SimpleNamespace(attempt_registry=SimpleNamespace(), protocols=SimpleNamespace(base_dir=base))
    live = live_data_root_for(state)
    assert live == base

    inside = base / "ws"
    inside.mkdir()
    with pytest.raises(ValueError, match="live data root"):
        finalize_synthetic_acquisition(inside, {"run_id": "r", "run_dir": str(inside / "data" / "r")}, {}, live_data_root=live)
    # data root of the workspace *is* the live root
    with pytest.raises(ValueError, match="live data root"):
        finalize_synthetic_acquisition(tmp_path, {"run_id": "r", "run_dir": str(base / "r")}, {}, live_data_root=live)

    outside = tmp_path / ".w" / "ws"
    (outside / "data").mkdir(parents=True)
    # Outside the live root the S3 guard passes; the call then fails for a different reason.
    with pytest.raises(Exception) as excinfo:
        finalize_synthetic_acquisition(outside, {"run_id": "r", "run_dir": str(tmp_path / "elsewhere" / "r")}, {}, live_data_root=live)
    assert "live data root" not in str(excinfo.value)


def test_a_registry_with_data_root_uses_it_as_the_live_root(tmp_path):
    from types import SimpleNamespace

    from eeg.routes_data import live_data_root_for

    state = SimpleNamespace(attempt_registry=SimpleNamespace(data_root=tmp_path / "reg"),
                            protocols=SimpleNamespace(base_dir=tmp_path / "other"))
    assert live_data_root_for(state) == tmp_path / "reg"
