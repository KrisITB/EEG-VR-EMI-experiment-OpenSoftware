"""Shared Pre-run / Campaign-page state routes (stage A).

- ``GET/POST /api/pre-run/purpose``: the server-held purpose every browser
  reads (NOT ``/api/acquisition/purpose``, which is the per-attempt scientific
  purpose controller). A genuinely running campaign's purpose wins.
- ``GET /api/pre-run/readiness-signature``: "is Pre-run complete?" for a
  purpose (digest, time, signer, plain reason) -- the same function every
  Arm/Start door uses to refuse (``eeg.pre_run_readiness``).
- ``GET /api/pre-run/shared-state``: everything a page needs to re-read on
  load or WebSocket ``onopen`` in one call.
- ``GET /api/run-page/refresh-h1-controls``: display only. The H1 rows
  of the frozen collision-safe control registry
  (``eeg.analysis.components.build_component_registry``), read-only, so the Run
  page's Refresh H1 card can draw one safe contrast beside the running
  condition without a copied table in the browser.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Literal, Optional

from fastapi import Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict

from eeg import pre_run_readiness, tv_mode
from eeg.analysis.components import PATHS, build_component_registry
from eeg import main_test_mode
from eeg.card_file_counter import (
    CardFilePredictor,
    CardFileUse,
    card_file_name,
    parse_card_counter,
    planned_remaining_runs,
    prediction_caveat,
)
from eeg.page_snapshot import (
    SharedSnapshot,
    install_mutation_revision,
    mutation_revision,
    path_identity,
    recording_phase,
)
from eeg.pre_run_readiness import PreRunPurposeHolder, VALID_PURPOSES, purpose_policy
from eeg.runtime_fingerprint import is_known_fingerprint


class PreRunPurposePayload(BaseModel):
    model_config = ConfigDict(extra="forbid")
    purpose: Literal["rehearsal", "hardware_system_test", "main"]


def purpose_holder(state) -> PreRunPurposeHolder:
    holder = getattr(state, "pre_run_purpose", None)
    if holder is None:
        holder = PreRunPurposeHolder()
        state.pre_run_purpose = holder
    return holder


def campaign_purpose(state) -> Optional[str]:
    fn = getattr(state, "campaign_active_purpose", None)
    try:
        value = fn() if callable(fn) else None
    except Exception:  # noqa: BLE001 -- a broken probe must not hide the purpose
        value = None
    return value if value in VALID_PURPOSES else None


def refresh_h1_display_controls() -> dict:
    """The H1 rows of the frozen collision-safe control registry, for display.

    Every value comes from ``build_component_registry()``; nothing is chosen
    or recomputed here. Display only: no Run, recording or analysis reads it.
    """
    registry = build_component_registry()
    conditions = [
        {
            "condition_hz": row["active_condition_hz"],
            "wireless_alias_hz": row["aliases_hz"]["wireless"],
            "final_control_conditions_hz": list(row["final_control_conditions_hz"]),
        }
        for row in registry["components"]
        if row["harmonic"] == 1
    ]
    return {
        "schema_version": "run_page_refresh_h1_controls.v1",
        "display_only": True,
        "source": "eeg.analysis.components.build_component_registry",
        "registry_id": registry["registry_id"],
        "registry_digest": registry["registry_digest"],
        "harmonic": 1,
        "wireless_sample_rate_hz": PATHS["wireless"],
        "conditions": conditions,
    }


def register_run_page_routes(app, state, bfm) -> None:
    @app.get("/api/run-page/refresh-h1-controls")
    async def get_refresh_h1_controls():
        return refresh_h1_display_controls()

    @app.get("/api/pre-run/purpose")
    async def get_pre_run_purpose():
        return purpose_holder(state).snapshot(campaign_purpose(state), purpose_policy(state))

    @app.post("/api/pre-run/purpose")
    async def set_pre_run_purpose(payload: PreRunPurposePayload):
        policy = purpose_policy(state)
        accepted, snapshot = purpose_holder(state).select(payload.purpose, campaign_purpose(state), policy)
        if not accepted and not snapshot["locked_by_campaign"]:
            allowed = snapshot["allowed_purposes"]
            return JSONResponse(
                status_code=409,
                content={
                    **snapshot,
                    "reason_code": "purpose_not_allowed_for_setup",
                    "error": (
                        f"{policy['explanation']} The purpose cannot be set to {payload.purpose}."
                        if not allowed else
                        f"The current device setup does not allow {payload.purpose}. "
                        f"Allowed: {', '.join(allowed)}."
                    ),
                },
            )
        if not accepted:
            return JSONResponse(
                status_code=409,
                content={
                    **snapshot,
                    "reason_code": "purpose_locked_by_campaign",
                    "error": (
                        f"A {snapshot['campaign_purpose']} campaign is running; its purpose "
                        "cannot be changed until it finishes or is aborted."
                    ),
                },
            )
        return snapshot

    # fix 3 (PM pm385/pm389): both polled reads below are display snapshots
    # (eeg.page_snapshot): built off the loop, encoded on a worker thread, shared
    # by every page, held while a Run records. Every Arm/Start door still calls
    # pre_run_readiness.signature_refusal itself, fresh, at the press.
    install_mutation_revision(app)
    card_names = CardFilePredictor()

    async def build_readiness_signature(purpose: Optional[str]):
        # P7b: the file reads (study state and signature record in
        # purpose_policy; the signature record in signature_readiness) run on
        # a worker thread, in the same order. The purpose holder is still read
        # on the loop. (signature_readiness judges currency live.)
        chosen = purpose
        if not chosen:
            policy = await asyncio.to_thread(purpose_policy, state)
            chosen = purpose_holder(state).snapshot(campaign_purpose(state), policy)["purpose"]
        if chosen is None:
            return 409, await asyncio.to_thread(pre_run_readiness.signature_readiness, state, None)
        result = await asyncio.to_thread(pre_run_readiness.signature_readiness, state, chosen)
        if result["reason_code"] == "pre_run_purpose_unknown":
            return 400, result
        return 200, result

    readiness_display = SharedSnapshot(
        "readiness-signature",
        build_readiness_signature,
        key=lambda purpose: readiness_display_revision(state),
        recording=lambda: recording_phase(state),
        share_s=READINESS_DISPLAY_SHARE_S,
        # Only the known purposes are kept; any other value is answered fresh (F6).
        variants=(None, *VALID_PURPOSES),
    )

    @app.get("/api/pre-run/readiness-signature")
    async def get_pre_run_readiness_signature(request: Request, purpose: Optional[str] = None):
        return await readiness_display.respond(request, purpose or None)

    async def build_shared_state(_variant):
        # P7b: purpose_policy reads the study-state file and, with real
        # hardware on both sources in the freeze/collection phase, parses the
        # whole signature record; it runs on a worker thread. The holder is
        # still read on the loop.
        policy = await asyncio.to_thread(purpose_policy, state)
        purpose = purpose_holder(state).snapshot(campaign_purpose(state), policy)
        manifest = state.arm_manifest_store.current()
        # P7 /: three views (Experiments, Pre-run validation
        # Diagnostics testing) poll this every 5 s, also while a Run records.
        # The signature check below parses the whole investigator-validation
        # record (it grows with every signing), so that pure file read runs on
        # a worker thread. Same function, same answer. The Arm manifest read
        # is in memory and stays on the loop.
        readiness = await asyncio.to_thread(pre_run_readiness.signature_readiness, state, purpose["purpose"])
        # P22: the running build, read from the boot identity already in memory, so
        # a tab loaded before a restart onto new code can say it is out of date.
        boot_fingerprint = getattr(getattr(state, "backend_boot_identity", None), "boot_runtime_fingerprint", None)
        # pm406 item 2: display-only card file name prediction (eeg.card_file_counter), shared by
        # every client, scanned on a worker thread; this answer is held while a Run records.
        # Never waited for: a call returns at once (a background scan; "still reading" first, then
        # the block on a later build, at most READINESS_DISPLAY_SHARE_S later while no Run records).
        data_root = _card_data_root(state)
        live_name = _last_acknowledged_card_name(state)
        test_mode = main_test_mode.current().enabled
        card_file_prediction = card_names.current(
            data_root,
            key=(mutation_revision(), live_name),
            extra_roots=_card_extra_roots(data_root, test_mode),
            workflow_states=lambda: _card_workflow_states(state),
            live_uses=lambda: _card_live_uses(live_name),
            planned=lambda: planned_remaining_runs(data_root),
            caveat=prediction_caveat(test_mode=test_mode),
        )
        return 200, {
            "card_file_prediction": card_file_prediction,
            "purpose": purpose,
            "readiness_signature": readiness,
            # pm224: the page hides and relabels the TV campaign doors when False.
            "tv_mode": tv_mode.enabled(),
            "build": {"runtime_fingerprint": boot_fingerprint if is_known_fingerprint(boot_fingerprint) else None},
            "arm": {
                "armed": manifest is not None,
                "purpose": (getattr(manifest, "configuration", None) or {}).get("purpose")
                if manifest is not None else None,
            },
        }

    shared_state_display = SharedSnapshot(
        "shared-state",
        build_shared_state,
        # The Arm manifest is in memory: its identity is part of the revision.
        key=lambda _variant: (readiness_display_revision(state), id(state.arm_manifest_store.current())),
        recording=lambda: recording_phase(state),
        share_s=READINESS_DISPLAY_SHARE_S,
    )

    @app.get("/api/pre-run/shared-state")
    async def get_pre_run_shared_state(request: Request):
        return await shared_state_display.respond(request)


def _card_data_root(state) -> Path:
    """The data folder the SD drop-folder matcher reads (``SDDropzoneService(data_dir=
    protocols.base_dir)``), else the attempt registry's."""

    base = getattr(getattr(state, "protocols", None), "base_dir", None)
    if base is None:
        base = getattr(getattr(state, "attempt_registry", None), "data_root", None) or "data"
    return Path(base)


