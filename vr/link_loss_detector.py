"""VR transport-boundary link-loss detection.

Distinct from the refresh-rate verification machinery in ``refresh_state.py``
/ ``refresh_verification.py`` (which asks "what rate is the panel actually
running"), this module answers one narrower question: "is the Quest still
reachable over the USB/ADB transport at all". It exists because the two ways
a headset stops being reachable look nothing alike in the raw ADB surface,
and treating only one of them as "link loss" would silently miss the other:

1. ``adb get-state`` raising or erroring -- the ADB daemon itself cannot
   reach the device transport at all (device unplugged mid-command, daemon
   crashed/restarted, USB bus reset, etc). This is caught by
   :meth:`vr.quest_control.QuestService.adb_get_state`, which never raises
   but reports ``status: "error"`` for exactly this case.
2. ``adb devices -l`` returning an empty device list while the ADB daemon
   itself is still up and answering -- the more common "cable pulled" or
   "headset went to sleep and dropped the transport" case, where the daemon
   is healthy but simply has nothing attached.

Both are reported through one :class:`LinkLossState` so the operator-facing
banner does not need to know which ADB call surfaced the loss.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Optional

from eeg.device_state import utc_now_iso

LINK_LOSS_SCHEMA_VERSION = "vr_link_loss_state.v1"

REASON_CONNECTED = "connected"
REASON_GET_STATE_ERROR = "adb_get_state_error"
REASON_GET_STATE_RAISED = "adb_get_state_raised"
REASON_GET_STATE_NOT_READY = "adb_get_state_not_ready"
REASON_NO_DEVICES_LISTED = "no_devices_listed"
REASON_ADB_STATUS_RAISED = "adb_status_raised"
REASON_VR_OFF = "vr_off"

# `adb get-state` exits 0 with one of these transport states -- only
# "device" means the transport is actually up; "offline" and "unauthorized"
# both mean the daemon enumerated something but it is not a usable
# connection, and both must count as link loss just as much as a raised
# CalledProcessError does (fix) a status of "ok"
# from QuestService.adb_get_state means the *call* succeeded, not that the
# reported transport state is healthy, and the two must not be conflated.
GET_STATE_READY_VALUES = frozenset({"device"})


@dataclass(frozen=True)
class LinkLossState:
    """One point-in-time verdict from :class:`VrLinkLossDetector`."""

    link_lost: bool
    reason: str
    detail: str
    checked_at: str
    raw: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict:
        return {
            "schema_version": LINK_LOSS_SCHEMA_VERSION,
            "link_lost": self.link_lost,
            "detected": self.link_lost,
            "reason": self.reason,
            "detail": self.detail,
            "checked_at": self.checked_at,
            "raw": self.raw,
        }


class VrLinkLossDetector:
    """Detects VR transport-boundary link loss against a live QuestService.

    The two failure shapes are checked in a fixed order because shape 1 (a
    raised/errored ``adb get-state``) is the stronger, more direct signal --
    it means the daemon cannot reach the device at all -- while shape 2 (an
    empty ``adb devices -l`` while the daemon answers) is checked only once
    shape 1 has already reported the daemon itself as reachable, so the two
    checks never contradict each other in the returned reason.
    """

    def __init__(self, quest_service) -> None:
        self._quest_service = quest_service

    def check(self, *, serial: Optional[str] = None) -> LinkLossState:
        """
        Run both failure-shape checks against the live `QuestService`.

        When the emulator is enabled, `quest_service`'s runner is the
        synthetic ADB runner, so this exercises exactly the same code path
        as real hardware -- including any fault armed via
        `QuestService.inject_emulator_link_fault` /
        `SyntheticQuestHeadset.inject_link_fault`. There is deliberately no
        special-cased "emulator is always connected" shortcut here: that
        would make the emulator's fault injection untestable through this
        detector, defeating the point of having it. Callers decide whether
        it is meaningful to call this at all (see `REASON_VR_OFF` / callers
        gating on VR selection before invoking `check()`).
        """
        now = utc_now_iso()

        # Failure shape 1: `adb get-state` raising/erroring.
        try:
            get_state = self._quest_service.adb_get_state(serial=serial)
        except Exception as exc:  # pragma: no cover - QuestService.adb_get_state
            # already catches everything it knows about; this is a defensive
            # backstop against library/typing surprises, not the expected path.
            return LinkLossState(
                link_lost=True,
                reason=REASON_GET_STATE_RAISED,
                detail=str(exc),
                checked_at=now,
            )
        if not isinstance(get_state, dict) or get_state.get("status") != "ok":
            message = ""
            if isinstance(get_state, dict):
                message = str(get_state.get("message") or get_state.get("details") or "")
            return LinkLossState(
                link_lost=True,
                reason=REASON_GET_STATE_ERROR,
                detail=message or "adb get-state did not return an ok status.",
                checked_at=now,
                raw=get_state if isinstance(get_state, dict) else {},
            )
        transport_state = str(get_state.get("state") or "").strip()
        if transport_state not in GET_STATE_READY_VALUES:
            # A successful call (status: "ok") can still report "offline" or
            # "unauthorized" -- real `adb get-state` exits 0 for those too.
            # Treating that as "connected" would be exactly the requested-
            # vs-achieved mismatch this detector exists to avoid.
            return LinkLossState(
                link_lost=True,
                reason=REASON_GET_STATE_NOT_READY,
                detail=(
                    "adb get-state succeeded but reported transport state "
                    f"'{transport_state or '(empty)'}', not 'device'."
                ),
                checked_at=now,
                raw=get_state,
            )

        # Failure shape 2: `adb devices -l` returning empty while the daemon
        # itself is reachable (already proven by the get-state check above).
        try:
            status = self._quest_service.adb_status()
        except Exception as exc:  # pragma: no cover - defensive backstop
            return LinkLossState(
                link_lost=True,
                reason=REASON_ADB_STATUS_RAISED,
                detail=str(exc),
                checked_at=now,
            )
        devices = status.get("devices") if isinstance(status, dict) else None
        devices = devices if isinstance(devices, list) else []
        if not devices:
            return LinkLossState(
                link_lost=True,
                reason=REASON_NO_DEVICES_LISTED,
                detail=(
                    "ADB daemon reachable (get-state ok), but `adb devices -l` "
                    "listed no devices."
                ),
                checked_at=now,
                raw=status if isinstance(status, dict) else {},
            )

        return LinkLossState(
            link_lost=False,
            reason=REASON_CONNECTED,
            detail="ADB daemon reachable and at least one device is listed.",
            checked_at=now,
            raw=status if isinstance(status, dict) else {},
        )


def vr_off_link_state() -> LinkLossState:
    """A non-alarming verdict for when VR has never been selected.

    A headset that was never selected has no transport to *lose* -- reporting
    link loss before an operator has ever turned VR on would be a false
    alarm, not a detection. Callers (the route handler) use this instead of
    invoking `VrLinkLossDetector.check()` while
    `state.vr_device.state.selected_mode` is Off.
    """
    return LinkLossState(
        link_lost=False,
        reason=REASON_VR_OFF,
        detail="VR is Off; no transport is selected to lose.",
        checked_at=utc_now_iso(),
    )


__all__ = [
    "LINK_LOSS_SCHEMA_VERSION",
    "LinkLossState",
    "VrLinkLossDetector",
    "vr_off_link_state",
    "REASON_CONNECTED",
    "REASON_GET_STATE_ERROR",
    "REASON_GET_STATE_RAISED",
    "REASON_GET_STATE_NOT_READY",
    "REASON_NO_DEVICES_LISTED",
    "REASON_ADB_STATUS_RAISED",
    "REASON_VR_OFF",
    "GET_STATE_READY_VALUES",
]
