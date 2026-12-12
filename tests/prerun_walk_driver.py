"""The Pre-run -> signing -> Arm walk driver (item 7), commit-agnostic.

One driver, run unchanged against BEFORE (7e9d5437) and AFTER: it presses the
real routes in the operator's order and RECORDS every refusal/blocked state it
meets (``WalkLog``) instead of asserting, so the same script can be pointed at
a commit that cannot reach Arm and still list every wall.  The test file
asserts on the AFTER outcome; the BEFORE run just prints the log.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any

SIGNER = "Testing 123"
PURPOSE = "hardware_system_test"


@dataclass
class WalkLog:
    events: list[dict] = field(default_factory=list)

    def add(self, step: str, call: str, status: int | None, refusal: str | None, **extra: Any) -> dict:
        event = {"n": len(self.events) + 1, "step": step, "call": call, "status": status,
                 "refusal": refusal, **extra}
        self.events.append(event)
        return event

    def refusals(self) -> list[dict]:
        return [e for e in self.events if e["refusal"]]

    def dump(self) -> str:
        return json.dumps(self.events, indent=2, sort_keys=True, default=str)


def _body(resp) -> Any:
    try:
        return resp.json()
    except Exception:  # noqa: BLE001
        return {"raw": resp.text[:500]}


def _refusal_of(resp) -> str | None:
    """The operator-visible refusal text of a response, or None if it passed."""
    body = _body(resp)
    if resp.status_code >= 400:
        if isinstance(body, dict):
            return str(body.get("error") or body.get("detail") or body.get("reason") or body)[:1200]
        return str(body)[:1200]
    return None


def _comment_lines(path) -> int | None:
    if path is None:
        return None
    return sum(1 for line in open(path, encoding="utf-8") if line.lstrip().startswith("#"))


def _short_detail(detail: Any) -> str:
    """Compact detail for the log: drop the bulky QC/threshold blocks."""
    if isinstance(detail, dict):
        keep = {k: v for k, v in detail.items() if k not in ("hardware_qc_thresholds", "refresh_settling_proposal")}
        return json.dumps(keep, default=str)[:1800]
    return json.dumps(detail, default=str)[:1800]


def _failed_arm_steps(body: dict) -> list[dict]:
    out = []
    for attempt in (body.get("attempts") or [])[-1:]:
        for step in attempt.get("steps") or []:
            if not step.get("passed"):
                out.append({"name": step.get("name"), "message": step.get("message"),
                            "detail": _short_detail(step.get("detail"))})
    return out


def press(client, log: WalkLog, step: str, method: str, path: str, **kw) -> Any:
    resp = client.request(method, path, **kw)
    log.add(step, f"{method} {path}", resp.status_code, _refusal_of(resp))
    return resp


def arm(client, log: WalkLog, step: str, rig: dict | None = None) -> dict:
    """Press Arm; log a refusal (HTTP 409 OR a 200 whose sequence did not arm)."""
    if rig and rig.get("feed_stream_sample"):
        rig["feed_stream_sample"]()  # STUB-9: the stream loop's continuous delivery
    resp = client.post("/api/arm", json={"purpose": PURPOSE})
    body = _body(resp)
    refusal = _refusal_of(resp)
    failed: list[dict] = []
    if resp.status_code == 200 and isinstance(body, dict):
        failed = _failed_arm_steps(body)
        if body.get("state") != "armed":
            refusal = "; ".join(f"[{f['name']}] {f['message']}" for f in failed) or f"state={body.get('state')}"
    all_steps = [
        {"name": st.get("name"), "passed": st.get("passed"), "message": st.get("message")}
        for att in ((body or {}).get("attempts") or [])[-1:] if isinstance(body, dict)
        for st in att.get("steps") or []
    ]
    log.add(step, "POST /api/arm", resp.status_code, refusal, all_steps=all_steps, arm_state=(body or {}).get("state") if isinstance(body, dict) else None,
            failed_steps=failed, reason_code=(body or {}).get("reason_code") if isinstance(body, dict) else None)
    return body if isinstance(body, dict) else {}


def restart(client) -> None:
    """``POST /api/arm/restart``. NOT used by the operator walk (no page calls it since
    B phase 7b); kept for ``walk()`` and the older Pre-run -> Arm rehearsals."""
    client.post("/api/arm/restart", json={"ack_warning": True})


ARM_ROUTE = "/api/arm"


class StartOnlyClient:
    """The operator walk's client: the routes the page calls, and no others (B phase 7b).

    The page has no Arm step, no "Un-arm and reset" and no "Resume readiness": a
    campaign Start makes the pre-run checks session itself, and the one Resume button
    (shown only for a paused campaign) presses ``POST /api/arm``
    (``static/modules/features/arm_control.js``). So this client FAILS the walk
    (``AssertionError``, before the request reaches the server) on
    ``POST /api/arm/restart``, ``POST /api/arm/resume``, any other ``/api/arm/...``
    route, and a ``POST /api/arm`` while no campaign is paused. ``GET /api/arm`` (the
    page reads it for the firmware notice) and every other route go through.
    ``arm_route_calls`` lists each refused call."""

    def __init__(self, client, purpose: str = PURPOSE) -> None:
        self._client = client
        self._purpose = purpose
        self.arm_route_calls: list[dict] = []

    def _campaign_paused(self) -> bool:
        resp = self._client.request("GET", "/api/campaign/status", params={"purpose": self._purpose})
        body = _body(resp)
        return isinstance(body, dict) and body.get("state") == "paused"

    def _refusal(self, method: str, url: str) -> str | None:
        path = str(url).split("?", 1)[0]
        if path != ARM_ROUTE and not path.startswith(ARM_ROUTE + "/"):
            return None
        if method == "GET" and path == ARM_ROUTE:
            return None
        if method == "POST" and path == ARM_ROUTE:
            if self._campaign_paused():
                return None  # Resume of a paused campaign, as the page's Resume button
            return "a plain Arm press (POST /api/arm with no campaign paused); a Start makes the session"
        return f"{method} {path} (no page calls it since B phase 7b)"

    def request(self, method: str, url, **kw):
        method = str(method).upper()
        why = self._refusal(method, url)
        if why is not None:
            self.arm_route_calls.append({"method": method, "path": str(url).split("?", 1)[0], "why": why})
            raise AssertionError(f"The operator walk pressed an Arm route the page does not call: {why}")
        return self._client.request(method, url, **kw)

    def get(self, url, **kw):
        return self.request("GET", url, **kw)

    def post(self, url, **kw):
        return self.request("POST", url, **kw)

    def put(self, url, **kw):
        return self.request("PUT", url, **kw)

    def delete(self, url, **kw):
        return self.request("DELETE", url, **kw)

    def patch(self, url, **kw):
        return self.request("PATCH", url, **kw)

    def head(self, url, **kw):
        return self.request("HEAD", url, **kw)

    def options(self, url, **kw):
        return self.request("OPTIONS", url, **kw)

    def stream(self, method: str, url, **kw):
        method = str(method).upper()
        why = self._refusal(method, url)
        if why is not None:
            self.arm_route_calls.append({"method": method, "path": str(url).split("?", 1)[0], "why": why})
            raise AssertionError(f"The operator walk pressed an Arm route the page does not call: {why}")
        return self._client.stream(method, url, **kw)

    def __getattr__(self, name):
        # [EEG] review F6: every request verb is defined above and goes through the
        # check; anything else (app, cookies, ...) is read from the real client.
        return getattr(self._client, name)


def resume(client, log: WalkLog, step: str, rig: dict | None = None) -> tuple[int, dict]:
    """Press the page's Resume (a paused campaign only): ``POST /api/arm``, which runs every
    pre-run check and, when they pass, continues the campaign. Returns (HTTP status, body);
    logged like an Arm attempt. Through :class:`StartOnlyClient` it fails the walk when no
    campaign is paused."""
    if rig and rig.get("feed_stream_sample"):
        rig["feed_stream_sample"]()  # STUB-9: the stream loop's continuous delivery
    resp = client.post(ARM_ROUTE, json={"purpose": PURPOSE})
    body = _body(resp)
    refusal = _refusal_of(resp)
    failed: list[dict] = []
    if resp.status_code == 200 and isinstance(body, dict):
        failed = _failed_arm_steps(body)
        if body.get("state") != "armed":
            refusal = "; ".join(f"[{f['name']}] {f['message']}" for f in failed) or f"state={body.get('state')}"
    log.add(step, "POST /api/arm (Resume)", resp.status_code, refusal, failed_steps=failed,
            reason_code=(body or {}).get("reason_code") if isinstance(body, dict) else None)
    return resp.status_code, body if isinstance(body, dict) else {}


def end_walk_session(state) -> None:
    """Walk TEARDOWN only (in-process, not an operator press): the walk shares the
    process-wide ``main.state`` across the walks of one command, so drop what a walk
    left the way the old ``POST /api/arm/restart`` cleanup did -- the frozen session,
    the attempt budget, the acquisition purpose, a Stopped/Paused pair state (logged by
    ``restart_pair_state`` itself), and restore the headset. Never raises."""
    store = getattr(state, "arm_manifest_store", None)
    for action in (
        lambda: store.clear_for_restart(),
        lambda: state.arm_attempt_budget.reset(),
        lambda: state.acquisition_purpose.clear(),
    ):
        try:
            action()
        except Exception:  # noqa: BLE001 -- teardown must not mask the walk's own failure
            pass
    try:
        protocols = getattr(state, "protocols", None)
        machine = getattr(protocols, "pair_state_machine", None)
        if machine is not None and getattr(machine.state, "value", None) in ("stopped", "paused"):
            protocols.restart_pair_state()
    except Exception:  # noqa: BLE001
        pass
    try:
        from eeg.headset_session import restore_headset

        restore_headset(getattr(state, "quest", None), "stop")
    except Exception:  # noqa: BLE001
        pass
    for action in (lambda: reset_campaign_holder(state), lambda: reset_pre_run_purpose(state)):
        try:
            action()
        except Exception:  # noqa: BLE001
            pass


def campaign_holder(state) -> dict | None:
    """The campaign routes' process-wide holder (``eeg/routes_campaign.py``,
    ``register_campaign_routes``: ``holder = {"orchestrator": None, "executor": None}``),
    reached through the closure of ``state.campaign_active_purpose`` it registers. ``None`` when
    the routes are not registered."""

    import inspect

    probe = getattr(state, "campaign_active_purpose", None)
    if not callable(probe):
        return None
    holder = inspect.getclosurevars(probe).nonlocals.get("holder")
    return holder if isinstance(holder, dict) and "orchestrator" in holder else None


def reset_campaign_holder(state) -> bool:
    """Walk TEARDOWN: drop the technical-validation campaign orchestrator a walk built.

    The orchestrator is built lazily on the first campaign call and bound to THAT walk's data
    root (``state.attempt_registry.data_root`` at build time) and executor; it then lives for the
    process. A later walk in the same process (a new throwaway workspace) would reuse it: its
    campaign is driven against the first walk's data root and its state then holds the purpose
    lock (``campaign_blocking_purpose``) so the later walk's "8 Purpose Main" is refused 409
    'A hardware_system_test campaign is running'. Dropping it makes the next campaign call build
    a fresh one on the next walk's workspace, as on a fresh server. Refuses (returns False,
    nothing dropped) while its campaign task is still running."""

    holder = campaign_holder(state)
    if holder is None or holder.get("orchestrator") is None:
        return False
    if holder["orchestrator"].is_running():
        return False
    holder["orchestrator"] = None
    holder["executor"] = None
    return True


def reset_pre_run_purpose(state) -> None:
    """Walk TEARDOWN: forget the operator's purpose choice held in ``state.pre_run_purpose``
    (a fresh server holds none; the next walk's step 1 makes its own)."""

    holder = getattr(state, "pre_run_purpose", None)
    lock = getattr(holder, "_lock", None)
    if holder is None or lock is None:
        return
    with lock:
        holder._purpose = None
        holder._updated_at = None


def gate_snapshot(client, log: WalkLog, step: str) -> dict:
    """Record every Pre-run gate that is not passing right now (blocked states)."""
    resp = client.get("/api/pre-run-validation", params={"purpose": PURPOSE})
    body = _body(resp)
    blocked = []
    if isinstance(body, dict):
        for gate in body.get("gates") or body.get("steps") or []:
            if isinstance(gate, dict) and gate.get("status") not in ("passed", "pass", "sealed"):
                blocked.append({"step": gate.get("step") or gate.get("key"), "status": gate.get("status"),
                                "message": gate.get("message")})
    log.add(step, f"GET /api/pre-run-validation?purpose={PURPOSE}", resp.status_code, None, gates_not_passing=blocked)
    return body if isinstance(body, dict) else {}


def _satisfy(client, log: WalkLog, rig: dict, text: str, step: str) -> str | None:
    """What an operator (or the rig) does to clear a wall, chosen by the
    refusal text; returns the satisfier's name or None if nothing applies.
    Every satisfier is logged as its own event so the table can say how each
    wall was cleared."""
    low = (text or "").lower()
    if "timing verdict" in low and rig.get("seed_timing_verdict"):
        wid = rig["seed_timing_verdict"]()
        log.add(f"{step} -> STUB-6", "rig.seed_timing_verdict()", None, None, workflow_id=wid)
        return "STUB-6 cyton_daisy_timing_verdict"
    return None


def _satisfy_arm(client, log: WalkLog, rig: dict, text: str, step: str) -> str | None:
    low = (text or "").lower()
    if "boundary-calibration record" in low and rig.get("seed_boundary_calibration"):
        pair = rig["seed_boundary_calibration"]()
        log.add(f"{step} -> STUB-8", "rig.seed_boundary_calibration()", None, None, record=pair)
        return "STUB-8 boundary_calibration_record (BEFORE only)"
    return None


def sign_flow(client, log: WalkLog, rig: dict, out: dict, tag: str) -> bool:
    """Protocol signing (retry after each wall is cleared); True once signed."""
    signed_ok = False
    for attempt in range(1, 6):
        snap = press(client, log, f"{tag} Sign (snapshot, try {attempt})", "GET", "/api/protocol/signing-snapshot")
        snap_body = _body(snap)
        out["snapshot"] = snap_body
        if not (snap.status_code == 200 and isinstance(snap_body, dict) and snap_body.get("snapshot_id")):
            break
        signed = press(client, log, f"{tag} Sign (try {attempt})", "POST", "/api/protocol/sign",
                       json={"snapshot_id": snap_body["snapshot_id"], "name": SIGNER, "acknowledged": True})
        out["signed"] = _body(signed)
        items = ((snap_body.get("content") or {}).get("approval_items") or [])
        log.events[-1]["refresh_settling_item"] = next(
            ({"record_id": i.get("record_id"), "digest": i.get("digest")} for i in items if i.get("kind") == "refresh_settling"), None)
        if signed.status_code == 200:
            signed_ok = True
            break
        how = _satisfy(client, log, rig, _refusal_of(signed) or "", f"{tag} Sign (try {attempt})")
        if how is None:
            break
        log.events[-1]["satisfied_by"] = how
    ready = client.get("/api/pre-run/readiness-signature", params={"purpose": PURPOSE})
    out["readiness"] = _body(ready)
    log.add(f"{tag}b Pre-run complete?", "GET /api/pre-run/readiness-signature", ready.status_code,
            None if (out["readiness"] or {}).get("complete") else (out["readiness"] or {}).get("reason"))
    return signed_ok


def walk(client, log: WalkLog, rig: dict | None = None) -> dict:
    """Operator order (item 3): purpose -> premature Arm -> (devices: connected by the seam, STUB-0) -> quality
    limits (contact + recording) -> Headset response check (D-50) -> sign -> Arm.  No step is re-run (D-63: no timing verdict is needed).
    ``rig`` (the seam handles) lets the driver clear a wall the way the rig
    would; absent, the driver only records."""
    rig = rig or {}
    out: dict[str, Any] = {}
    # 1 Purpose
    press(client, log, "1 Purpose", "POST", "/api/pre-run/purpose", json={"purpose": PURPOSE})
    press(client, log, "1 Purpose", "POST", "/api/acquisition/purpose/select", json={"purpose": "TECHNICAL_VALIDATION"})
    restart(client)
    out["gates_at_start"] = gate_snapshot(client, log, "0 Empty workspace")
    # a premature Arm press (nothing done yet): the first wall an operator meets
    arm(client, log, "A0 Arm pressed first (empty workspace)", rig)
    restart(client)
    # 2 Connect both devices (D-66): the operator's Connect press prepares the headset; Arm's
    #   device_liveness gate refuses a hardware-source Quest that was never prepared.
    press(client, log, "2 Connect headset", "POST", "/api/quest/connect")
    config_copy = rig.get("config_copy")
    comments_before = _comment_lines(config_copy)
    # 3 quality limits (item 3, PM ruling 1: the limits press changes the study-config
    #   fingerprint, so it comes BEFORE the headset check): contact scan then recording, one press
    r = press(client, log, "3 Quality limits", "POST", "/api/pre-run/hardware-system-test/qc-thresholds")
    out["limits"] = _body(r)
    log.add("3a Config text after the limits press", "(config copy on disk)", None, None,
            comment_lines_before=comments_before, comment_lines_after=_comment_lines(config_copy))
    # 4 Headset response check (D-50), the stubbed rig actions feed the REAL record
    r = press(client, log, "4 Headset response check", "POST", "/api/pre-run/headset-response-check")
    out["d50"] = _body(r)
    # what the Pre-run page's step 4 row reads: it must be current under the live config
    d50_status = client.get("/api/pre-run/headset-response-check")
    log.add("4a Step 4 status after the check", "GET /api/pre-run/headset-response-check",
            d50_status.status_code, None, done=(_body(d50_status) or {}).get("done"),
            not_current=(_body(d50_status) or {}).get("not_current"))
    out["gates_before_sign"] = gate_snapshot(client, log, "4c Gates before signing")
    signed_ok = sign_flow(client, log, rig, out, "5")
    # 6 Arm (retry after each wall is cleared)
    for attempt in range(1, 6):
        out["arm"] = arm(client, log, f"6 Arm (try {attempt})", rig)
        if out["arm"].get("state") == "armed":
            break
        how = _satisfy_arm(client, log, rig, log.events[-1]["refusal"] or "", f"6 Arm (try {attempt})")
        if how is None:
            break
        log.events[-1]["satisfied_by"] = how
        restart(client)
        # the satisfier changed the study config: the D-50 record and the
        # signature are bound to its fingerprint, so the operator redoes them
        press(client, log, f"6 Arm (try {attempt}) -> re-run step 4", "POST", "/api/pre-run/headset-response-check")
        sign_flow(client, log, rig, out, f"6 Arm (try {attempt}) -> re-sign")
    return out