def _last_acknowledged_card_name(state):
    """The card file name the board last acknowledged in this process (in memory), so a new SD
    open refreshes the prediction at once. Never raises."""

    session = getattr(getattr(state, "bfm", None), "physical_sd_session", None)
    if not isinstance(session, dict):
        return None
    return session.get("acknowledged_filename") or session.get("expected_filename")


def _card_extra_roots(data_root: Path, test_mode: bool) -> list:
    """The real-mode server on the live store (``<repo>/data``) also reads the Main test root's
    data (recordings made in Main test mode use the same board and card). Any other server -- a
    test-mode server, or a pytest / e2e / operator-walk server in a throwaway workspace -- reads
    only its own data root (eeg-review N1)."""

    if test_mode:
        return []
    try:
        repo = Path(main_test_mode.REPOSITORY_ROOT)
        if Path(data_root).resolve() != (repo / "data").resolve():
            return []
        root = main_test_mode.configured_root(repository_root=repo) / "data"
        if main_test_mode.data_says_test_mode(root) and root.resolve() != Path(data_root).resolve():
            return [root]
    except Exception:  # noqa: BLE001 -- display only
        pass
    return []


def _card_live_uses(name) -> list:
    """The name the board acknowledged last in this process, as a use (time: now; import not
    known)."""

    counter = parse_card_counter(name)
    if counter is None:
        return []
    from datetime import datetime, timezone

    return [CardFileUse(name=card_file_name(counter), started_at=datetime.now(timezone.utc).isoformat(), imported=None,
                        where="this server's last card file open (in memory)")]


