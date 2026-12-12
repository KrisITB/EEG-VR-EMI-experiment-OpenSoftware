from __future__ import annotations

from pathlib import Path

import pytest

import eeg.acquisition.io as acquisition_io


def test_atomic_write_removes_temporary_file_when_replace_fails(
    tmp_path: Path,
    monkeypatch,
) -> None:
    destination = tmp_path / "state.json"
    destination.write_bytes(b"previous")

    def fail_replace(_source, _destination) -> None:
        raise OSError("injected replace failure")

    monkeypatch.setattr(acquisition_io.os, "replace", fail_replace)

    with pytest.raises(OSError, match="injected replace failure"):
        acquisition_io.atomic_write_bytes(destination, b"replacement")

    assert destination.read_bytes() == b"previous"
    assert not list(tmp_path.glob(".tmp-*"))
