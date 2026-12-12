"""Technical-validation evidence never reaches scientific feature services.

P5 (pre-freeze batch): the sealed operational-QC publication tests that used
to live here went with ``eeg/technical_validation/qc_publication.py`` (it
served only the deleted dry-hardware and phantom-reversal workflows). This
firewall test is about the live analysis boundary and stays.
"""

from __future__ import annotations

import pytest

from eeg.analysis.contracts import AnalysisError
from eeg.analysis.run_features import build_run_features


def test_phase7b_feature_boundary_rejects_technical_validation_before_reading_arrays(tmp_path):
    with pytest.raises(AnalysisError) as blocked:
        build_run_features(
            {"manifest": {"scientific_purpose": "TECHNICAL_VALIDATION"}},
            tmp_path,
        )
    assert blocked.value.code == "technical_validation_scientific_analysis_blocked"
