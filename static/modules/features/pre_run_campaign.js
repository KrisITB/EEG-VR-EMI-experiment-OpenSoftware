(function preRunCampaignModule(root) {
    'use strict';

    // One press runs the campaign. The Pre-run page's
    // Start row, for purpose=main or purpose=hardware_system_test, launches
    // the whole campaign through POST /api/campaign/start -- N Runs, with the
    // pair machine and the boundary scans handled by the server. This
    // module owns only: the run-count field, the one Start press, the
    // "Run n of N" / last-boundary-verdict readout, Stop, and the
    // paused-campaign controls: End campaign here, Resume / End and start a new
    // one in the pre-run checks area (arm_control.js calls the functions below).
    // A paused campaign continues ONLY through the one Resume button (POST /api/arm
    // while paused: every pre-run check runs, then the campaign continues).
    //
    //  - main: the PLANNED Run count from the server (planned_run_count; 24 when an
    //    older server omits it). Before the first Main booking the operator chooses it
    //    here (even, 8..24, T-452; 2..8 in Main test mode, pm349); read-only once booked.
    //  - hardware_system_test: an operator run count, whole number 1..24.
    //  - rehearsal / anything else: no campaign controls (rehearsal has its own
    //    panels, and only those carry a speed selector).
    //
    // There is deliberately NO speed/clock control here: a main or system-test
    // campaign always runs at real timing. The server refuses accelerated
    // timing on hardware regardless (409 in protocol_start_service.py).

    const MAIN_RUN_COUNT = 24;   // fallback only: older server without planned_run_count
    const MIN_RUN_COUNT = 2;
    const MAX_RUN_COUNT = 24;

    function plannedMainRuns(status) {
        const n = Number(status && status.planned_run_count);
        return Number.isInteger(n) && n > 0 ? n : MAIN_RUN_COUNT;
    }
    function finalPlannedRun(status) {
        if (status && status.purpose === 'main') return plannedMainRuns(status);
        const n = Number(status && status.run_count);
        return Number.isInteger(n) && n > 0 ? n : MAIN_RUN_COUNT;
    }
    const MAIN_COUNT_LABEL = 'Planned runs (fixed at the first Main run)';
    // T-452 (researcher's ruling, pm215): before the first Main booking the operator chooses the
    // Main planned count here, like the technical-validation count: even, 8 to 24, default 24
    // (Main test mode: 2 to 8, pm349).
    // The server says whether the choice is still open (status.planned_run_count_selectable) and
    // refuses any other value itself; the first Main Run records it and it is locked afterwards.
    // pm348/pm349: the range shown is the server's (planned_run_count_min/max): 8 to 24, or 2 to 8 in Main test mode.
    function mainCountLabelSelectable(status) {
        const { low, high } = mainCountRange(status);
        return `Planned Main runs (even, ${low} to ${high}; fixed at the first Main run)`;
    }
    const MAIN_MIN_RUN_COUNT = 8;

    function mainCountSelectable(status) {
        return !!status && status.planned_run_count_selectable === true;
    }

    function mainCountRange(status) {
        const low = Number(status && status.planned_run_count_min);
        const high = Number(status && status.planned_run_count_max);
        return {
            low: Number.isInteger(low) && low > 0 ? low : MAIN_MIN_RUN_COUNT,
            high: Number.isInteger(high) && high > 0 ? high : MAX_RUN_COUNT,
        };
    }
    const TV_COUNT_LABEL = 'Number of Runs';

    function isCampaignPurpose(purpose) {
        return purpose === 'main' || purpose === 'hardware_system_test';
    }

    // ---- pm224: technical-validation mode -----------------------------------
    // With TV mode off (tv_mode: false from the server; the shipped default) the
    // purpose hardware_system_test is Preparation's rig check: no technical-
    // validation campaign is started, resumed or restarted from this page. A TV
    // campaign left paused on disk stays visible with End. An absent field keeps
    // today's behaviour. Main is never affected.
    const TV_RESTART_TEXT = 'Restart the server with --tv-mode to continue this campaign.';
    const TV_OFF_START_NOTE = 'Preparation (rig check) ends with the signature (step 5). It starts no campaign: '
        + 'this server was not started in technical-validation mode. To run a technical-validation campaign, restart the server with --tv-mode.';
    function tvModeOff(status) {
        if (status && typeof status.tv_mode === 'boolean') return status.tv_mode === false;
        const shared = root.PreRunSharedState;
        return !!(shared && typeof shared.tvModeOff === 'function' && shared.tvModeOff());
    }
    function isTvCampaignStatus(status) {
        const purpose = status && status.purpose ? String(status.purpose) : currentPurpose();
        return purpose === 'hardware_system_test';
    }
    // true while the TV campaign controls are switched off on this page.
    function tvCampaignOff(status) {
        return currentPurpose() === 'hardware_system_test' && isTvCampaignStatus(status) && tvModeOff(status);
    }

    function parseRunCount(purpose, raw) {
        if (purpose === 'main') {
            if (!mainCountSelectable(lastStatus)) return { ok: true, value: plannedMainRuns(lastStatus) };
            const { low, high } = mainCountRange(lastStatus);
            const text = String(raw ?? '').trim();
            const value = Number(text);
            if (!/^\d+$/.test(text) || value < low || value > high) {
                return { ok: false, message: `Enter an even number of planned Main runs from ${low} to ${high}.` };
            }
            if (value % 2 !== 0) {
                return { ok: false, message: `Enter an even number of planned Main runs (pairs): ${value} is odd. Use ${value - 1} or ${value + 1}.` };
            }
            return { ok: true, value };
        }
        if (purpose !== 'hardware_system_test') {
            return { ok: false, message: 'This purpose has no campaign.' };
        }
        const text = String(raw ?? '').trim();
        if (!/^\d+$/.test(text)) {
            return { ok: false, message: `Enter an even number of Runs from ${MIN_RUN_COUNT} to ${MAX_RUN_COUNT}.` };
        }
        const value = Number(text);
        if (value < MIN_RUN_COUNT || value > MAX_RUN_COUNT) {
            return { ok: false, message: `Enter an even number of Runs from ${MIN_RUN_COUNT} to ${MAX_RUN_COUNT}.` };
        }
        if (value % 2 !== 0) {
            return { ok: false, message: `Enter an even number of Runs (pairs): ${value} is odd. Use ${value - 1} or ${value + 1}.` };
        }
        return { ok: true, value };
    }

    function el(id) {
        return root.document ? root.document.getElementById(id) : null;
    }

    // the purpose is the SERVER's (pre_run_shared_state.js); null until
    // the server has answered. Never a local default.
    function currentPurpose() {
        return root.__preRunSelectedPurpose || null;
    }

    // ---- campaign state helpers (P9) --------------------------------------
    // A campaign is "active" in every state except these: Start, the run count
    // and the placement lock all follow it. An unknown state counts as active
    // (fail closed: Start stays locked until the server says otherwise).
    // 'collection_ended': a Main collection ended as finished (operator).
    const MAIN_ENDED_STATE = 'collection_ended';
    const NOT_ACTIVE_STATES = ['idle', 'ended', 'complete', 'collection_complete', MAIN_ENDED_STATE];
    const FINISHED_STATES = ['ended', 'complete', 'collection_complete', MAIN_ENDED_STATE];

    function stateOf(status) {
        return status && status.state != null ? String(status.state) : null;
    }

    function isActiveCampaign(status) {
        const state = stateOf(status);
        return state !== null && !NOT_ACTIVE_STATES.includes(state);
    }

    function isFinishedState(status) {
        return FINISHED_STATES.includes(stateOf(status));
    }

    function campaignIdOf(status) {
        return status && status.campaign_id ? String(status.campaign_id) : null;
    }

    // A short, readable form of the campaign id for the panel and the Stop question.
    function shortCampaignId(status) {
        const id = campaignIdOf(status);
        return id ? id.replace(/^main-collection-/, '').slice(0, 8) : null;
    }

    const RUN_COUNT_FIXED_NOTE = 'Fixed for this campaign.';

    function syncControls() {
        const purpose = currentPurpose();
        const box = el('preRunCampaignControls');
        if (!box) return;
        const show = isCampaignPurpose(purpose);
        // pm224: TV mode off -> no run count and no Start for a new TV campaign;
        // the box stays only while a TV campaign is active or paused (for End).
        const tvOff = show && tvCampaignOff(lastStatus);
        box.hidden = !show || (tvOff && !isActiveCampaign(lastStatus));
        // While a campaign is active its own run count is shown and locked: there
        // is no way to change a running campaign's number of Runs.
        const active = show && isActiveCampaign(lastStatus);
        const input = el('preRunCampaignRunCount');
        if (input) {
            const target = Number(lastStatus && lastStatus.run_count);
            if (active && Number.isInteger(target) && target > 0) {
                if (input.value !== String(target)) input.value = String(target);
                input.disabled = true;
            } else if (active) {
                input.disabled = true;
            } else if (purpose === 'main' && mainCountSelectable(lastStatus)) {
                // T-452: open until the first Main booking; the server's planned count (an earlier
                // choice, else 24) is shown until the operator types another value.
                const { low, high } = mainCountRange(lastStatus);
                input.min = String(low);
                input.max = String(high);
                // pm349: a fallback default above the range (24 in Main test mode, capped at 8) shows the top of the range.
                if (input.dataset.mainCountEdited !== 'true') input.value = String(Math.min(plannedMainRuns(lastStatus), high));
                input.disabled = false;
            } else if (purpose === 'main') {
                input.value = String(plannedMainRuns(lastStatus));
                input.disabled = true;
            } else {
                input.min = String(MIN_RUN_COUNT);
                input.max = String(MAX_RUN_COUNT);
                input.disabled = false;
            }
        }
        const countLabel = el('preRunCampaignRunCountLabel');
        if (countLabel) {
            const labelText = purpose !== 'main' ? TV_COUNT_LABEL
                : (mainCountSelectable(lastStatus) && !active ? mainCountLabelSelectable(lastStatus) : MAIN_COUNT_LABEL);
            if (countLabel.textContent !== labelText) countLabel.textContent = labelText;
        }
        const note = el('preRunCampaignRunCountNote');
        if (note) {
            note.hidden = !active;
            const text = active ? RUN_COUNT_FIXED_NOTE : '';
            if (note.textContent !== text) note.textContent = text;
        }
        applyStartLock(show ? lastStatus : null);
    }

    // ---- the Start button follows the campaign state (P9) -----------------
    const START_LABEL_NEW = 'Start a NEW collection';
    const START_LABEL_PAUSED = 'Paused: use Resume';
    const START_LABEL_RUNNING = 'Collection in progress';
    // P24 (U-02): in a rehearsal the button starts nothing; it opens the
    // rehearsal panel on Pre-run (pre_run_checklist.js pressStart).
    const START_LABEL_REHEARSAL = 'Go to the rehearsal panel (Preparation)';

    // T-451: Main waits for its cards after the last planned Run
    // ('acquisition_complete_deferred_reconciliation'). A pair set aside since (failed QC
    // after the import, card unusable, repeat-the-pair) is recorded again by the same
    // Start: the server offers it (status.rerecord_offered, status.rerecord_slots = both
    // Runs of every set-aside pair) and refuses it itself when it is not allowed.
    const MAIN_DEFERRED_STATE = 'acquisition_complete_deferred_reconciliation';

    function setAsidePairs(status) {
        const slots = status && Array.isArray(status.rerecord_slots)
            ? status.rerecord_slots.map(Number).filter(n => Number.isInteger(n) && n > 0)
            : [];
        const odds = [...new Set(slots.map(n => (n % 2 === 1 ? n : n - 1)))].sort((a, b) => a - b);
        return odds.map(odd => [odd, odd + 1]);
    }

    function mainRerecordOffered(status) {
        return currentPurpose() === 'main' && stateOf(status) === MAIN_DEFERRED_STATE
            && !!status && status.rerecord_offered === true && setAsidePairs(status).length > 0;
    }

    function rerecordLabel(status) {
        const n = setAsidePairs(status).length;
        return n === 1 ? 'Record the pair again' : `Record the ${n} pairs again`;
    }

    function setAsidePairsText(status) {
        return setAsidePairs(status).map(([odd, even]) => `Runs ${odd} and ${even} (pair ${(odd + 1) / 2})`).join('; ');
    }

    function rerecordNote(status) {
        return `Set aside after the last planned Run, not yet recorded again: ${setAsidePairsText(status)}. `
            + 'Each pair is recorded again in full, odd Run first. The pre-run checks run first; the other Runs are kept.';
    }

    // G2: the board state the side panel last read (api_and_help.js eegDeviceSnapshot):
    // 'on', 'off', 'lost' (stream lost) or 'unknown' (never locks on its own).
    function eegBoardState() {
        let snap = null;
        try { snap = typeof root.eegDeviceSnapshot === 'function' ? root.eegDeviceSnapshot() : null; } catch (err) { snap = null; }
        const eeg = snap && snap.eeg;
        if (!eeg || typeof eeg.connected !== 'boolean') return 'unknown';
        if (snap.stream && snap.stream.lost === true) return 'lost';
        return eeg.connected === true && eeg.active_source && eeg.active_source !== 'none' ? 'on' : 'off';
    }
    const REREC_BOARD_OFF_TEXT = 'The EEG board is off, so the pair cannot be recorded again yet. Set EEG to Real in the side panel first.';
    // R3 (E2): a card fault on the card panel is first set aside there ("Set this pair aside"),
    // then recorded again here. Start waits only when it would record that same pair; a fault on
    // another pair is a note.
    const REREC_SD_FIRST_TEXT = 'A pair with a card file problem waits to be set aside: press "Set this pair aside" in the card panel first, then record again here.';
    function sdSetAsideRuns() {
        const ma = root.PreRunMorningAfter;
        const runs = ma && typeof ma.sdSetAsideRuns === 'function' ? ma.sdSetAsideRuns() : [];
        return Array.isArray(runs) ? runs.map(Number).filter(n => Number.isInteger(n) && n > 0) : [];
    }
    function sdSetAsideBlocksStart(status) {
        const pairs = setAsidePairs(status);
        return sdSetAsideRuns().some(n => pairs.some(pair => pair.includes(n)));
    }
    function sdSetAsideNote(status) {
        if (sdSetAsideBlocksStart(status)) return '';
        const runs = sdSetAsideRuns();
        if (!runs.length) return '';
        return `A card file problem also waits for Run ${runs.join(', Run ')}: set its pair aside in the card panel ("Set this pair aside") when you are ready.`;
    }
    const REREC_STREAM_LOST_TEXT = 'The EEG stream was lost, so the pair cannot be recorded again yet. Set EEG to Off, check that the board is switched on and the dongle is plugged in, then set EEG to Real.';

    function startButtonView(status) {
        if (tvCampaignOff(status)) {
            if (isRunningState(status)) {
                return { label: START_LABEL_RUNNING, locked: true, hidden: true, note: '' };
            }
            if (isPausedState(status) || isActiveCampaign(status)) {
                return { label: START_LABEL_PAUSED, locked: true, hidden: true, note: `This technical-validation campaign is paused. ${TV_RESTART_TEXT} End campaign below ends it; the Runs already completed are kept.` };
            }
            return { label: START_LABEL_NEW, locked: true, hidden: true, note: TV_OFF_START_NOTE };
        }
        if (mainRerecordOffered(status)) {
            // G2: advisory lock while the board is off or its stream is lost (the server checks again).
            const board = eegBoardState();
            const why = sdSetAsideBlocksStart(status) ? REREC_SD_FIRST_TEXT
                : board === 'off' ? REREC_BOARD_OFF_TEXT : board === 'lost' ? REREC_STREAM_LOST_TEXT : '';
            const extra = sdSetAsideNote(status);
            const note = [why, rerecordNote(status), extra].filter(Boolean).join(' ');
            return { label: rerecordLabel(status), locked: !!why, note };
        }
        if (stateOf(status) === MAIN_ENDED_STATE) {
            return {
                label: 'Main collection ended', locked: true,
                note: 'This Main collection was ended as finished. It cannot be resumed or started again; the accepted Runs are kept.',
            };
        }
        if (isPausedState(status)) {
            return {
                label: START_LABEL_PAUSED, locked: true,
                // Same-hardware note (the operator) a paused campaign keeps its
                // signed protocol and resumes on the hardware it started with.
                note: 'This campaign is paused. It continues only through Resume in the pre-run checks area above. A new collection can be started only after this campaign is ended. Resume with the same EEG board and VR headset as the campaign started with.',
            };
        }
        if (isActiveCampaign(status)) {
            return {
                label: START_LABEL_RUNNING, locked: true,
                note: 'A campaign is running. A new collection can be started only after this campaign has finished or been ended.',
            };
        }
        return { label: currentPurpose() === 'rehearsal' ? START_LABEL_REHEARSAL : START_LABEL_NEW, locked: false, note: '' };
    }

    // The campaign's own lock on #preRunGoToStart. The Pre-run gate
    // (pre_run_shared_state.js applyGate) never re-enables a button this locks.
    function applyStartLock(status) {
        if (!root.document) return;
        const btn = el('preRunGoToStart');
        const note = el('preRunGoToStartLockNote');
        const view = startButtonView(status);
        if (btn) {
            if (btn.textContent !== view.label) btn.textContent = view.label;
            // pm224: TV mode off hides the Start of a TV campaign (pre_run_checklist.js
            // renderStartRow keeps it hidden while data-tv-hidden is set).
            if (view.hidden) {
                btn.dataset.tvHidden = 'true';
                btn.hidden = true;
            } else if (btn.dataset.tvHidden) {
                delete btn.dataset.tvHidden;
                btn.hidden = false;
            }
            if (view.locked || startInFlight) {
                btn.dataset.campaignLocked = 'true';
                btn.disabled = true;
            } else if (btn.dataset.campaignLocked) {
                delete btn.dataset.campaignLocked;
                if (root.PreRunSharedState && typeof root.PreRunSharedState.applyGate === 'function') root.PreRunSharedState.applyGate();
                else btn.disabled = false;
            }
        }
        if (note) {
            note.hidden = !view.note;
            if (note.textContent !== view.note) note.textContent = view.note;
        }
    }

    function verdictText(verdict) {
        if (!verdict) return 'No boundary scan yet.';
        if (verdict.passed === false || verdict.status === 'fail') return 'Last boundary scan: FAILED.';
        return 'Last boundary scan: passed.';
    }

    // plain-English next actions the main campaign can stop on.
    const NEXT_ACTION_TEXT = {
        resolve_boundary_contact_scan_then_resume: 're-gel the failed electrode(s), then press Resume.',
        // D-158 (one Resume): Resume is the one action after a failed contact scan.
        repeat_both_runs_of_reversal_pair: 'this Run\'s own contact scan failed, so both Runs of its reversal pair are recorded again. Re-gel the failed electrode(s), then press Resume.',
        accept_run_and_advance: 'review the Run, then use Accept Run and Advance in the Main operator panel.',
        continue_full_auto: 'check the reason above, then Resume.',
        resume: 'Resume.',
    };

    const REPEAT_PAIR_CODE = 'repeat_both_runs_of_reversal_pair';
    const REPEAT_PAIR_REASON = 'own_boundary_scan_failed_repeat_pair';

    // while this is the reason, Re-arm and resume cannot work (it just re-pauses)
    // so it is never offered.
    function isRepeatPairStop(status) {
        return !!status && (status.next_action === REPEAT_PAIR_CODE || status.pause_reason_code === REPEAT_PAIR_REASON);
    }

    function nextActionText(code) {
        return NEXT_ACTION_TEXT[code] || String(code || '').replaceAll('_', ' ');
    }

    // ---- FR-01: one-action recovery from a failed boundary scan --------------
    // Everything shown here comes from GET /api/campaign/status ->
    // `pair_recovery` (durable, server-side), never from client memory, so a
    // page refresh or a server restart midway keeps the same picture. The
    // page keys on `pair_recovery`, NOT on the controller's pause reason code.
    // D-158 (one Resume, TV and Main): after a failed contact scan there is no separate button; the
    // failed-electrode message stays and the operator re-gels and presses Resume.
    const PAIR_RESOLVE_ROUTE = '/api/experiments/experiment1.v1/boundary-contact/resolve';
    const REGEL_RESUME_TEXT = 'Re-gel and press Resume.';
    // Plain words for the contact rule a failed scan was judged by (the server's rule code).
    const CONTACT_RULE_TEXT = {
        postflight_policy: 'end-of-Run contact limit',
        preflight_policy_and_within_scan_ratio: 'start-of-Run contact limit and within-scan ratio',
    };
    // a not-valid end-of-Run contact check (a board fault, block kind
    // post_scan_not_valid). No re-check: reset the board, then "Repeat the pair" --
    // the button takes no scan; the repeated Run's own start scan checks the contact.
    const NOT_VALID_KIND = 'post_scan_not_valid';
    const NOT_VALID_ACTION_LABEL = 'Repeat the pair';
    const NOT_VALID_PHYSICAL_TEXT = 'BEFORE YOU PRESS THE BUTTON: RESET THE BOARD — switch EEG Off, switch the board off and on, set EEG back to Real. '
        + 'The button takes no scan; the first Run of the pair checks the contact when it starts.';
    function isNotValidKind(pr) {
        return !!pr && (pr.block_kind === NOT_VALID_KIND || (pr.action && pr.action.takes_scan === false));
    }
    // Only the not-valid (board fault) stop has a button; its label comes from the server when given.
    function pairActionLabel(pr) {
        const label = isNotValidKind(pr) && pr.action && pr.action.label;
        return label ? String(label) : NOT_VALID_ACTION_LABEL;
    }
    // "Fp1 41.5 kΩ, O2 55 kΩ (end-of-Run contact limit)": channel, value, rule, from the server's record.
    function failedElectrodeText(pr) {
        const scan = (pr && pr.failed_scan) || {};
        const values = scan.values && typeof scan.values === 'object' ? scan.values : {};
        const channels = Array.isArray(scan.channels) && scan.channels.length ? scan.channels.map(String) : Object.keys(values);
        if (!channels.length) return '';
        const parts = channels.map(name => {
            const value = Number(values[name]);
            return values[name] != null && Number.isFinite(value) ? `${name} ${value} kΩ` : name;
        });
        const rule = scan.rule_text || contactRuleText(scan.rule);
        return `Failed electrode${channels.length === 1 ? '' : 's'}: ${parts.join(', ')}${rule ? ` (rule: ${rule})` : ''}.`;
    }
    // The server's rule is a policy word, optionally followed by the reason in brackets, e.g.
    // "postflight_policy (CH09 96.0 kOhm is 3.01x the scan median 31.9 kOhm (limit 3x))".
    // Shown as plain words plus that reason; never the internal word alone.
    function contactRuleText(rule) {
        const text = String(rule || '').trim();
        if (!text) return '';
        const match = /^([a-z0-9_]+)\s*(?:\(([\s\S]*)\))?$/.exec(text);
        if (!match) return text;
        const plain = CONTACT_RULE_TEXT[match[1]] || 'contact limit';
        const reason = (match[2] || '').trim();
        return reason ? `${plain}: ${reason}` : plain;
    }
    // Plain-English wording for every refusal the recovery route can give.
    // Each says what to do next; none shows a raw code.
    // Where no safe step exists on this page.
    const NO_SAFE_STEP_TEXT = 'Stop here and note the time; everything recorded so far is kept.';
    const PAIR_CONFLICT_TEXT = {
        emulator_source_cannot_resolve_main_block: 'The EEG board is currently a simulated one. A fresh contact scan only counts when it is taken on the REAL EEG board. Connect the real EEG board, then press the button again. Nothing was changed.',
        hardware_transaction_still_active: 'The EEG board is still busy finishing another step. Wait for it to finish or stop it, then press the button again. Nothing was changed.',
        boundary_contact_resolve_scan_unavailable: 'The fresh contact scan could not start because the board is not ready to scan. Check the board is switched on and connected, then press the button again. Nothing was changed.',
        pair_supersession_failed: 'The failed pair could not be marked as superseded, so nothing was changed: the failed pair is still in place and the campaign stays stopped. ' + NO_SAFE_STEP_TEXT,
        pair_attempt_identity_missing: 'The page could not identify which two Runs belong to the failed pair, so nothing was changed and the campaign stays stopped. ' + NO_SAFE_STEP_TEXT,
        pair_generation_mismatch: 'The failed pair on this page does not match the record on the server (it is out of step). Nothing was changed. Reload the page and look again before pressing anything.',
        no_boundary_contact_block_active: 'There is no failed contact scan waiting any more, so there is nothing to repeat here (this page may be out of date, for example if it was changed in another tab or window). Nothing was changed. Reload the page to see where the campaign is now.',
        campaign_not_paused_on_block: 'The campaign is not currently stopped on a failed contact scan, so there is nothing to repeat. Nothing was changed. Reload the page to see where the campaign is now.',
    };
    const PAIR_CONFLICT_FALLBACK = 'The fresh contact scan was refused. Nothing was changed and the campaign stays stopped. Reload the page. If it happens again: ' + NO_SAFE_STEP_TEXT;

    let pairRecoveryInFlight = false;
    let lastStatus = null;

    function pairRecoveryOffered(status) {
        return !!(status && status.pair_recovery && status.pair_recovery.offered === true);
    }

    function pairRecoveryPhase(status) {
        return status && status.pair_recovery ? String(status.pair_recovery.phase || 'none') : 'none';
    }

    // Plain words for a known server reason_code when the server sent no `reason`
    // (the blocked phase). Only a record with no known code is "could not be read".
    const PAIR_BLOCKED_REASONS = {
        block_belongs_to_another_purpose_or_state: 'The failed contact scan belongs to another campaign (or to a different kind of Run), so it cannot be repeated from this page. End the previous campaign first, then start a new one. If this keeps appearing: ' + NO_SAFE_STEP_TEXT,
        pair_run_identity_missing: 'The Run that failed its contact scan cannot be matched to this campaign, so the pair cannot be repeated from this page.',
    };

    // Pure view-model: what the panel should say, from the server's descriptor.
    function pairRecoveryView(status) {
        const pr = status && status.pair_recovery;
        const phase = pairRecoveryPhase(status);
        if (!pr || phase === 'none') return { show: false };
        // An ended or complete campaign records no more Runs: nothing to repeat.
        if (isFinishedState(status)) return { show: false };
        const post = pr.post_recovery || {};
        // The recovered state carries no attempts / generations of its own:
        // it is described by post_recovery, so fall back to that (never print null).
        const failedGen = pr.failed_pair_generation != null ? pr.failed_pair_generation : post.superseded_generation;
        const alreadyBy = pr.already_superseded_by || post.already_superseded_by
            || (Array.isArray(pr.already_superseded_recoveries) && pr.already_superseded_recoveries.length && phase === 'recovered'
                ? pr.already_superseded_recoveries[pr.already_superseded_recoveries.length - 1].already_superseded_by : null);
        const rows = Array.isArray(pr.affected_attempts) ? pr.affected_attempts : [];
        const attempts = rows.map(row => ({
            failed: !!row.failed_boundary_scan,
            text: row.failed_boundary_scan
                ? `${row.label} — its contact scan failed`
                : `${row.label} — must be repeated as well`,
        }));
        const names = rows.map(row => row.label).join(' and ');
        // The last planned Run (pm162): Main's planned count, a system test's run count;
        // 24 when an older server omits it.
        const finalNote = pr.is_final_boundary ? ` This was the final contact check, after Run ${finalPlannedRun(status)}.` : '';
        const pairId = pr.reversal_pair_id != null ? pr.reversal_pair_id : post.reversal_pair_id;
        const pairText = pairId != null ? `pair ${pairId}, ` : '';
        const otherReason = alreadyBy
            ? ' This pair had already been marked to be repeated earlier for another technical reason; the fresh scan is recorded together with that, and the pair is still repeated once.'
            : '';
        // Never print "generation undefined": omit the generation when unknown.
        const genText = failedGen != null ? `generation ${failedGen}` : '';
        const pairGen = `${pairText}${genText}`.replace(/,\s*$/, '');
        const view = {
            show: true,
            phase,
            // D-158: a button only for the not-valid (board fault) stop; a contact failure goes on with Resume.
            offered: pr.offered === true && isNotValidKind(pr),
            attempts,
            title: 'A contact scan failed. Both Runs of this pair must be recorded again.',
            explain: `The contact scan after ${names || 'this pair'} failed. To keep the reversal pair balanced, BOTH Runs of it${pairGen ? ` (${pairGen})` : ''} are recorded again.${finalNote}${otherReason}`,
            physical: '',
            superseded: '',
        };
        if (phase === 'recovery_offered' && isNotValidKind(pr)) {
            view.title = 'The end-of-Run contact check was not valid (board fault). The pair is recorded again.';
            view.explain = `${pr.reason || ''}`.trim() || view.explain;
            view.physical = NOT_VALID_PHYSICAL_TEXT;
            view.superseded = `Pressing the button takes no scan. The pair${genText ? ` (${genText})` : ''} is kept in the records and marked superseded — nothing is deleted.`;
        } else if (phase === 'recovery_offered') {
            const electrodes = failedElectrodeText(pr);
            view.physical = `${electrodes ? `${electrodes} ` : ''}${REGEL_RESUME_TEXT}`;
            view.superseded = `The failed pair${genText ? ` (${genText})` : ''} is kept in the records and marked superseded — nothing is deleted.`;
        } else if (phase === 'recovered') {
            if (!attempts.length) {
                view.explain = `The contact scan failed earlier${pairId != null ? ` (pair ${pairId})` : ''}. To keep the reversal pair balanced, BOTH Runs of it are recorded again.${otherReason}`;
            }
            const sup = post.superseded_generation != null ? post.superseded_generation : failedGen;
            const active = post.active_generation != null ? post.active_generation : pr.next_pair_generation;
            // Never print "generation undefined" / "generation null": omit an unknown number.
            const supText = sup != null ? ` (generation ${sup})` : '';
            const againText = active != null ? ` as generation ${active}` : '';
            view.title = post.block_kind === NOT_VALID_KIND
                ? 'The pair is set to be recorded again. The pair with the not-valid end-of-Run check is superseded.'
                : 'The fresh contact scan passed. The failed pair is superseded.';
            view.superseded = `The failed pair${supText} is superseded: it is kept in the records, not deleted. Use Resume to record both Runs again${againText}.`;
        } else {
            // recovery_blocked / unreadable: no button; say why, in plain words.
            view.title = 'The pair cannot be repeated from this page right now.';
            const known = PAIR_BLOCKED_REASONS[pr.reason_code];
            // The "End the previous campaign first" reasons already say what to do.
            const otherCampaign = pr.reason_code === 'block_belongs_to_another_purpose_or_state';
            view.superseded = otherCampaign
                ? `${pr.reason || known} Nothing is started until then.`
                : pr.reason
                ? `${pr.reason} The campaign stays stopped. ${NO_SAFE_STEP_TEXT}`
                : known
                ? `${known} The campaign stays stopped.`
                : `The record of the failed pair could not be read, so the campaign stays stopped. ${NO_SAFE_STEP_TEXT}`;
        }
        return view;
    }

    // Off-screen drafts (static/modules/core/no_redraw.js). Without the helper
    // (a test page that does not load it) the node itself is built into.
    const NR = root.NoRedraw || { draft: n => n, commit: () => {}, live: n => n };

    function renderPairRecovery(status) {
        const box = el('preRunPairRecovery');
        if (!box) return;
        const view = pairRecoveryView(status);
        box.hidden = !view.show;
        // Option 1 F3: a contact failure is said once. While this box shows, the Main
        // collection notice (aliasing.js) is hidden; otherwise it shows if it has words.
        const notice = el('mainRepeatPairNotice');
        if (notice) notice.hidden = view.show || !notice.textContent.trim();
        const action = el('preRunPairRecoveryAction');
        if (!view.show) {
            if (action) action.hidden = true;
            return;
        }
        const set = (id, text) => { const n = el(id); if (n) n.textContent = text; };
        set('preRunPairRecoveryTitle', view.title);
        set('preRunPairRecoveryExplain', view.explain);
        // Built off-screen; only the differences reach the page
        // (static/modules/core/no_redraw.js), so an unchanged poll writes nothing.
        const list = NR.draft(el('preRunPairRecoveryAttempts'));
        if (list) {
            list.textContent = '';
            view.attempts.forEach(item => {
                const li = root.document.createElement('li');
                li.textContent = item.text;
                if (item.failed) li.className = 'pair-recovery-failed-member';
                list.appendChild(li);
            });
            NR.commit(list);
        }
        const physical = NR.draft(el('preRunPairRecoveryPhysical'));
        if (physical) {
            physical.textContent = '';
            NR.live(physical).hidden = !view.physical;
            if (view.physical) {
                const strong = root.document.createElement('strong');
                strong.textContent = view.physical;
                physical.appendChild(strong);
            }
            NR.commit(physical);
        }
        set('preRunPairRecoverySuperseded', view.superseded);
        if (action) {
            action.textContent = pairActionLabel(status && status.pair_recovery);
            action.hidden = !view.offered;
            action.disabled = pairRecoveryInFlight;
        }
    }

    // L2 U-10: never read from the hidden Run Label box. This flow has no
    // visible name field yet (open decision, freeze triage U-10), so the
    // literal placeholder is sent, as it was whenever that box was empty.
    function operatorIdentity() {
        return 'experiment1_operator';
    }

    async function runPairRecoveryAction() {
        const message = el('preRunPairRecoveryMessage');
        const action = el('preRunPairRecoveryAction');
        // D-158: only the not-valid (board fault) stop has this button; a contact failure goes on with Resume.
        const notValid = isNotValidKind(lastStatus && lastStatus.pair_recovery);
        if (pairRecoveryInFlight || !pairRecoveryOffered(lastStatus) || !notValid) return null;
        const acknowledged = typeof root.confirm !== 'function' ? false : root.confirm(
            'THE END-OF-RUN CONTACT CHECK WAS NOT VALID (BOARD FAULT).\n\n'
            + 'Before you press OK: switch EEG Off, switch the board off and on, set EEG back to Real.\n\n'
            + 'The pair is kept as superseded (nothing is deleted) and is recorded again from its first Run when you use Resume. '
            + 'This button takes no scan. Continue?'
        );
        if (!acknowledged) return null;
        pairRecoveryInFlight = true;
        if (action) action.disabled = true;
        if (message) message.textContent = 'Setting the pair to be recorded again…';
        let result;
        try {
            result = await postJson(PAIR_RESOLVE_ROUTE, { operator_identity: operatorIdentity() });
        } catch (err) {
            result = { ok: false, status: 0, data: {} };
        } finally {
            pairRecoveryInFlight = false;
        }
        if (result.ok && result.data && result.data.resolved === true) {
            const performed = !!(result.data.pair_recovery && result.data.pair_recovery.performed === true);
            if (message) {
                message.textContent = performed
                    ? 'The pair is now superseded (kept, not deleted). Use Resume to record the pair again from its first Run.'
                    : 'The stop was cleared. Check the status above, then use Resume to continue.';
            }
        } else if (result.ok) {
            if (message) message.textContent = 'The pair was not set to be recorded again. Nothing was changed and the campaign stays stopped. Check the status above.';
        } else if (message) {
            const code = result.data && result.data.reason_code;
            message.textContent = PAIR_CONFLICT_TEXT[code] || PAIR_CONFLICT_FALLBACK;
        }
        await refreshStatus();
        if (action) action.disabled = false;
        return result;
    }

    // a campaign stopped before all its Runs are done.
    function isPausedState(status) {
        return !!status && /paused|interrupted|restart_recovery/.test(String(status.state || ''));
    }

    // Resume is held back when the server says so (its own words), while a not-valid (board
    // fault) stop still needs its "Repeat the pair" button, or while the failed-pair record cannot
    // be used at all. D-158: a failed contact scan alone never holds Resume back on this page;
    // Resume is the one action after it (the server checks the conditions itself).
    function rearmBlockedText(status) {
        if (!isPausedState(status)) return '';
        const phase = pairRecoveryPhase(status);
        const pr = status.pair_recovery;
        const pairBlocks = (pairRecoveryOffered(status) && isNotValidKind(pr))
            || !['none', 'recovered', 'recovery_offered'].includes(phase);
        if (status.rearm_resume_available === false || pairBlocks) {
            return String(status.rearm_resume_refusal
                || 'The campaign cannot continue yet. Read the box above, then Resume.');
        }
        return '';
    }

    // End on a paused Main collection (operator) End campaign ends it
    // as finished, behind a confirm step. "End this campaign and start a new one" (Arm area)
    // stays greyed out for Main: an ended Main collection is never started again.
    function endBlockedForMain(status) {
        return !!status && status.purpose === 'main';
    }
    function isMainStatus(status) {
        return !!status && status.purpose === 'main';
    }
    function acceptedRunsOf(status) {
        const ended = status && status.collection_ended;
        const n = Number(ended && ended.accepted_count != null ? ended.accepted_count : status && status.accepted_runs);
        return Number.isFinite(n) ? n : 0;
    }
    function mainFinishedText(status) {
        return `Main collection ended: finished with ${acceptedRunsOf(status)} of ${plannedMainRuns(status)} Runs accepted.`;
    }

    // Dead-ends item 11: a campaign Run is in progress (TV "running", or a
    // Main controller state between a Run's start and the next Run). An unknown state is
    // not "running": the Arm area then keeps its ordinary controls (the server refuses
    // Arm, Resume and Un-arm on its own while a Run is active).
    const RUNNING_STATES = ['running', 'stopping', 'starting', 'preflight_impedance', 'acquiring', 'postflight_impedance',
        'awaiting_sd', 'running_operational_qc', 'accepting', 'advancing', 'stop_requested'];
    function isRunningState(status) {
        return RUNNING_STATES.includes(stateOf(status));
    }
    // Option 1 (pm302): a Run is under way and can be paused or stopped. The same list as above,
    // so the current Main's own words (acquiring, awaiting_sd, ...) show "Pause after this pair"
    // and "Stop this Run now" exactly as TV's 'running' does; a Stop already asked for (TV
    // 'stopping', Main 'stop_requested') is not.
    const STOP_PENDING_STATES = ['stopping', 'stop_requested'];
    function isRunInProgress(status) {
        return isRunningState(status) && !STOP_PENDING_STATES.includes(stateOf(status));
    }

    // The protocol conductor's own progress (condition n of m, the current step),
    // read only while a campaign is running; null when not known.
    let lastConductor = null;
    async function fetchConductor() {
        try {
            const response = await root.fetch('/api/protocols/status');
            if (!response.ok) return null;
            const body = await response.json();
            return body && typeof body.conductor === 'object' ? body.conductor : null;
        } catch (err) {
            return null;
        }
    }

    // Tells the Arm area (arm_control.js) what the campaign looks like now.
    function notifyStatus(status) {
        if (!root.document || typeof root.CustomEvent !== 'function') return;
        const running = isRunningState(status);
        root.document.dispatchEvent(new root.CustomEvent('campaign-status-updated', {
            detail: {
                status, paused: isPausedState(status),
                rearmBlocked: (isPausedState(status) && tvCampaignOff(status) ? TV_RESTART_TEXT : '') || rearmBlockedText(status),
                running, conductor: running ? lastConductor : null,
                endBlocked: isPausedState(status) && endBlockedForMain(status),
                // pm224: TV mode off -> no Resume and no "start a new one" for a TV campaign.
                tvBlocked: isPausedState(status) && tvCampaignOff(status) ? TV_RESTART_TEXT : '',
                // An End press is being checked or sent (or was not answered and waits
                // for a fresh status): the Arm area greys its End button too.
                endInFlight: endInFlight || endHeld,
            },
        }));
    }

    // A pair queued to be recorded again (status.rerecord_slots, 1-based Run numbers) is what Resume records
    // next; "Run done+1 of N" would name a Run that does not exist after a finished campaign.
    // Every Run slot the server says is set aside and waits to be recorded again: the Main status's
    // rerecord_slots (after the last planned Run) and set_aside_slots (the registry projection, read
    // while paused). Display only.
    function statusSetAsideSlots(status) {
        const pick = key => (status && Array.isArray(status[key]) ? status[key] : []);
        const all = [...pick('rerecord_slots'), ...pick('set_aside_slots')]
            .map(Number).filter(n => Number.isInteger(n) && n > 0);
        return [...new Set(all)].sort((a, b) => a - b);
    }

    function slotRangesText(slots) {
        const groups = [];
        for (const n of slots) {
            const last = groups[groups.length - 1];
            if (last && n === last[1] + 1) last[1] = n; else groups.push([n, n]);
        }
        const words = groups.map(([low, high]) => (low === high ? `Run ${low}` : `Runs ${low}-${high}`));
        return words.length > 1 ? `${words.slice(0, -1).join(', ')} and ${words[words.length - 1]}` : words[0];
    }

    function rerecordRunsText(status) {
        const slots = statusSetAsideSlots(status);
        if (!slots.length) return '';
        return `recording ${slotRangesText(slots)} again`;
    }

    function nextRunText(status) {
        const total = Number(status && status.run_count);
        const done = Number(status && status.completed_runs);
        if (Number.isFinite(total) && Number.isFinite(done) && total > 0) {
            return `Run ${done + 1} of ${total}`;
        }
        return (status && status.run_label) || 'the next Run';
    }

    // One plain-English OK/Cancel dialog (the page's existing confirm pattern).
    function askConfirm(text) {
        return typeof root.confirm === 'function'
            ? !!root.confirm(`${text}\n\nChoose OK to confirm, or Cancel to change nothing.`)
            : false;
    }

    // P24 (U-02): the one question before a new collection starts. Purpose and
    // devices are the server's words (pre_run_shared_state.js); display only.
    const START_PURPOSE_LABEL = { main: 'Main experiment', hardware_system_test: 'Hardware system test' };
    // (pm224: a hardware_system_test Start is only ever confirmed with TV mode on, so its label is unchanged.)
    function deviceWords(source, name) {
        if (source === 'hardware') return `REAL ${name}`;
        if (source === 'emulator') return `SIMULATED ${name} (emulator)`;
        if (source === null) return `${name} NOT CONNECTED`;
        return `${name} (real or simulated: not known to this page)`;
    }
    function startConfirmText(purpose, runCount, sources) {
        const s = sources || {};
        return 'Start a new collection?\n\n'
            + `Purpose: ${START_PURPOSE_LABEL[purpose] || String(purpose || 'not known')}. Runs: ${runCount}. `
            + `Devices: ${deviceWords(s.eeg, 'EEG board')}, ${deviceWords(s.quest, 'headset')}. `
            + 'The pre-run checks run first (about 10-20 s); if one fails, nothing is started. Then the first contact scan (about 6 minutes) starts.';
    }
    function rerecordConfirmText(status, sources) {
        const s = sources || {};
        return `${rerecordLabel(status)}?\n\n`
            + `${setAsidePairsText(status)}. Each pair is recorded again in full, odd Run first; the other Runs are kept. `
            + `Devices: ${deviceWords(s.eeg, 'EEG board')}, ${deviceWords(s.quest, 'headset')}. `
            + 'The pre-run checks run first (about 10-20 s); if one fails, nothing is started. Then the first contact scan (about 6 minutes) starts.';
    }
    const START_CANCELLED_TEXT = 'Nothing was started.';
    function closeCampaignConfirmText(data) {
        return `${data.warning || data.error}\n\nStart the new campaign anyway?`;
    }

    function rearmConfirmText(status) {
        return 'Resume this campaign?\n\n'
            + 'Every pre-run check will run again from the start. If they all pass, the campaign continues '
            + (rerecordRunsText(status) ? `by ${rerecordRunsText(status)} (set aside, odd Run of each pair first)` : `at ${nextRunText(status)}`)
            + '. Runs already completed are kept. '
            + 'Once the pre-run checks pass, recording starts for real, so only continue if the participant or phantom set-up is ready.';
    }

    // D-156: the one question, exactly "End as <signer>? Press only if you are <signer>.", then what
    // End does: a real Main End is final; a test-mode End saves the report and cleans up later (D-157).
    function mainTestMode(status) {
        return !!status && status.main_test_mode === true;
    }
    function mainEndConfirmText(status, signer) {
        const planned = plannedMainRuns(status);
        const what = mainTestMode(status)
            ? 'This is a test mode collection. End saves the report; the test data are cleaned up after the server stops.'
            : 'This End is final: the Main collection cannot be resumed, continued or started again. '
                + `Everything recorded is kept and reported (${acceptedRunsOf(status)} of ${planned} Runs accepted). `
                + `No analysis is run unless all ${planned} planned Runs are accepted.`;
        return `End as ${signer}? Press only if you are ${signer}.\n\n${what}`;
    }
    // The server names who may End (D-156: the signer of the latest protocol signature).
    function endSignerOf(status) {
        const signer = status && status.end_signer;
        const name = signer && typeof signer === 'object' ? signer.name : signer;
        return name ? String(name).trim() : '';
    }
    const END_NO_SIGNER_TEXT = 'The server names no current protocol signer, so End cannot ask who you are. Nothing was ended.';
    // End is offered on a paused campaign, and on a COMPLETE test-mode Main collection (D-157):
    // the current Main engine's words after the last planned Run.
    const MAIN_COMPLETE_STATES = [MAIN_DEFERRED_STATE, 'collection_complete'];
    function endOffered(status) {
        return isPausedState(status)
            || (isMainStatus(status) && mainTestMode(status) && MAIN_COMPLETE_STATES.includes(stateOf(status)));
    }

    function endConfirmText(startNew) {
        return 'End this campaign?\n\n'
            + 'Runs already completed are kept and are not changed. This campaign cannot be resumed afterwards. '
            + (startNew ? 'You will then be able to press Start to start a new campaign.' : 'Start will then start a new campaign.');
    }

    // "Pause after this pair" replaces
    // "Pause after this Run". It pauses when the pair in flight ends (pressed during a
    // pair's first Run: after the next Run; during its second: after this Run), so no
    // recorded Run is set aside. It does not stop or abort anything; the server owns
    // whether a pause is pending. The same button cancels a pending pause.
    const PAUSE_LABEL = 'Pause after this pair';
    const PAUSE_CANCEL_LABEL = 'Cancel pause after this pair';
    // D-163: a pause keeps the EEG board streaming (and the headset prepared) for up to 2 hours;
    // the board line of the pause explanation (boardHoldText) says until when.
    const PAUSE_OPERATOR_NOTE = 'This campaign is paused because you pressed Pause after this pair. It is an operator pause, not a failure; '
        + 'everything recorded so far is kept.';
    // pm343: an explicit operator Stop releases the board at once, and Stop puts the headset back
    // to its normal settings, so the operator connects both devices before Resume.
    const STOPPED_OPERATOR_NOTE = 'This campaign is paused because you pressed Stop this Run now. It is an operator stop, not a failure, '
        + 'and it is not retried automatically. The stopped Run is kept as an aborted attempt; nothing was deleted. '
        + 'Stop released the EEG board and put the headset back to its normal settings. '
        + 'Press Connect both devices (Preparation step 2), then Resume. Every pre-run check runs again first.';
    const CONNECT_BEFORE_RESUME = 'Press Connect both devices (Preparation step 2) before you press Resume.';
    const OPERATOR_PAUSE_CODES = ['operator_pause_after_pair', 'operator_pause_after_run'];
    let pauseInFlight = false;

    function pairEndOf(status) {
        const given = Number(status && status.pause_after_pair_after_run);
        if (Number.isFinite(given) && given > 0) return given;
        const current = Number(status && status.current_run);
        if (!Number.isFinite(current) || current <= 0) return null;
        return current % 2 === 0 ? current : current + 1;
    }

    // F4 / Q10: the one Pause lives in the campaign bar; it shows only while a Run is under way.
    function renderPause(status) {
        const pause = el('preRunCampaignPause');
        const running = isRunInProgress(status);
        const pending = running && status.pause_after_pair_requested === true;
        if (pause) {
            pause.hidden = !running;
            pause.disabled = pauseInFlight;
            const label = pending ? PAUSE_CANCEL_LABEL : PAUSE_LABEL;
            if (pause.textContent !== label) pause.textContent = label;
        }
    }

    // review: the visible way to withdraw a pending automatic retry (in the campaign bar).
    let autoRetryCancelInFlight = false;
    function renderAutoRetry(status) {
        const btn = el('preRunCampaignAutoRetryCancel');
        const offered = isWaitingRetry(status);
        if (btn) {
            btn.hidden = !offered;
            btn.disabled = autoRetryCancelInFlight;
        }
    }

    // ---- the campaign bar (F4 + G1 + Q10, pm341) -------------------------------------------
    // One bar, pinned under the top menu on every page while a campaign is active or waiting to
    // retry. It holds the ONE Stop (TV and Main), the one Pause and Cancel retry (moved here,
    // never copied), and a short live status. While plainly paused it is one line linking to the
    // pause explanation at the Resume button (SH1), plus "Release the board now" (the side-panel
    // EEG Off). Never End from the bar.
    const MAIN_DEFERRED_FOR_BAR = 'acquisition_complete_deferred_reconciliation';

    function isWaitingRetry(status) {
        const pending = status && status.auto_retry_pending;
        return isPausedState(status) && ((!!pending && typeof pending === 'object') || status.auto_retry_cancel_available === true);
    }

    function campaignWord(status) {
        return isMainStatus(status) ? 'Main collection' : 'Technical validation';
    }

    // "Run 3 of 8": the Run in progress (shared with the Arm area's running line).
    // Item 7: while a Run of a set-aside pair is recorded again the server sends rerecord_current (read from
    // the registry: the slot's pair already has a superseded generation); the words are the server's label.
    // Any other time the line stays exactly "Run 3 of 8".
    function rerecordCurrentLabel(status) {
        const r = status && status.rerecord_current;
        return r && typeof r.label === 'string' ? r.label : '';
    }
    function runPositionText(status) {
        const st = status || {};
        if (rerecordCurrentLabel(st)) return rerecordCurrentLabel(st);
        const total = Number(st.run_count);
        const current = Number(st.current_run) || (Number(st.completed_runs) || 0) + 1;
        if (Number.isFinite(total) && total > 0) return `Run ${Math.min(current, total)} of ${total}`;
        return st.run_label ? String(st.run_label) : '';
    }

    // The step the Run is on, from the protocol conductor: contact check (channel x of 16 when
    // the page has heard it), baseline, or epoch x of 96. '' when not known.
    const IMPEDANCE_PROGRESS_FRESH_MS = 60000;
    function impedanceChannelText() {
        const progress = root.__impedanceProgress;
        if (!progress || typeof progress !== 'object') return '';
        const channel = Number(progress.channel);
        const total = Number(progress.total) || 16;
        const at = Number(progress.at);
        if (!Number.isInteger(channel) || channel < 1 || !Number.isFinite(at) || nowMs() - at > IMPEDANCE_PROGRESS_FRESH_MS) return '';
        return `channel ${Math.min(channel, total)} of ${total}`;
    }
    function runStepText(conductor) {
        const c = conductor || {};
        const phase = String(c.phase || '');
        if (/impedance/.test(phase)) {
            const words = /post/.test(phase) ? 'checking electrode contact after the stimulus' : 'checking electrode contact before the stimulus';
            const channel = impedanceChannelText();
            return channel ? `${words}, ${channel}` : words;
        }
        if (/baseline/.test(phase)) return 'recording the resting baseline';
        const index = c.current_block && c.current_block.index;
        const planned = Number(c.planned_blocks);
        if (index !== null && index !== undefined && Number.isFinite(Number(index)) && Number.isFinite(planned) && planned > 0) {
            return `epoch ${Math.min(Number(index) + 1, planned)} of ${planned}`;
        }
        return '';
    }

    function hhmmss(epochSeconds) {
        const n = Number(epochSeconds);
        return Number.isFinite(n) ? clockText(n * 1000) : '';
    }
    function countdownText(epochSeconds) {
        const left = Math.max(0, Math.round(Number(epochSeconds) - nowMs() / 1000));
        if (!Number.isFinite(left)) return '';
        const m = Math.floor(left / 60);
        const s = String(left % 60).padStart(2, '0');
        return `${m}:${s}`;
    }
    // The cause of a pending retry, as a short sentence (the full text is in the pause explanation).
    function retryReasonText(status) {
        const pending = (status && status.auto_retry_pending) || {};
        const raw = pending.original_reason;
        const text = typeof raw === 'string' ? raw
            : raw && typeof raw === 'object' ? String(raw.reason || raw.error || raw.text || '') : '';
        const trimmed = text.trim();
        if (!trimmed) return '';
        const first = /^[\s\S]*?[.!?](\s|$)/.exec(trimmed);
        return (first ? first[0] : trimmed).trim();
    }

    // The board hold of a paused campaign (D-163): Main carries it inside the controller status.
    function streamHoldOf(status) {
        if (!status) return null;
        const hold = status.stream_hold || (status.controller && status.controller.stream_hold);
        return hold && typeof hold === 'object' ? hold : null;
    }
    // E1 / E3: "Release the board now" only on a plainly paused campaign (not waiting to retry,
    // not a state this page does not know) whose server hold says the board is held. No hold
    // field = not offered (fail closed): the server's EEG Off would stop a recording Run.
    function releaseOffered(status) {
        if (!isPausedState(status) || isWaitingRetry(status)) return false;
        const hold = streamHoldOf(status);
        return !!hold && hold.held === true;
    }
    // A Resume (or Arm) press is running its pre-run checks (arm_control.js).
    function armPressInFlight() {
        return typeof root.isArmPressInFlight === 'function' && root.isArmPressInFlight() === true;
    }

    const STOP_WAITING_LABEL = 'Stop: cancel the retry and release the board';
    const RELEASE_LABEL = 'Release the board now';
    const PAUSE_LINK_LABEL = 'Why it paused and what to do next';

    // Pure: what the bar shows for a campaign status (and the conductor while a Run records).
    function campaignBarView(status, conductor) {
        if (!status || !isActiveCampaign(status) || stateOf(status) === MAIN_DEFERRED_FOR_BAR) return { show: false };
        const word = campaignWord(status);
        const run = runPositionText(status);
        // The step a Stop has reached (every open page).
        const stopNow = status.stop_progress && status.stop_progress.active ? String(status.stop_progress.text) : '';
        if (isRunningState(status)) {
            const stopping = STOP_PENDING_STATES.includes(stateOf(status));
            const step = stopping ? '' : runStepText(conductor);
            let next = '';
            if (!stopping && status.pause_after_pair_requested === true) {
                const end = pairEndOf(status);
                next = `Pauses when this pair ends${end ? ` (after Run ${end})` : ''}.`;
            }
            return {
                show: true, kind: stopping ? 'stopping' : 'running',
                title: stopping ? 'Stopping the Run' : `${word} running`,
                status: [[run, step, stopping ? stopNow : ''].filter(Boolean).join(' · '), next].filter(Boolean).join(' '),
                stop: true, stopLabel: stopping ? 'Stopping…' : STOP_LABEL, stopDisabled: stopping,
                pause: !stopping, cancelRetry: false, release: false, pauseLink: false,
            };
        }
        if (isWaitingRetry(status)) {
            const p = status.auto_retry_pending || {};
            const n = Number(p.retry_number);
            const of = Number(p.max_retries);
            const which = Number.isFinite(n) && Number.isFinite(of) && of > 0 ? ` ${n} of ${of}` : '';
            const at = p.due_at != null ? ` at ${hhmmss(p.due_at)} (in ${countdownText(p.due_at)})` : '';
            const reason = retryReasonText(status);
            return {
                show: true, kind: 'waiting_retry', title: 'Waiting to retry',
                status: [`Automatic retry${which}${at}.`, reason ? `Reason: ${reason}` : ''].filter(Boolean).join(' '),
                stop: true, stopLabel: STOP_WAITING_LABEL, stopDisabled: false,
                pause: false, cancelRetry: true, release: false, pauseLink: false,
            };
        }
        if (!isPausedState(status)) {
            // E3 / m3: an internal failure, or a state this page does not know, offers nothing
            // (no Release, no link to a pause explanation that is not shown for it).
            const failed = stateOf(status) === 'failed_internal';
            return {
                show: true, kind: failed ? 'failed' : 'unknown',
                title: failed ? `${word} stopped by an internal error` : `${word}: state not recognised`,
                status: failed
                    ? 'Nothing more is being recorded. The reason is shown on the Campaign page.'
                    : `This page does not recognise the campaign state "${stateOf(status)}", so it offers no button here. Check the Campaign page.`,
                stop: false, pause: false, cancelRetry: false, release: false, pauseLink: false,
            };
        }
        return {
            show: true, kind: 'paused', title: `${word} paused`, status: stopNow,
            stop: false, pause: false, cancelRetry: false, release: releaseOffered(status), pauseLink: true,
        };
    }

    let lastBarStatus = null;
    let barReadAt = null; // when the server's active campaign (no purpose given) was last read
    let releaseInFlight = false;
    function purposeOf(status) {
        return status && status.purpose ? String(status.purpose) : null;
    }
    // B1: the bar shows the server's ACTIVE campaign (the no-purpose read). A status read for this
    // page's own purpose feeds the bar only while it is that campaign's purpose (or none was read
    // yet), so a 'main' tab during a technical validation (or the reverse) never shows the wrong one.
    function feedsBar(status) {
        const bar = purposeOf(lastBarStatus);
        const mine = purposeOf(status);
        return barReadAt === null || bar === null || mine === null || bar === mine;
    }
    // An answer from the server to a bar control (or its re-read) is the active campaign: it always
    // feeds the bar, and the Campaign-page panel only when it is this page's purpose.
    function renderAnswer(status) {
        if (!status || typeof status !== 'object') return;
        const page = currentPurpose();
        const mine = purposeOf(status);
        if (isCampaignPurpose(page) && (mine === null || mine === page)) renderStatus(status);
        lastFreshAt = nowMs();
        renderCampaignBar(status, isRunningState(status) ? lastConductor : null);
    }
    function renderCampaignBar(status, conductor) {
        const bar = el('campaignBar');
        // The bar's Pause and Cancel retry follow the bar's campaign (also on pages with no campaign purpose).
        renderPause(status);
        renderAutoRetry(status);
        if (!bar) return;
        lastBarStatus = status || null;
        const view = campaignBarView(status, conductor);
        if (bar.hidden !== !view.show) bar.hidden = !view.show;
        bar.dataset.kind = view.show ? view.kind : '';
        const set = (id, text) => { const n = el(id); if (n && n.textContent !== text) n.textContent = text; };
        set('campaignBarTitle', view.title || '');
        set('campaignBarStatus', view.status || '');
        const statusNode = el('campaignBarStatus');
        if (statusNode) statusNode.hidden = !view.status;
        const stop = el('preRunCampaignStop');
        if (stop) {
            stop.hidden = !view.stop;
            stop.disabled = !!view.stopDisabled || stopInFlight;
            if (view.stop && stop.textContent !== view.stopLabel) stop.textContent = view.stopLabel;
        }
        const link = el('campaignBarPauseLink');
        if (link) link.hidden = !view.pauseLink;
        const release = el('campaignBarRelease');
        if (release) {
            // E1: hidden while a Resume press is running its checks.
            release.hidden = !view.release || armPressInFlight();
            release.disabled = releaseInFlight;
        }
        renderBarStale();
    }

    // A status that could not be read is marked stale on the bar; the bar is never hidden for it.
    function renderBarStale() {
        const node = el('campaignBarStale');
        if (!node) return;
        const text = isStale() ? `Not updated since ${clockText(lastFreshAt)}; it may be out of date.` : '';
        node.hidden = !text;
        if (node.textContent !== text) node.textContent = text;
    }

    function barMessageText() {
        const node = el('campaignBarMessage') || el('preRunCampaignMessage');
        return node ? node.textContent : '';
    }
    function barMessage(text) {
        const node = el('campaignBarMessage') || el('preRunCampaignMessage');
        if (!node) return;
        node.textContent = text || '';
        if (node.id === 'campaignBarMessage') node.hidden = !text;
    }

    // The bar's pause line opens the pause explanation at the Resume button (SH1).
    function openPauseExplanation() {
        if (typeof root.switchView === 'function') root.switchView('view-experiments');
        const target = el('armCampaignPausedNote') || el('section-arm-control');
        const go = () => { if (target && typeof target.scrollIntoView === 'function') target.scrollIntoView({ behavior: 'smooth', block: 'center' }); };
        if (typeof root.setTimeout === 'function') root.setTimeout(go, 0); else go();
    }

    const RELEASE_CONFIRM_TEXT = 'Release the EEG board now?\n\n'
        + 'The board stops streaming at once (the same as EEG Off in the side panel). The campaign stays paused; '
        + 'everything recorded so far is kept. Before you press Resume, set EEG to Real.';
    const RELEASED_TEXT = 'The EEG board was released. The campaign stays paused. Before you press Resume, set EEG to Real.';
    const CHANGED_TEXT_RELEASE = 'The campaign changed since this page last showed it (for example it was resumed, or an automatic retry is waiting). Nothing was released. The bar is now up to date: check it, then press again if you still want to release the board.';
    const UNREAD_TEXT_RELEASE = 'The page could not read the campaign status from the server, so nothing was released. The server may be busy or not answering. Press the button again in a few seconds.';
    const RESUME_BUSY_TEXT_RELEASE = 'Resume is running its pre-run checks, so nothing was released. Wait for Resume to finish.';
    function releaseRefused(text) {
        barMessage(text);
        consoleReport({ step: 'Release the board now', reason: `Not sent — ${text}` });
        return null;
    }
    // pm341: "Release the board now" is exactly the side-panel EEG Off (api_and_help.js). The
    // server's EEG Off stops a recording Run, so (E1) after the question the campaign is read
    // again, as Stop does, and Off is sent only if it is still the same campaign, still plainly
    // paused (not waiting to retry), the board is still held, and no Resume press is running.
    async function releaseBoardNow() {
        if (releaseInFlight) return null;
        const seen = lastBarStatus;
        if (armPressInFlight()) return releaseRefused(RESUME_BUSY_TEXT_RELEASE);
        if (!releaseOffered(seen)) return releaseRefused(CHANGED_TEXT_RELEASE);
        if (!askConfirm(RELEASE_CONFIRM_TEXT)) return null;
        releaseInFlight = true;
        renderCampaignBar(lastBarStatus, lastConductor);
        let out;
        try {
            const purpose = purposeOf(seen) || currentPurpose();
            const fresh = isCampaignPurpose(purpose) ? await fetchStatusBounded(purpose) : null;
            if (!fresh) return releaseRefused(UNREAD_TEXT_RELEASE);
            if (campaignIdOf(fresh) !== campaignIdOf(seen) || !releaseOffered(fresh)) {
                renderAnswer(fresh);
                return releaseRefused(CHANGED_TEXT_RELEASE);
            }
            if (armPressInFlight()) return releaseRefused(RESUME_BUSY_TEXT_RELEASE);
            out = typeof root.setEegEmulatorSelection === 'function'
                ? await root.setEegEmulatorSelection('off')
                : { error: 'the side panel is not loaded on this page' };
        } catch (err) {
            out = { error: (err && err.message) || 'the request could not be sent' };
        } finally {
            releaseInFlight = false;
            if (!out) renderCampaignBar(lastBarStatus, lastConductor);
        }
        if (out && out.error) {
            barMessage(`The board was not released: ${out.error}. Try EEG Off in the side panel.`);
            consoleReport({ step: 'Release the board now', reason: `Refused — ${out.error}` });
        } else {
            barMessage(RELEASED_TEXT);
        }
        await refreshStatus();
        return out;
    }

    // ---- SH1: the one pause explanation (shown at the single Resume, arm_control.js) --------
    function boardHoldText(status) {
        const hold = streamHoldOf(status);
        if (!hold) return '';
        if (hold.state === 'release_failed_still_held') {
            return String(hold.next_step || 'The EEG board could not be released automatically, so it is still streaming. Set EEG to Off in the side panel to release it.');
        }
        if (hold.held === true && hold.release_due_at != null) {
            return `The EEG board keeps streaming while paused, until ${hhmmss(hold.release_due_at)}; then it is released to save its battery. `
                + 'If it has been released, set EEG to Real before you press Resume.';
        }
        if (hold.held === true) return 'The EEG board keeps streaming while paused.';
        const last = hold.last_release;
        if (hold.state === 'released' && last) {
            const why = last.reason === 'pause_time_limit' ? 'after 2 hours of pause, to save its battery'
                : last.reason === 'operator_stop' ? 'because you pressed Stop'
                    : last.reason === 'stream_loss' ? 'because its stream was lost'
                        : 'from the side panel';
            // E2: Stop also puts the headset back to its normal settings.
            if (last.reason === 'operator_stop') {
                return `The EEG board was released ${why}, and the headset was put back to its normal settings. ${CONNECT_BEFORE_RESUME}`;
            }
            return `The EEG board was released ${why}. Set EEG to Real before you press Resume.`;
        }
        return '';
    }

    function isContactStop(status) {
        return isRepeatPairStop(status) || /boundary|contact/.test(String((status && status.pause_reason_code) || ''));
    }

    // {reason, board}: why the campaign is paused (said once, here) and what the board does.
    function pauseExplanation(status) {
        if (!isPausedState(status)) return { reason: '', board: '' };
        const code = status.pause_reason_code;
        let reason = '';
        if (code === 'operator_stopped_run') reason = STOPPED_OPERATOR_NOTE;
        else if (OPERATOR_PAUSE_CODES.includes(code)) reason = PAUSE_OPERATOR_NOTE;
        else if (status.human_pause_reason && !(pairRecoveryView(status).show && isContactStop(status))) {
            reason = stopPauseText(String(status.human_pause_reason));
        }
        const board = boardHoldText(status);
        // Said once: the Stop note already says the board and headset were released.
        return { reason, board: reason === STOPPED_OPERATOR_NOTE && board.includes(CONNECT_BEFORE_RESUME) ? '' : board };
    }

    async function cancelAutoRetry() {
        if (autoRetryCancelInFlight) return null;
        autoRetryCancelInFlight = true;
        const message = el('campaignBarMessage') || el('preRunCampaignMessage');
        if (message) message.hidden = false;
        const btn = el('preRunCampaignAutoRetryCancel');
        if (btn) btn.disabled = true;
        let result;
        try {
            result = await postJson('/api/campaign/auto-retry/cancel', {});
        } catch (err) {
            result = { ok: false, status: 0, data: { error: 'The request could not be sent. Nothing was changed; the automatic retry may still happen.' } };
        } finally {
            autoRetryCancelInFlight = false;
        }
        if (result.ok) {
            // Report only the server's explicit outcome; never infer a cancel from an empty pending field.
            const outcome = result.data && result.data.auto_retry_cancel;
            if (message) {
                if (!outcome || outcome.cancelled !== true) {
                    message.textContent = 'The automatic retry had already started or finished before the cancel; check the campaign state.';
                } else if (outcome.reason === 'cancel_requested') {
                    message.textContent = 'Cancel requested; the retry will stop at its next step.';
                } else if (outcome.reason !== 'cancelled') {
                    message.textContent = 'The automatic retry had already started or finished before the cancel; check the campaign state.';
                } else {
                    message.textContent = 'The automatic retry was cancelled. The campaign stays paused until you decide what to do.';
                }
            }
            if (result.data && result.data.state != null) renderAnswer(result.data);
            else await refreshStatus();
        } else {
            if (message) message.textContent = (result.data && result.data.error) || 'The cancel request was refused, so nothing was changed.';
            reportRefusal('Cancel automatic retry', result, 'The cancel request was refused.');
            if (lastBarStatus) renderAutoRetry(lastBarStatus);
        }
        return result;
    }

    async function pauseAfterPair() {
        barMessage('');
        const result = await postJson('/api/campaign/pause-after-pair', {});
        if (!result.ok) {
            barMessage(result.data.error || 'The pause request was refused, so the campaign will not pause after this pair.');
            reportRefusal('Pause after this pair', result, 'The pause request was refused.');
        } else {
            renderAnswer(result.data);
        }
        return result;
    }

    async function cancelPauseAfterPair() {
        const result = await postJson('/api/campaign/pause-after-pair/cancel', {});
        if (result.ok) renderAnswer(result.data);
        else {
            barMessage((result.data && result.data.error) || 'The cancel was refused, so the campaign still pauses when this pair ends.');
            reportRefusal('Cancel pause after this pair', result, 'The cancel was refused.');
        }
        return result;
    }

    // One button: request the pause, or cancel the pending one (what the server last said).
    async function togglePauseAfterPair() {
        if (pauseInFlight) return null;
        pauseInFlight = true;
        try {
            const pending = Boolean(lastBarStatus && lastBarStatus.pause_after_pair_requested === true);
            return await (pending ? cancelPauseAfterPair() : pauseAfterPair());
        } finally {
            pauseInFlight = false;
            if (lastBarStatus) renderPause(lastBarStatus);
        }
    }

    // An ended or complete campaign: one plain line instead of the last Run's
    // progress, verdict and recovery text (which describe a campaign that is over).
    function finishedText(status) {
        if (stateOf(status) === MAIN_ENDED_STATE) return mainFinishedText(status);
        const total = Number(status && status.run_count);
        const done = Number(status && status.completed_runs);
        const head = stateOf(status) === 'ended' ? 'Campaign ended' : 'Campaign complete';
        if (Number.isFinite(total) && total > 0 && Number.isFinite(done)) {
            return `${head}; ${Math.min(done, total)} of ${total} Run${total === 1 ? '' : 's'} recorded.`;
        }
        return `${head}.`;
    }

    // Option 1 (pm302): one status line, the same shape for Main and TV, each fact said once.
    // No "No boundary scan yet." beside a stop or its reason; the server's reason is left out
    // while the operator pause note or the failed-pair box already says it; no Main-only
    // "Next:" or "accepted automatically" line (the box above and Resume carry the next action).
    function operatorNoteShown(status) {
        if (stateOf(status) !== 'paused') return false;
        return OPERATOR_PAUSE_CODES.includes(status.pause_reason_code) || status.pause_reason_code === 'operator_stopped_run';
    }
    // Item 6b (pre-freeze polish): a paused campaign must not look idle. One bold line says why it
    // stopped (the server's human_pause_reason, else its code in words) and what to do next
    // (next_action in the existing plain-language texts, else Resume), and names any set-aside pairs.
    function haltLineText(status) {
        if (!status || !isPausedState(status) || isFinishedState(status)) return '';
        const code = String(status.pause_reason_code || '');
        let reason = status.human_pause_reason ? stopPauseText(String(status.human_pause_reason)) : '';
        if (!reason && OPERATOR_PAUSE_CODES.includes(code)) reason = 'you paused it with Pause after this pair.';
        if (!reason) reason = code ? `${code.replaceAll('_', ' ')}.` : 'no reason was recorded.';
        if (!/[.!?]$/.test(reason)) reason += '.';
        const next = status.next_action ? nextActionText(status.next_action) : 'press Resume in the pre-run checks area above.';
        const nextWords = /[.!?]$/.test(next) ? next : `${next}.`;
        const aside = statusSetAsideSlots(status);
        const asideWords = aside.length ? ` Set aside, recorded again at Resume: ${slotRangesText(aside)}.` : '';
        return `Campaign paused, nothing is recording: ${reason} Next: ${nextWords}${asideWords}`;
    }

    function renderHaltLine(status) {
        const node = el('preRunCampaignHaltLine');
        if (!node) return;
        const text = haltLineText(status);
        if (node.textContent !== text) node.textContent = text;
        node.hidden = !text;
    }

    function statusLineText(status) {
        const stopped = /paused|restart_recovery|failed_internal/.test(String(status.state || ''));
        // SH1: a paused campaign's reason is said once, in the pause explanation at Resume.
        const reasonShownElsewhere = operatorNoteShown(status) || pairRecoveryView(status).show || isPausedState(status);
        const reason = status.human_pause_reason && !reasonShownElsewhere ? String(status.human_pause_reason) : '';
        const verdict = status.last_boundary_verdict;
        const scan = verdict || !(stopped || reason) ? verdictText(verdict) : '';
        return [scan, reason].filter(Boolean).join(' ');
    }

    // ---- freshness (P9): when did the panel last hear from the server? ----
    // VisiblePoll stops polling in a hidden tab, so a tab brought back to the
    // front can show an old picture for a moment; after about 15 s without a
    // fresh status the panel says so.
    const STALE_AFTER_MS = 15000;
    const STALE_NOTICE_TEXT = 'The campaign status shown was last updated more than 15 seconds ago, so it may be out of date.';
    let lastFreshAt = null;

    function nowMs() { return (root.Date || Date).now(); }

    function clockText(ms) {
        const d = new Date(ms);
        const two = n => String(n).padStart(2, '0');
        return `${two(d.getHours())}:${two(d.getMinutes())}:${two(d.getSeconds())}`;
    }

    function isStale() {
        return lastFreshAt !== null && nowMs() - lastFreshAt > STALE_AFTER_MS;
    }

    function renderFreshness() {
        const node = el('preRunCampaignUpdated');
        if (!node) return;
        if (lastFreshAt === null) {
            node.hidden = true;
            const quiet = el('preRunCampaignStaleNotice');
            if (quiet && quiet.textContent) quiet.textContent = '';
            return;
        }
        const stale = isStale();
        const text = stale
            ? `Status last updated ${clockText(lastFreshAt)}. That is more than 15 seconds ago, so what is shown may be out of date. Keep this tab in front or reload the page before you press anything.`
            : `Status last updated ${clockText(lastFreshAt)}.`;
        // The time changes on every poll: update the one text node in place
        // (no node is added or removed, so nothing in the panel is rebuilt).
        if (node.childNodes.length === 1 && node.firstChild.nodeType === 3) {
            if (node.firstChild.data !== text) node.firstChild.data = text;
        } else if (node.textContent !== text) {
            node.textContent = text;
        }
        node.hidden = false;
        if (stale) node.dataset.stale = 'true';
        else delete node.dataset.stale;
        // Screen readers hear only the change INTO "out of date" (the clock line
        // itself is not a live region: it changes on every poll).
        const notice = el('preRunCampaignStaleNotice');
        if (notice) {
            const said = stale ? STALE_NOTICE_TEXT : '';
            if (notice.textContent !== said) notice.textContent = said;
        }
        const box = el('preRunCampaignControls');
        if (box) {
            if (stale) box.dataset.stale = 'true';
            else delete box.dataset.stale;
        }
        // The bar's retry countdown moves with this 2 s text timer (no extra request).
        if (lastBarStatus && isWaitingRetry(lastBarStatus)) renderCampaignBar(lastBarStatus, null);
        else renderBarStale();
    }

    function renderStatus(status) {
        const progress = el('preRunCampaignProgress');
        const verdict = el('preRunCampaignVerdict');
        const endBtn = el('preRunCampaignEnd');
        if (!status) return;
        lastStatus = status;
        lastFreshAt = nowMs();
        // S1 (T-457): say what was shown, so a view held back while a campaign records
        // (the Main readiness card) can read once when it stops. Announces only.
        if (root.document && typeof root.CustomEvent === 'function') {
            root.document.dispatchEvent(new root.CustomEvent('pre-run-campaign-status', { detail: { running: isRunningState(status) } }));
        }
        renderFreshness();
        syncControls();
        renderHaltLine(status);
        renderPairRecovery(status);
        // The ONE Stop (TV and Main), POST /api/campaign/stop-run, sits in the campaign bar:
        // "Stop this Run now" while a Run records (disabled "Stopping…" while a Stop is under
        // way); while waiting to retry it cancels the retry and releases the board (pm341).
        // B1: only while this status is the bar's (the server's active) campaign; renderCampaignBar
        // also draws the bar's Pause and Cancel retry.
        if (feedsBar(status)) renderCampaignBar(status, isRunningState(status) ? lastConductor : null);
        const finished = isFinishedState(status);
        if (progress) {
            const label = rerecordCurrentLabel(status) || status.run_label || '';
            const state = status.state ? ` (${String(status.state).replaceAll('_', ' ')})` : '';
            const short = shortCampaignId(status);
            const campaign = short && isActiveCampaign(status) ? ` \u00b7 campaign ${short}` : '';
            progress.textContent = finished ? finishedText(status) : (label ? `${label}${state}${campaign}` : '');
        }
        if (verdict && finished) {
            verdict.textContent = '';
            verdict.hidden = true;
        } else if (verdict) {
            verdict.hidden = false;
            verdict.textContent = statusLineText(status);
        }
        if (endBtn) {
            const offered = endOffered(status);
            endBtn.hidden = !offered;
            endBtn.disabled = endInFlight || endHeld;
            // pm623 lane D: an End banner left from an earlier press (done, or not sent) goes once a
            // campaign is running or a new one has started; a working banner stays until its outcome.
            const kind = endBannerKind();
            if (kind && kind !== 'working' && !endInFlight && !endPoll && isActiveCampaign(status) && !offered) showEndBanner('');
            // Main: one plain sentence on what End does to the collection.
            const endNote = el('preRunCampaignEndNote');
            if (endNote) endNote.hidden = !(offered && isMainStatus(status));
        }
        notifyStatus(status);
    }

    async function postJson(endpoint, body) {
        const response = await root.fetch(endpoint, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(body),
        });
        let data = {};
        try { data = await response.json(); } catch (err) { data = {}; }
        return { ok: response.ok, status: response.status, data };
    }

    // One read of the server's campaign status; null when it cannot be read.
    async function fetchStatus(purpose) {
        try {
            const response = await root.fetch(`/api/campaign/status?purpose=${encodeURIComponent(purpose)}`);
            if (!response.ok) return null;
            return await response.json();
        } catch (err) {
            return null;
        }
    }

    // the read a Start / Stop / Release press makes is bounded (10 s, #886: cold reads of a busy
    // server measured 3.3 s, 7.8 s and 2.4 s, so the former 3 s refused good presses) a hung server
    // answers null here instead of holding the press.
    const STATUS_READ_DEFAULT_MS = 10000;
    let STATUS_READ_TIMEOUT_MS = STATUS_READ_DEFAULT_MS;
    // pm623 lane D (3): End only waits longer for its status read (5 x the bound, about 15 s). End is
    // terminal, not an emergency control, so a slower answer with the banner saying "checking" is better
    // than a silent "Not sent"; a retry of a 3 s read would fail the same way while the server is busy
    // (12 Dec: its loop was held 33 s). Start and Stop keep the short bound.
    const END_STATUS_READ_FACTOR = 5;
    const END_STATUS_READ_CAP_MS = 15000;
    // The one bound End uses for its pre-read (both the press and the poll), the same constant as above.
    function endStatusReadMs() {
        return Math.min(STATUS_READ_TIMEOUT_MS * END_STATUS_READ_FACTOR, Math.max(STATUS_READ_TIMEOUT_MS, END_STATUS_READ_CAP_MS));
    }

    async function fetchStatusBounded(purpose, boundMs) {
        const controller = typeof root.AbortController === 'function' ? new root.AbortController() : null;
        let timer = null;
        const timeout = new Promise(resolve => {
            timer = root.setTimeout(() => {
                if (controller) controller.abort();
                resolve(null);
            }, boundMs || STATUS_READ_TIMEOUT_MS);
        });
        const read = (async () => {
            try {
                const url = `/api/campaign/status?purpose=${encodeURIComponent(purpose)}`;
                const response = controller ? await root.fetch(url, { signal: controller.signal }) : await root.fetch(url);
                if (!response.ok) return null;
                return await response.json();
            } catch (err) {
                return null;
            }
        })();
        try {
            return await Promise.race([read, timeout]);
        } finally {
            root.clearTimeout(timer);
        }
    }

    // One press of Start, Stop or End at a time (a double-click sends once).
    let startInFlight = false;
    let stopInFlight = false;
    let endInFlight = false;
    const CHECKING_TEXT = 'Checking which campaign is running…';
    const STOP_LABEL = 'Stop this Run now';

    function setStopBusy(busy) {
        const stop = el('preRunCampaignStop');
        if (stop) stop.disabled = busy || STOP_PENDING_STATES.includes(stateOf(lastBarStatus));
    }

    // B1: every poll reads the server's active campaign for the bar (no purpose given), then,
    // on a page with a campaign purpose, that purpose's status for the Campaign-page panel.
    // pm363: when the bar's answer already is for this page's purpose, the server builds the
    // same body for both (routes_campaign.py campaign_status), so it is not asked twice.
    async function refreshStatus() {
        const purpose = currentPurpose();
        const bar = await refreshBarOnly();
        if (!isCampaignPurpose(purpose)) return bar;
        const status = purposeOf(bar) === purpose ? bar : await fetchStatus(purpose);
        // A fresh status read releases an End that was never answered, except while the End poll
        // (pm623 lane D) is still deciding from its own purpose's status whether the End went through.
        if (status && !endPoll) endHeld = false;
        if (status && isRunningState(status) && !(bar && isRunningState(bar))) lastConductor = await fetchConductor();
        if (status) renderStatus(status);
        return status;
    }

    // Q10: the bar shows on every page while a campaign is active, whatever purpose this page
    // holds: the server's active campaign is read (no purpose given) and drawn in the bar, with
    // its Stop, Pause and Cancel retry. An unreadable status leaves the bar as it was, marked stale.
    async function refreshBarOnly() {
        let status = null;
        try {
            const response = await root.fetch('/api/campaign/status');
            status = response.ok ? await response.json() : null;
        } catch (err) {
            status = null;
        }
        if (!status) { renderBarStale(); return null; }
        lastFreshAt = nowMs();
        barReadAt = lastFreshAt;
        noteStopProgress(status.stop_progress);
        lastConductor = isRunningState(status) ? await fetchConductor() : null;
        renderCampaignBar(status, lastConductor);
        return status;
    }

    // P9: Start and Stop re-read the server first. The press is refused, with
    // nothing sent, when the campaign (its state or its id) is not the one this
    // page showed when the button was pressed -- for example a tab left open
    // on an earlier campaign. The server checks the id again (409).
    function sameCampaign(seen, fresh) {
        return stateOf(seen) === stateOf(fresh) && campaignIdOf(seen) === campaignIdOf(fresh);
    }

    const CHANGED_TEXT_START = 'The campaign changed since this page last showed it (for example in another tab or window). Nothing was started. The status above is now up to date: check it, then press again if you still want to start a new collection.';
    const CHANGED_TEXT_STOP = 'The campaign changed since this page last showed it (for example in another tab or window). Nothing was stopped. The status above is now up to date: check which campaign and Run are shown, then press Stop again if you still want to.';
    const UNREAD_TEXT_START = 'The page could not read the campaign status from the server, so nothing was started. The server may be busy or not answering. Press the button again in a few seconds.';
    const UNREAD_TEXT_END = 'The page could not read the campaign status from the server, so nothing was ended. The server can be busy for a minute or so after the card import or the analysis: wait about a minute, check the status above, then press End once.';
    const CHANGED_TEXT_END = 'The campaign changed since this page last showed it (for example in another tab or window). Nothing was ended. The status above is now up to date: check it, then press again if you still want to end it.';
    const RUN_MOVED_TEXT_STOP = 'The campaign moved on to another Run while the question was open. Nothing was stopped. Check the Run shown above, then press Stop again if you still want to.';
    const RUN_MOVED_SINCE_SHOWN_TEXT_STOP = 'The campaign moved on to another Run since this page last showed it. Nothing was stopped. Check the Run shown above, then press Stop again if you still want to.';
    // P9 last fix round: what the operator sees once Stop or End has been sent.
    const STOP_SENT_TEXT = 'Stop sent; waiting for the server to confirm…';
    const STOP_SLOW_NOTE = ' The server has not answered yet: it waits for the Run to end and for the headset to be put back to its normal settings, which can take a little while.';
    const STOP_UNREACHED_TEXT = 'The page could not reach the server, so it cannot tell whether the Stop arrived. Check the status above; if the Run is still going, press Stop again.';
    const END_UNREACHED_TEXT = 'The page could not reach the server, so it cannot tell whether the campaign was ended. Reload the page and check the campaign status before you press End again.';
    const END_IGNORED_TEXT = 'End campaign is already being checked or sent. Wait for its answer before you press it again.';
    let STOP_WAIT_NOTE_MS = 10000;
    // The Stop request answers only when the whole Stop is done (over a minute when the
    // board's radio has to be reset). The server says meanwhile that it accepted it and
    // which step it has reached: status.stop_progress (every page) and the
    // campaign_stop_progress message (eeg/stop_progress.py).
    const STOP_ACCEPTED_TEXT = 'Stop accepted by the server. The step it has reached is shown above and updates by itself; there is no need to press Stop again.';
    let STOP_FOLLOW_MS = 1000;
    // A status read that lacks the record (a shared answer built just before the Stop was
    // accepted) does not forget one seen this recently.
    const STOP_PROGRESS_KEEP_MS = 5000;
    // A frame timeout the headset reports within its own 1 s stoppage threshold of the Stop
    // began before the Stop (static/vr_refresh.js callback_stopped), so it stays a fault.
    const FRAME_TIMEOUT_THRESHOLD_MS = 1000;
    // After the Stop finished: the headset reports every 0.5 s with a 1 s threshold.
    const STOP_AFTERMATH_MS = 10000;
    let lastStopProgress = null;
    let lastStopProgressAt = 0;

    function noteStopProgress(progress) {
        if (progress && typeof progress === 'object') {
            lastStopProgress = progress;
            lastStopProgressAt = nowMs();
        } else if (lastStopProgress && nowMs() - lastStopProgressAt > STOP_PROGRESS_KEEP_MS) {
            lastStopProgress = null;
        }
    }

    function noteStopBroadcast(progress) {
        noteStopProgress(progress);
        return refreshBarOnly();
    }

    // True only when the Stop the operator pressed explains this epoch's retained-window
    // failure: the frame timeout is the only reason, on the stopped Run, first seen after
    // the Stop. Anything else is shown as a failure. Display only; the record is unchanged.
    function stopExplainsFrameTimeout(result) {
        const stop = lastStopProgress;
        const reasons = (result && result.invalidation_reasons) || [];
        if (!stop || !stop.run_id || stop.run_id !== result.run_id) return false;
        if (reasons.length !== 1 || reasons[0] !== 'callback_stream_timeout') return false;
        const failedAt = Date.parse(result.first_failure_time);
        const askedAt = Date.parse(stop.requested_at);
        if (!Number.isFinite(failedAt) || !Number.isFinite(askedAt)) return false;
        if (failedAt - askedAt < FRAME_TIMEOUT_THRESHOLD_MS) return false;
        if (stop.active) return true;
        const doneAt = Date.parse(stop.finished_at);
        return Number.isFinite(doneAt) && failedAt - doneAt <= STOP_AFTERMATH_MS;
    }

    function acceptedStop(campaignId) {
        const stop = lastStopProgress;
        return stop && stop.active && stop.campaign_id === campaignId ? stop : null;
    }

    function stopWorkingText(stop) {
        const seconds = Math.round(Number(stop.elapsed_s));
        const since = Number.isFinite(seconds) && seconds > 0 ? ` ${seconds} s ago` : '';
        return `Stop accepted${since} and still in progress. Now: ${stop.text} There is no need to press Stop again.`;
    }

    // While the Stop request is unanswered: read the status and keep the bar's message true.
    function followStop(campaignId) {
        let released = false;
        let shown = null;
        let reading = false;
        let timer = null;
        const ours = () => [STOP_SENT_TEXT, STOP_SENT_TEXT + STOP_SLOW_NOTE, NO_ANSWER_STOP_TEXT, shown].includes(barMessageText());
        const show = () => {
            const stop = acceptedStop(campaignId);
            if (!stop || !ours()) return;
            shown = released ? stopWorkingText(stop) : STOP_ACCEPTED_TEXT;
            barMessage(shown);
        };
        const end = () => { if (timer !== null) root.clearInterval(timer); timer = null; };
        timer = root.setInterval(async () => {
            if (reading) return;
            reading = true;
            try {
                await refreshBarOnly();
                if (timer === null) return;
                show();
                if (released && !acceptedStop(campaignId)) {
                    const done = lastStopProgress;
                    if (done && done.campaign_id === campaignId && ours()) { shown = done.text; barMessage(shown); }
                    end();
                }
            } finally {
                reading = false;
            }
        }, STOP_FOLLOW_MS);
        return {
            end,
            // The press is released with no answer: true when the server did accept the Stop
            // (the following goes on); false when nothing says it arrived.
            release() {
                released = true;
                const stop = acceptedStop(campaignId);
                if (!stop) { end(); return false; }
                shown = stopWorkingText(stop);
                barMessage(shown);
                return true;
            },
            text: () => shown,
        };
    }

    // Final review ui: a Stop or End request that is accepted but never
    // answered releases the press after this long (the request is not
    // cancelled; a late answer is shown only if nothing newer happened).
    let NO_ANSWER_RELEASE_MS = 45000;
    const NO_ANSWER_STOP_TEXT = 'The server has not answered the Stop for 45 s. Check the status above; if the Run is still going, press Stop again or reload the page.';
    const END_HELD_TEXT = 'End campaign stays locked until the page has read the campaign status again, because the last End was not answered. Reload the page, or wait for the status above to update, and check it before you press End again.';
    let stopPressSeq = 0;
    let endHeld = false;

    // pm623 lane D: the End banner (#preRunCampaignEndBanner, next to End). It says End is working from
    // the press until the answer, says plainly when End was NOT sent and why, and, when the server does
    // not answer within the release limit, keeps saying End is working while the page reads the campaign
    // status every few seconds to see whether the campaign ended (End stays locked meanwhile).
    const END_WORKING_CHECK_TEXT = 'End campaign is working: checking the campaign status with the server. Do not press End again.';
    const END_WORKING_SENT_TEXT = 'End campaign is working: the server is ending the campaign and saving its records. This can take a minute or more. Do not press End again.';
    const END_POLLING_TEXT = 'End campaign is still working: the server has not answered after 45 s, so the page is reading the campaign status every few seconds to see whether the campaign has ended. Do not press End again and do not reload.';
    const END_POLL_UNREAD_TEXT = 'End campaign was sent but not answered, and the page could not read the campaign status for 5 minutes, so it cannot tell whether the campaign was ended. End stays locked. Reload the page and check the campaign status before you press End again.';
    const END_DONE_TEXT = 'End campaign is done: the campaign has ended. Everything recorded is kept.';
    const END_NOT_ENDED_TEXT = 'The server has not answered End campaign, and the campaign status shows the campaign has NOT ended. Check the status above first; press End again only if you still want to end it.';
    const END_CHANGED_TEXT = 'The server has not answered End campaign, and the campaign status now shows something else (another campaign, or this one no longer waiting to be ended). Check the status above before you do anything else.';
    let END_POLL_MS = 3000;
    let END_POLL_LIMIT_MS = 300000;
    // The End press waiting for its outcome from the status: { seq, purpose, campaignId, startedAt,
    // notEnded } while the poll runs, else null.
    let endPoll = null;
    let endPressSeq = 0;

    function showEndBanner(text, kind) {
        const banner = el('preRunCampaignEndBanner');
        if (!banner) return;
        banner.textContent = text || '';
        banner.hidden = !text;
        banner.dataset.kind = text ? (kind || 'working') : '';
        // the existing bold red line style (pre-run halt line) for a refusal or a failure
        banner.classList.toggle('pre-run-failure-line', !!text && kind === 'refused');
    }
    function endBannerKind() {
        const banner = el('preRunCampaignEndBanner');
        return banner && !banner.hidden ? banner.dataset.kind || '' : '';
    }

    // What a status read says about an End that was sent but not answered (pure; exported for tests):
    // 'unread' (no status), 'ended' (the same campaign, now finished and not offering End),
    // 'not_ended' (the same campaign, still offering End), 'changed' (anything else).
    function endOutcomeFromStatus(fresh, campaignId) {
        if (!fresh) return 'unread';
        if (campaignIdOf(fresh) !== campaignId) return 'changed';
        if (endOffered(fresh)) return 'not_ended';
        return isFinishedState(fresh) ? 'ended' : 'changed';
    }

    function settleEndPoll(poll, outcome, fresh) {
        if (endPoll !== poll) return;
        endPoll = null;
        poll.settled = outcome;
        if (outcome === 'gave_up') {
            // still unknown: End stays locked until a fresh status read (as before pm623)
            showEndBanner(END_POLL_UNREAD_TEXT, 'refused');
            consoleReport({ step: 'End campaign', reason: END_POLL_UNREAD_TEXT });
            notifyStatus(lastStatus);
            return;
        }
        endHeld = false;
        if (fresh) renderStatus(fresh);
        const text = outcome === 'ended' ? END_DONE_TEXT : outcome === 'not_ended' ? END_NOT_ENDED_TEXT : END_CHANGED_TEXT;
        showEndBanner(text, outcome === 'ended' ? 'done' : 'refused');
        consoleReport({ step: 'End campaign', level: outcome === 'ended' ? 'success' : undefined, reason: `No answer to End; status read: ${text}` });
        const endBtn = el('preRunCampaignEnd');
        if (endBtn) endBtn.disabled = endInFlight;
        notifyStatus(lastStatus);
    }

    // One bounded status read of the End's own purpose every END_POLL_MS, until the status decides or
    // END_POLL_LIMIT_MS has passed. "Not ended" must be read twice in a row before End is offered again,
    // so one read taken just before the server records the End does not re-open it.
    function scheduleEndPoll(poll) {
        root.setTimeout(async () => {
            if (endPoll !== poll) return;
            const fresh = await fetchStatusBounded(poll.purpose, endStatusReadMs());
            if (endPoll !== poll) return;
            const outcome = endOutcomeFromStatus(fresh, poll.campaignId);
            poll.notEnded = outcome === 'not_ended' ? poll.notEnded + 1 : 0;
            if (outcome === 'ended' || outcome === 'changed' || poll.notEnded >= 2) return settleEndPoll(poll, outcome, fresh);
            if (nowMs() - poll.startedAt >= END_POLL_LIMIT_MS) return settleEndPoll(poll, 'gave_up', null);
            scheduleEndPoll(poll);
        }, END_POLL_MS);
    }

    // Races a request against the release limit: {kind: 'answer', result},
    // {kind: 'error', err} or {kind: 'timeout', late} (late settles like the first two).
    function withRelease(request) {
        const settled = request.then(result => ({ kind: 'answer', result }), err => ({ kind: 'error', err }));
        let timer = null;
        const limit = new Promise(resolve => { timer = root.setTimeout(() => resolve({ kind: 'timeout' }), NO_ANSWER_RELEASE_MS); });
        return Promise.race([settled, limit]).then(out => {
            root.clearTimeout(timer);
            return out.kind === 'timeout' ? { kind: 'timeout', late: settled } : out;
        });
    }

    function stopFailedText(status) {
        return `The server could not carry out the Stop (error ${status}), so the Run may still be going. Check the status above; if the Run is still going, press Stop again.`;
    }

    function endFailedText(status) {
        return `The server could not end the campaign (error ${status}). Reload the page and check the campaign status before you press End again.`;
    }

    // The server's own refusals (409) are written for the operator; any other
    // failure is said in plain words with its number only.
    function failureText(result, fallback) {
        const data = (result && result.data) || {};
        return result && result.status === 409 && data.error ? String(data.error) : fallback(result ? result.status : 0);
    }

    // Hardware session 7: Start / End / Stop refusals also go to the
    // Pre-run page console (pre_run_console.js -> the app's standard log).
    function consoleReport(entry) {
        if (root.PreRunConsole) root.PreRunConsole.report(entry);
    }

    function reportRefusal(step, result, fallback) {
        const data = (result && result.data) || {};
        consoleReport({
            step,
            httpStatus: result ? result.status : null,
            reason: `Refused — ${data.error || data.reason_code || fallback}`,
            extra: [data.error && data.reason_code ? `reason code: ${data.reason_code}` : ''],
        });
    }

    // before Start sends anything, the page re-reads the server and
    // refuses if Pre-run is not complete or the purpose was changed on
    // another screen since this page showed it.
    async function guardStart() {
        const message = el('preRunCampaignMessage');
        const shared = root.PreRunSharedState;
        if (!shared) return { ok: true };
        const check = await shared.confirmPurposeUnchanged();
        if (!check.ok) return { ok: false, message: check.message };
        if (shared.gateComplete() !== true) return { ok: false, message: shared.gateReasonText() };
        return { ok: true, purpose: check.purpose };
    }

    function startRefused(text) {
        const message = el('preRunCampaignMessage');
        if (message) message.textContent = text;
        consoleReport({ step: 'Start', reason: `Not sent — ${text}` });
        return null;
    }

    async function startCampaign() {
        if (startInFlight) return null;
        startInFlight = true;
        applyStartLock(lastStatus);
        const message = el('preRunCampaignMessage');
        if (message) message.textContent = CHECKING_TEXT;
        try {
            return await startPress();
        } finally {
            startInFlight = false;
            applyStartLock(lastStatus);
        }
    }

    async function startPress() {
        const message = el('preRunCampaignMessage');
        const seen = lastStatus; // what the operator was looking at when pressing Start
        // the count the operator typed, read before any status refresh below can redraw the box
        const typedCount = el('preRunCampaignRunCount')?.value;
        const guard = await guardStart();
        if (!guard.ok) {
            if (message) message.textContent = guard.message;
            consoleReport({ step: 'Start', reason: `Not sent — ${guard.message}` });
            return null;
        }
        const purpose = guard.purpose || currentPurpose();
        // Start fails closed: a status that cannot be read starts nothing.
        const fresh = await fetchStatusBounded(purpose);
        if (!fresh) return startRefused(UNREAD_TEXT_START);
        // pm224: never send a TV campaign Start while TV mode is off (the server refuses it too).
        if (purpose === 'hardware_system_test' && tvModeOff(fresh)) {
            renderStatus(fresh);
            return startRefused(startButtonView(fresh).note || TV_OFF_START_NOTE);
        }
        if (seen && !sameCampaign(seen, fresh)) {
            renderStatus(fresh);
            return startRefused(CHANGED_TEXT_START);
        }
        renderStatus(fresh);
        const rerecord = mainRerecordOffered(fresh);
        if (isActiveCampaign(fresh) && !rerecord) return startRefused(startButtonView(fresh).note);
        if (rerecord && sdSetAsideBlocksStart(fresh)) return startRefused(REREC_SD_FIRST_TEXT);
        const parsed = parseRunCount(purpose, typedCount);
        if (!parsed.ok) {
            if (message) message.textContent = parsed.message;
            consoleReport({ step: 'Start', reason: `Not sent — ${parsed.message}` });
            return null;
        }
        // P24 (U-02): one question before anything is sent. Cancel starts nothing.
        const shared = root.PreRunSharedState;
        const sources = shared && typeof shared.deviceSources === 'function' ? shared.deviceSources() : {};
        if (rerecord) {
            if (!askConfirm(rerecordConfirmText(fresh, sources))) return startRefused(START_CANCELLED_TEXT);
        } else if (!askConfirm(startConfirmText(purpose, parsed.value, sources))) return startRefused(START_CANCELLED_TEXT);
        if (message) message.textContent = '';
        // The id of the campaign this page showed (null for none): the server
        // refuses the Start if that is no longer the current one.
        const body = { purpose, run_count: parsed.value, campaign_id: campaignIdOf(fresh) };
        let result;
        try {
            result = await postJson('/api/campaign/start', body);
        } catch (err) {
            consoleReport({ step: 'Start', reason: `Could not reach the server (${err && err.message}).` });
            throw err;
        }
        // a complete campaign still waiting for card files is closed by this Start. The server
        // answers with the warning (nothing changed); one more question, then the same Start is sent.
        if (!result.ok && result.data && result.data.reason_code === 'campaign_close_needs_confirmation') {
            if (!askConfirm(closeCampaignConfirmText(result.data))) return startRefused(START_CANCELLED_TEXT);
            try {
                result = await postJson('/api/campaign/start', { ...body, confirm_closes_campaign: true });
            } catch (err) {
                consoleReport({ step: 'Start', reason: `Could not reach the server (${err && err.message}).` });
                throw err;
            }
        }
        if (!result.ok) {
            if (message) {
                // A2: the server's own words (cause and next step); never a bare code.
                const checksFailed = !!(result.data && result.data.pre_run_checks);
                message.textContent = result.data.error
                    || (checksFailed ? 'The campaign was not started: a pre-run check failed. Fix the failed check shown above, then press Start again.'
                        : `The campaign was not started (the server answered ${result.status} without a reason). Check the status above, then press Start again.`);
            }
            reportRefusal('Start', result, 'The campaign could not be started.');
            // Phase 7 step (b): a Start refused by its own pre-run checks shows each
            // check's result in the pre-run checks area (arm_control.js).
            if (result.data && result.data.pre_run_checks && typeof root.renderPreRunChecksResult === 'function') {
                root.renderPreRunChecksResult(result.data.pre_run_checks);
            }
            if (result.data.reason_code === 'campaign_changed_since_page_loaded') await refreshStatus();
            return result;
        }
        consoleReport({ step: 'Start', httpStatus: result.status, level: 'success', reason: `Campaign started (${purpose}, ${parsed.value} Run${parsed.value === 1 ? '' : 's'}).` });
        renderStatus(result.data);
        return result;
    }

    // End the campaign (no more Runs; completed Runs kept).
    // pm623 lane D (3): a press that sends nothing says so in the End banner, in bold red, with the reason
    // (it used to be one small line under the button, easy to miss).
    function endRefused(text) {
        const message = el('preRunCampaignMessage');
        if (message) message.textContent = '';
        showEndBanner(`Not sent — ${text}`, 'refused');
        consoleReport({ step: 'End campaign', reason: `Not sent — ${text}` });
        return null;
    }

    async function endCampaign(options) {
        const message = el('preRunCampaignMessage');
        if (endInFlight) {
            // Either End button (here, or "End this campaign and start a new one"
            // in the Arm area) pressed again while one press is in flight.
            if (message) message.textContent = END_IGNORED_TEXT;
            return null;
        }
        if (endHeld) {
            if (message) message.textContent = END_HELD_TEXT;
            return null;
        }
        endInFlight = true;
        endPressSeq += 1;
        const endBtn = el('preRunCampaignEnd');
        if (endBtn) endBtn.disabled = true;
        notifyStatus(lastStatus);
        if (message) message.textContent = '';
        showEndBanner(END_WORKING_CHECK_TEXT, 'working');
        try {
            return await endPress(options);
        } finally {
            endInFlight = false;
            if (endBtn) endBtn.disabled = endHeld;
            notifyStatus(lastStatus);
        }
    }

    function isEndInFlight() { return endInFlight || endHeld; }

    // End is terminal and NOT an emergency control, so it fails
    // closed: it re-reads the status and ends nothing unless it is still the
    // paused campaign this page showed; the server checks the id again (409).
    async function endPress(options) {
        const seen = lastStatus;
        const purpose = currentPurpose();
        const fresh = isCampaignPurpose(purpose) ? await fetchStatusBounded(purpose, endStatusReadMs()) : null;
        if (!fresh) return endRefused(UNREAD_TEXT_END);
        if (!seen || campaignIdOf(seen) !== campaignIdOf(fresh) || !endOffered(fresh)) {
            renderStatus(fresh);
            return endRefused(CHANGED_TEXT_END);
        }
        const startNew = !!(options && options.startNew);
        const main = isMainStatus(fresh);
        // D-156: the signer of the latest protocol signature, from the server; none = no End.
        const signer = main ? endSignerOf(fresh) : '';
        if (main && !signer) {
            renderStatus(fresh);
            return endRefused(String(fresh.end_signer_refusal || END_NO_SIGNER_TEXT));
        }
        if (!askConfirm(main ? mainEndConfirmText(fresh, signer) : endConfirmText(startNew))) {
            showEndBanner('');
            return null;
        }
        showEndBanner(END_WORKING_SENT_TEXT, 'working');
        // Main: the server ends it only with confirm: true (a stray request ends nothing).
        const endBody = { reason: 'operator_end', campaign_id: campaignIdOf(fresh) };
        if (main) {
            endBody.confirm = true;
            endBody.confirmed_in_end_dialog = true;
            const signatureId = fresh.end_signer && typeof fresh.end_signer === 'object' ? fresh.end_signer.signature_id : null;
            if (signatureId) endBody.signature_id = String(signatureId);
        }
        const out = await withRelease(postJson('/api/campaign/end', endBody));
        if (out.kind === 'timeout') {
            // pm623 lane D (2): End is final, so the press is released but End stays locked; the banner
            // keeps saying End is working while the page reads this purpose's status every few seconds and
            // decides from it: ended (done, released), not ended (End offered again, check first), or
            // something else (released, check first). A late answer settles it too.
            endHeld = true;
            const poll = { seq: endPressSeq, purpose, campaignId: campaignIdOf(fresh), startedAt: nowMs(), notEnded: 0, settled: null };
            endPoll = poll;
            showEndBanner(END_POLLING_TEXT, 'working');
            consoleReport({ step: 'End campaign', reason: `No answer from the server after ${Math.round(NO_ANSWER_RELEASE_MS / 1000)} s; reading the campaign status to see whether it ended.` });
            scheduleEndPoll(poll);
            out.late.then(late => {
                if (late.kind !== 'answer') return; // unreachable: the status reads decide
                if (endPoll === poll) {
                    endPoll = null;
                    poll.settled = 'answer';
                    endHeld = false;
                    handleEndAnswer(late.result);
                    const endBtn = el('preRunCampaignEnd');
                    if (endBtn) endBtn.disabled = endInFlight;
                    notifyStatus(lastStatus);
                } else if (poll.seq === endPressSeq && poll.settled !== 'ended' && late.result.ok) {
                    // the status said otherwise first, but the server has now answered that it ended
                    handleEndAnswer(late.result);
                    notifyStatus(lastStatus);
                }
            });
            return null;
        }
        if (out.kind === 'error') {
            // End is final: the operator must check before pressing again.
            showEndBanner(END_UNREACHED_TEXT, 'refused');
            consoleReport({ step: 'End campaign', reason: `Could not reach the server (${out.err && out.err.message}). ${END_UNREACHED_TEXT}` });
            return null;
        }
        return handleEndAnswer(out.result);
    }

    function handleEndAnswer(result) {
        const message = el('preRunCampaignMessage');
        if (message) message.textContent = '';
        if (!result.ok) {
            showEndBanner(failureText(result, endFailedText), 'refused');
            reportRefusal('End campaign', result, 'The campaign could not be ended.');
            if (result.data.reason_code === 'campaign_changed_since_page_loaded') refreshStatus();
        }
        if (result.ok) {
            showEndBanner(END_DONE_TEXT, 'done');
            renderStatus(result.data);
        }
        return result;
    }

    // Resume runs every pre-run check (POST /api/arm while paused); when they pass the campaign continues.
    function rearmAndResume() {
        if (isPausedState(lastStatus) && tvCampaignOff(lastStatus)) {
            const message = el('preRunCampaignMessage');
            if (message) message.textContent = TV_RESTART_TEXT;
            return null;
        }
        if (!askConfirm(rearmConfirmText(lastStatus))) return null;
        return typeof root.pressArm === 'function' ? root.pressArm() : null;
    }

    // "Stop this Run now". Names the campaign and the Run the Stop acts on
    // and says what happens next (P9). From the code: Stop ends the Run in progress
    // at once, gracefully; the attempt is kept on disk as aborted; the campaign
    // PAUSES (it does not end); Resume runs every pre-run check, then records the
    // Run again (the whole pair if it was a pair's second Run); it is never retried
    // automatically; End campaign is what ends it for good. `shownAt`: the time of
    // the last status, given when the page could not refresh it.
    // pm341: Stop while an automatic retry waits cancels the retry and releases the board; the
    // campaign stays paused (never ended).
    function stopWaitingConfirmText(status, shownAt) {
        const short = shortCampaignId(status);
        const head = `Stop the automatic retry of ${short ? `campaign ${short}` : 'this campaign'}${shownAt != null ? `, as shown at ${clockText(shownAt)}? The page could not refresh the status.` : '?'}`;
        return `${head}\n\n`
            + 'The automatic retry is cancelled, the EEG board is released at once and the headset is put back to its normal settings. '
            + 'The campaign stays PAUSED; it does not end. Everything recorded so far is kept. '
            + 'Afterwards press Connect both devices (Preparation step 2), then Resume. '
            + 'To keep the board streaming and only cancel the retry, press Cancel automatic retry instead.';
    }
    // E2: what the bar says once a Stop while waiting to retry is done.
    const STOP_WAITING_DONE_TEXT = 'The automatic retry was cancelled, the EEG board was released and the headset was put back to its normal settings. '
        + 'The campaign stays paused. ' + CONNECT_BEFORE_RESUME;

    function stopConfirmText(status, shownAt) {
        if (isWaitingRetry(status)) return stopWaitingConfirmText(status, shownAt);
        const run = rerecordCurrentLabel(status) ? `Re-recording Run ${status.rerecord_current.slot} (pair ${status.rerecord_current.pair_first}\u2013${status.rerecord_current.pair_last})` : (status && status.run_label) || 'the Run in progress';
        const short = shortCampaignId(status);
        const what = `${run} of ${short ? `campaign ${short}` : 'this campaign'}`;
        const head = shownAt != null
            ? `Stop ${what}, as shown at ${clockText(shownAt)}? The page could not refresh the status.`
            : `Stop ${what}?`;
        const end = status && status.purpose === 'main'
            ? ''
            : ' To end the campaign for good, press End campaign once it has paused.';
        return `${head}\n\n`
            + 'This stops the Run in progress right away. The campaign then PAUSES; it does not end. It is not retried automatically. '
            + 'The stopped Run is kept in the records as an aborted attempt (nothing is deleted), and is recorded again when you press Resume; '
            + 'if it was the second Run of a pair, both Runs of the pair are recorded again. '
            + 'Runs already completed are kept. If the Stop lands between two Runs, nothing is aborted; '
            + 'if that is between the first and the second Run of a pair, the first Run is set aside and both Runs are recorded again. '
            + 'Stop releases the EEG board at once and puts the headset back to its normal settings, so afterwards press Connect both devices (Preparation step 2), then Resume. '
            + 'To stop without losing a Run, use Pause after this pair instead.'
            + end;
    }

    // The after-text for a Stop whose saved server pause text is the bare code 'operator_abort'
    // (an older Main stop path); it is shown as this sentence.
    const STOP_PAUSE_TEXT = 'You stopped this Run with Stop this Run now. It was ended at once and is kept on disk as an aborted attempt; '
        + 'nothing was deleted. It will be recorded again (the whole pair, if it was the second Run of a pair). '
        + 'Stop released the EEG board and put the headset back to its normal settings: press Connect both devices (Preparation step 2), then Resume.';
    function stopPauseText(raw) {
        return raw === 'operator_abort' ? STOP_PAUSE_TEXT : raw;
    }
    function confirmStop(status) {
        return askConfirm(stopConfirmText(status));
    }

    function stopRefused(text) {
        barMessage(text);
        consoleReport({ step: 'Stop', reason: `Not sent — ${text}` });
        return null;
    }

    async function stopCampaign() {
        if (stopInFlight) return null;
        stopInFlight = true;
        stopPressSeq += 1;
        setStopBusy(true);
        barMessage(CHECKING_TEXT);
        try {
            return await stopPress();
        } finally {
            stopInFlight = false;
            setStopBusy(false);
        }
    }

    // Stop is the page's emergency control and must never become
    // impossible. A status read that fails or hangs does NOT block it: the
    // question then names the last-shown campaign and Run and when they were
    // shown, and OK sends that campaign's id (the server still refuses, 409, a
    // Stop naming a campaign that is not the current one). Only a POSITIVE
    // mismatch refuses: another campaign, not running, or another Run after
    // the question.
    // Stop is offered while a Run records and while an automatic retry waits (pm341).
    function stoppable(status) {
        return isRunInProgress(status) || isWaitingRetry(status);
    }

    async function stopPress() {
        const seen = lastBarStatus; // what the bar showed when Stop was pressed (B1: on every page)
        const seenAt = lastFreshAt;
        // B1: re-read with the shown campaign's own purpose, not this page's.
        const purpose = purposeOf(seen) || currentPurpose();
        if (!seen || !stoppable(seen)) return stopRefused(CHANGED_TEXT_STOP);
        const fresh = isCampaignPurpose(purpose) ? await fetchStatusBounded(purpose) : null;
        let target = seen;
        let shownAt = seenAt;
        if (fresh) {
            if (campaignIdOf(seen) !== campaignIdOf(fresh) || !stoppable(fresh) || isWaitingRetry(seen) !== isWaitingRetry(fresh)) {
                renderAnswer(fresh);
                return stopRefused(CHANGED_TEXT_STOP);
            }
            renderAnswer(fresh);
            target = fresh;
            shownAt = null;
        }
        // Plain wording (zero-code policy): says exactly what Stop does and
        // does not do, before it happens -- this is a control that can halt
        // an in-progress hardware Run, so the operator must know that going in.
        const acknowledged = typeof root.confirm === 'function' ? askConfirm(stopConfirmText(target, shownAt)) : false;
        if (!acknowledged) {
            barMessage('');
            return null;
        }
        // The question can stay open for a while: check once more, and refuse
        // only if the server positively shows another campaign or Run.
        const now = await fetchStatusBounded(purpose);
        if (now) {
            if (campaignIdOf(now) !== campaignIdOf(target) || !stoppable(now) || isWaitingRetry(now) !== isWaitingRetry(target)) {
                renderAnswer(now);
                return stopRefused(CHANGED_TEXT_STOP);
            }
            if (!isWaitingRetry(now) && (now.run_label || null) !== (target.run_label || null)) {
                renderAnswer(now);
                // The question named the last-shown Run when the first read failed.
                return stopRefused(shownAt != null ? RUN_MOVED_SINCE_SHOWN_TEXT_STOP : RUN_MOVED_TEXT_STOP);
            }
        }
        // The server waits for the Run to end and the headset to be restored:
        // legitimately some seconds. Say so, and say it again if it is slow.
        barMessage(STOP_SENT_TEXT);
        const slow = root.setTimeout(() => {
            if (barMessageText() === STOP_SENT_TEXT) barMessage(STOP_SENT_TEXT + STOP_SLOW_NOTE);
        }, STOP_WAIT_NOTE_MS);
        const seq = stopPressSeq;
        const waiting = isWaitingRetry(target);
        const follow = followStop(campaignIdOf(target));
        let out;
        try {
            out = await withRelease(postJson('/api/campaign/stop-run', { campaign_id: campaignIdOf(target) }));
        } catch (err) {
            follow.end();
            throw err;
        } finally {
            root.clearTimeout(slow);
        }
        if (out.kind === 'timeout') {
            // Release the press (Stop usable again); the request is not cancelled.
            const accepted = follow.release();
            if (!accepted) barMessage(NO_ANSWER_STOP_TEXT);
            consoleReport({ step: 'Stop', reason: accepted ? follow.text() : `No answer from the server. ${NO_ANSWER_STOP_TEXT}` });
            out.late.then(late => {
                follow.end();
                // Shown only if no newer Stop press happened and nothing replaced the message.
                if (seq !== stopPressSeq || stopInFlight) return;
                if (barMessageText() !== (follow.text() || NO_ANSWER_STOP_TEXT)) return;
                handleStopAnswer(late, waiting);
            });
            return null;
        }
        follow.end();
        return handleStopAnswer(out, waiting);
    }

    function handleStopAnswer(out, waiting) {
        if (out.kind === 'error') {
            // Stop stays usable (the press ends here): the operator presses again.
            barMessage(STOP_UNREACHED_TEXT);
            consoleReport({ step: 'Stop', reason: `Could not reach the server (${out.err && out.err.message}). ${STOP_UNREACHED_TEXT}` });
            return null;
        }
        const result = out.result;
        if (!result.ok) {
            barMessage(failureText(result, stopFailedText));
            reportRefusal('Stop', result, 'Stop was refused.');
            if (result.data.reason_code === 'campaign_changed_since_page_loaded') refreshStatus();
            return result;
        }
        barMessage(waiting ? STOP_WAITING_DONE_TEXT : '');
        if (result.data && result.data.stop_progress) noteStopProgress(result.data.stop_progress);
        renderAnswer(result.data);
        return result;
    }

    const api = {
        isRepeatPairStop, nextActionText, pairRecoveryView, pairRecoveryOffered, runPairRecoveryAction,
        PAIR_CONFLICT_TEXT, pairActionLabel, isNotValidKind,
        MAIN_RUN_COUNT, MIN_RUN_COUNT, MAX_RUN_COUNT,
        isCampaignPurpose, parseRunCount, syncControls, renderStatus,
        refreshStatus, startCampaign, endCampaign, rearmAndResume, stopCampaign, pauseAfterPair, cancelPauseAfterPair, togglePauseAfterPair, cancelAutoRetry,
        isPausedState, isRunningState, rearmBlockedText, __last: () => lastStatus, rearmConfirmText, endConfirmText, mainEndConfirmText,
        isActiveCampaign, isFinishedState, MAIN_DEFERRED_STATE, finishedText, startButtonView, stopConfirmText, stopPauseText, confirmStop, STALE_AFTER_MS,
        askConfirm, startConfirmText, tvCampaignOff, TV_RESTART_TEXT, TV_OFF_START_NOTE,
        renderFreshness, __fresh: () => lastFreshAt,
        // Tests only: shorten the bounded status read.
        __setStatusReadTimeout: ms => { STATUS_READ_TIMEOUT_MS = Number(ms) || STATUS_READ_DEFAULT_MS; },
        __setStopWaitNoteMs: ms => { STOP_WAIT_NOTE_MS = Number(ms) || 10000; },
        __setStopFollowMs: ms => { STOP_FOLLOW_MS = Number(ms) || 1000; },
        noteStopBroadcast, stopExplainsFrameTimeout,
        __setNoAnswerReleaseMs: ms => { NO_ANSWER_RELEASE_MS = Number(ms) || 45000; },
        __setEndPoll: (ms, limitMs) => { END_POLL_MS = Number(ms) || 3000; END_POLL_LIMIT_MS = Number(limitMs) || 300000; },
        isEndInFlight, endOutcomeFromStatus,
        // Option 1 (pm302)
        isRunInProgress, statusLineText, haltLineText, statusSetAsideSlots, slotRangesText, endOffered, mainRerecordOffered, eegBoardState, applyStartLock,
        // realign lane P: the campaign bar and the one pause explanation (SH1)
        campaignBarView, renderCampaignBar, isWaitingRetry, runPositionText, runStepText, pauseExplanation,
        boardHoldText, releaseBoardNow, openPauseExplanation, refreshBarOnly,
        releaseOffered, STOP_WAITING_DONE_TEXT, __lastBar: () => lastBarStatus,
    };
    root.PreRunCampaign = api;
    if (typeof module !== 'undefined' && module.exports) module.exports = api;

    if (root.document) {
        root.document.addEventListener('pre-run-purpose-changed', () => {
            syncControls();
            refreshStatus();
        });
        // pm224: the server's TV mode decides which campaign controls are offered.
        // E1: Release is hidden while a Resume press runs its checks (arm_control.js says when).
        root.document.addEventListener('arm-press-changed', () => { if (lastBarStatus) renderCampaignBar(lastBarStatus, lastConductor); });
        root.document.addEventListener('tv-mode-changed', () => { syncControls(); if (lastStatus) notifyStatus(lastStatus); });
        root.document.addEventListener('DOMContentLoaded', () => {
            // T-452: a Main count the operator typed is kept until the page reloads.
            ['input', 'change'].forEach(type => el('preRunCampaignRunCount')?.addEventListener(type, event => {
                if (currentPurpose() === 'main') event.target.dataset.mainCountEdited = 'true';
            }));
            el('preRunCampaignEnd')?.addEventListener('click', () => endCampaign());
            el('preRunCampaignStop')?.addEventListener('click', stopCampaign);
            el('preRunCampaignPause')?.addEventListener('click', togglePauseAfterPair);
            el('preRunCampaignAutoRetryCancel')?.addEventListener('click', cancelAutoRetry);
            el('campaignBarRelease')?.addEventListener('click', releaseBoardNow);
            el('campaignBarPauseLink')?.addEventListener('click', openPauseExplanation);
            el('preRunPairRecoveryAction')?.addEventListener('click', runPairRecoveryAction);
            syncControls();
        });
        // Q10 / guardian point 3: the campaign bar is on every page, so this one poll runs on every
        // page (only a hidden tab pauses it); without a campaign purpose it feeds the bar alone.
        const pollCampaign = () => refreshStatus();
        if (root.VisiblePoll) root.VisiblePoll.start(pollCampaign, 5000);
        else if (typeof root.setInterval === 'function') root.setInterval(pollCampaign, 5000);
        // P9: re-mark the "last updated" line as stale while no poll arrives
        // (text only, no request; it writes only when the text changes).
        // B2: a hidden tab writes nothing (the bar it also moves is not seen); the
        // visibilitychange line below re-renders at once when the tab comes back.
        if (typeof root.setInterval === 'function') {
            root.setInterval(() => { if (!(root.document && root.document.hidden)) renderFreshness(); }, 2000);
        }
        // A tab brought back to the front re-checks at once (timers may have
        // been slowed while it was hidden).
        root.document.addEventListener('visibilitychange', renderFreshness);
    }
})(typeof window !== 'undefined' ? window : globalThis);
