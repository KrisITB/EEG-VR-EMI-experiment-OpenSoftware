"""Backend-served operator copy for dashboard and help app shells.

The dashboard and help pages still ship as static HTML/CSS/JS shells, but
editable guidance and reference text come from this service. Content is stored
in a small local SQLite database seeded from defaults.
"""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


DEFAULT_UI_CONTENT: dict[str, Any] = {
    "app": {
        "title": "EEG-VR Lab",
        "tagline": "Protocol control, data stewardship, and analysis in one operator console.",
        "content_status": "Copy served by backend content layer",
    },
    "navigation": {
        "eeg_flightdeck": "EEG Flightdeck",
        "vr_flightdeck": "VR Flightdeck",
        "experiments": "-=CAMPAIGN=-",
        "data_management": "Data Management",
        "analysis": "Analysis",
        "sidebar_title": "Sections",
    },
    "eeg_flightdeck": {
        "brief_title": "Info",
        "brief_body": (
            "Connect the OpenBCI stream and inspect signal quality. "
            "Protocol impedance gates live on the Campaign page."
        ),
        "brief_items": [
            "Start the physical OpenBCI board before launching a protocol.",
            "Use the Run protocol gate for pre-flight impedance; post-flight runs automatically when timed epochs finish.",
            "Check the live stream, FFT, head map, and board logs from this page.",
        ],
    },
    "vr_flightdeck": {
        "brief_title": "Info",
        "brief_body": (
            "Control Quest ADB, launch WebXR, verify headset focus, and inspect stimulus output "
            "without crowding the EEG controls."
        ),
        "brief_items": [
            "Confirm ADB readiness and headset connection.",
            "Use remote USB launch to open the headset stimulus client.",
            "Use manual preview and check controls to verify headset behavior.",
        ],
    },
    "experiments": {
        "brief_title": "Collect New Runs",
        "brief_body": (
            "Review the fixed aliasing/Nyquist proof protocol and keep each collected run "
            "tied to its approved backend sequence."
        ),
        "brief_items": [],
    },
    "data_management": {
        "brief_title": "Run Data Library",
        "brief_body": (
            "Each row is one run ID with the live stream, markers, SD-card files, "
            "and report artifacts needed for analysis."
        ),
        "brief_items": [
            "SD-card files copied into the dropzone are matched and attached when you press Scan SD dropzone and confidence is high.",
            "Use EXTRACT to create regenerable derived data for an explicit Run and Attempt; dataset, analysis, and reporting continue in the Analysis workspace.",
            "Artifact tags explain expected files and open present CSV/TXT/JSON artifacts in the in-browser viewer.",
            "Questionable repetitions can be moved to Bin without permanent deletion.",
            "Missing or ambiguous files stay visible so the next operator action is obvious.",
        ],
    },
    "analysis": {
        "brief_title": "Analysis & Reporting",
        "brief_body": (
            "Create the accepted-attempt dataset, run a new analysis with a readable execution ID, "
            "then render a new report from its saved results without recalculating scientific values."
        ),
        "brief_items": [
            "Saved ordinary analysis states are authoritative and remain diagnostic under the current blocked policies.",
            "Scientific reports are deterministic, traceable, and presentation-only.",
        ],
    },
    "sections": {
        "eeg_stream": "Live Stream",
        "eeg_fft": "Frequency Spectrum",
        "eeg_headmap": "10-20 Head Map",
        "eeg_logs": "EEG Logs",
        "protocols": "Protocol Launcher",
        "experiment_deploy": "Run",
        "hardware_eeg": "EEG Connection",
        "hardware_vr": "VR Connection",
        "hardware_logs": "VR Logs",
        "sandbox_power": "Connected Headset",
        "sandbox_webxr": "WebXR Launch & Preview",
        "data_browser": "Run Data Library",
        "analysis_runner": "Run Analysis",
    },
    "cards": {
        "protocol_routes": "Protocol Route",
        "experiment_selector": "Selected Protocol",
        "run_setup": "Run This Protocol",
        "protocol_details": "Protocol Details",
        "lab_report": "Lab Report",
        "run_folders": "Run Data Library",
    },
}


# Audit C, C5 (2026-11-24): what the analysis is under the v1.0 checkpoint
# ("The six confirmatory families"; Analysis Plan: the policy is
# experiment1_run_level_primary_analysis.v6; pipeline-test mode, D-84). D-149 (option C):
# policy v7, each family eight tests (four refresh rates on the whole head and on Fp1/Fp2).
# D-178/D-179 (PM pm397): policy v8, four confirmatory families; the third harmonics exploratory.
HELP_ANALYSE_ITEM = (
    "Analyse creates a new ordinary result with a readable execution ID. It applies the "
    "analysis policy `experiment1_run_level_primary_analysis.v8`: four confirmatory families "
    "(H1, H2a.1, H2a.2, H2b.2) of eight tests each (the four refresh rates on the "
    "whole head and on Fp1 and Fp2), each with its own Holm correction, and an equivalence "
    "check (within 3 dB) beside every confirmatory test; the third-harmonic families (H2a.3, "
    "H2b.3) are exploratory, and the mixed model and the cluster/FDR maps are planned exploratory."
)
HELP_PIPELINE_TEST_ITEM = (
    "Technical-validation recordings can be put through the same analysis and report as a "
    "pipeline test; that report is marked as a pipeline test, is never a result, and "
    "its data never join Main."
)
HELP_REPORTS_ITEM = (
    "A Main report gives each confirmatory family's p-values and Holm decisions from the saved "
    "analysis; supporting, robustness and exploratory results are reported beside them and "
    "cannot overturn a confirmatory result."
)
_STALE_HELP_ITEMS = {
    "Analyse creates a new ordinary result with a readable execution ID. Current processing and completeness policies keep confirmatory inference blocked.":
        HELP_ANALYSE_ITEM,
    "Mandatory pipeline-test warnings appear in scientific test reports; technical validation uses its permanently QC-only publication.":
        HELP_PIPELINE_TEST_ITEM,
    "Current reports are diagnostic because the saved processing policy is provisional, completeness is unresolved, and confirmatory inference is blocked.":
        HELP_REPORTS_ITEM,
    # 2026-11-25: the same sentence carried a decision number; operator text
    # carries none (tests/e2e/operator_visible_text.spec.js).
    "Technical-validation recordings can be put through the same analysis and report as a pipeline test (D-84); that report is marked as a pipeline test, is never a result, and its data never join Main.":
        HELP_PIPELINE_TEST_ITEM,
}


