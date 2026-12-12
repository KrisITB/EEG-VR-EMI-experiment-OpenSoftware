"""Config writer F8/F9: unwritable directory and symlinked config path.

Both must surface a plain-English StudyConfigError (never a raw OSError),
leave the original file/link byte-identical, and leave no temp file behind.
"""

from __future__ import annotations

import os
import shutil

import pytest

from eeg.study_config import ACTIVE_CONFIG_PATH, StudyConfigError, apply_edits

pytestmark = pytest.mark.tier1

EDIT = {"operational_qc_thresholds.thresholds.sync_anchors_min_count": 7}


@pytest.fixture()
def config_copy(tmp_path):
    path = tmp_path / "study_config.yaml"
    shutil.copyfile(ACTIVE_CONFIG_PATH, path)
    return path


def test_unwritable_directory_gives_plain_error_and_leaves_file_untouched(config_copy, monkeypatch):
    before = config_copy.read_bytes()

    def deny(*args, **kwargs):
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr("eeg.study_config.tempfile.mkstemp", deny)
    with pytest.raises(StudyConfigError) as info:
        apply_edits(EDIT, path=config_copy)
    message = str(info.value)
    assert str(config_copy) in message
    assert "nothing was written" in message
    assert config_copy.read_bytes() == before
    assert [p.name for p in config_copy.parent.iterdir()] == [config_copy.name]


def test_replace_failure_gives_plain_error_and_removes_temp_file(config_copy, monkeypatch):
    before = config_copy.read_bytes()

    def fail(*args, **kwargs):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr("eeg.study_config.os.replace", fail)
    with pytest.raises(StudyConfigError, match="nothing was written"):
        apply_edits(EDIT, path=config_copy)
    assert config_copy.read_bytes() == before
    assert [p.name for p in config_copy.parent.iterdir()] == [config_copy.name]


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores directory permissions")
def test_really_read_only_directory_gives_plain_error(config_copy):
    before = config_copy.read_bytes()
    config_copy.parent.chmod(0o555)
    try:
        with pytest.raises(StudyConfigError, match="nothing was written"):
            apply_edits(EDIT, path=config_copy)
    finally:
        config_copy.parent.chmod(0o755)
    assert config_copy.read_bytes() == before
    assert [p.name for p in config_copy.parent.iterdir()] == [config_copy.name]


def test_symlinked_config_path_is_refused_and_link_and_target_untouched(tmp_path):
    real = tmp_path / "real" / "study_config.yaml"
    real.parent.mkdir()
    shutil.copyfile(ACTIVE_CONFIG_PATH, real)
    link = tmp_path / "study_config.yaml"
    link.symlink_to(real)
    before = real.read_bytes()
    with pytest.raises(StudyConfigError) as info:
        apply_edits(EDIT, path=link)
    assert "symbolic link" in str(info.value)
    assert str(link) in str(info.value)
    assert link.is_symlink() and link.resolve() == real.resolve()
    assert real.read_bytes() == before
    assert sorted(p.name for p in tmp_path.iterdir()) == ["real", "study_config.yaml"]
    assert [p.name for p in real.parent.iterdir()] == ["study_config.yaml"]
