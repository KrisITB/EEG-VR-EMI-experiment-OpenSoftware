from __future__ import annotations

import pytest

from eeg.acquisition import FrozenAllocationRuntime
from eeg.contracts.purpose import AcquisitionPurpose
from eeg.extraction.library import ExtractionLibraryService
from eeg.research_provenance import ResearchProvenanceStore


@pytest.mark.tier1
def test_data_library_projects_existing_reversal_pair_identity(tmp_path):
    store = ResearchProvenanceStore(tmp_path)
    state = store.allocate(
        FrozenAllocationRuntime().execution_snapshot(
            1, AcquisitionPurpose.MAIN_EXPERIMENT
        ),
        {
            "purpose": AcquisitionPurpose.MAIN_EXPERIMENT.value,
            "operator_id": "t022-operator",
            "context_id": "t022-pair-projection",
        },
    )
    identity = store.load(state["run_dir"])["scientific_identity"]

    rows = ExtractionLibraryService(tmp_path).list_runs()

    assert len(rows) == 1
    assert rows[0]["reversal_pair_id"] == identity["reversal_pair_id"]
    assert rows[0]["pair_generation"] == identity["pair_generation"]
    assert rows[0]["reversal_role"] == identity["reversal_role"]
