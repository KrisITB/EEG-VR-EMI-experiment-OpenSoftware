"""Gate 5 link-readiness evaluation (DAY BRIEF

``eeg/acquisition/pre_run_validation.py`` names gate 5 "EEG preflight
(battery)" -- the decision
(``docs/coordination/DIAGNOSTICS_FLOW_REVIEW_2026-09-06.md`` section on the
new Pre-run checklist, step 5). The battery and electrode-contact
components had **no implementing check anywhere in the codebase**
(confirmed by that same audit: "No current battery check exists"), so gate 5
stayed a fixed "not yet available" placeholder.

This module builds the one buildable slice of that was buildable at
the time: a real, re-evaluated **link-readiness** check -- is the EEG node
linked, is its data stream present, is the VR headset linked -- so the
operator gets genuine fault detail (which of the three is missing) instead
of a static message.

**Reconciled with ``eeg.eeg_preflight``.** §9 (``docs/coordination/D16_PAIR_RECOVERY_DESIGN.md``) records
the rule that there is **no separate
battery check to build at all** -- a dead battery is reported as connection
lost, exactly like any other EEG link loss, which link-readiness above
already does. The electrode-contact component, by contrast, is no longer
unbuilt: ``eeg.eeg_preflight.evaluate_eeg_preflight``
is a real, independently
reviewed check covering board streaming, the stream-loss monitor, contact
qualification and the marker/AUX path. Before this, gate 5 kept
reporting "not yet available in this version" even in the same session Arm
reported "EEG preflight passed" -- two contradictory answers to what is
meant to be one question. ``build_d16_preflight_check`` now takes an
optional ``eeg_preflight_source`` callable; when supplied and the link is
ready, gate 5 **delegates to it** instead of returning its own fixed
placeholder, so gate 5 and Arm step 7 can no longer silently disagree --
there is one real check, reused at two call sites, not two independently
maintained ones. ``eeg_preflight_source`` omitted keeps the previous
always-blocked placeholder behaviour (back-compatible for any caller not
yet wired to pass it).

**This module still never fabricates a pass.** ``evaluate_link_readiness``
reports link status honestly (it *can* pass, since "is the link up" is a
plain fact, not a QC policy); when the link is not ready, gate 5 stays
blocked on that fact alone -- ``eeg_preflight``'s own sub-checks require a
live, delivering stream as their own precondition, so there is nothing
useful to delegate to until the link is up.

This module knows nothing about HTTP, hardware or the FastAPI app --
dependency-injected the same way as the other checks in
``pre_run_validation.py``. The caller (``eeg/routes_pre_run.py``, owned) supplies ``link_status_source`` from live device/board state
and now also ``eeg_preflight_source`` -- see that module for the wiring.
"""

from __future__ import annotations

from typing import Callable, Mapping

from eeg.eeg_preflight import EEG_RECONNECT_ACTION

LINK_READINESS_SCHEMA_VERSION = "experiment1_link_readiness.v1"


def evaluate_link_readiness(
    *, eeg_node_present: bool, eeg_stream_present: bool, vr_present: bool
) -> dict:
    """Pure evaluation of the three link-readiness preconditions.

    Returns a mapping shaped like the other pre-run gate checks (``passed``,
    ``message``, and, when not passed, ``action``), plus a ``detail``
    breakdown of all three booleans so an operator surface can show exactly
    which link is missing. This function may legitimately report
    ``passed: True`` -- "is the link up" is a plain observed fact, not a QC
    policy call. See the module docstring for why the gate-5 *wrapper*
    (``build_d16_preflight_check``) does not pass that straight through.
    """
    missing: list[str] = []
    if not eeg_node_present:
        missing.append("EEG board is not linked")
    if not eeg_stream_present:
        missing.append("EEG data stream is not present")
    if not vr_present:
        missing.append("Quest headset is not linked")

    detail = {
        "eeg_node_present": bool(eeg_node_present),
        "eeg_stream_present": bool(eeg_stream_present),
        "vr_present": bool(vr_present),
        "schema_version": LINK_READINESS_SCHEMA_VERSION,
    }

    if not missing:
        return {
            "passed": True,
            "message": "EEG node, EEG stream and Quest headset are all linked.",
            "detail": detail,
        }

    action = (
        EEG_RECONNECT_ACTION
        if (not eeg_node_present or not eeg_stream_present)
        else "Retry Quest connection"
    )
    return {
        "passed": False,
        "message": "; ".join(missing),
        "action": action,
        "detail": detail,
    }