DEFAULT_HELP_CONTENT: dict[str, Any] = {
    "title": "EEG-VR Lab Help",
    "back_label": "Back to dashboard",
    "sections": [
        {
            "id": "openbci-emulator",
            "title": "OpenBCI Emulator",
            "intro": "The OpenBCI emulator is a synthetic Cyton+Daisy source for UI, math, recording, and report stress tests. It does not read from the dongle.",
            "groups": [
                {
                    "heading": "Data rates",
                    "items": [
                        "Live stream data is generated at `125 Hz`.",
                        "Emulated SD-card files are generated at `250 Hz`.",
                        "Saved output is marked with emulator source metadata where the recording path supports manifests.",
                    ],
                },
                {
                    "heading": "Noise model",
                    "items": [
                        "An explicit nonformal raw line-power source is present in emulator samples; the EEG Flightdeck can switch its fundamental between `50 Hz` and `60 Hz`.",
                        "The mains H1/H2/H3 components use source amplitudes `30/6/2.4 uV` before the modeled ADS1299 and wireless transfer stages and retain phase relationships representing nonlinear harmonic byproducts.",
                        "Quest display-refresh H1-H3 components are independent sources gated by the Quest VR emulator and awake display state.",
                        "Every emulator component is diagnostic-only and cannot enable formal acquisition or confirmatory inference.",
                        "Aliased frequencies are shown in the emulator status panel for the live stream and SD-card sample rates.",
                    ],
                },
            ],
            "callout": "The dashboard uses persistent causal filter state: Notch rejects 50/60 Hz, HP applies a 5 Hz high-pass, and Full applies a 5-50 Hz bandpass plus both line notches. Check the explicit emulator line source in Raw or in saved CSV/SD data.",
        },
        {
            "id": "quest-emulator",
            "title": "Quest Emulator",
            "intro": "The Quest emulator is a synthetic Meta Quest 2 state machine behind the same endpoints used by the real ADB headset controls.",
            "groups": [
                {
                    "heading": "What it emulates",
                    "items": [
                        "ADB authorization/status, USB reverse, wake, sleep, keep-awake, proximity, browser launch, WebXR entry, and VR focus.",
                        "Refresh-rate, brightness, synthetic screenshot, and telemetry readbacks.",
                        "Screenshot output is generated as a synthetic PNG and includes `X-EEG-VR-Synthetic: true`.",
                    ],
                },
                {
                    "heading": "How synthetic state is labelled",
                    "items": [
                        "Quest emulator responses include `synthetic: true`, `emulated: true`, and `source: quest_headset_emulator`.",
                        "Dashboard status panels show `QUEST HEADSET EMULATOR ACTIVE` while it is enabled.",
                        "Shared ADB routes use synthetic command responses while the emulator is enabled, so no physical headset or ADB server is required.",
                    ],
                },
            ],
        },
        {
            "id": "sprint4-workspaces",
            "title": "Sprint 4 Workspaces",
            "intro": "The dashboard is organized into dedicated operator workspaces so hardware control, aliasing run control, file handling, and reporting do not compete for the same surface.",
            "groups": [
                {
                    "heading": "EEG Flightdeck",
                    "items": [
                        "Contains live EEG, board status, manual impedance diagnostics, FFT, head map, and EEG logs.",
                        "Protocol-phase impedance controls live inside the Aliasing workflow, not on the Flightdeck.",
                        "Use it to set up and monitor the EEG path before and during data collection.",
                    ],
                },
                {
                    "heading": "VR Flightdeck",
                    "items": [
                        "Contains the Connected Headset status grid, ADB restart/status checks, wake/sleep, keep-awake, experiment-default restore, refresh-rate control, brightness controls, USB WebXR launch, VR focus verification, and headset preview.",
                        "Use Check Up to refresh focus and preview diagnostics after launch or after changing headset state.",
                        "Use the Quest Emulator switch when validating the workflow without a physical headset.",
                    ],
                },
                {
                    "heading": "Aliasing protocol",
                    "items": [
                        "Displays the aliasing/Nyquist proof hypothesis, research question, fixed refresh-rate conditions, counterbalanced sequence, and measurement focus.",
                        "The launcher calls `/api/protocols/aliasing_nyquist_proof/start` and saves each run into the aliasing protocol folder.",
                        "Pre/post impedance gates, run notes, SD recording duration, sequence preview, and protocol stop controls live here.",
                    ],
                },
                {
                    "heading": "Data Management",
                    "items": [
                        "Shows current ordinary Run and Attempt identities, including invalid current rows that remain visible but cannot be selected.",
                        "Opening the page does not scan `data/sd_dropzone/`; press Scan SD dropzone to attach confident SD matches to their Runs.",
                        "Use EXTRACT to create regenerable derived data for the explicit ordinary Run and Attempt.",
                        "Use Download run bundle for one run or Download protocol bundle in the Aliasing Nyquist Proof header for the full protocol zip.",
                        "Artifact tags carry hover definitions; left-click opens the viewer and right-click offers viewer/new-tab and Explorer actions.",
                        "Move to bin removes a dataset from the operator library without permanently deleting it; the Bin section can restore it or delete it permanently.",
                        "Technical folder paths stay inside the run metadata and are not shown as a separate Files browser.",
                    ],
                },
                {
                    "heading": "Analysis",
                    "items": [
                        "Create one dataset from the exact accepted-attempt inventory; paths and implicit latest pointers are not analysis authority.",
                        HELP_ANALYSE_ITEM,
                        "Select a saved analysis result, then Generate Report to create a deterministic report without rerunning scientific computation.",
                        HELP_PIPELINE_TEST_ITEM,
                        "Scientific reports are served from validated output roles and remain linked to the exact saved analysis ID; retired report policies are not loaded by the current reporter.",
                    ],
                },
            ],
        },
        {
            "id": "dashboard-content",
            "title": "Dashboard Content",
            "intro": "The dashboard and help HTML files are static app shells, not editable content sources. Operator-facing copy is loaded from backend CMS content endpoints.",
            "groups": [
                {
                    "heading": "Content database",
                    "items": [
                        "Dashboard copy is loaded from `/api/content/ui`.",
                        "Help page sections are loaded from `/api/content/help`.",
                        "The local CMS database lives at `data/_cms/content.sqlite`.",
                        "Default bundles are seeded into the database so the pages work before any custom editing.",
                    ],
                },
                {
                    "heading": "What remains static",
                    "items": [
                        "`static/index.html` and `static/help.html` provide stable regions, controls, ids, and content anchors.",
                        "`static/index.css` and `static/help.css` style the shells and backend-served content.",
                        "The dashboard JavaScript is split across `static/modules/core/` and `static/modules/features/`; it loads content, renders text/list keys, and keeps fallback status messaging if an endpoint is unavailable.",
                    ],
                },
            ],
        },
        {
            "id": "protocol-runs",
            "title": "Protocol Runs",
            "intro": "The protocol backend creates aliasing run folders through the canonical protocol registry.",
            "groups": [
                {
                    "heading": "Canonical protocol names",
                    "items": [
                        "`aliasing_nyquist_proof`: Quest 2 white-screen refresh sweep at 72, 80, 90, and 120 Hz.",
                    ],
                },
                {
                    "heading": "Saved layout",
                    "items": [
                        "Runs are saved under `data/[hypothesis_name]/[run_id]/`.",
                        "Launch-time repetition notes are mirrored into `run_manifest.json.dataset.repetition_note`.",
                        "The bundle catalog records exact immutable Run-bundle revision and seal references.",
                        "Extraction status identifies the registered Phase 7A2 publication without changing formal slot state.",
                        "The 125 Hz live path writes `continuous_eeg.csv`.",
                        "LSL markers write to `lsl_markers.csv`.",
                        "`run_manifest.json` records source metadata, SD status, and protocol parameters.",
                        "`sd_card/` is reserved for raw and parsed 250 Hz SD-card data.",
                    ],
                },
                {
                    "heading": "Backend conductor",
                    "items": [
                        "`main.py` is now the FastAPI composition layer; request models live in `eeg/api_models.py`, runtime services in `eeg/app_runtime.py`, Quest/ADB control in `vr/quest_control.py`, VR routes in `vr/routes.py`, and synthetic hardware in `emulators/`.",
                        "By default, `/api/protocols/{hypothesis_name}/start` creates the run and prepares the backend-owned timed execution plan behind an operator gate.",
                        "Operator-gated launches first show a readiness checklist, headset instructions, and the full wire-color-to-electrode montage before timed epochs begin.",
                        "Run the input-specific pre-flight contact check from the gate. The Experiment 1 watermelon phantom uses the separately versioned phantom-contact policy; dummy loads do not inherit that criterion.",
                        "Python owns block timing, ADB actions, stabilization buffers, condition markers, cancellation, and manifest audit events.",
                        "H1 runs use the Quest 2 server WebXR session plus ADB state controls.",
                        "If Quest/WebXR readiness is not satisfied after impedance is handled, the conductor stays paused and shows the readiness issue instead of emitting condition markers.",
                        "The Continue controls call `/api/protocols/continue`; backend checks enforce impedance and VR-readiness rules even if the UI is bypassed.",
                        "Set `auto_execute=false` only when creating a run folder without immediately running timed epochs.",
                        "`/api/protocols/status` exposes conductor phase, current epoch, planned epoch count, VR ACK state, abort reason, and ADB stabilization state.",
                        "`/api/protocols/stop` cancels the conductor, writes `PROTOCOL_STOP`, closes files, and starts SD ingest.",
                        "Stopping a protocol never runs analysis automatically. Analysis is launched later from the Analysis workspace against selected datasets.",
                    ],
                },
                {
                    "heading": "VR backends",
                    "items": [
                        "The H1 protocol is fixed to Quest 2 provenance and emulator behavior.",
                        "Quest 2 brightness and power actions are ADB-backed.",
                        "Quest 2 WebXR launch is handled through the Quest ADB/browser controls.",
                        "Only the Quest emulator is exposed in the H1-only aliasing project.",
                    ],
                },
                {
                    "heading": "Provenance",
                    "items": [
                        "`run_manifest.json.provenance` records git hash, Python version, MNE version, BrainFlow board ID, live/SD sample rates, headset, panel technology, VR backend, refresh rate, brightness, ADB serial, and PRNG seed when those launch readbacks are available.",
                        "SD ingest state is mirrored into `provenance.sd_transfer_status`, `sd_transfer_provenance`, and `sd_transfer`.",
                        "Safe pre/post impedance baselines are mirrored into `provenance.impedance_baselines`.",
                    ],
                },
            ],
            "callout": "Do not rename protocol folders. The protocol route name is also the export folder name.",
        },
        {
            "id": "validation-traceability",
            "title": "Traceability",
            "intro": "Sprint 6 makes each thesis-grade run auditable from the run folder alone.",
            "groups": [
                {
                    "heading": "Acceptance checks",
                    "items": [
                        "The watermelon-phantom check uses complete pre/post 16-channel evidence, absolute and balance limits, per-channel change, railing and saturation. A hard failure excludes the entire Run.",
                        "Inter-epoch stabilization intervals (refresh-managed, WHITE screen) are host-marked separately from condition epochs and exported to `epoch_intervals.csv` as excluded spans.",
                        "Backend-owned H1 sequences match across headset launches with the same run index and sequence payload.",
                        "Every adjacent epoch pair is separated by a refresh-managed stabilization interval on a WHITE screen (the next refresh is requested and verified there), with no condition marker during the interval.",
                        "SD stop status, emulator mock attachment, manual upload, and dropzone attachment update run provenance.",
                        "Live-vs-SD aliasing checks preserve the expected folded LSL peak on synthetic fixtures.",
                        "MNE cluster permutation reports stable significant regions when repeated synthetic epochs are available.",
                    ],
                },
            ],
        },
        {
            "id": "sd-ingest",
            "title": "SD Ingest",
            "intro": "Protocol runs start SD recording and either auto-attach emulator SD mockups or mark the 250 Hz hardware SD recording as ready for operator attachment after post-flight impedance closes the run.",
            "groups": [
                {
                    "heading": "End-of-run behavior",
                    "items": [
                        "The backend sends the SD stop command so the board can close the file.",
                        "Stock Cyton firmware starts and stops SD logging, but it does not expose an over-air command to dump the saved file back through the radio link.",
                        "After the close delay, emulator runs copy the synthetic SD card file into `data/sd_mockup/<run_id>/` and attach it automatically; hardware runs are marked `manual_upload_required`.",
                        "Status is written to `sd_card/transfer_status.json` and mirrored into `run_manifest.json`.",
                    ],
                },
                {
                    "heading": "Canonical attachment paths",
                    "items": [
                        "Use Choose SD file to check a copied SD file through the dropzone, or move copied SD card files into `data/sd_dropzone/`; press Scan SD dropzone in the Run Data Library to attach confident matches (nothing is scanned when the page opens).",
                        "Use the run row's Attach SD file manually fallback only when automatic dropzone matching cannot identify the correct file.",
                        "OpenBCI files usually arrive as auto-incremented `OBCI_*.TXT` names and are parsed into `sd_card_eeg_250hz.csv` plus `sd_card_eeg_250hz_marked.csv` for analysis.",
                        "Attached files are recorded as `emulator_mockup_auto_attach`, `dropzone_auto_match`, or `manual_upload` provenance in the run manifest.",
                    ],
                },
                {
                    "heading": "Dropzone matching",
                    "items": [
                        "Move copied SD files into `data/sd_dropzone/` instead of hand-placing files in run folders; the Run Data Library checks the dropzone only when you press Scan SD dropzone, never when the page opens.",
                        "The scanner matches by expected filename when known, file timestamp, SD duration, sample rate, and run metadata.",
                        "Confident matches are copied into the selected run's `sd_card/` directory and archived under `data/sd_dropzone/_attached/`.",
                        "Ambiguous files remain in the dropzone for review rather than being guessed into the wrong protocol run.",
                        "The Analysis dashboard should clearly flag LSL-only degraded mode until SD data is attached.",
                    ],
                },
            ],
        },
        {
            "id": "webxr-determinism",
            "title": "WebXR Determinism",
            "intro": "Protocol-mode VR playback consumes the backend-owned H1 sequence so the browser never shuffles condition order.",
            "groups": [
                {
                    "heading": "Backend sequence",
                    "items": [
                        "The backend sequence tracker owns the exhaustive H1 order and run-index reversal policy.",
                        "The backend conductor stores the selected order once as `stimulus_sequence.json` and references it from the run manifest.",
                        "The H1 WebXR client consumes the backend-owned aliasing sequence and does not shuffle conditions.",
                        "Protocol pages stay black on load and do not self-advance in backend-conductor mode.",
                    ],
                },
                {
                    "heading": "Protocol commands and markers",
                    "items": [
                        "The backend sends `protocol_condition` commands over the WebSocket session.",
                        "The browser applies the visual/rate condition and sends `protocol_condition_ack`.",
                        "The backend emits `PROTOCOL_START`, `CONDITION_START`, `CONDITION_END`, inter-epoch stabilization markers, stimulus completion, and `PROTOCOL_STOP` on the host LSL marker stream.",
                        "`CONDITION_START` is emitted only after browser ACK for backend-commanded H1 epochs.",
                        "Condition and stabilization markers use a compact schema with event timing, sequence index, condition/rate fields, and a `stimulus_sequence.json` hash reference.",
                        "The backend mirrors parsed marker provenance into `events`, `condition_events`, compact `webxr` sequence references, and derived epoch interval files in the run manifest.",
                        "Malformed markers and stale headset tabs with the wrong run ID remain in `lsl_markers.csv` but do not update structured manifest fields.",
                    ],
                },
            ],
        },
        {
            "id": "impedance-emulator",
            "title": "Impedance Checks",
            "intro": "H1 impedance checks are restricted to safe pre/post-flight baselines.",
            "groups": [
                {
                    "heading": "Safe pre/post-flight baseline",
                    "items": [
                        "The safe path uses `/api/impedance` or `/api/impedance/{channel}`.",
                        "It may pause streaming and use the normal ADS1299 lead-off settling workflow because it is run outside analysis epochs.",
                        "Call it with `phase=pre` or `phase=post` during a protocol run to store results in `run_manifest.json`.",
                        "Phase requests are rejected before hardware commands are sent if no protocol run is active or the phase is not `pre`/`post`.",
                        "Baseline manifest entries include channel-level impedance values, pass/fail state, timestamp, and optional operator notes.",
                    ],
                },
                {
                    "heading": "Emulated timing and recording pause",
                    "items": [
                        "Manual all-channel checks progress channel by channel and estimate duration from `EEG_EMULATOR_IMPEDANCE_CHANNEL_DELAY_S`.",
                        "The default emulator delay is `5 s` per channel, matching the normal single-channel settling wait.",
                        "During the safe/manual path, live streaming to the dashboard, local EEG recording, and emulated SD writing are paused.",
                        "Markers are written for impedance start, each completed channel, and impedance stop.",
                    ],
                },
                {
                    "heading": "Synthetic contact decay",
                    "items": [
                        "Only the OpenBCI emulator uses synthetic impedance decay; real board checks still use ADS1299 lead-off measurement.",
                        "Each synthetic electrode follows a `log1p(age_s / tau_s)` contact-settling curve with small deterministic motion wobble.",
                        "Quest 2 emulator output includes a display baseline component for H1 refresh-rate testing.",
                        "The H1 emulator models Quest 2 refresh-rate-linked interference for aliasing development.",
                        "Emulator impedance responses include `synthetic: true`, `emulated: true`, and `impedance_model.type`.",
                    ],
                },
            ],
            "callout": "For fast automated tests, set `EEG_EMULATOR_IMPEDANCE_CHANNEL_DELAY_S=0.01` before starting the server.",
            "callout_variant": "ok",
        },
        {
            "id": "remote-start",
            "title": "Remote Headset Start",
            "intro": "Remote start opens the VR stimulus page on the headset over USB, applies power and Guardian steps, then attempts WebXR immersive entry.",
            "groups": [
                {
                    "heading": "Stabilization after ADB",
                    "items": [
                        "Any Python-triggered ADB command inside an automated protocol can cause an electrical hardware pop.",
                        "Every epoch boundary is a refresh-managed stabilization interval on a WHITE screen; its settling time is set by the Run's refresh procedure.",
                        "Condition markers should be emitted only after that interval completes.",
                        "Runtime ADB state changes should be logged as `adb_stabilization_buffer` manifest events, not condition markers.",
                    ],
                },
                {
                    "heading": "Quest emulator mode",
                    "items": [
                        "USB reverse, browser launch, Guardian clearing, power, brightness, refresh-rate, and immersive-entry calls return synthetic ADB-shaped results.",
                        "The synthetic headset state is updated to the selected color/noise condition and refresh rate.",
                        "Preview frames come from the synthetic PNG generator, not from a physical headset.",
                    ],
                },
                {
                    "heading": "Compact controls",
                    "items": [
                        "Connected Headset shows ADB state, serial, model, refresh rate, frame drops, last update, wake/sleep, keep-awake, and experiment-default restore controls.",
                        "WebXR Launch & Preview owns USB launch, Guardian/browser/WebXR options, VR focus verification, source preview, headset preview, and the Check Up action.",
                        "Operational result text is written into small terminal-style status panes under the relevant control group.",
                    ],
                },
            ],
        },
        {
            "id": "analysis-artifacts",
            "title": "Analysis Artifacts",
            "intro": "Current extraction, datasets, analyses, reports, and exports use explicit readable identities and fail closed when their saved authority is invalid.",
            "groups": [
                {
                    "heading": "Saved artifacts",
                    "items": [
                        "Ordinary analyses live under `data/analyses/experiment1/` with readable execution IDs and explicit saved-result references.",
                        "Ordinary scientific reports live under `data/reports/experiment1/` and contain deterministic HTML, Markdown, TeX source, and presentation-only figures.",
                        "Report manifests bind each report to one explicit saved analysis and enumerate its downloadable outputs.",
                        "Invalid current publications remain visible but cannot be selected for downstream actions.",
                    ],
                },
                {
                    "heading": "Analysis rules",
                    "items": [
                        "Ordinary analysis owns filtering, target-power integration, modelling, multiplicity, and saved scientific states.",
                        "Scientific reporting reads verified saved values only; it does not rerun analysis or reconstruct missing results.",
                        "A failed or not-evaluable model remains reportable evidence; invalid authority, artifacts, markings, or publication state block rendering.",
                        HELP_REPORTS_ITEM,
                    ],
                },
            ],
        },
    ],
}


