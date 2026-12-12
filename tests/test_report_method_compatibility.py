from __future__ import annotations

import json

import pytest

from eeg.reports.contracts import ReportError
from eeg.reports.ordinary import resolve_ordinary_analysis


def test_current_report_rejects_retired_mixedlm_primary_schema(
    tmp_path,
) -> None:
    analysis_id = "analysis_20260816_001"
    root = tmp_path / "analyses" / "experiment1" / analysis_id
    root.mkdir(parents=True)
    (root / "analysis_manifest.json").write_text(
        json.dumps(
            {
                "schema_version": "experiment1_analysis_manifest.v1",
                "analysis_id": analysis_id,
                "execution_status": "complete",
            }
        ),
        encoding="utf-8",
    )

    with pytest.raises(ReportError) as caught:
        resolve_ordinary_analysis(tmp_path, analysis_id)

    assert caught.value.code == "unsupported_input_contract"
