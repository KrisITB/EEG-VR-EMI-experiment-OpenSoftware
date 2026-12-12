"""Deterministic Phase 6B Quest refresh evidence scenarios."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Optional

from eeg.contracts.scientific_design import REFRESH_RATES_HZ


# The Experiment 1 condition set, read from the one authority rather than
# repeated here.  These two guards are a validation boundary: a stale copy
# would reject a legitimate rate after a change to the condition set.
SUPPORTED_REFRESH_RATES = set(REFRESH_RATES_HZ)


@dataclass(frozen=True)
class SyntheticQuestRefreshScenario:
    requested_target_rate_hz: int
    synthetic_active_rate_hz: int
    request_outcome: str = "fulfilled"
    observed_nominal_rate_hz: Optional[float] = None
    adb_active_mode_hz: Optional[float] = None
    emit_frameratechange: bool = True
    callback_jitter_ms: float = 0.0
    # Covers the strict two-second evidence duration even at 120 Hz.
    callback_count: int = 260
    display_active: bool = True
    headset_wake_state: str = "Awake"
    browser_visible_vr: bool = True
    immersive_session_active: bool = True
    document_visible: bool = True
    scene_visual_state: str = "WHITE"
    brightness_percent: int = 100
    provenance: str = "synthetic_quest_refresh_scenario.v1"
    #: pm256 (F): the rate the emulated page delivers frames at, on its own
    #: (computer) clock -- the declared rate of the active condition times the
    #: record's board-to-computer factor (``vr.declared_rate_check.
    #: emulator_frame_rate_hz``). ``None`` keeps the nominal period.
    frame_rate_hz: Optional[float] = None

    def __post_init__(self) -> None:
        if self.requested_target_rate_hz not in SUPPORTED_REFRESH_RATES:
            raise ValueError("Synthetic requested rate must be an Experiment 1 rate")
        if self.synthetic_active_rate_hz not in SUPPORTED_REFRESH_RATES:
            raise ValueError("Synthetic active rate must be an Experiment 1 rate")

    def callback_timestamps_ms(self, *, start_ms: float = 0.0) -> list[float]:
        rate = self.frame_rate_hz if self.frame_rate_hz is not None else self.synthetic_active_rate_hz
        interval = 1000.0 / float(rate)
        values = [float(start_ms)]
        for index in range(1, self.callback_count):
            jitter = self.callback_jitter_ms if index % 2 else -self.callback_jitter_ms
            values.append(values[-1] + interval + jitter)
        return values

    def evidence(self) -> dict[str, Any]:
        nominal = self.observed_nominal_rate_hz
        if nominal is None:
            nominal = float(self.synthetic_active_rate_hz)
        adb = self.adb_active_mode_hz
        if adb is None:
            adb = float(self.synthetic_active_rate_hz)
        return {
            "requested_target_rate_hz": self.requested_target_rate_hz,
            "synthetic_active_rate_hz": self.synthetic_active_rate_hz,
            "request_outcome": self.request_outcome,
            "observed_nominal_rate_hz": nominal,
            "adb_active_mode_hz": adb,
            "callback_timestamps_ms": self.callback_timestamps_ms(),
            "display_active": self.display_active,
            "headset_wake_state": self.headset_wake_state,
            "browser_visible_vr": self.browser_visible_vr,
            "immersive_session_active": self.immersive_session_active,
            "document_visible": self.document_visible,
            "xr_callbacks_active": self.callback_count > 1,
            "scene_visual_state": self.scene_visual_state,
            "brightness_percent": self.brightness_percent,
            "synthetic": True,
            "evidence_provenance": self.provenance,
            # the synthetic headset already runs at its active rate when the
            # first frame is recorded, so its event precedes every frame (the page
            # reports no earlier frame) and the whole window is counted.
            "frameratechange_events": ([{
                "observed_nominal_rate_hz": nominal,
                "last_callback_timestamp_ms": None,
                "callback_index_at_event": 0,
            }] if self.emit_frameratechange else []),
        }


class QuestSyntheticDisplayAdapter:
    """Sole deterministic Quest-to-EEG physical display-state adapter.

    Verification controls interval eligibility, never the physical synthetic
    source.  VR Real and VR Off cannot enable this coupling.
    """

    def __init__(self, quest_service, board_manager, vr_device) -> None:
        self.quest_service = quest_service
        self.board_manager = board_manager
        self.vr_device = vr_device

    def sync(self) -> Optional[dict[str, Any]]:
        if not self.board_manager.is_emulator:
            return None
        selected_mode = self.vr_device.state.selected_mode.value
        quest = self.quest_service.emulator_status()
        enabled = bool(selected_mode == "emulator" and self.quest_service.is_emulator_enabled)
        wakefulness = str(quest.get("wakefulness") or "Awake").strip().lower()
        display_active = bool(enabled and wakefulness == "awake")
        result = self.board_manager.update_emulator_vr_state(
            enabled=enabled,
            visual_state=quest.get("visual_state"),
            rate_hz=quest.get("synthetic_active_rate_hz"),
            brightness_percent=quest.get("brightness_percent"),
            display_active=display_active,
        )
        if isinstance(result, dict):
            result["physical_source_provenance"] = "deterministic_quest.synthetic_active_rate_hz"
            result["synthetic_active_rate_hz"] = quest.get("synthetic_active_rate_hz")
            result["verification_controls_physical_source"] = False
        return result


__all__ = ["SUPPORTED_REFRESH_RATES", "QuestSyntheticDisplayAdapter", "SyntheticQuestRefreshScenario"]
