"""Item 4 (PM brief 6155108740): the study-config writer updates ONLY the
target values in place and preserves every other line byte for byte
(comments, quoting, yes/no, inline layout). Every test writes to a tmp_path
copy of the real committed config; the real file is never written.
"""

from __future__ import annotations

import shutil

import pytest

from eeg.study_config import (
    ACTIVE_CONFIG_PATH,
    StudyConfigError,
    apply_edits,
    fingerprint,
    load,
)

pytestmark = pytest.mark.tier1


@pytest.fixture()
def config_copy(tmp_path):
    path = tmp_path / "study_config.yaml"
    shutil.copyfile(ACTIVE_CONFIG_PATH, path)
    return path


def _lines(path):
    return path.read_bytes().decode("utf-8").splitlines(keepends=True)


def _press_edits(config_path):
    current = load(config_path)["operational_qc_thresholds"]["thresholds"]
    thresholds = dict(current)
    thresholds["sync_anchors_min_count"] = 7
    thresholds["effective_sd_rate_min_hz"] = 248.5
    thresholds["screenshot_timeout_max_s"] = 11.0
    return {
        "operational_qc_thresholds.source": "technical_validation",
        "operational_qc_thresholds.record": {
            "path": "eeg/operational_qc/records/example.json",
            "digest": "sha256:" + "a" * 64,
        },
        "operational_qc_thresholds.thresholds": thresholds,
    }


def test_press_write_changes_only_target_lines(config_copy):
    before = _lines(config_copy)
    edits = _press_edits(config_copy)
    apply_edits(edits, path=config_copy, _quality_limits_press=True)
    after = _lines(config_copy)

    assert len(after) == len(before)
    changed = [i for i, (a, b) in enumerate(zip(before, after)) if a != b]
    changed_text = "".join(after[i] for i in changed)
    assert len(changed) == 5, changed_text  # source, record, 3 thresholds
    for key in ("source:", "record:", "sync_anchors_min_count:",
                "effective_sd_rate_min_hz:", "screenshot_timeout_max_s:"):
        assert key in changed_text
    # comments (inline and block) and yes/no survive
    assert sum(1 for l in after if "#" in l) == sum(1 for l in before if "#" in l)
    assert "approved: yes" in "".join(after)
    # the stale inline comment of an edited threshold line is replaced by a
    # short provenance note naming the record
    edited = next(l for l in after if "sync_anchors_min_count:" in l)
    assert "ASSUMED" not in edited and "NOT MEASURED" not in edited
    assert "record example.json" in edited and "sha256:aaaaaaaaaaaa" in edited
    assert edited.rstrip().count("#") == 1


def test_press_write_parsed_result_equals_intent(config_copy):
    edits = _press_edits(config_copy)
    result = apply_edits(edits, path=config_copy, _quality_limits_press=True)
    qc = load(config_copy)["operational_qc_thresholds"]
    assert qc["source"] == "technical_validation"
    assert qc["record"] == edits["operational_qc_thresholds.record"]
    assert qc["thresholds"] == edits["operational_qc_thresholds.thresholds"]
    assert result["operational_qc_thresholds"] == qc


def test_fingerprint_moves_only_through_values(config_copy):
    base = fingerprint(config_copy)
    same = {"operational_qc_thresholds.thresholds":
            dict(load(config_copy)["operational_qc_thresholds"]["thresholds"])}
    before = config_copy.read_bytes()
    apply_edits(same, path=config_copy, _quality_limits_press=True)
    assert fingerprint(config_copy) == base
    assert config_copy.read_bytes() == before
    apply_edits(_press_edits(config_copy), path=config_copy, _quality_limits_press=True)
    assert fingerprint(config_copy) != base


def test_unlocatable_target_fails_closed_without_writing(config_copy):
    text = config_copy.read_text(encoding="utf-8")
    # remove the inline `record:` line so the press target cannot be found
    broken = text.replace("  record: {path: null, digest: null}\n", "", 1)
    assert broken != text
    config_copy.write_text(broken, encoding="utf-8")
    before = config_copy.read_bytes()
    with pytest.raises(StudyConfigError):
        apply_edits(
            {"operational_qc_thresholds.record.path": "x/y.json"},
            path=config_copy, _quality_limits_press=True,
        )
    assert config_copy.read_bytes() == before


