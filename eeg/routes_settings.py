"""stage 3: the settings screen's backend routes.

See docs/coordination/STUDY_CONFIG_DESIGN_2026-09-12.md section (e). These
routes are the settings screen's (`static/settings.html`/`.js`) only
backend contact: a read of the whole configuration plus its fingerprint and a
write path for non-frozen, non-approval field edits (the former
``POST /api/settings/approve`` route and its ``eeg.study_config.approve``
writer were deleted before the freeze; approvals are signed on the Protocol
page). Every write goes through
``eeg.study_config``'s own ``validate_study_config`` (via ``apply_edits``)
-- never a raw-text write to ``config/study_config.yaml`` -- so
a bad edit, including one that names a ``frozen: true`` field directly, is
caught before it ever touches disk (the tested lock's API-layer half; the
front-end half is the settings screen rendering no control for a frozen
field at all).
"""

from __future__ import annotations

import asyncio
from typing import Any

from fastapi import Request
from fastapi.responses import JSONResponse

from eeg.page_snapshot import SharedSnapshot, install_mutation_revision, recording_phase
from eeg.protocol_signing import (
    ProtocolSigningError,
    ProtocolSigningService,
    STALE_SNAPSHOT_MESSAGE,
    StaleProtocolSnapshotError,
)
from eeg.study_config import (
    APPROVAL_KINDS_SETTINGS_SCREEN,
    FROZEN_FIELD_PATHS,
    StudyConfigError,
    apply_edits,
    validate_signer_name,
    error_field,
    fingerprint as compute_fingerprint,
    load as load_config,
)


#: fix 3: the Protocol page's signing snapshot is shared by every page for at most this long
#: while no Run records (about one 5 s poll); an input its revision watches shows at once.
SIGNING_DISPLAY_SHARE_S = 5.0


def _error_response(exc: StudyConfigError, *, status_code: int = 422) -> JSONResponse:
    return JSONResponse(
        status_code=status_code,
        content={"error": str(exc), "field": error_field(exc)},
    )


def register_settings_routes(app, state=None) -> None:
    protocol_signing = None
    if state is not None and getattr(state, "investigator_validation", None) is not None:
        protocol_signing = getattr(state, "protocol_signing", None)
        if protocol_signing is None:
            protocol_signing = ProtocolSigningService(
                state.investigator_validation,
                state=state,
            )
            state.protocol_signing = protocol_signing

        # Dead-ends fix (OF-05 reopened and closed differently on
        # relaying the
        # 'all these needs to be fixed tonight'
        # (dead-end list, ~02:40Z 15 Nov)) no middleware voids the
        # signature when a setup re-test is POSTed (it used to fire before the
        # route ran, so a press the route then REFUSED, for example while a
        # campaign is paused, still voided it). A finished re-test still
        # makes the signature not current: new limits move the study-config
        # fingerprint and the new record changes the signed evidence, and
        # every gate checks currency live (ProtocolSigningService.currency).

    signing_display = None
    if protocol_signing is not None:
        service = protocol_signing

        async def build_signing_display(_variant):
            # fix 3: built on a worker thread, without the signing lock (a Sign
            # press never waits for a display build), and shared by every page.
            # snapshot never invalidates the signature; it only appends a drift
            # event to the separate append-only drift log
            # (eeg.investigator_validation.record_protocol_signature_currency).
            try:
                build = getattr(service, "display_snapshot", None) or service.snapshot
                return 200, await asyncio.to_thread(build)
            except (ProtocolSigningError, StudyConfigError, ValueError) as exc:
                return 409, {"error": str(exc)}

        install_mutation_revision(app)
        signing_display = SharedSnapshot(
            "signing-snapshot",
            build_signing_display,
            key=lambda _variant: service.display_revision(),
            recording=lambda: recording_phase(state),
            share_s=SIGNING_DISPLAY_SHARE_S,
        )
        state.protocol_signing_display = signing_display

    @app.get("/api/protocol/signing-snapshot")
    async def get_protocol_signing_snapshot(request: Request):
        # Display only (fix 3): POST /api/protocol/sign rebuilds the snapshot
        # under the signing lock and refuses a page snapshot id that is not
        # the fresh one ("The protocol changed since you reviewed it").
        if signing_display is None:
            return JSONResponse(status_code=503, content={"error": "Protocol signing is unavailable."})
        return await signing_display.respond(request)

    @app.post("/api/protocol/sign")
    async def post_protocol_sign(request: Request):
        if protocol_signing is None:
            return JSONResponse(status_code=503, content={"error": "Protocol signing is unavailable."})
        try:
            body = await request.json()
        except ValueError:
            return JSONResponse(status_code=400, content={"error": "request body must be JSON"})
        if not isinstance(body, dict):
            return JSONResponse(status_code=400, content={"error": "request body must be a JSON object"})
        snapshot_id = body.get("snapshot_id")
        name = body.get("name")
        acknowledged = body.get("acknowledged")
        if not isinstance(snapshot_id, str) or not snapshot_id:
            return JSONResponse(status_code=400, content={"error": "'snapshot_id' is required"})
        try:
            validate_signer_name(name)
        except ValueError as exc:
            return JSONResponse(status_code=400, content={"error": f"'name' -- {exc}"})
        if acknowledged is not True:
            return JSONResponse(status_code=400, content={"error": "'acknowledged' must be true"})
        try:
            return protocol_signing.sign(
                snapshot_id=snapshot_id,
                name=name,
                acknowledged=True,
            )
        except StaleProtocolSnapshotError:
            return JSONResponse(status_code=409, content={"error": STALE_SNAPSHOT_MESSAGE})
        except (ProtocolSigningError, StudyConfigError, ValueError) as exc:
            return JSONResponse(status_code=409, content={"error": str(exc)})

    @app.get("/api/settings/config")
    async def get_settings_config():
        try:
            config = load_config()
            digest = compute_fingerprint()
        except StudyConfigError as exc:
            return _error_response(exc, status_code=500)
        return {
            "config": config,
            "fingerprint": digest,
            "frozen_paths": sorted(FROZEN_FIELD_PATHS),
            "approval_kinds": list(APPROVAL_KINDS_SETTINGS_SCREEN),
        }

    @app.post("/api/settings/config")
    async def post_settings_config(request: Request):
        try:
            body = await request.json()
        except ValueError:
            return JSONResponse(status_code=400, content={"error": "request body must be JSON"})
        if not isinstance(body, dict):
            return JSONResponse(status_code=400, content={"error": "request body must be a JSON object"})
        edits: Any = body.get("edits")
        if not isinstance(edits, dict) or not edits:
            return JSONResponse(
                status_code=400,
                content={"error": "'edits' must list at least one field to change, with its new value."},
            )
        try:
            config = apply_edits(edits)
            digest = compute_fingerprint()
        except StudyConfigError as exc:
            return _error_response(exc)
        return {
            "saved": True,
            "config": config,
            "fingerprint": digest,
            "message": "Saved. This change is now live for the next pre-run checks.",
        }