def _card_workflow_states(state) -> list:
    """Saved timing-workflow states (25-second check and 10-minute recording stores; their own
    read-only ``list``). Runs on the prediction's worker thread."""

    out: list = []
    for attr in ("technical_validation_workflows", "clock_timing_information_workflows"):
        store = getattr(state, attr, None)
        lister = getattr(store, "list", None)
        if callable(lister):
            try:
                out.extend(lister())
            except Exception:  # noqa: BLE001 -- display only
                continue
    return out


#: fix 3: readiness-signature and shared-state answers are shared by every page for at most
#: this long while no Run records. Shorter than the 5 s poll, so a drift shows on the next poll.
READINESS_DISPLAY_SHARE_S = 4.0


def readiness_display_revision(state) -> tuple:
    """fix 3: the input revision of the readiness DISPLAY answers (read on the loop: stat
    calls and in-memory facts). ``signature_readiness`` judges the signature's currency
    against the live Protocol content, so the Protocol display revision is part of it.
    Without a signing service that can say its revision, nothing is shared (fail closed)."""

    service = getattr(state, "protocol_signing", None)
    revision = getattr(service, "display_revision", None)
    signing = revision() if callable(revision) else object()
    holder = getattr(state, "pre_run_purpose", None)
    study = getattr(state, "experiment1_study_state", None)
    registry_study = getattr(getattr(state, "attempt_registry", None), "study_state", None)
    return (
        signing,
        _record_identity(state),
        path_identity(getattr(study, "current_path", None)),
        path_identity(getattr(registry_study, "current_path", None)),
        (getattr(holder, "_purpose", None), getattr(holder, "_updated_at", None)),
        campaign_purpose(state),
        tv_mode.enabled(),
    )


#: B1d: the Campaign page's signer read (``eeg.routes_campaign.shared_signer_record``) is shared
#: this long. (The shared-state poll's own inner cache is gone: fix 3 serves that whole answer from
#: one display snapshot.) Doors never read either.
READINESS_SHARE_S = 4.0


def _record_identity(state) -> tuple:
    path = getattr(getattr(state, "investigator_validation", None), "path", None)
    try:
        stat = Path(path).stat()
        return (str(path), stat.st_size, stat.st_mtime_ns)
    except (OSError, TypeError):
        return (str(path), None, None)


__all__ = ["register_run_page_routes", "readiness_display_revision", "purpose_holder", "campaign_purpose", "refresh_h1_display_controls"]