def test_guard_catches_type_corruption_and_writes_nothing(config_copy, monkeypatch):
    import eeg.study_config as sc

    # Precondition: the corruption target exists in the config copy, so the
    # test cannot pass vacuously if the config ever stops containing it.
    assert "approved: yes" in config_copy.read_text(encoding="utf-8")

    real = sc._patch_document_text
    applied = []

    def corrupt(raw, edits, *note):
        out = real(raw, edits, *note)
        applied.append("approved: yes" in out)
        # bool -> int on an untouched line (True != 1 under canonical JSON).
        return out.replace("approved: yes", "approved: 1", 1)

    monkeypatch.setattr(sc, "_patch_document_text", corrupt)
    before = config_copy.read_bytes()
    # The guard compares the WHOLE re-parsed document with the intended one, so
    # a type corruption on an untouched line is caught too (P3 cluster 1: the
    # former ``approve`` writer is deleted; the press path is the writer now).
    with pytest.raises(StudyConfigError, match="did not reproduce the intended document"):
        apply_edits(_press_edits(config_copy), path=config_copy, _quality_limits_press=True)
    assert applied == [True], "the corruption must actually have been applied"
    assert config_copy.read_bytes() == before


def test_atomic_write_failure_leaves_original_and_no_temp(config_copy, monkeypatch):
    import os

    import eeg.study_config as sc

    def boom(src, dst):
        raise OSError("simulated replace failure")

    monkeypatch.setattr(sc.os, "replace", boom)
    before = config_copy.read_bytes()
    with pytest.raises(StudyConfigError, match="nothing was written"):
        apply_edits(_press_edits(config_copy), path=config_copy, _quality_limits_press=True)
    assert config_copy.read_bytes() == before
    assert sorted(p.name for p in config_copy.parent.iterdir()) == [config_copy.name]


def test_ambiguous_target_fails_closed():
    import eeg.study_config as sc

    text = "a:\n  b: 1\n  b: 2\n"
    with pytest.raises(StudyConfigError):
        sc._patch_document_text(text, {"a.b": 3})


def test_patch_preserves_layout_and_comments():
    import eeg.study_config as sc

    text = ("# top\nx:\n  # c\n  flag: yes   # keep\n  n: 5         # five\n"
            "  rec: {path: null, digest: null}\n  s: \"old\"\n")
    out = sc._patch_document_text(text, {
        "x.n": 6, "x.rec": {"path": "p/q", "digest": "sha256:ab"}, "x.s": "new",
    })
    assert out == ("# top\nx:\n  # c\n  flag: yes   # keep\n  n: 6         # five\n"
                   "  rec: {path: p/q, digest: \"sha256:ab\"}\n  s: \"new\"\n")


def test_press_writes_counts_as_integers(config_copy):
    edits = _press_edits(config_copy)
    edits["operational_qc_thresholds.thresholds"]["sync_anchors_min_count"] = 26.0
    apply_edits(edits, path=config_copy, _quality_limits_press=True)
    line = next(l for l in _lines(config_copy) if "sync_anchors_min_count:" in l and "ASSUMED" not in l
                and "measured 7 anchors" not in l)
    assert line.split("#")[0].split(":", 1)[1].strip() == "26"
    value = load(config_copy)["operational_qc_thresholds"]["thresholds"]["sync_anchors_min_count"]
    assert type(value) is int and value == 26


def test_non_finite_count_is_left_to_the_validator(config_copy):
    # nan / inf must reach the validator's plain-English error, not a raw
    # ValueError / OverflowError from int().
    for bad in (float("nan"), float("inf")):
        edits = _press_edits(config_copy)
        edits["operational_qc_thresholds.thresholds"]["sync_anchors_min_count"] = bad
        with pytest.raises(StudyConfigError):
            apply_edits(edits, path=config_copy, _quality_limits_press=True)


def test_untouched_lines_keep_their_comments(config_copy):
    before = _lines(config_copy)
    apply_edits(_press_edits(config_copy), path=config_copy, _quality_limits_press=True)
    after = _lines(config_copy)
    # an unedited threshold line (anchor_temporal_span_min_s) keeps its ASSUMED comment
    unchanged = [l for l in after if l.lstrip().startswith("anchor_temporal_span_min_s:") and "ASSUMED" in l]
    assert unchanged
    assert [l for l in before if "ASSUMED" in l and "anchor_temporal_span_min_s" in l] == unchanged