def _now() -> str:
    """
    Get the current UTC time in ISO 8601 format.

    Returns
    -------
    str
        The current UTC timestamp formatted to seconds precision (e.g., '2023-10-27T10:00:00+00:00').
    """
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    """
    Recursively merge two dictionaries, overriding the base with the override values.

    Parameters
    ----------
    base : dict[str, Any]
        The default or base dictionary.
    override : dict[str, Any]
        The dictionary containing values to override in the base.

    Returns
    -------
    dict[str, Any]
        A new dictionary with the merged content.
    """
    merged = deepcopy(base)
    for key, value in override.items():
        # If both values are dictionaries, recursively merge them.
        if isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key] = _deep_merge(merged[key], value)
        # Otherwise, simply overwrite or add the value from the override.
        else:
            merged[key] = value
    return merged


def _migrate_stale_content(key: str, content: dict[str, Any]) -> dict[str, Any]:
    """
    Migrate deprecated or stale CMS content to current standard phrases.

    As the application evolves, old static text saved in the database may become
    obsolete. This function detects known obsolete strings and replaces them with
    their current equivalents before serving the content to the UI.

    Parameters
    ----------
    key : str
        The bundle key being loaded (e.g., 'ui' or 'help').
    content : dict[str, Any]
        The raw JSON content loaded from the database.

    Returns
    -------
    dict[str, Any]
        The migrated content dictionary.
    """
    migrated = deepcopy(content)
    if key == "ui":
        navigation = migrated.get("navigation")
        if isinstance(navigation, dict) and navigation.get("experiments") in {"Aliasing", "RUN"}:
            navigation["experiments"] = DEFAULT_UI_CONTENT["navigation"]["experiments"]

        sections = migrated.get("sections")
        if isinstance(sections, dict):
            sections.pop("sandbox_deploy", None)
            sections.pop("sandbox_preview", None)
            sections.pop("sandbox_headset", None)
            sections.pop("sandbox_launch", None)
            
        eeg = migrated.get("eeg_flightdeck")
        if isinstance(eeg, dict):
            old_body = (
                "Connect the OpenBCI stream, inspect signal quality, and run pre/post impedance baselines. "
                "Protocol launch and run gates live in the Aliasing workspace."
            )
            # Replace old body string with the updated default string if matched.
            if eeg.get("brief_body") == old_body:
                eeg["brief_body"] = DEFAULT_UI_CONTENT["eeg_flightdeck"]["brief_body"]
            
            items = eeg.get("brief_items")
            if isinstance(items, list):
                old_item = "Use safe pre-flight and post-flight impedance baselines only."
                eeg["brief_items"] = [
                    DEFAULT_UI_CONTENT["eeg_flightdeck"]["brief_items"][1] if item == old_item else item
                    for item in items
                ]
    elif key == "help":
        for section in migrated.get("sections", []):
            if not isinstance(section, dict):
                continue
            for group in section.get("groups", []):
                if not isinstance(group, dict) or not isinstance(group.get("items"), list):
                    continue
                replacements = {
                    # Audit C, C5 (2026-11-24): the v1.0 analysis wording.
                    **_STALE_HELP_ITEMS,
                    "Run the pre-flight impedance check from the gate. Failed channels list the exact wire color and electrode that need reseating or gel; the operator may rerun impedance or continue with an explicit override.":
                        "Run the input-specific pre-flight contact check from the gate. The Experiment 1 watermelon phantom uses the separately versioned phantom-contact policy; dummy loads do not inherit that criterion.",
                    "H1 uses pre/post impedance baselines only; impedance is not used as a between-block epoch exclusion rule.":
                        "The watermelon-phantom check uses complete pre/post 16-channel evidence, absolute and balance limits, per-channel change, railing and saturation. A hard failure excludes the entire Run.",
                    "Use PREPROCESS after the canonical live, marker, epoch, and marked SD inputs are present; it generates the MNE report under the run folder.":
                        "Use EXTRACT to create regenerable derived data for the explicit ordinary Run and Attempt.",
                    "Use PREPROCESS only after the canonical live, marker, epoch, passing impedance, and marked SD inputs are present; preregistration QC blocks incomplete or invalid runs.":
                        "Use EXTRACT to create regenerable derived data for the explicit ordinary Run and Attempt.",
                    "Second and third mains harmonics are quadratic/cubic byproducts of a nonlinear synthetic coupling model, not independent sine-wave injections.":
                        "The mains H1/H2/H3 components use source amplitudes `30/6/2.4 uV` before the modeled ADS1299 and wireless transfer stages and retain phase relationships representing nonlinear harmonic byproducts.",
                    "Quest display-refresh EMI uses the same nonlinear coupling formula, gated by the Quest VR emulator state and awake display state; the current calibrated display byproduct is the quadratic second refresh harmonic.":
                        "Quest display-refresh H1-H3 components are independent sources gated by the Quest VR emulator and awake display state.",
                    # P10 (inventory cluster 6): the black boundary is removed;
                    # content saved before P10 is rewritten when it is read.
                    "Inter-epoch black stabilization intervals are host-marked separately from condition epochs and exported to `epoch_intervals.csv` as excluded spans.":
                        "Inter-epoch stabilization intervals (refresh-managed, WHITE screen) are host-marked separately from condition epochs and exported to `epoch_intervals.csv` as excluded spans.",
                    "The stabilization rule remains `2000 ms` black screen between every adjacent epoch, with no condition marker during the buffer.":
                        "Every adjacent epoch pair is separated by a refresh-managed stabilization interval on a WHITE screen (the next refresh is requested and verified there), with no condition marker during the interval.",
                    "Condition markers should be emitted only after that buffer completes.":
                        "Condition markers should be emitted only after that interval completes.",
                    "Protocol metadata exposes a required `2000 ms` black-screen stabilization buffer.":
                        "Every epoch boundary is a refresh-managed stabilization interval on a WHITE screen; its settling time is set by the Run's refresh procedure.",
                }
                group["items"] = [replacements.get(item, item) for item in group["items"]]
                
            if section.get("id") == "openbci-emulator":
                for group in section.get("groups", []):
                    if not isinstance(group, dict) or group.get("heading") != "Noise model":
                        continue
                    items = group.get("items")
                    harmonic_note = "The mains H1/H2/H3 components use source amplitudes `30/6/2.4 uV` before the modeled ADS1299 and wireless transfer stages and retain phase relationships representing nonlinear harmonic byproducts."
                    display_note = "Quest display-refresh H1-H3 components are independent sources gated by the Quest VR emulator and awake display state."
                    
                    # Ensure specific emulator notes are included in the items list.
                    if isinstance(items, list) and harmonic_note not in items:
                        insert_at = 1 if items else 0
                        items.insert(insert_at, harmonic_note)
                    if isinstance(items, list) and display_note not in items:
                        insert_at = 2 if len(items) >= 2 else len(items)
                        items.insert(insert_at, display_note)
                        
            if section.get("id") == "dashboard-content":
                for group in section.get("groups", []):
                    if not isinstance(group, dict) or group.get("heading") != "Content database":
                        continue
                    items = group.get("items")
                    if isinstance(items, list):
                        # Filter out stale file references.
                        group["items"] = [
                            item for item in items if "ui_content.json" not in item
                        ]

            if section.get("id") == "quest-emulator":
                for group in section.get("groups", []):
                    if not isinstance(group, dict):
                        continue
                    items = group.get("items")
                    if not isinstance(items, list):
                        continue
                    if group.get("heading") == "What it emulates":
                        group["items"] = [
                            "Refresh-rate, brightness, synthetic screenshot, and telemetry readbacks."
                            if item == "Refresh-rate, brightness, screenshot, screenrecord, and telemetry readbacks."
                            else item
                            for item in items
                        ]
                    elif group.get("heading") == "How synthetic state is labelled":
                        replacement = "Shared ADB routes use synthetic command responses while the emulator is enabled, so no physical headset or ADB server is required."
                        group["items"] = [
                            replacement
                            if item == "Screenrecord creates a synthetic manifest file instead of claiming to save physical headset pixels."
                            else item
                            for item in items
                        ]
                        
            if section.get("id") != "sprint4-workspaces":
                if section.get("id") == "dashboard-content":
                    for group in section.get("groups", []):
                        if not isinstance(group, dict) or group.get("heading") != "What remains static":
                            continue
                        items = group.get("items")
                        if not isinstance(items, list):
                            continue
                        old_item = "JavaScript loads content, renders text/list keys, and keeps fallback status messaging if an endpoint is unavailable."
                        replacement = "The dashboard JavaScript is split across `static/modules/core/` and `static/modules/features/`; it loads content, renders text/list keys, and keeps fallback status messaging if an endpoint is unavailable."
                        group["items"] = [replacement if item == old_item else item for item in items]
                if section.get("id") == "remote-start":
                    for group in section.get("groups", []):
                        if not isinstance(group, dict) or group.get("heading") != "Quest emulator mode":
                            continue
                        items = group.get("items")
                        if not isinstance(items, list):
                            continue
                        old_item = "USB reverse, browser launch, Guardian clearing, and immersive entry return synthetic success without calling ADB."
                        replacement = "USB reverse, browser launch, Guardian clearing, power, brightness, refresh-rate, and immersive-entry calls return synthetic ADB-shaped results."
                        group["items"] = [replacement if item == old_item else item for item in items]
                continue
                
            for group in section.get("groups", []):
                if not isinstance(group, dict):
                    continue
                if group.get("heading") == "VR Flightdeck":
                    items = group.get("items")
                    if isinstance(items, list):
                        old_item = "Contains Quest ADB/WebXR controls, headset preview, screenrecord, sandbox launch, and manual headset controls."
                        newer_old_item = "Contains Quest ADB/WebXR controls, headset preview, screenrecord, USB headset launch, and manual headset controls."
                        replacement = "Contains the Connected Headset status grid, ADB restart/status checks, wake/sleep, keep-awake, experiment-default restore, refresh-rate control, brightness controls, USB WebXR launch, VR focus verification, and headset preview."
                        migrated_items = [replacement if item in {old_item, newer_old_item} else item for item in items]
                        checkup_note = "Use Check Up to refresh focus and preview diagnostics after launch or after changing headset state."
                        emulator_note = "Use the Quest Emulator switch when validating the workflow without a physical headset."
                        if checkup_note not in migrated_items:
                            migrated_items.append(checkup_note)
                        if emulator_note not in migrated_items:
                            migrated_items.append(emulator_note)
                        group["items"] = migrated_items
                    continue
                if group.get("heading") != "EEG Flightdeck":
                    continue
                items = group.get("items")
                if isinstance(items, list):
                    old_item = "Contains live EEG, board status, safe pre/post impedance controls, FFT, head map, and EEG logs."
                    replacement = "Contains live EEG, board status, manual impedance diagnostics, FFT, head map, and EEG logs."
                    migrated_items = [replacement if item == old_item else item for item in items]
                    phase_note = "Protocol-phase impedance controls live inside the Aliasing workflow, not on the Flightdeck."
                    if phase_note not in migrated_items:
                        migrated_items.insert(1, phase_note)
                    group["items"] = migrated_items
    return migrated


