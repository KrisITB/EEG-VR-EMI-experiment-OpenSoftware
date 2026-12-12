"""Concurrency coverage for the current acquisition bundle catalog."""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import eeg.contracts.bundle_catalog as bundle_catalog_module
from eeg.contracts.bundle_catalog import Phase7A1BundleCatalog


def _run_concurrently(*operations) -> None:
    barrier = threading.Barrier(len(operations))
    errors: list[BaseException] = []

    def invoke(operation) -> None:
        try:
            barrier.wait()
            operation()
        except BaseException as exc:  # pragma: no cover - surfaced below
            errors.append(exc)

    threads = [threading.Thread(target=invoke, args=(operation,)) for operation in operations]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)
    assert all(not thread.is_alive() for thread in threads)
    assert not errors


def _slow_atomic(monkeypatch, module) -> None:
    original = module.atomic_json_replace

    def delayed(path, value) -> None:
        time.sleep(0.05)
        original(path, value)

    monkeypatch.setattr(module, "atomic_json_replace", delayed)


def _bundle_revision(data_root: Path, run_id: str, revision_id: str) -> tuple[Path, Path]:
    run_dir = data_root / "acquisitions" / run_id
    revision_dir = run_dir / "bundle_revisions" / "r1"
    revision_dir.mkdir(parents=True)
    (revision_dir / "run_bundle_seal.v1.json").write_text(json.dumps({
        "seal_id": f"{revision_id}-seal",
        "seal_digest": f"sha256:{revision_id:0<64}"[:71],
    }), encoding="utf-8")
    (revision_dir / "sealed_run_bundle_manifest.v1.json").write_text(
        json.dumps({"scientific_purpose": "PIPELINE_TEST"}), encoding="utf-8",
    )
    (revision_dir / "bundle_revision.v1.json").write_text(json.dumps({
        "run_id": run_id,
        "bundle_revision_id": revision_id,
    }), encoding="utf-8")
    return run_dir, revision_dir


def test_bundle_catalog_preserves_two_concurrent_writers(tmp_path: Path, monkeypatch) -> None:
    _slow_atomic(monkeypatch, bundle_catalog_module)
    def verified(_data_root, run_dir, revision_dir):
        revision_root = Path(revision_dir).resolve(strict=False)
        return SimpleNamespace(
            run_dir=Path(run_dir).resolve(strict=False),
            revision_dir=revision_root,
            revision=json.loads((revision_root / "bundle_revision.v1.json").read_text(encoding="utf-8")),
            bundle_manifest=json.loads(
                (revision_root / "sealed_run_bundle_manifest.v1.json").read_text(encoding="utf-8")
            ),
            bundle_seal=json.loads((revision_root / "run_bundle_seal.v1.json").read_text(encoding="utf-8")),
        )
    monkeypatch.setattr(bundle_catalog_module, "verify_bundle_publication", verified)
    catalog = Phase7A1BundleCatalog(tmp_path)
    first = _bundle_revision(tmp_path, "run-a", "revision-a")
    second = _bundle_revision(tmp_path, "run-b", "revision-b")

    _run_concurrently(lambda: catalog.register(*first), lambda: catalog.register(*second))

    assert {item["run_id"] for item in catalog.load()["entries"]} == {"run-a", "run-b"}
