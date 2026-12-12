"""Passive retained-interval adherence monitoring for Phase 6B."""

from __future__ import annotations

from typing import Any, Iterable
from datetime import datetime, timezone

from vr.refresh_state import QuestRefreshResult, RetainedAdherenceStatus


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


_FINAL_STATUSES = frozenset({
    RetainedAdherenceStatus.ADHERENT.value,
    RetainedAdherenceStatus.FAILED.value,
    RetainedAdherenceStatus.INCOMPLETE.value,
})


#: D-164 (the human researcher, 3 Dec; PM pm341): frame-gap findings that are still
#: computed, recorded per epoch and reported, but never fail an epoch (or a Run) on their own.
RECORDED_NOT_FAILING_REASONS = ("callback_long_gap", "repeated_missed_frames")


class QuestRetainedAdherenceMonitor:
    def start(self, result: QuestRefreshResult, *, marker_linkage: dict[str, Any]) -> QuestRefreshResult:
        if result.verified_active_rate_hz is None:
            raise ValueError("Retained acquisition requires verified refresh evidence")
        result.marker_linkage = dict(marker_linkage)
        result.retained_started_at = utc_now()
        result.retained_ended_at = None
        result.threshold_status.pop("retained_incomplete_reasons", None)
        result.retained_adherence_status = RetainedAdherenceStatus.ACTIVE.value
        result.last_valid_time = result.retained_started_at
        return result

    @staticmethod
    def window_finalized(result: QuestRefreshResult) -> bool:
        """True once ``finalize`` has labelled this retained window."""

        return bool(
            result.retained_ended_at is not None
            and result.retained_adherence_status in _FINAL_STATUSES
        )

    def window_open(self, result: QuestRefreshResult) -> bool:
        """The retained window has started and is not yet labelled.

        pm297 (issue #588) F2: an in-window failure does not end the window. The
        page keeps sending its evidence until the label is final, so its arrivals
        still count as coverage of the window. The label is unaffected: a window
        that already failed stays failed (``finalize`` only labels ``active``).
        """

        return bool(
            result.retained_started_at is not None
            and not self.window_finalized(result)
            and result.retained_adherence_status in {
                RetainedAdherenceStatus.ACTIVE.value, RetainedAdherenceStatus.FAILED.value,
            }
        )

    def window_observable(self, result: QuestRefreshResult) -> bool:
        """Retained evidence still counts: the window is active or already finalized.

        R-05: evidence for a finalized window is a late arrival. It is never
        discarded: while the coordinator's late-judgement bound is open (up to
        the page's closing marker) a late failure overrides an earlier
        ``adherent`` label; after it, the evidence is a diagnostic only.
        """

        return (
            result.retained_adherence_status == RetainedAdherenceStatus.ACTIVE.value
            or self.window_finalized(result)
        )

    @staticmethod
    def _after_close_diagnostic(result: QuestRefreshResult, reasons: Iterable[str]) -> None:
        for reason in reasons:
            diagnostic = f"retained_evidence_after_window_closed:{reason}"
            if diagnostic not in result.post_decision_diagnostics:
                result.post_decision_diagnostics.append(diagnostic)

    def mark_incomplete(
        self, result: QuestRefreshResult, reason: str, *, late_relabel_allowed: bool = True,
    ) -> bool:
        """Record retained evidence loss. Returns True when a final label changed.

        While the window is active the reason is held and applied at
        ``finalize`` (the status stays ``active`` so later failures still count).
        After finalization an ``adherent`` label is downgraded to ``incomplete``;
        a ``failed`` label is never softened.
        """

        if self.window_finalized(result) and not late_relabel_allowed:
            self._after_close_diagnostic(result, [reason])
            return False
        pending = result.threshold_status.setdefault("retained_incomplete_reasons", [])
        if reason not in pending:
            pending.append(reason)
        if not self.window_finalized(result):
            return False
        result.invalidation_reasons = list(dict.fromkeys(result.invalidation_reasons + [reason]))
        diagnostic = f"late_retained_evidence_loss_after_finalize:{reason}"
        if diagnostic not in result.post_decision_diagnostics:
            result.post_decision_diagnostics.append(diagnostic)
        if result.retained_adherence_status == RetainedAdherenceStatus.ADHERENT.value:
            result.retained_adherence_status = RetainedAdherenceStatus.INCOMPLETE.value
            result.reverification_required = True
            return True
        return False

    @staticmethod
    def _record_frame_gap_observation(
        result: QuestRefreshResult, event: dict[str, Any], reasons: list[str], *, late: bool,
    ) -> None:
        """D-164: keep a long gap or repeated missed frames on the record, as information."""

        observations = result.threshold_status.setdefault("retained_frame_gap_observations", [])
        observations.append({
            "reasons": list(reasons),
            "long_gap_count": int(event.get("long_gap_count") or 0),
            "repeated_missed_frames": bool(event.get("repeated_missed_frames")),
            "evidence_sequence": event.get("evidence_sequence"),
            "after_window_labelled": bool(late),
            "observed_at": event.get("backend_received_timestamp") or utc_now(),
            "fails_epoch": False,
        })
        counts = result.threshold_status.setdefault(
            "retained_frame_gap_counts", {name: 0 for name in RECORDED_NOT_FAILING_REASONS},
        )
        for reason in reasons:
            counts[reason] = int(counts.get(reason, 0)) + 1
        result.warnings = list(dict.fromkeys(result.warnings + [f"{reason}_recorded" for reason in reasons]))

    def mark_failed(
        self, result: QuestRefreshResult, reason: str, *, late_relabel_allowed: bool = True,
    ) -> bool:
        """An off-rate finding judged when the window closes (v6). Returns True when a
        final ``adherent`` label changed to ``failed``; an ``incomplete`` label keeps its
        status and gains the reason (both count as not verified)."""

        if self.window_finalized(result) and not late_relabel_allowed:
            self._after_close_diagnostic(result, [reason])
            return False
        result.invalidation_reasons = list(dict.fromkeys(result.invalidation_reasons + [reason]))
        if result.retained_adherence_status in {
            RetainedAdherenceStatus.ADHERENT.value, RetainedAdherenceStatus.ACTIVE.value,
        }:
            result.retained_adherence_status = RetainedAdherenceStatus.FAILED.value
            result.first_failure_time = result.first_failure_time or utc_now()
            result.reverification_required = True
            return True
        return False

    def observe(
        self, result: QuestRefreshResult, event: dict[str, Any], *, late_relabel_allowed: bool = True,
    ) -> QuestRefreshResult:
        late = self.window_finalized(result)
        recorded: list[str] = []
        if event.get("long_gap_count", 0) > 0:
            recorded.append("callback_long_gap")
        if event.get("repeated_missed_frames"):
            recorded.append("repeated_missed_frames")
        if recorded and not (late and not late_relabel_allowed):
            # D-164: recorded while the window's evidence counts (frames after the
            # closing marker are not this epoch's), never a failure reason.
            self._record_frame_gap_observation(result, event, recorded, late=late)
        if result.retained_adherence_status != RetainedAdherenceStatus.ACTIVE.value and not late:
            return result
        reasons: list[str] = []
        if event.get("browser_session_id") != result.browser_session_id:
            reasons.append("browser_session_changed")
        if event.get("refresh_revision") != result.refresh_revision:
            reasons.append("wrong_refresh_revision")
        if event.get("condition_id") not in {None, result.condition_id}:
            reasons.append("stale_or_wrong_condition")
        checks = {
            "document_visible": True,
            "immersive_session_active": True,
            "xr_callbacks_active": True,
            "scene_visual_state": "WHITE",
        }
        for field_name, expected in checks.items():
            if field_name in event and event.get(field_name) != expected:
                reasons.append(f"{field_name}_lost")
        nominal = event.get("observed_nominal_rate_hz")
        if nominal is not None and result.verified_active_rate_hz is not None:
            tolerance = float(result.policy.thresholds["nominal_tolerance_hz"])
            if abs(float(nominal) - float(result.verified_active_rate_hz)) > tolerance:
                reasons.append("sustained_rate_departure")
        if event.get("frameratechange_observed_nominal_rate_hz") is not None:
            changed = float(event["frameratechange_observed_nominal_rate_hz"])
            if changed != float(result.verified_active_rate_hz):
                reasons.append("mid_retained_frameratechange")
        if event.get("callback_stopped"):
            reasons.append("callback_stream_timeout")
        if "display_active" in event and event.get("display_active") is not True:
            reasons.append("display_inactive")
        if "headset_wake_state" in event and str(event.get("headset_wake_state") or "").lower() != "awake":
            reasons.append("headset_not_awake")
        if "browser_visible_vr" in event and event.get("browser_visible_vr") is not True:
            reasons.append("browser_not_visible_vr")
        active_mode = event.get("adb_active_mode_hz")
        if active_mode is not None and result.verified_active_rate_hz is not None:
            tolerance = float(result.policy.thresholds["nominal_tolerance_hz"])
            if abs(float(active_mode) - float(result.verified_active_rate_hz)) > tolerance:
                reasons.append("post_audit_active_mode_mismatch")
        synthetic_active = event.get("synthetic_active_rate_hz")
        if synthetic_active is not None and result.verified_active_rate_hz is not None:
            if int(synthetic_active) != int(result.verified_active_rate_hz):
                reasons.append("post_audit_synthetic_active_rate_mismatch")
        expected_brightness = result.threshold_status.get("brightness_percent_at_verification")
        if event.get("brightness_percent") is not None and expected_brightness is not None:
            if int(event["brightness_percent"]) != int(expected_brightness):
                reasons.append("post_audit_brightness_changed")
        if late and not late_relabel_allowed:
            # R-05: after the window's closing marker (or the coordinator's
            # bound) evidence describes frames after the window: diagnostic only.
            self._after_close_diagnostic(result, reasons)
            return result
        if late:
            # R-05: a failure observed after the window was labelled, but before
            # its closing marker, is kept; it overrides any earlier pass.
            if reasons:
                late_reasons = ["late_retained_failure_after_finalize"] + reasons
                result.invalidation_reasons = list(dict.fromkeys(result.invalidation_reasons + late_reasons))
                for reason in reasons:
                    diagnostic = f"late_retained_failure_after_finalize:{reason}"
                    if diagnostic not in result.post_decision_diagnostics:
                        result.post_decision_diagnostics.append(diagnostic)
                result.retained_adherence_status = RetainedAdherenceStatus.FAILED.value
                result.first_failure_time = result.first_failure_time or event.get("backend_received_timestamp") or utc_now()
                result.reverification_required = True
            return result
        post_audit_brightness = (
            event.get("evidence_provenance") == "excluded_post_epoch_headset_audit.v1"
            and event.get("brightness_percent") is not None
        )
        if (event.get("passive_brightness") or post_audit_brightness) and event.get("brightness_percent") is not None:
            result.passive_brightness_observations.append({
                "observed_at": event.get("backend_received_timestamp") or utc_now(),
                "brightness_percent": event.get("brightness_percent"),
                "provenance": event.get("evidence_provenance"),
            })
        if reasons:
            result.retained_adherence_status = RetainedAdherenceStatus.FAILED.value
            result.first_failure_time = result.first_failure_time or event.get("backend_received_timestamp") or utc_now()
            result.invalidation_reasons = list(dict.fromkeys(result.invalidation_reasons + reasons))
            result.reverification_required = True
        else:
            result.last_valid_time = event.get("backend_received_timestamp") or utc_now()
        return result

    def finalize(
        self,
        result: QuestRefreshResult,
        *,
        post_audit_complete: bool,
        coverage_reasons: Iterable[str] = (),
    ) -> QuestRefreshResult:
        """Label the retained window.

        ``coverage_reasons`` are evidence-coverage gaps found by the caller
        (missing or non-continuous retained evidence, queue loss, persistence
        failure, drain timeout). Any one of them prevents ``adherent``; the
        window is ``incomplete`` unless it already failed (R-05, safe default
        pending the operator coverage-rule decision).
        """

        coverage = list(dict.fromkeys(
            list(coverage_reasons)
            + list(result.threshold_status.get("retained_incomplete_reasons") or [])
        ))
        result.retained_ended_at = utc_now()
        if result.continuous_brightness_observable is not True:
            result.warnings = list(dict.fromkeys(
                result.warnings + ["continuous_brightness_not_observable"]
            ))
        if result.retained_adherence_status == RetainedAdherenceStatus.ACTIVE.value:
            start_brightness_present = bool(
                result.brightness_verified_at_start is True
                and result.threshold_status.get("brightness_percent_at_verification") is not None
            )
            post_audit_brightness_present = any(
                item.get("brightness_percent") is not None
                and item.get("provenance") == "excluded_post_epoch_headset_audit.v1"
                for item in result.passive_brightness_observations
            )
            if not post_audit_complete:
                result.retained_adherence_status = RetainedAdherenceStatus.INCOMPLETE.value
                result.invalidation_reasons.append("post_epoch_audit_incomplete")
            elif not start_brightness_present:
                result.retained_adherence_status = RetainedAdherenceStatus.INCOMPLETE.value
                result.invalidation_reasons.append("start_brightness_evidence_missing")
            elif not post_audit_brightness_present:
                result.retained_adherence_status = RetainedAdherenceStatus.INCOMPLETE.value
                result.invalidation_reasons.append("post_audit_brightness_evidence_missing")
            else:
                result.retained_adherence_status = RetainedAdherenceStatus.ADHERENT.value
            if coverage and result.retained_adherence_status == RetainedAdherenceStatus.ADHERENT.value:
                result.retained_adherence_status = RetainedAdherenceStatus.INCOMPLETE.value
        if coverage:
            result.invalidation_reasons = list(dict.fromkeys(result.invalidation_reasons + coverage))
        return result


__all__ = ["QuestRetainedAdherenceMonitor", "RECORDED_NOT_FAILING_REASONS"]
