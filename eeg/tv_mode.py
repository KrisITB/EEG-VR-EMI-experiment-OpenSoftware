"""Technical-validation mode (``./start.sh --tv-mode``; ``EEG_TV_MODE=1``), off by default.

The human researcher's ruling (issue #588, pm224, category 1): the reduced design. With
TV mode OFF (the shipped default) the server refuses ONLY what starts or continues a
technical-validation campaign, and the TV analysis build:

* ``POST /api/campaign/start`` for purpose ``hardware_system_test``;
* the Resume (``POST /api/arm`` while a hardware-system-test campaign is paused) and
  ``POST /api/campaign/restart`` of such a campaign;
* ``POST /api/analysis/tv-campaigns/{id}/dataset``;
* a plain ``POST /api/protocols/{name}/start`` that would run a TECHNICAL_VALIDATION Run.

Everything else stays: Preparation under purpose ``hardware_system_test`` (purpose select,
checklist, limits press, headset check, Sign), the Cyton-Daisy timing check, every GET,
card files for existing Runs, End/Abort/Stop-run. There is no guard below the routes.

This module is the ONLY place ``EEG_TV_MODE`` is read (:mod:`eeg.boot_flag`).
"""

from __future__ import annotations

from fastapi.responses import JSONResponse

from eeg.boot_flag import BootFlag

ENV = "EEG_TV_MODE"
OPTION = "--tv-mode"
REASON_CODE = "tv_mode_required"
MESSAGE = "This server was not started in technical-validation mode. Restart it with --tv-mode."
#: Shown on a TV campaign left paused or unfinished on disk while TV mode is off.
CONTINUE_MESSAGE = "Restart the server with --tv-mode to continue this campaign."
#: The label of purpose ``hardware_system_test`` while TV mode is off (the value is unchanged).
PREPARATION_LABEL = "Preparation (rig check)"
TV_PURPOSE = "hardware_system_test"

_FLAG = BootFlag(ENV, OPTION)
boot = _FLAG.boot
enabled = _FLAG.enabled
override_for_tests = _FLAG.override_for_tests


def refusal() -> JSONResponse | None:
    """The 409 a TV-only door returns while TV mode is off; ``None`` when it is on."""

    if enabled():
        return None
    return JSONResponse(status_code=409, content=refusal_body())


def refusal_body() -> dict:
    return {"reason_code": REASON_CODE, "error": MESSAGE, "message": MESSAGE, "tv_mode": False}


def purpose_label(purpose: str | None, label: str) -> str:
    """The operator label for ``purpose``: relabelled only for ``hardware_system_test``
    while TV mode is off; otherwise ``label`` unchanged."""

    if purpose == TV_PURPOSE and not enabled():
        return PREPARATION_LABEL
    return label
