"""P7b task 2, the Run-stop sequence through a real synthetic Run (slow).

One synthetic Run (virtual clock, the same ``ProtocolRunManager`` wiring as the
live server: ``manifest_writer=OrderedManifestWriter()``). At the moment
``stop()`` inventories ``raw/`` (``record_raw_files``, the hashing):

* the writer has nothing queued or in flight, and no temporary file of it is in
  ``raw/``;
* ``protocol_runtime.json`` on disk is byte-identical to what the synchronous
  path writes from the same in-memory manifest (``json_payload_bytes`` of
  ``_json_safe(manifest)``), so its inventoried sha256 is that digest;
* the Run's in-Run rewrites really went through the writer thread.
"""

from __future__ import annotations

import hashlib
import shutil
import uuid
from pathlib import Path

import pytest

pytestmark = [pytest.mark.slow]


@pytest.mark.asyncio
async def test_run_stop_drains_the_writer_before_hashing_and_digests_match(request, monkeypatch):
    import eeg.protocols.run_manager as run_manager_module
    from eeg.acquisition.io import json_payload_bytes
    from eeg.protocols.manifest_writer import OrderedManifestWriter
    from eeg.research_provenance import ResearchProvenanceStore
    from eeg.testing.contracts import ClockMode, TestingWorkflowConfig
    from eeg.testing.synthetic_runtime import execute_synthetic_single_run

    task_root = Path.cwd() / ".s" / uuid.uuid4().hex[:6]
    request.addfinalizer(lambda: shutil.rmtree(task_root, ignore_errors=True))
    seen: dict = {"submits": 0, "managers": []}

    real_submit = OrderedManifestWriter.submit

    def counting_submit(self, path, payload):
        seen["submits"] += 1
        return real_submit(self, path, payload)

    monkeypatch.setattr(OrderedManifestWriter, "submit", counting_submit)
    real_stop = run_manager_module.ProtocolRunManager.stop

    def capturing_stop(self, *args, **kwargs):
        seen["managers"].append(self)
        return real_stop(self, *args, **kwargs)

    monkeypatch.setattr(run_manager_module.ProtocolRunManager, "stop", capturing_stop)
    real_record = ResearchProvenanceStore.record_raw_files

    def checking_record(self, attempt_dir, files):
        files = list(files)
        manager = seen["managers"][-1]
        writer = manager.manifest_writer
        runtime = Path(attempt_dir) / "raw" / "host_events" / "protocol_runtime.json"
        expected = json_payload_bytes(run_manager_module._json_safe(manager._manifest))
        seen["check"] = {
            "writer": isinstance(writer, OrderedManifestWriter),
            "pending": writer.pending() if writer else None,
            "tmp_files": sorted(p.name for p in runtime.parent.iterdir() if p.name.startswith(".tmp-")),
            "identical": runtime.read_bytes() == expected,
            "expected_sha256": "sha256:" + hashlib.sha256(expected).hexdigest(),
            "listed": sorted(Path(p).name for _role, p in files),
        }
        result = real_record(self, attempt_dir, files)
        seen["inventory"] = {item["relative_path"]: item["sha256"] for item in result}
        return result

    monkeypatch.setattr(ResearchProvenanceStore, "record_raw_files", checking_record)
    result = await execute_synthetic_single_run(
        task_root / "ws",
        TestingWorkflowConfig(
            profile_id="synthetic_full_campaign.v1",
            clock_mode=ClockMode.VIRTUAL,
            run_slot=1,
            seed=913682553,
            workspace_id="p7b-run-stop",
        ),
        acquisition_only=True,
    )
    assert result["run_id"] == "run_001"
    check = seen["check"]
    assert check["writer"] is True
    assert check["pending"] == 0
    assert check["tmp_files"] == []
    assert check["identical"] is True
    assert "protocol_runtime.json" in check["listed"]
    assert seen["submits"] > 0, "no in-Run write went through the writer thread"
    # The inventoried digest of protocol_runtime.json is the synchronous path's digest.
    assert seen["inventory"]["raw/host_events/protocol_runtime.json"] == check["expected_sha256"]
