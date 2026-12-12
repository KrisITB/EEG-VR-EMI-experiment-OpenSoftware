"""T-355 (PM ruling, 2026-11-16): the continuation evidence a Main Run's card record
keeps (``sd_card.reconnect_continuation`` in ``raw/host_events/protocol_runtime.json``,
or ``run_manifest.json`` in the legacy layout) is READ and SHOWN, in plain operator
words, by the campaign attempt table and by the report bundle's technical trace.

A Run attempt without the field shows nothing; existing columns keep their order.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from eeg import campaign_attempt_table as cat
from eeg.contracts.purpose import CONTINUATION_REFUSAL_SENTENCES, continuation_record_text

REPO = Path(__file__).resolve().parents[1]

BOARD_IDENTITY = {
    "board_id": 2,
    "firmware_identity": "v3.1.2",
    "firmware_status": "established",
    "serial_port": "/dev/ttyUSB0",
    "dongle_usb_serial": "DQ0081",
}

IN_PROCESS = {
    "classification": "reconnect_continuation_formal_fresh_connection",
    "reasons": [],
    "board_identity": dict(BOARD_IDENTITY),
    "previous_connection_source": "process",
    "release_basis": "release_recorded_in_process",
}

RESTART = {
    **IN_PROCESS,
    "board_identity": dict(BOARD_IDENTITY),
    "previous_connection_source": "registry_checkpoint",
    "release_basis": "inferred_from_process_exit",
}

REFUSED = {
    **RESTART,
    "reasons": ["continuation_restart_dongle_differs"],
}

RECONNECT = "Continued after reconnect."
RESTARTED = "Continued after server restart."
IDENTITY = "Identity compared: board id, firmware, dongle."
INFERRED = "Release of the previous connection inferred, not proved."

# The attempt table's columns before this change, in order (they keep their meaning).
EARLIER_COLUMNS = (
    "tree", "context", "campaign_id", "slot", "attempt", "started_at", "duration_s",
    "outcome", "rule_code", "sd_close_failed", "channel", "value", "unit", "threshold",
    "sd_file", "reason", "commit", "runtime_fingerprint", "started_by",
)


def _attempt(root: Path, run: int, attempt: int, *, continuation=None, simple=True,
             disposition="accepted") -> Path:
    d = root / "experiment1" / "main" / f"run_{run:03d}" / f"attempt_{attempt:02d}"
    (d / "raw" / "host_events").mkdir(parents=True, exist_ok=True)
    manifest = {
        "operational_metadata": {
            "started_at": "2026-11-16T10:00:00+00:00",
            "completed_at": "2026-11-16T10:40:00+00:00",
            "disposition": disposition,
            "status_details": {},
        },
    }
    sd_card = {"status": "recording"}
    if continuation is not None:
        sd_card["reconnect_continuation"] = continuation
    if simple:
        manifest["schema_version"] = "experiment1_run_manifest.v1"
        (d / "raw" / "host_events" / "protocol_runtime.json").write_text(
            json.dumps({"sd_card": sd_card}), encoding="utf-8"
        )
    else:
        manifest["sd_card"] = sd_card
    from tests.freeze_record_helpers import merge_into_run_manifest

    # Merged over a seeded Main manifest when one is on file (seed_ordinary_analysis),
    # so the report's on-file slot re-check still finds the bound identities.
    merge_into_run_manifest(d / "run_manifest.json", manifest)
    return d


def _rows(root: Path) -> dict:
    return {(r["slot"], r["attempt"]): r for r in cat.build_rows(root)}


# ---------------------------------------------------------------- the sentences


@pytest.mark.tier1
def test_in_process_continuation_sentences():
    text = continuation_record_text(IN_PROCESS)
    assert RECONNECT in text and IDENTITY in text
    assert RESTARTED not in text and INFERRED not in text


@pytest.mark.tier1
def test_restart_continuation_sentences_say_release_is_inferred():
    text = continuation_record_text(RESTART)
    assert RESTARTED in text and IDENTITY in text and INFERRED in text
    assert RECONNECT not in text


@pytest.mark.tier1
def test_identity_lists_only_the_items_present_in_the_recorded_identity():
    # T-355 methodology F-C (OLD -> SUCCESSOR): old name
    # ``test_identity_lists_only_the_items_actually_compared`` claimed the text knew what
    # was compared; the text only lists the items present in the RECORDED identity.
    partial = {**IN_PROCESS, "board_identity": {"board_id": 2, "firmware_identity": None,
                                                "serial_port": None, "dongle_usb_serial": None}}
    assert "Identity compared: board id." in continuation_record_text(partial)
    assert "Identity compared: not recorded." in continuation_record_text(
        {**IN_PROCESS, "board_identity": None}
    )


@pytest.mark.tier1
def test_refused_continuation_shows_the_refusal_reason_sentence():
    text = continuation_record_text(REFUSED)
    assert "Continuation after server restart refused:" in text
    assert CONTINUATION_REFUSAL_SENTENCES["continuation_restart_dongle_differs"] in text
    assert RESTARTED not in text


@pytest.mark.tier1
def test_no_evidence_is_no_text():
    assert continuation_record_text(None) == ""
    assert continuation_record_text({}) == ""
    assert continuation_record_text("garbage") == ""


@pytest.mark.tier1
def test_the_sentences_never_say_arm():
    for evidence in (IN_PROCESS, RESTART, REFUSED):
        assert "arm" not in continuation_record_text(evidence).lower()


# ---------------------------------------------------------------- the attempt table


@pytest.mark.tier1
def test_attempt_table_columns_are_appended_only():
    assert cat.COLUMNS[: len(EARLIER_COLUMNS)] == EARLIER_COLUMNS
    assert cat.COLUMNS[-1] == "continuation"


@pytest.mark.tier1
def test_attempt_table_shows_in_process_and_restart_continuations(tmp_path):
    _attempt(tmp_path, 3, 1, continuation=IN_PROCESS)
    _attempt(tmp_path, 4, 1, continuation=RESTART)
    rows = _rows(tmp_path)
    in_process, restart = rows[(3, 1)]["continuation"], rows[(4, 1)]["continuation"]
    assert RECONNECT in in_process and IDENTITY in in_process and INFERRED not in in_process
    assert RESTARTED in restart and IDENTITY in restart and INFERRED in restart
    assert RESTARTED in cat.to_markdown(list(rows.values()))
    assert RECONNECT in cat.to_csv(list(rows.values()))


@pytest.mark.tier1
def test_attempt_table_reads_the_legacy_run_manifest_layout(tmp_path):
    _attempt(tmp_path, 5, 1, continuation=IN_PROCESS, simple=False)
    assert RECONNECT in _rows(tmp_path)[(5, 1)]["continuation"]


@pytest.mark.tier1
def test_attempt_table_shows_a_refused_continuation_reason(tmp_path):
    _attempt(tmp_path, 6, 2, continuation=REFUSED, disposition="aborted")
    text = _rows(tmp_path)[(6, 2)]["continuation"]
    assert CONTINUATION_REFUSAL_SENTENCES["continuation_restart_dongle_differs"] in text


@pytest.mark.tier1
def test_attempt_without_the_field_shows_nothing_and_keeps_its_row(tmp_path):
    _attempt(tmp_path, 1, 1)
    _attempt(tmp_path, 2, 1, simple=False)
    plain = _attempt(tmp_path, 7, 1)
    (plain / "raw" / "host_events" / "protocol_runtime.json").unlink()  # no runtime record
    rows = _rows(tmp_path)
    for key in ((1, 1), (2, 1), (7, 1)):
        assert rows[key]["continuation"] == ""
        assert rows[key]["outcome"] == "completed"
    assert "Continued after" not in cat.to_markdown(list(rows.values()))


# ---------------------------------------------------------------- the report (technical trace)


def _authority(data_root: Path, refs: dict[int, str]) -> dict:
    return {
        "data_root": str(data_root),
        "dataset": {"manifest": {"accepted_inputs": [
            {"run_id": f"run_{n:03d}", "formal_run_number": n, "run_manifest_ref": ref}
            for n, ref in refs.items()
        ]}},
    }


@pytest.mark.tier1
def test_report_collects_and_renders_one_line_per_continued_run(tmp_path):
    from eeg.reports.continuation_trace import (
        collect_reconnect_continuations,
        reconnect_continuation_trace_lines,
    )

    _attempt(tmp_path, 3, 1, continuation=IN_PROCESS)
    _attempt(tmp_path, 4, 1, continuation=RESTART, simple=False)
    _attempt(tmp_path, 5, 1)
    block = collect_reconnect_continuations(_authority(tmp_path, {
        n: f"experiment1/main/run_{n:03d}/attempt_01/run_manifest.json" for n in (3, 4, 5)
    }))
    assert [run["run_id"] for run in block["runs"]] == ["run_003", "run_004"]
    assert block["run_records_read"] == 3
    lines = reconnect_continuation_trace_lines(block)
    assert len(lines) == 2
    assert "Run 3" in lines[0] and RECONNECT in lines[0] and IDENTITY in lines[0]
    assert "Run 4" in lines[1] and RESTARTED in lines[1] and INFERRED in lines[1]
    assert not any("run_005" in line for line in lines)


@pytest.mark.tier1
def test_report_without_continuations_has_no_lines(tmp_path):
    from eeg.reports.continuation_trace import (
        collect_reconnect_continuations,
        reconnect_continuation_trace_lines,
    )

    _attempt(tmp_path, 5, 1)
    block = collect_reconnect_continuations(_authority(tmp_path, {
        5: "experiment1/main/run_005/attempt_01/run_manifest.json"
    }))
    assert block["runs"] == []
    assert reconnect_continuation_trace_lines(block) == []


@pytest.mark.tier1
def test_technical_trace_has_the_section_only_when_a_run_was_continued():
    from eeg.reports.technical_trace import _continuation_section_lines

    block = {"runs": [{"run_id": "run_004", "formal_run_number": 4,
                       "text": continuation_record_text(RESTART)}]}
    lines = _continuation_section_lines({"reconnect_continuations": block})
    assert any(RESTARTED in line for line in lines)
    assert _continuation_section_lines({"reconnect_continuations": {"runs": []}}) == []
    assert _continuation_section_lines({}) == []


@pytest.mark.tier1
def test_unreadable_run_records_say_the_continuation_status_is_unknown(tmp_path):
    """[METHODOLOGY] F-A: a Run record that cannot be read is not "no continued Runs"."""
    from eeg.reports.continuation_trace import (
        collect_reconnect_continuations,
        reconnect_continuation_trace_lines,
    )
    from eeg.reports.technical_trace import _continuation_section_lines

    _attempt(tmp_path, 5, 1)
    authority = _authority(tmp_path, {
        5: "experiment1/main/run_005/attempt_01/run_manifest.json",
        6: "experiment1/main/run_006/attempt_01/run_manifest.json",  # no such file
    })
    authority["dataset"]["manifest"]["accepted_inputs"].append(
        {"run_id": "run_007", "formal_run_number": 7, "run_manifest_ref": None}
    )
    block = collect_reconnect_continuations(authority)
    assert block["runs"] == []
    lines = reconnect_continuation_trace_lines(block)
    assert any("2 Run record(s) could not be read" in line and "unknown" in line for line in lines)
    section = _continuation_section_lines({"reconnect_continuations": block})
    assert section and any("continuation status unknown" in line for line in section)
    # nothing unreadable and nothing continued: still no section
    assert _continuation_section_lines({"reconnect_continuations": {
        "runs": [], "run_records_unreadable": 0, "runs_without_record_reference": 0}}) == []


def test_ordinary_report_bundle_shows_the_continuation_in_the_technical_trace(tmp_path):
    from eeg.reports import OrdinaryReportConfig, generate_ordinary_report
    from tests.test_d75_decision_index import _add_run_manifest_refs
    from tests.test_wave3a_reporting_provenance import seed_ordinary_analysis

    analysis = seed_ordinary_analysis(tmp_path)
    data = tmp_path / "data"
    _attempt(data, 7, 1, continuation=RESTART)
    _attempt(data, 12, 1)
    _add_run_manifest_refs(analysis, data, {
        7: "experiment1/main/run_007/attempt_01/run_manifest.json",
        12: "experiment1/main/run_012/attempt_01/run_manifest.json",
    })
    root = Path(generate_ordinary_report(analysis.name, OrdinaryReportConfig(data)).path)
    trace = (root / "technical_summary.md").read_text(encoding="utf-8")
    lines = [line for line in trace.splitlines() if "Continued after" in line]
    assert len(lines) == 1 and "run_007" in lines[0] and INFERRED in lines[0]
    summary = json.loads((root / "report_summary.v4.json").read_text(encoding="utf-8"))
    assert [r["run_id"] for r in summary["reconnect_continuations"]["runs"]] == ["run_007"]
