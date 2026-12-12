"""P7b fix round, eeg-review F1 at the conductor level (slow; two synthetic Runs).

A queued manifest write of the Run fails on the writer thread (ENOSPC injected on
the payload that first carries ``master_sequence_complete``). Before P7b that write
raised on the conductor's main path: the Run ended ABORTED with ``str(exc)`` as its
reason. Required now: the same outcome, and the failure recorded in the Run's
manifest (``warnings``: ``manifest_background_write_failed``) so the hashed final
``protocol_runtime.json`` carries it.

* checkpoint: the conductor's checkpoint after ``master_sequence_complete`` raises
  it on the main path (the before-P7b abort path, same reason);
* no checkpoint (the checkpoint disabled, as for a stop that does not come from
  the main path): the best-effort ``physical_main_sd_close`` record is written
  and does not swallow it, and ``stop()`` turns the "ended" stop into ABORTED with
  the same reason; nothing is left half done (raw files inventoried).
"""

from __future__ import annotations

import hashlib
import json
import shutil
import uuid
from pathlib import Path

import pytest

pytestmark = [pytest.mark.slow]


async def _run(request, monkeypatch, *, checkpoint: bool) -> dict:
    import eeg.protocols.run_manager as run_manager_module
    import eeg.testing.synthetic_runtime as synthetic_runtime
    from eeg.acquisition.io import atomic_write_bytes
    from eeg.protocol_execution.conductor import ProtocolConductor
    from eeg.protocols.manifest_writer import OrderedManifestWriter
    from eeg.testing.contracts import ClockMode, TestingWorkflowConfig

    task_root = Path.cwd() / ".s" / uuid.uuid4().hex[:6]
    request.addfinalizer(lambda: shutil.rmtree(task_root, ignore_errors=True))
    seen: dict = {"stops": [], "failed": []}

    def flaky(path, payload):
        if not seen["failed"] and b'"master_sequence_complete"' in payload:
            seen["failed"].append(str(path))
            raise OSError(28, "No space left on device (P7b fix-round test)")
        atomic_write_bytes(path, payload)

    monkeypatch.setattr(synthetic_runtime, "OrderedManifestWriter",
                        lambda: OrderedManifestWriter(write_bytes=flaky))
    if not checkpoint:
        monkeypatch.setattr(ProtocolConductor, "_raise_background_manifest_write_failure", lambda self: None)
    real_stop = run_manager_module.ProtocolRunManager.stop

    def capturing_stop(self, *args, **kwargs):
        run_dir = Path(self.active_run.run_dir) if self.active_run is not None else None
        result = real_stop(self, *args, **kwargs)
        seen["stops"].append({"kwargs": kwargs, "run_dir": run_dir, "result": result})
        return result

    monkeypatch.setattr(run_manager_module.ProtocolRunManager, "stop", capturing_stop)
    try:
        await synthetic_runtime.execute_synthetic_single_run(
            task_root / "ws",
            TestingWorkflowConfig(
                profile_id="synthetic_full_campaign.v1", clock_mode=ClockMode.VIRTUAL,
                run_slot=1, seed=913682553, workspace_id=f"p7b-fix-{int(checkpoint)}",
            ),
            acquisition_only=True,
        )
    except Exception as exc:  # noqa: BLE001 -- an aborted Run may end the acquisition with an error
        seen["acquisition_error"] = exc
    return seen


def _final(seen: dict) -> tuple[dict, dict]:
    stop = next(item for item in seen["stops"] if item["run_dir"] is not None)
    runtime = stop["run_dir"] / "raw" / "host_events" / "protocol_runtime.json"
    raw = runtime.read_bytes()
    authority = json.loads((stop["run_dir"] / "run_manifest.json").read_text())
    inventory = {item["relative_path"]: item["sha256"]
                 for item in authority["operational_metadata"]["raw_files"]}
    assert inventory["raw/host_events/protocol_runtime.json"] == "sha256:" + hashlib.sha256(raw).hexdigest()
    return json.loads(raw), stop


def _assert_aborted_with_the_failure(manifest: dict) -> None:
    assert manifest["status"] == "aborted"
    assert manifest["abort_reason"].startswith("[Errno 28] No space left on device (P7b fix-round test)")
    warnings = [w for w in manifest.get("warnings") or [] if w.get("code") == "manifest_background_write_failed"]
    assert len(warnings) == 1, manifest.get("warnings")
    assert warnings[0]["errno"] == 28 and warnings[0]["error_type"] == "OSError"
    assert warnings[0]["failed_at"].endswith("+00:00")


@pytest.mark.asyncio
async def test_checkpoint_ends_the_run_aborted_like_before_and_records_the_failure(request, monkeypatch):
    seen = await _run(request, monkeypatch, checkpoint=True)
    assert seen["failed"], "the injected failure never happened"
    manifest, stop = _final(seen)
    # The before-P7b path: the conductor's abort handler stops with status aborted.
    assert stop["kwargs"].get("status") == "aborted"
    _assert_aborted_with_the_failure(manifest)


@pytest.mark.asyncio
async def test_without_the_checkpoint_stop_still_ends_it_aborted_and_records_it(request, monkeypatch):
    seen = await _run(request, monkeypatch, checkpoint=False)
    assert seen["failed"], "the injected failure never happened"
    manifest, stop = _final(seen)
    assert stop["kwargs"].get("status") == "ended"  # the conductor asked for a normal end
    _assert_aborted_with_the_failure(manifest)  # stop() made it aborted, no stale raise
    events = [e["type"] for e in manifest["events"]]
    assert "physical_main_sd_close" in events or "master_sequence_complete" in events
