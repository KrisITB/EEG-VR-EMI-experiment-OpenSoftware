"""D-108: no marker-order rule is added; the EXISTING timing checks already refuse an out-of-order card file.

A card file with every marker present but in a different order is still matchable at attach
(tests/test_d106_campaign_bound_identity.py::test_n6, no loss, by design). What refuses it before
analysis is the card/host alignment: ``align_normalized_events`` returns INVALID with no fit when
the card's event order contradicts the host manifest, and the Run's operational QC then reads
``affine_fit_available`` False (eeg/operational_qc/automation.py) and fails its
``synchronization_evidence`` check (eeg/operational_qc/main_run.py).
"""

from __future__ import annotations

from dataclasses import replace

from emulators.sd_host_alignment import AlignmentStatus, align_normalized_events
from emulators.semantic_event_normalization import SourcePath
from tests.test_sd_host_alignment import _events, _manifest


def test_card_file_with_all_markers_but_out_of_order_is_refused_by_alignment():
    events = list(_events(count=6))
    # Swap the card (SD) positions of condition onsets 3 and 4; every event is still present.
    pos = {e.semantic_event_id: e.sd_sample_index for e in events if e.source_path is SourcePath.SD}
    for i, e in enumerate(events):
        if e.source_path is SourcePath.SD and e.semantic_event_id in (3, 4):
            other = 7 - e.semantic_event_id
            events[i] = replace(e, sd_sample_index=pos[other], frame_start_offset=pos[other])
    result = align_normalized_events(events, _manifest(6))
    assert result.alignment_status is AlignmentStatus.INVALID
    assert result.fit_available is False
    assert result.primary_fit is None
    assert result.estimated_clock_drift_ppm is None and result.residuals_seconds == ()
    assert any("order contradicts the host manifest" in r for r in result.failure_reasons)
    # nothing is missing: this is purely an ordering refusal
    assert result.missing_sd_event_ids == () and result.missing_wireless_event_ids == ()


def test_the_same_events_in_order_fit_normally():
    result = align_normalized_events(_events(count=6), _manifest(6))
    assert result.fit_available is True
    assert result.alignment_status is not AlignmentStatus.INVALID


def test_run_qc_fails_when_the_affine_fit_is_not_available():
    """The Run's operational QC reads the alignment's fit_available (automation.py) and fails closed."""

    from tests.test_main_run_operational_qc import FrozenAllocationRuntime, complete_evidence, evaluate

    slot = FrozenAllocationRuntime().slot(1)
    evidence = complete_evidence(slot)
    evidence["synchronization_evidence"]["affine_fit_available"] = False
    result = evaluate(evidence, slot)
    assert result["overall_status"] == "failed"
    assert any("synchronization" in str(item).lower() for item in result["blocking_failures"])