def build_d16_preflight_check(
    link_status_source: Callable[[], Mapping],
    eeg_preflight_source: Callable[[], Mapping] | None = None,
) -> Callable[[], dict]:
    """Build the gate-5 ("EEG preflight") check callable.

    ``link_status_source`` is a zero-argument callable returning a mapping
    with ``eeg_node_present``, ``eeg_stream_present`` and ``vr_present``
    bool fields, read fresh on every call -- the same re-derive-every-poll
    shape every other pre-run gate check already uses.

    ``eeg_preflight_source``, when supplied, is a zero-argument callable
    returning the same ``{"passed", "message", "detail"}`` mapping
    ``eeg.eeg_preflight.evaluate_eeg_preflight`` returns. When the link is ready, gate 5 delegates to this
    callable instead of returning its own fixed placeholder -- so gate 5
    and Arm step 7 read the same real check, and can no longer disagree.
    When the link is **not** ready, gate 5 still blocks on the link fault
    alone: it does not call ``eeg_preflight_source`` at all, since
    ``eeg_preflight``'s own sub-checks require a live, delivering stream as
    a precondition and would have nothing meaningful to evaluate yet.
    ``eeg_preflight_source`` omitted (``None``, the default) keeps the
    previous always-blocked-with-explanation behaviour, so an existing
    caller that has not been wired to pass it still gets a safe, honest
    answer rather than a crash.

    When the link itself has a fault, the message and action name that
    fault directly (so the operator does not have to guess whether the
    block is a link problem or something else) -- but the action is
    followed by a plain note that fixing the link alone cannot seal this
    gate on its own once ``eeg_preflight_source`` is wired, since the
    remaining sub-checks (contact qualification, marker/AUX path) still
    have to pass too (an unqualified
    reconnect-the-EEG action reads as if it would unblock the gate,
    which it never can here on its own).

    ``link_status_source`` is read defensively: a malformed source (a
    missing or unexpected key) is reported as a blocked gate 5 rather than
    letting a ``TypeError`` propagate out of ``PreRunValidation.status``
    and fail the whole pre-run panel.
    """

    def _check() -> dict:
        raw = link_status_source() or {}
        try:
            fields = {
                "eeg_node_present": bool(raw["eeg_node_present"]),
                "eeg_stream_present": bool(raw["eeg_stream_present"]),
                "vr_present": bool(raw["vr_present"]),
            }
        except (KeyError, TypeError):
            return {
                "passed": False,
                "message": "Link status is unavailable.",
                "action": None,
                "detail": {"d16_preflight_status": "link_status_unavailable"},
            }
        link = evaluate_link_readiness(**fields)
        if not link["passed"]:
            note = (
                " Fixing this cannot unlock this gate by itself -- the "
                "remaining EEG preflight checks (contact qualification, "
                "marker/AUX path) still have to pass once the link is up."
                if eeg_preflight_source is not None
                else " Fixing this cannot unlock this gate by itself in this "
                "version -- EEG preflight checks, including electrode "
                "contact, are still not yet available."
            )
            return {
                "passed": False,
                "message": link["message"] + note,
                "action": link["action"],
                "detail": {**link["detail"], "d16_preflight_status": "link_not_ready"},
            }
        if eeg_preflight_source is None:
            return {
                "passed": False,
                "message": (
                    "Link is ready (EEG node, EEG stream and Quest headset). "
                    "EEG preflight checks, including electrode contact, are "
                    "not yet available in this version."
                ),
                "action": None,
                "detail": {
                    **link["detail"],
                    "d16_preflight_status": "link_ready_preflight_not_implemented",
                },
            }
        preflight = dict(eeg_preflight_source() or {})
        return {
            "passed": bool(preflight.get("passed")),
            "message": str(preflight.get("message") or ""),
            "action": preflight.get("action"),
            "detail": {
                **link["detail"],
                **dict(preflight.get("detail") or {}),
                "d16_preflight_status": (
                    "eeg_preflight_passed"
                    if preflight.get("passed")
                    else "eeg_preflight_failed"
                ),
            },
        }

    return _check
