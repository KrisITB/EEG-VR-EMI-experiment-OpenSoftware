"""Provisional Phase 6B boundary budgets including serialized screenshots."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from vr.refresh_state import QuestRefreshPolicy


PHASE6B_BOUNDARY_BUDGET_VERSION = "phase6b_refresh_boundary_provisional.v1"


@dataclass(frozen=True)
class Phase6BBoundaryBudget:
    model_version: str
    policy_name: str
    policy_version: str
    vr_mode: str
    rate_changed: bool
    components_seconds: tuple[tuple[str, float], ...]
    total_seconds: float
    configured_boundary_seconds: float
    margin_seconds: float
    screenshot_required: bool = True
    screenshot_serialized_with_adb: bool = True
    screenshot_serialized_with_marker: bool = True
    hardware_interface_status: str = "provisional"
    formal_acquisition_allowed: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            **self.__dict__,
            "components_seconds": dict(self.components_seconds),
        }


def phase6b_boundary_budget(
    policy: QuestRefreshPolicy,
    *,
    vr_mode: str,
    rate_changed: bool,
) -> Phase6BBoundaryBudget:
    mode = str(vr_mode).lower()
    if mode not in {"emulator", "real"}:
        raise ValueError("Phase 6B boundary mode must be emulator or real")
    changed = bool(rate_changed)
    if mode == "emulator" and changed:
        request, evidence, operational_margin = 0.75, 2.00, 0.48
    elif mode == "emulator":
        request, evidence, operational_margin = 0.50, 1.50, 0.23
    elif changed:
        # the real browser-evidence wait is 10 s (was 9 s); the extra second is
        # operational margin, so the components still add up to the configured boundary.
        request, evidence, operational_margin = 1.00, 3.00, 3.23
    else:
        # 8 s (was 7 s), same treatment.
        request, evidence, operational_margin = 0.75, 2.50, 1.98
    screenshot = float(policy.thresholds[f"{mode}_screenshot_allowance_seconds"])
    screenshot_margin = float(policy.thresholds["screenshot_safety_margin_seconds"])
    boundary = float(policy.thresholds[f"{mode}_{'changed' if changed else 'same'}_boundary_seconds"])
    components = (
        ("request_dispatch_and_browser_receipt", 0.25),
        ("promise_and_initial_observations", request),
        ("parallel_cadence_and_headset_evidence", evidence),
        ("serialized_screenshot_allowance", screenshot),
        ("semantic_marker_resend_and_wireless_observation", 1.52),
        ("screenshot_safety_margin", screenshot_margin),
        ("operational_safety_margin", operational_margin),
    )
    total = sum(value for _, value in components)
    return Phase6BBoundaryBudget(
        model_version=PHASE6B_BOUNDARY_BUDGET_VERSION,
        policy_name=policy.name,
        policy_version=policy.version,
        vr_mode=mode,
        rate_changed=changed,
        components_seconds=components,
        total_seconds=total,
        configured_boundary_seconds=boundary,
        margin_seconds=boundary - total,
        hardware_interface_status=policy.hardware_interface_status,
    )


__all__ = ["PHASE6B_BOUNDARY_BUDGET_VERSION", "Phase6BBoundaryBudget", "phase6b_boundary_budget"]
