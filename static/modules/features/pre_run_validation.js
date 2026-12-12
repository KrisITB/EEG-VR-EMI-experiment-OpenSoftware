(function preRunValidationModule() {
    'use strict';

    // Plain-language status words only, per
    // docs/coordination/PRE_RUN_FLOW_PROPOSAL_2026-09-06.md section 2:
    // "Locked / Not yet run / Running / Passed / Blocked" — never a raw
    // code, error string, or JSON fragment.
    const STATUS_LABEL = {
        locked: 'Locked',
        not_yet_run: 'Not yet run',
        passed: 'Passed',
        blocked: 'Blocked',
    };

    const STATUS_TONE_CLASS = {
        locked: 'pre-run-gate--locked',
        not_yet_run: 'pre-run-gate--not-yet-run',
        passed: 'pre-run-gate--passed',
        blocked: 'pre-run-gate--blocked',
    };

    // Reuses the Diagnostic page's blockerTarget/scroll-to-fix pattern
    // (static/modules/features/diagnostics_testing.js:1061-1069) rather than
    // reinventing it -- per docs/coordination/UX_LEAN_AUDIT.md section 4's
    // recommendation that the Pre-run gate action buttons reuse exactly this
    // template. `blockerTarget` itself only knows about same-view element
    // ids on the Diagnostic page; a Pre-run gate's fix can live on a
    // different nav tab entirely (EEG/VR Flightdeck), so this function also
    // names which view to switch to first via the existing global
    // `switchView` (static/modules/core/ui.js:353), then scrolls.
    function gateActionTarget(gate) {
        const step = Number(gate.step);
        const message = String(gate.message || '');
        const detail = gate.detail || {};
        const connected = (entry) => Boolean(entry && entry.connected) && ['hardware', 'emulator'].includes(entry.active_source);
        if(step === 1) {
            // Gate 1 "Connections" -- point at whichever device the check
            // actually reported unreachable (detail.eeg / detail.vr, same
            // shape returned by GET /api/devices/state).
            if(!connected(detail.eeg)) return {view: 'view-eeg-flightdeck', target: 'section-hardware-eeg'};
            return {view: 'view-vr-flightdeck', target: 'section-sandbox-power'};
        }
        if(step === 2) {
            // Gate 2 "Device liveness" -- board configuration vs Quest focus.
            const boardOk = detail.board && !detail.board.recovery_required;
            if(!boardOk) return {view: 'view-eeg-flightdeck', target: 'section-hardware-eeg'};
            return {view: 'view-vr-flightdeck', target: 'section-sandbox-power'};
        }
        if(step === 3) {
            // Gate 3 "Policy loaded & approved" -- the approval lines are read on
            // the settings screen and sealed by the Protocol signature, which is
            // Preparation step 5 (the Diagnostic page no longer carries a copy).
            return {view: 'view-pre-run-validation', target: 'pre-run-step-approvals'};
        }
        if(step === 6) return {view: 'view-pre-run-validation', target: 'mainExperimentReadiness'};
        // No named target for this gate (e.g. gate 5's unbuilt placeholder,
        // which never carries an action to begin with) -- fall back to the
        // Diagnostic overview rather than rendering an inert control, same
        // as blockerTarget's own unmatched-reason fallback.
        return {view: 'view-diagnostics-testing', target: 'section-diagnostics-overview'};
    }

    // Item 6: the operator sees ONE numbering, the checklist's steps 1-5
    // (pre_run_steps.js). A gate row names the page step it belongs to, or
    // "Checked by the pre-run checks"; the server gate key is only the row's id/data-step.
    function stepLabel(serverStep) {
        return window.PreRunSteps ? window.PreRunSteps.gateStepLabel(serverStep) : '';
    }
    function stepTitle(serverStep, gate) {
        return window.PreRunSteps ? window.PreRunSteps.gateStepTitle(serverStep, gate) : '';
    }

    function gateRowHtml(gate) {
        const tone = STATUS_TONE_CLASS[gate.status] || '';
        const label = STATUS_LABEL[gate.status] || escapeHtml(String(gate.status || ''));
        const isBlockedOrNotYetRun = gate.status === 'blocked' || gate.status === 'not_yet_run';
        // A blocked step's row expands automatically to show one
        // plain-English sentence naming the problem and, when one exists,
        // exactly one next action. A locked step never expands — there is
        // nothing to show yet.
        const detailLine = isBlockedOrNotYetRun && gate.message
            ? `<p class="pre-run-gate-detail">${escapeHtml(gate.message)}</p>`
            : '';
        // Was a fixed-disabled placeholder button on every gate ("Not
        // available yet in this version") regardless of which gate failed
        // or what its real fix was -- the worst finding on
        // docs/coordination/UX_CLARITY_TEST_LIST.md (state 8). Now an
        // enabled scroll-to-fix control, reusing the Diagnostic page's
        // blockerTarget pattern via gateActionTarget above.
        const target = gate.action ? gateActionTarget(gate) : null;
        const actionButton = gate.action
            ? `<span class="pre-run-gate-action-wrap">`
                + `<button class="btn btn--primary pre-run-gate-action" type="button"`
                + ` data-gate-action-view="${escapeHtml(target.view)}" data-gate-action-target="${escapeHtml(target.target)}">`
                + `${escapeHtml(gate.action)}</button>`
                + `</span>`
            : '';
        const lockedNote = gate.status === 'locked'
            ? `<span class="pre-run-gate-status-detail">${escapeHtml(gate.message || '')}</span>`
            : '';
        const noteText = window.PreRunSteps ? window.PreRunSteps.gateNote(gate.step, gate) : '';
        const note = noteText ? `<span class="pre-run-gate-status-detail pre-run-gate-note">${escapeHtml(noteText)}</span>` : '';
        return `
            <li class="pre-run-gate ${tone}" id="pre-run-gate-step-${Number(gate.step)}" data-step="${Number(gate.step)}">
                <div class="pre-run-gate-row">
                    <span class="pre-run-gate-step" title="${escapeHtml(stepTitle(gate.step, gate))}">${escapeHtml(stepLabel(gate.step))}</span>
                    <span class="pre-run-gate-name">${escapeHtml(gate.name || '')}</span>
                    <span class="pre-run-gate-status">${label}</span>
                    ${actionButton}
                </div>
                ${lockedNote}
                ${note}
                ${detailLine}
            </li>
        `;
    }

    function bindClickOnce(el, tag, handler) {
        if(window.NoRedraw) window.NoRedraw.bindOnce(el, 'click', tag, handler);
        else el.addEventListener('click', handler);
    }

    // The one "next step" sentence for an answer; the Seals overview strip
    // (seals_overview.js) shows this same sentence.
    window.preRunNextActionText = function preRunNextActionText(status) {
        const sharedForConnection = window.PreRunSharedState;
        // with nothing connected the server's "all checks passed"
        // would read as a finished Pre-run; say plainly there is no device.
        if(sharedForConnection && sharedForConnection.nothingConnected && sharedForConnection.nothingConnected()) {
            return 'No devices are connected, so Preparation cannot be complete. Connect the EEG board and the headset (step 2).';
        }
        return status && status.next_action
            ? String(status.next_action)
            : 'Preparation validation status unavailable.';
    };

    function renderPreRunValidation(status) {
        const list = document.getElementById('preRunValidationList');
        const nextAction = document.getElementById('preRunValidationNextAction');
        if(!list || !nextAction) return;
        // gate 4 is retired on the server (a never-blocking pass-through)
        // the page shows no row for it.
        const gates = (Array.isArray(status && status.gates) ? status.gates : []).filter(gate => gate.status !== 'retired');
        nextAction.textContent = window.preRunNextActionText(status);
        list.innerHTML = gates.map(gateRowHtml).join('');
        // The list is patched in place, so a kept button already has its
        // listener: bind each button once (static/modules/core/no_redraw.js).
        list.querySelectorAll('[data-gate-action-target]').forEach(button => bindClickOnce(button, 'gate-action', event => {
            const el = event.currentTarget;
            const view = el.dataset.gateActionView;
            const targetId = el.dataset.gateActionTarget;
            if(view && typeof switchView === 'function') switchView(view);
            const scrollTo = () => document.getElementById(targetId)?.scrollIntoView({behavior: 'smooth', block: 'start'});
            // Give switchView's DOM update a tick before scrolling, same as
            // other cross-view jumps in this codebase.
            if(view) setTimeout(scrollTo, 0); else scrollTo();
        }));
        const details = document.getElementById('preRunReadinessDetails');
        if(details && selectedPurpose === 'main') details.open = true;
    }

    // (brief, "Pre-run owns the experiment") the
    // purpose selector at the top of this page. Selecting a purpose
    // re-fetches GET /api/pre-run-validation?purpose=<value> and re-renders
    // gate 6 / the readiness panel from THAT response only -- this module
    // never re-derives Main-lock or rehearsal logic client-side; the
    // backend (eeg/routes_pre_run.py, commit 71eeed30) is the single source
    // of what a given purpose is allowed to do.
    // the purpose is held by the SERVER (pre_run_shared_state.js), never
    // defaulted here. null until the server has answered.
    let selectedPurpose = null;

    function applyPurposeSelectorState(status) {
        const select = document.getElementById('preRunPurposeSelect');
        if(!select) return;
        const bothSourcesHardware = Boolean(status && status.both_sources_hardware);
        const mainOption = select.querySelector('option[value="main"]');
        const hstOption = select.querySelector('option[value="hardware_system_test"]');
        if(mainOption) {
            mainOption.disabled = !bothSourcesHardware;
            mainOption.title = bothSourcesHardware
                ? ''
                : 'Main is only available when both the EEG board and the headset are real hardware.';
        }
        // wired: the backend's own
        // hardware_system_test_available flag (both sources real hardware
        // AND the study phase is development/technical_validation) is the
        // single source of whether this option may be offered at all --
        // this module never re-derives that gate client-side.
        const hardwareSystemTestAvailable = Boolean(status && status.hardware_system_test_available);
        // pm224: technical-validation mode off -> the same purpose is the rig check
        // Preparation runs; only the words change (the value stays hardware_system_test).
        const tvOff = Boolean(shared() && typeof shared().tvModeOff === 'function' && shared().tvModeOff());
        if(hstOption && tvOff) {
            hstOption.disabled = !hardwareSystemTestAvailable;
            hstOption.textContent = hardwareSystemTestAvailable
                ? 'Preparation (rig check) (real hardware)'
                : 'Preparation (rig check) (needs real EEG board and headset)';
            hstOption.title = hardwareSystemTestAvailable
                ? ''
                : 'Preparation (rig check) is only available when both the EEG board and the headset are real hardware, in the development or technical-validation study phase.';
        } else if(hstOption) {
            hstOption.disabled = !hardwareSystemTestAvailable;
            // the visible option text follows the server flag, never a
            // static "not available at this build".
            hstOption.textContent = hardwareSystemTestAvailable
                ? 'Hardware system test (real hardware, stamped SYSTEM TEST)'
                : 'Hardware system test (needs real EEG board and headset)';
            hstOption.title = hardwareSystemTestAvailable
                ? ''
                : 'Hardware system test is only available when both the EEG board and the headset are real hardware, in the development or technical-validation study phase.';
        }
        // when the server states the allowed purposes, they alone decide
        // which options are offered (no client-side re-derivation above).
        const allowed = shared() && shared().allowedPurposes ? shared().allowedPurposes() : null;
        if(allowed) {
            select.querySelectorAll('option').forEach(o => {
                if(o.value) {
                    o.disabled = !allowed.includes(o.value);
                    o.title = '';
                }
            });
            if(hstOption && allowed.includes('hardware_system_test')) {
                hstOption.textContent = tvOff ? 'Preparation (rig check) (real hardware)' : 'Hardware system test (real hardware, stamped SYSTEM TEST)';
            }
        }
        select.value = selectedPurpose || '';
    }

    function shared() { return window.PreRunSharedState || null; }

    window.refreshPreRunValidation = async function refreshPreRunValidation(purpose) {
        const nextActionEl = document.getElementById('preRunValidationNextAction');
        const sharedState = shared();
        if(sharedState) {
            if(purpose) {
                // The operator chose a purpose: the server records it (and
                // refuses while a campaign is running), then we show whatever
                // the server now holds.
                const result = await sharedState.setPurpose(purpose);
                if(!result.ok) {
                    const note = document.getElementById('preRunPurposeLockNote');
                    const reason = result.data && (result.data.error || result.data.detail);
                    if(note) {
                        note.hidden = false;
                        note.textContent = result.status === 409
                            ? 'The purpose cannot be changed while a campaign is running or paused. Stop the campaign first.'
                            : `The purpose was not changed (${typeof reason === 'string' ? reason : 'the server refused it'}).`;
                    }
                }
            } else {
                await sharedState.load();
            }
            // once the server states what the setup allows, its answer is
            // final, including "no purpose" -- never keep a stale earlier value.
            selectedPurpose = sharedState.allowedPurposes && sharedState.allowedPurposes() !== null
                ? sharedState.purpose()
                : (sharedState.purpose() || selectedPurpose);
        } else if(purpose) {
            selectedPurpose = purpose;
        }
        if(!selectedPurpose) {
            // a server that answered "no purpose" (mixed device sources)
            // gives its own plain explanation; otherwise it was unreachable.
            const why = sharedState && sharedState.setupExplanation ? sharedState.setupExplanation() : '';
            const noPurposeText = why || "The page couldn't read the purpose from the server. Check your connection and reload.";
            if(nextActionEl) nextActionEl.textContent = noPurposeText;
            document.dispatchEvent(new CustomEvent('pre-run-validation-no-purpose', {detail: {text: noPurposeText}}));
            return false;
        }
        window.__preRunSelectedPurpose = selectedPurpose;
        document.dispatchEvent(new CustomEvent('pre-run-purpose-changed', {detail: {purpose: selectedPurpose}}));
        const nextAction = document.getElementById('preRunValidationNextAction');
        try {
            const status = await apiGet(`/api/pre-run-validation?purpose=${encodeURIComponent(selectedPurpose)}`);
            applyPurposeSelectorState(status);
            renderPreRunValidation(status);
            // the readiness checklist
            // (pre_run_checklist.js) renders steps 1/2/6 (purpose, device
            // connection, approvals) from this same response instead of a
            // second, independently-maintained fetch of its own.
            document.dispatchEvent(new CustomEvent('pre-run-validation-rendered', {detail: status}));
            return true;
        } catch(err) {
            // Was appending the raw JS/HTTP err.message to the sentence
            // (anything from "Failed to fetch" to a stack-trace fragment) --
            // exactly what this module's own top-of-file rule forbids
            // (never a raw code, error string, or JSON fragment). Two plain
            // sentences instead: what happened, what to do.
            if(nextAction) {
                nextAction.textContent = "The page couldn't reach the server. Check your connection and reload.";
            }
            document.dispatchEvent(new CustomEvent('pre-run-validation-failed', {
                detail: {
                    error: err,
                    purpose: selectedPurpose,
                    action: "Check your connection and reload.",
                }
            }));
            return false;
        }
    };

    document.addEventListener('DOMContentLoaded', () => {
        document.getElementById('preRunPurposeSelect')?.addEventListener('change', event => {
            // Defense-in-depth: a disabled <option> should never fire a change
            // (browsers already refuse to select one), but never let a
            // disabled option's value reach refreshPreRunValidation if it
            // somehow does.
            const target = event.currentTarget;
            const chosen = target.options[target.selectedIndex];
            if(chosen && chosen.disabled && event.isTrusted) return;
            window.refreshPreRunValidation(target.value);
        });
    });

    // Poll while this tab is open, mirroring the convention used elsewhere
    // in the app (e.g. headset status polling, static/modules/core/init.js).
    // Without this the gate state only ever refreshed on tab-entry, so an
    // operator who fixed something (plugged in the board, approved a
    // policy) while the tab stayed open saw stale state (UI-UX review
    const PRE_RUN_POLL_INTERVAL_MS = 5000;
    // Idle-polling gate: also paused while the tab is hidden.
    if(window.VisiblePoll) {
        window.VisiblePoll.start(() => window.refreshPreRunValidation(), PRE_RUN_POLL_INTERVAL_MS,
            { views: ['view-pre-run-validation'] });
    } else setInterval(() => {
        const view = document.getElementById('view-pre-run-validation');
        if(view && view.classList.contains('active')) {
            window.refreshPreRunValidation();
        }
    }, PRE_RUN_POLL_INTERVAL_MS);
})();