@dataclass(frozen=True)
class ContentService:
    """
    Load app-shell copy from the local CMS database.
    
    This service manages serving and saving text/content for the dashboard UI
    and the help pages. It utilizes a SQLite database for persistence and performs
    automatic migration of deprecated text configurations on load.
    """

    content_dir: Path
    db_filename: str = "content.sqlite"

    @property
    def db_path(self) -> Path:
        """
        Get the absolute path to the local CMS SQLite database file.

        Returns
        -------
        Path
            The path to the SQLite database.
        """
        return self.content_dir / self.db_filename

    def ui_bundle(self) -> dict[str, Any]:
        """
        Load the UI content bundle for the dashboard.

        Returns
        -------
        dict[str, Any]
            A dictionary payload containing status, data source ('db' or 'defaults'),
            the path to the database, and the fully merged content bundle.
        """
        content, source = self._bundle("ui", DEFAULT_UI_CONTENT)
        return {
            "status": "ok",
            "source": source,
            "path": str(self.db_path),
            "content": content,
        }

    def help_bundle(self) -> dict[str, Any]:
        """
        Load the Help page content bundle.

        Returns
        -------
        dict[str, Any]
            A dictionary payload containing status, data source, path, and content.
        """
        content, source = self._bundle("help", DEFAULT_HELP_CONTENT)
        return {
            "status": "ok",
            "source": source,
            "path": str(self.db_path),
            "content": content,
        }

    def save_bundle(self, key: str, content: dict[str, Any]) -> None:
        """
        Save a specific content bundle to the SQLite database.

        Parameters
        ----------
        key : str
            The identifier key for the bundle (e.g., 'ui' or 'help').
        content : dict[str, Any]
            The new content payload to persist.
        """
        self._ensure_db()
        with closing(sqlite3.connect(self.db_path)) as conn:
            with conn:
                # Use UPSERT logic (ON CONFLICT) to update if the bundle key already exists.
                conn.execute(
                    """
                    INSERT INTO cms_bundles (bundle_key, content_json, updated_at)
                    VALUES (?, ?, ?)
                    ON CONFLICT(bundle_key) DO UPDATE SET
                        content_json = excluded.content_json,
                        updated_at = excluded.updated_at
                    """,
                    (key, json.dumps(content, indent=2, sort_keys=True), _now()),
                )

    def _bundle(self, key: str, default: dict[str, Any]) -> tuple[dict[str, Any], str]:
        """
        Fetch a specific bundle from the database, falling back to defaults if necessary.

        Parameters
        ----------
        key : str
            The identifier key of the bundle to retrieve.
        default : dict[str, Any]
            The fallback default content if the database is unreadable or missing.

        Returns
        -------
        tuple of (dict[str, Any], str)
            A tuple containing the loaded (and migrated) content dictionary,
            and a string indicating the source ('db' or 'defaults').
        """
        try:
            self._ensure_db()
        except (OSError, sqlite3.Error):
            return deepcopy(default), "defaults"
            
        try:
            with closing(sqlite3.connect(self.db_path)) as conn:
                row = conn.execute(
                    "SELECT content_json FROM cms_bundles WHERE bundle_key = ?",
                    (key,),
                ).fetchone()
        except sqlite3.Error:
            return deepcopy(default), "defaults"
            
        if not row:
            return deepcopy(default), "defaults"
            
        try:
            content = json.loads(row[0])
        except json.JSONDecodeError:
            return deepcopy(default), "defaults"
            
        if not isinstance(content, dict):
            return deepcopy(default), "defaults"
            
        # Migrate old strings automatically so users see up-to-date phrasing.
        content = _migrate_stale_content(key, content)
        
        # Merge the loaded database content on top of defaults to ensure no expected keys are missing.
        return _deep_merge(default, content), "db"

    def _ensure_db(self) -> None:
        """
        Ensure the SQLite database file and schema exist, seeding defaults if necessary.
        """
        self.content_dir.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.db_path)) as conn:
            with conn:
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS cms_bundles (
                        bundle_key TEXT PRIMARY KEY,
                        content_json TEXT NOT NULL,
                        updated_at TEXT NOT NULL
                    )
                    """
                )
                # Seed the database with the default configurations if not already present.
                self._seed_bundle(conn, "ui", DEFAULT_UI_CONTENT)
                self._seed_bundle(conn, "help", DEFAULT_HELP_CONTENT)

    def _seed_bundle(self, conn: sqlite3.Connection, key: str, content: dict[str, Any]) -> None:
        """
        Insert a default bundle into the database if it doesn't already exist.

        Parameters
        ----------
        conn : sqlite3.Connection
            An active database connection.
        key : str
            The identifier key for the bundle.
        content : dict[str, Any]
            The payload to insert.
        """
        exists = conn.execute(
            "SELECT 1 FROM cms_bundles WHERE bundle_key = ?",
            (key,),
        ).fetchone()
        
        if exists:
            return
            
        conn.execute(
            "INSERT INTO cms_bundles (bundle_key, content_json, updated_at) VALUES (?, ?, ?)",
            (key, json.dumps(content, indent=2, sort_keys=True), _now()),
        )
