function refreshAliasingHistoryViews() {
    invalidateAliasingSequenceCycle();
    refreshAliasingSequencePreview();
    if(activeViewId() === 'view-sequence-inspector') {
        refreshAliasingSequenceInspector({ forceReload: true });
    }
}

window.loadAliasingFullCycle = async function() {
    const panel = document.getElementById('aliasingFullCyclePanel');
    aliasingFullCycleLoading = true;
    if(panel) panel.innerHTML = '<div class="sequence-loading">Loading 24-run cycle...</div>';
    try {
        const cycle = await apiGet('/api/protocols/aliasing_nyquist_proof/sequence_cycle?run_count=24');
        if(cycle.error) throw new Error(cycle.error);
        aliasingFullCycleCache = cycle;
        const target = document.getElementById('aliasingFullCyclePanel');
        if(target) target.innerHTML = aliasingFullCycleHtml(cycle);
    } catch(err) {
        const target = document.getElementById('aliasingFullCyclePanel');
        if(target) target.innerHTML = `<div class="sequence-loading sequence-loading--error">Could not load cycle: ${escapeHtml(err.message)}</div>`;
    } finally {
        aliasingFullCycleLoading = false;
    }
};

function aliasingFullCycleHtml(cycle) {
    const runs = Array.isArray(cycle?.runs) ? cycle.runs : [];
    if(!runs.length) return '<div class="sequence-loading">No cycle rows returned.</div>';
    const stateCounts = aliasingCycleStateCounts(runs);
    return `
        <div class="aliasing-cycle-summary">
            <div><span>Runs</span><strong>${Number(cycle.run_count || runs.length)}</strong></div>
            <div><span>Completed</span><strong>${stateCounts.completed}</strong></div>
            <div><span>Pending</span><strong>${stateCounts.pending}</strong></div>
            <div><span>Preview</span><strong>${stateCounts.preview}</strong></div>
            <div><span>Formal Runs / Experiment</span><strong>24</strong></div>
            <div><span>Epochs / Formal Run</span><strong>96</strong></div>
            <div><span>Epochs / Complete Experiment</span><strong>2,304</strong></div>
            <div><span>Unique Row Permutations</span><strong>${escapeHtml(cycle.distribution?.unique_permutation_count ?? 24)}</strong></div>
        </div>
        ${aliasingCycleTableHtml(runs.slice(0, 12), 'Runs 1-12')}
        ${aliasingCycleTableHtml(runs.slice(12, 24), 'Runs 13-24')}
        ${aliasingPermutationCoverageHtml(cycle.distribution?.permutation_coverage || [])}
    `;
}

function aliasingCycleTableHtml(runs, title) {
    if(!runs.length) return '';
    const rowIndexes = Array.from({ length: 24 }, (_item, index) => index);
    return `
        <div class="aliasing-cycle-table-wrap">
            <div class="sequence-section-heading sequence-section-heading--compact">
                <h3>${escapeHtml(title)}</h3>
            </div>
            <table class="aliasing-cycle-table">
                <thead>
                    <tr>
                        <th>Row</th>
                        ${runs.map(run => `
                            <th>
                                ${aliasingCycleRunNumberHtml(run)}
                                ${aliasingCycleRunStateBadgeHtml(run)}
                                <small>${escapeHtml(aliasingCycleRunHeaderMeta(run))}</small>
                            </th>
                        `).join('')}
                    </tr>
                </thead>
                <tbody>
                    ${rowIndexes.map(rowIndex => `
                        <tr>
                            <th scope="row">${String(rowIndex + 1).padStart(2, '0')}</th>
                            ${runs.map(run => {
                                const row = Array.isArray(run.permutation_order) ? run.permutation_order[rowIndex] : [];
                                const source = aliasingCycleRunSourceText(run);
                                return `<td title="Run ${Number(run.run_number)}, row ${rowIndex + 1}, ${escapeHtml(source)}">${aliasingCycleCellHtml(row)}</td>`;
                            }).join('')}
                        </tr>
                    `).join('')}
                </tbody>
            </table>
        </div>
    `;
}

function aliasingCycleStateCounts(runs) {
    return (runs || []).reduce((counts, run) => {
        const state = aliasingCycleRunStateKey(run);
        counts[state] = (counts[state] || 0) + 1;
        return counts;
    }, { completed: 0, pending: 0, preview: 0, stored: 0 });
}

function aliasingCycleRunNumberHtml(run) {
    const runNumber = Number(run?.run_number || 0);
    const state = aliasingCycleRunStateKey(run);
    return `<span class="aliasing-cycle-run-number aliasing-cycle-run-number--${state}">Run ${runNumber}</span>`;
}

function aliasingCycleRunStateKey(run) {
    if(run?.state_source === 'completed_run') return 'completed';
    if(run?.state_source === 'pending_sequence') return 'pending';
    if(run?.inspection_only) return 'preview';
    return 'stored';
}

function aliasingCycleRunStateLabel(run) {
    return {
        completed: 'Completed',
        pending: 'Pending',
        preview: 'Preview',
        stored: 'Stored',
    }[aliasingCycleRunStateKey(run)] || 'Stored';
}

function aliasingCycleRunStateBadgeHtml(run) {
    const state = aliasingCycleRunStateKey(run);
    return `<b class="aliasing-cycle-state aliasing-cycle-state--${state}">${aliasingCycleRunStateLabel(run)}</b>`;
}

function aliasingCycleRunHeaderMeta(run) {
    if(run?.state_source === 'completed_run') {
        return `run id ${shortRunId(run?.source_run_id)}`;
    }
    return '';
}

function aliasingCycleRunSourceText(run) {
    if(run?.state_source === 'completed_run') return `completed run id ${shortRunId(run?.source_run_id)}`;
    if(run?.state_source === 'pending_sequence') return 'pending stored sequence';
    if(run?.inspection_only) return 'method preview, not saved';
    return run?.state_source || 'stored';
}

function shortRunId(value) {
    const text = String(value || '').trim();
    if(!text) return '--';
    return text.length > 12 ? `${text.slice(0, 8)}...` : text;
}

function aliasingCycleCellHtml(row) {
    return `
        <span class="aliasing-cycle-cell">
            ${(row || []).map(rate => `
                <i style="--rate-color:${aliasingRateColor(rate)}" title="${Number(rate)} Hz">${Number(rate)}</i>
            `).join('')}
        </span>
    `;
}

function aliasingPermutationCoverageHtml(coverage) {
    if(!Array.isArray(coverage) || !coverage.length) return '';
    
    const numRows = 6;
    let tableHtml = '<table class="aliasing-coverage-table"><tbody>';
    
    for (let r = 0; r < numRows; r++) {
        tableHtml += '<tr>';
        for (let c = 0; c < 4; c++) {
            const index = c * numRows + r;
            if (index < coverage.length) {
                const item = coverage[index];
                tableHtml += `
                    <td class="col-index">${String(index + 1).padStart(2, '0')}</td>
                    <td class="col-seq">${aliasingCycleCellHtml(item.rates_hz || [])}</td>
                    <td class="col-count"><strong>${Number(item.count || 0)}</strong></td>
                `;
            } else {
                tableHtml += '<td class="col-empty" colspan="3"></td>';
            }
        }
        tableHtml += '</tr>';
    }
    tableHtml += '</tbody></table>';

    return `
        <details class="aliasing-coverage-details">
            <summary>Permutation Coverage Counts</summary>
            <div class="aliasing-coverage-wrapper">
                ${tableHtml}
            </div>
        </details>
    `;
}

function selectedSdDuration(protocol) {
    const recommended = protocol?.recommended_sd_duration || '1hr';
    const select = document.getElementById('protocolSdDuration');
    const optionValues = select ? Array.from(select.options).map(option => option.value) : [];
    return optionValues.includes(recommended) ? recommended : '1hr';
}

// a Run on the real board opens its purpose profile's SD preset, not the
// auto recommendation. The Campaign page starts Main Runs, so MAIN_EXPERIMENT's entry
// applies. The server supplies preset and capacity (eeg/protocols/sd_span.py);
// nothing here restates them.
function physicalSdPlan(protocol) {
    if(currentBoardSource !== 'hardware') return null;
    return protocol?.physical_sd_presets?.MAIN_EXPERIMENT || null;
}

function physicalSdText(plan) {
    const short = String(plan.preset).replace(/^(\d+)hr$/, '$1 h').replace(/^(\d+)min$/, '$1 min');
    return `${short} preset (\u2248${plan.capacity_min} min of ${plan.channels}-channel data)`;
}

function applyRecommendedSdDuration(protocol) {
    const select = document.getElementById('protocolSdDuration');
    const hint = document.getElementById('protocolSdDurationHint');
    const plan = physicalSdPlan(protocol);
    if(plan) {
        // The server ignores any chosen window for a real-board Run, so the
        // select shows the fixed preset and is locked.
        if(select) {
            select.value = plan.preset;
            select.dataset.autoDuration = plan.preset;
            select.disabled = true;
        }
        if(hint) hint.textContent = `Fixed for a real-board Run: it opens the ${physicalSdText(plan)}. The automatic recommendation does not apply.`;
        return;
    }
    if(select) select.disabled = false;
    const duration = selectedSdDuration(protocol);
    if(select) {
        select.value = duration;
        select.dataset.autoDuration = duration;
    }
    if(hint) {
        const label = SD_DURATION_LABELS[duration] || duration;
        hint.textContent = protocol?.recommended_sd_duration_reason
            || `SD duration defaults to ${label}.`;
    }
}

function manualSdDurationOverride(protocol) {
    if(physicalSdPlan(protocol)) return null;
    const select = document.getElementById('protocolSdDuration');
    if(!select?.value) return null;
    const automaticDuration = selectedSdDuration(protocol);
    return select.value === automaticDuration ? null : select.value;
}

function protocolDesignPlanHtml(protocol) {
    return `
        <section class="experiment-plan-panel" id="protocolSequence" data-sidebar-anchor="true">
            ${aliasingSequencePreviewHtml()}
            <details class="experiment-foldable" style="margin-top: 16px;">
                <summary class="experiment-foldable-summary"><span>Protocol Details</span><small>Timing, sequence, and appendix</small></summary>
                <div class="experiment-foldable-body">
                    <div class="experiment-plan-grid">${aliasingPlanRows(protocol)}</div>
                </div>
            </details>
        </section>
    `;
}

function selectedExperiment() {
    if(!protocolDefinitions.length) return null;
    const match = protocolDefinitions.find(protocol => protocol.hypothesis_name === selectedExperimentKey);
    if(match) return match;
    selectedExperimentKey = protocolDefinitions[0].hypothesis_name;
    return protocolDefinitions[0];
}


function activeProtocolDisplayName() {
    if(!activeProtocolRun) return '';
    const key = activeProtocolRun.hypothesis_name;
    const found = protocolDefinitions.find(protocol => protocol.hypothesis_name === key);
    return found?.display_name || activeProtocolRun.protocol?.display_name || key || 'active protocol';
}

function experimentMockRunRequested() {
    return boardActive === true && currentBoardSource === 'emulator';
}

function experimentMockRunActive() {
    return activeProtocolRun?.config?.mock_run_rehearsal === true
        || activeProtocolRun?.config?.scientific_purpose === 'PIPELINE_TEST';
}

function experimentMockRunReady() {
    return experimentMockRunRequested()
        && authoritativeDeviceState?.vr?.active_source === 'emulator';
}

const MAIN_COLLECTION_ENDPOINT = '/api/experiments/experiment1.v1/collection-controller';
let mainCollectionState = null;

const MAIN_COLLECTION_MODE_LABELS = {
    full_auto: 'Full Auto',
    single_run: 'One pair',
};

const MAIN_COLLECTION_STATE_LABELS = {
    idle: 'Not started',
    starting: 'Starting',
    preflight_impedance: 'Preflight impedance',
    acquiring: 'Acquiring current Run',
    postflight_impedance: 'Postflight impedance',
    awaiting_sd: 'Awaiting SD',
    running_operational_qc: 'Running operational QC',
    accepting: 'Formal acceptance in progress',
    advancing: 'Advancing to next slot',
    stop_requested: 'Stop requested',
    paused_by_operator: 'Paused by operator',
    paused_by_gate: 'Paused by gate',
    restart_recovery_required: 'Restart recovery required',
    failed_internal: 'Internal failure',
    acquisition_complete_deferred_reconciliation: 'Acquisition complete — deferred reconciliation',
};

const MAIN_COLLECTION_NEXT_ACTION_LABELS = {
    collection_running: 'Collection running — monitor or stop',
    ingest_sd_and_complete_qc: 'Ingest SD and complete QC',
    retry_same_slot: 'Retry same slot from epoch 1',
    continue_full_auto_same_slot_fresh_attempt_from_epoch_1: 'Resume — same slot, fresh attempt from epoch 1',
    // D-158 (one Resume): Resume is the one action after a failed contact scan.
    repeat_both_runs_of_reversal_pair: "Re-gel the failed electrode(s), then press Resume on the Campaign page: both Runs of this Run's reversal pair are recorded again",
};

// this Run's own boundary contact scan failed.
// D-158 (one Resume): re-gel, then Resume records both Runs of the pair again.
const MAIN_COLLECTION_REPEAT_PAIR_NOTICE = "This Run's own boundary contact scan failed, so it cannot be accepted. Both Runs of its reversal pair are recorded again. Re-gel the failed electrode(s), then press Resume on the Campaign page.";

// A not-valid end-of-Run contact check (board fault, block kind
// "post_scan_not_valid") is not a contact failure: no fresh scan, no re-gel, and
// the pair is recorded again from its odd Run (the controller keeps the kind and
// that Run on its pause: pause_block_kind / pause_block_repeat_from_run).
const POST_SCAN_NOT_VALID_KIND = 'post_scan_not_valid';

function mainCollectionPairRepeatFrom(state) {
    const run = Number(state && state.pause_block_repeat_from_run);
    return Number.isInteger(run) && run > 0
        ? `This pair is recorded again from Run ${run}`
        : 'This pair is recorded again from its first Run';
}

function mainCollectionIsNotValidRepeat(state) {
    return !!state && state.pause_block_kind === POST_SCAN_NOT_VALID_KIND;
}

function mainCollectionRepeatPairNotice(state) {
    if(!mainCollectionIsNotValidRepeat(state)) return MAIN_COLLECTION_REPEAT_PAIR_NOTICE;
    return `The end-of-Run contact check was not valid (board fault), so this Run cannot be accepted. ${mainCollectionPairRepeatFrom(state)}. Reset the board (EEG Off, board off and on, EEG Real), then press "Repeat the pair" on the Campaign page, then Resume.`;
}

function mainCollectionNextActionLabels(state) {
    if(!mainCollectionIsNotValidRepeat(state)) return MAIN_COLLECTION_NEXT_ACTION_LABELS;
    return {
        ...MAIN_COLLECTION_NEXT_ACTION_LABELS,
        repeat_both_runs_of_reversal_pair: `${mainCollectionPairRepeatFrom(state)} — reset the board (EEG Off, board off and on, EEG Real), then press "Repeat the pair" on the Campaign page, then Resume`,
    };
}

function mainCollectionIsRepeatPairStop(state) {
    return !!state && (state.next_action === 'repeat_both_runs_of_reversal_pair'
        || state.pause_reason_code === 'own_boundary_scan_failed_repeat_pair');
}

function humanizeMainCollectionToken(value, labels = {}) {
    const raw = String(value || '');
    if(!raw) return '—';
    if(labels[raw]) return labels[raw];
    const acronyms = { sd: 'SD', qc: 'QC', eeg: 'EEG', vr: 'VR' };
    const words = raw.split('_').filter(Boolean).map(word => acronyms[word] || word);
    if(!words.length) return '—';
    words[0] = words[0].charAt(0).toUpperCase() + words[0].slice(1);
    return words.join(' ');
}

function mainCollectionTokenValue(value, labels = {}) {
    const raw = String(value || '');
    const human = humanizeMainCollectionToken(raw, labels);
    const title = raw && raw !== human ? ` title="Internal value: ${escapeHtml(raw)}"` : '';
    return `<dd${title}>${escapeHtml(human)}</dd>`;
}

function mainCollectionOptionalNumber(value, suffix = '') {
    const number = Number(value);
    return Number.isFinite(number) ? `${number}${suffix}` : `—${suffix}`;
}

// realign lane P (F4/G1/Q10): the one Stop for TV and Main is in the campaign bar
// (index.html #campaignBar, pre_run_campaign.js renderCampaignBar), bound to
// POST /api/campaign/stop-run. The former Main-only safety dock and its own Stop are retired.

function renderMainCollectionController(state = {}) {
    mainCollectionState = state;
    // B3 explicit, testable contract so
    // protocols.js's Accept-button gate reads the live server reconcile
    // signal (pause_reason_code / next_action) on every render, not a
    // cached or stale value.
    window.mainCollectionState = state;
    // pm623 lane D: the Finish panel and the card poll follow an ended Main collection (finish_campaign.js).
    if(typeof CustomEvent === 'function' && typeof document.dispatchEvent === 'function') {
        document.dispatchEvent(new CustomEvent('main-collection-state', { detail: { state: state.state || null } }));
    }
    const paused = ['paused_by_operator', 'paused_by_gate', 'restart_recovery_required', 'failed_internal'].includes(state.state);
    // L2 U-08: no Main start or continue control is rendered here; Main is
    // started and resumed only by Arm / Start / Re-arm and resume.
    const setHidden = (id, hidden) => { const el = document.getElementById(id); if(el) el.hidden = hidden; };
    const repeatPairStop = paused && mainCollectionIsRepeatPairStop(state);
    // Option 1 F3: the pair box (Campaign page, pre_run_campaign.js) says it when it shows; not twice.
    const pairBox = document.getElementById('preRunPairRecovery');
    setHidden('mainRepeatPairNotice', !repeatPairStop || !!(pairBox && !pairBox.hidden));
    const repeatPairNotice = document.getElementById('mainRepeatPairNotice');
    if(repeatPairNotice) repeatPairNotice.textContent = repeatPairStop ? mainCollectionRepeatPairNotice(state) : '';
    const rail = state.live_rail_safety || {};
    const railTrip = rail.tripped === true && rail.reason_code === 'live_wireless_rail_detected';
    setHidden('mainRailSafetyBanner', !railTrip);
    const railMessage = document.getElementById('mainRailSafetyMessage');
    if(railMessage && railTrip) {
        // UX_CLARITY_TEST_LIST.md state 28: was five clauses in one
        // paragraph ("rail", "attempt", "formal slot", "accepted",
        // "continuation armed", "epoch") with the one instruction that
        // matters buried in the middle. Two sentences: what happened, what
        // to do. The bookkeeping (channels, attempt id, slot, accepted
        // count) moves to the detail list already rendered just below this
        // message (see the <dl> a few lines down), not dropped, just not
        // the operator's first read.
        railMessage.textContent = 'Electrical interference was detected - this attempt was stopped automatically, nothing was lost.';
        const railInstruction = document.getElementById('mainRailSafetyInstruction');
        if(railInstruction) railInstruction.textContent = 'Reapply gel, wait for the warning to clear, then press Resume.';
    }
    const facts = document.getElementById('mainCollectionStatus');
    // Main planned Run count (pm162): the server's planned_run_count (older server: 24) and the
    // plain refusal while incomplete; kept inline because tests slice this function out.
    const plannedField = Number(state.planned_run_count);
    const plannedRuns = Number.isInteger(plannedField) && plannedField > 0 ? plannedField : 24;
    const collectedRuns = Number(state.accepted_run_count ?? state.accepted_count ?? 0) || 0;
    const incompleteText = Number.isInteger(plannedField) && plannedField > 0 && collectedRuns < plannedRuns
        ? `planned ${plannedRuns}, collected ${collectedRuns}; analysis needs all planned runs` : '';
    const acquisitionCursor = state.acquisition_cursor_slot == null
        && state.state === 'acquisition_complete_deferred_reconciliation'
        ? 'Complete'
        : mainCollectionOptionalNumber(state.acquisition_cursor_slot);
    if(facts) facts.innerHTML = `
        <dt>Mode</dt>${mainCollectionTokenValue(state.mode || 'not_started', MAIN_COLLECTION_MODE_LABELS)}
        <dt>Acquisition cursor</dt><dd>${escapeHtml(acquisitionCursor)}</dd>
        <dt>Acceptance cursor</dt><dd>${escapeHtml(mainCollectionOptionalNumber(state.acceptance_cursor_slot))}</dd>
        <dt>Provisionally acquired</dt><dd>${escapeHtml(mainCollectionOptionalNumber(state.provisional_acquired_count, ` / ${plannedRuns}`))}</dd>
        <dt>Awaiting SD</dt><dd>${escapeHtml(mainCollectionOptionalNumber(state.acquired_pending_sd_count))}</dd>
        <dt>Pending QC</dt><dd>${escapeHtml(mainCollectionOptionalNumber(state.pending_qc_count))}</dd>
        <dt>Formally accepted</dt><dd>${collectedRuns} / ${plannedRuns}</dd>
        ${incompleteText ? `<dt>Analysis</dt><dd>${escapeHtml(incompleteText)}</dd>` : ''}
        <dt>Current formal slot</dt><dd>${state.current_formal_slot ?? '—'}</dd>
        <dt>Attempt</dt><dd>${escapeHtml(state.current_attempt_id || '—')}</dd>
        <dt>Phase</dt>${mainCollectionTokenValue(state.current_phase || state.state || 'idle', MAIN_COLLECTION_STATE_LABELS)}
        <dt>Epoch</dt><dd>${Number(state.epoch_progress?.completed || 0)} / ${Number(state.epoch_progress?.total || 96)}</dd>
        <dt>Preflight</dt><dd>${escapeHtml(state.preflight_status || 'not run')}</dd>
        <dt>Postflight</dt><dd>${escapeHtml(state.postflight_status || 'not run')}</dd>
        <dt>SD</dt><dd>${escapeHtml(state.sd_status || 'not run')}</dd>
        <dt>Controller</dt>${mainCollectionTokenValue(state.state || 'idle', MAIN_COLLECTION_STATE_LABELS)}
        <dt>Unattended continuation on</dt><dd>${state.unattended_continuation_armed === true ? 'yes' : 'no'}</dd>
        <dt>Live rail</dt><dd>${escapeHtml(rail.status || 'unavailable')}${rail.current_channels?.length ? ` — ${escapeHtml(rail.current_channels.join(', '))}` : ''}</dd>
        <dt>Pause reason</dt><dd>${escapeHtml(window.PreRunCampaign?.stopPauseText ? window.PreRunCampaign.stopPauseText(state.human_pause_reason) || '—' : (state.human_pause_reason || '—'))}</dd>
        <dt>Next action</dt>${mainCollectionTokenValue(state.next_action, mainCollectionNextActionLabels(state))}`;
}

// B1e: when the controller was last asked (requestMainCollectionRefresh below).
let mainCollectionReadAt = 0;
window.refreshMainCollectionController = async function() {
    mainCollectionReadAt = Date.now();
    try {
        const state = await apiGet(MAIN_COLLECTION_ENDPOINT);
        if(!state.error) renderMainCollectionController(state);
        return state;
    } catch(_err) { return null; }
};

// B1e: renderExperimentMockRunMode runs on every device-state answer (the side panel reads it
// every 5 s, and on every push), and used to re-read the collection controller each time. That
// read also feeds the Main rail-safety banner and the repeat-pair notice (role=alert, outside any
// fold), so while the Campaign page is open and the tab visible it still reads on every device
// answer, and once on switching to the page (the view/visibility lifecycle event, core/ui.js).
// Only off-page it reads when something it depends on changed (device source/lifecycle, the
// active Run, the Mock Run mode) or at most once per 15 s; never while the tab is hidden.
// "Campaign page open and tab visible" is eeg_stream.js experimentRendererActive().
const MAIN_COLLECTION_PUSH_MIN_MS = 15000;
let mainCollectionDeviceKey = null;
function mainCollectionDependencyKey() {
    const device = typeof authoritativeDeviceState !== 'undefined' ? (authoritativeDeviceState || {}) : {};
    const part = d => d ? [d.active_source, d.lifecycle_status, d.selected_mode, d.connected] : null;
    return JSON.stringify([part(device.eeg), part(device.vr),
        activeProtocolRun ? [activeProtocolRun.run_id, activeProtocolRun.status] : null,
        experimentMockRunRequested(), experimentMockRunActive()]);
}
function requestMainCollectionRefresh() {
    if(document.hidden) return null;
    const key = mainCollectionDependencyKey();
    const changed = key !== mainCollectionDeviceKey;
    mainCollectionDeviceKey = key;
    if(!changed && !experimentRendererActive() && Date.now() - mainCollectionReadAt < MAIN_COLLECTION_PUSH_MIN_MS) return null;
    return window.refreshMainCollectionController?.();
}
window.addEventListener('flightdeck-render-lifecycle-change', () => {
    if(experimentRendererActive()) window.refreshMainCollectionController?.();
});
window.requestMainCollectionRefresh = requestMainCollectionRefresh;

window.renderExperimentMockRunMode = function() {
    const mockMode = experimentMockRunRequested() || experimentMockRunActive();
    const banner = document.getElementById('experimentMockRunBanner');
    if(banner) banner.hidden = !mockMode;
    setText('experimentMockEegSource', mockMode ? 'Synthetic EEG emulator' : 'Real hardware required');
    const vrState = authoritativeDeviceState?.vr || {};
    setText('experimentMockVrSource', vrState.active_source === 'emulator'
        ? 'Synthetic VR emulator'
        : vrState.active_source === 'hardware'
        ? 'Real Quest: the Mock Run needs the VR Emulator'
        : 'Select and activate the VR Emulator before starting');
    const setup = document.getElementById('experimentRunSetup');
    const formalAllowed = window.mainExperimentAuthority?.start_allowed === true;
    if(setup) {
        const show = formalAllowed || !!activeProtocolRun || experimentMockRunRequested() || experimentMockRunActive();
        setup.hidden = !show;
        setup.style.display = show ? '' : 'none';
    }
    const setupTitle = document.getElementById('experimentRunSetupTitle');
    if(setupTitle) setupTitle.textContent = mockMode
        ? 'Start Emulator-Only Mock Run'
        : 'Start Server-Authoritative Current Slot';
    const timing = document.getElementById('mockRunTimingGroup');
    if(timing) timing.hidden = !mockMode;
    requestMainCollectionRefresh();
    renderProtocolActionControls();
};

function renderProtocolActionControls() {
    const startBtn = document.getElementById('btnProtocolStart');
    const selected = selectedExperiment();
    const postImpedanceRequired = activeProtocolRun?.status === 'post_impedance_required';

    if(!startBtn) return;
    const mockMode = experimentMockRunRequested() || experimentMockRunActive();
    startBtn.hidden = !mockMode;
    if(!mockMode) return;
    startBtn.classList.toggle('btn--primary', !activeProtocolRun && !mockMode);
    startBtn.classList.toggle('btn--pending', !activeProtocolRun && mockMode);
    startBtn.classList.toggle('btn--danger', !!activeProtocolRun && !postImpedanceRequired);
    startBtn.classList.toggle('btn--secondary', !!activeProtocolRun && postImpedanceRequired);

    if(!selected) {
        startBtn.disabled = true;
        startBtn.textContent = 'Loading Protocol';
        startBtn.title = 'The aliasing protocol has not loaded yet.';
        return;
    }

    if(!activeProtocolRun) {
        if(experimentMockRunRequested()) {
            const ready = experimentMockRunReady();
            startBtn.disabled = !ready;
            startBtn.textContent = ready ? 'Start Mock Run' : 'Mock Run Requires VR Emulator';
            startBtn.title = ready
                ? 'Start a synthetic PIPELINE_TEST rehearsal with no formal-slot effect and no scientific analysis.'
                : 'Select and activate the VR Emulator before starting the mock Run.';
            return;
        }
        // L2 U-08: never a Main start from this panel.
        startBtn.disabled = true;
        startBtn.textContent = 'Mock Run only';
        startBtn.title = 'This panel only starts a rehearsal Mock Run. Start Main with Start at the top of this page.';
        return;
    }

    startBtn.disabled = postImpedanceRequired;
    startBtn.textContent = postImpedanceRequired
        ? 'Post Impedance Required'
        : experimentMockRunActive() ? 'Stop Mock Run' : 'Stop Protocol';
    startBtn.title = postImpedanceRequired
        ? 'Timed epochs are complete. Run post-flight impedance before the run closes.'
        : `Stop active run ${activeProtocolRun.run_id || activeProtocolDisplayName()}`;
}

function selectedProtocolPageHtml(protocol, index) {
    const targets = Array.isArray(protocol.specific_targets) && protocol.specific_targets.length
        ? protocol.specific_targets.join(', ')
        : protocol.measurement_focus?.join(', ') || '';
    const orderMethodLabel = protocol.hypothesis_name === H1_ALIASING_HYPOTHESIS
        ? 'Counterbalancing Method'
        : (protocol.prng_seed ? 'Randomization Method' : 'Presentation Order Method');
    return `
        <article class="experiment-protocol-card" id="experiment-protocol-${escapeHtml(protocol.hypothesis_name)}">
            <header class="experiment-method-header" id="protocolOverview" data-sidebar-anchor="true">
                <div>
                    <div class="experiment-kicker">Hypothesis H${escapeHtml(index + 1)}</div>
                    <h3>${escapeHtml(protocol.display_name || protocol.hypothesis_name)}</h3>
                </div>
            </header>
        <details class="experiment-foldable">
            <summary class="experiment-foldable-summary"><span>Hypothesis & Target Frequencies</span><small>Research question and frequency targets</small></summary>
            <div class="experiment-thesis-grid">
                <section>
                    <span class="experiment-meta-label">Hypothesis</span>
                    <p>${escapeHtml(protocol.hypothesis || protocol.description || '')}</p>
                    <span class="experiment-meta-label" style="margin-top: 12px; display: block;">Research Question</span>
                    <p>${escapeHtml(protocol.research_question || protocol.route_behavior || '')}</p>
                </section>
                <section>
                    <span class="experiment-meta-label">Target Frequencies</span>
                    <p>${escapeHtml(targets)}</p>
                </section>
            </div>
        </details>
        ${protocolDesignPlanHtml(protocol)}
        <details class="experiment-foldable">
            <summary class="experiment-foldable-summary"><span>Methodology</span><small>Conditions, counterbalancing, QC, analysis</small></summary>
            <div class="experiment-methodology-grid">
                ${methodologySectionHtml('Conditions', protocol.conditions, 'protocolConditions')}
                ${methodologySectionHtml(orderMethodLabel, protocol.randomization_method, 'protocolCounterbalancing')}
                ${methodologySectionHtml('Specific Targets', protocol.specific_targets, 'protocolTargets')}
                ${methodologySectionHtml('Analysis Plan', protocol.analysis_method, 'protocolAnalysis')}
                ${methodologySectionHtml('Quality Control', protocol.quality_control, 'protocolQualityControl')}
            </div>
        </details>
        </article>
    `;
}

function renderProtocolCards() {
    const container = document.getElementById('protocolCards');
    if(!container) return;
    if(!protocolDefinitions.length) {
        container.innerHTML = '<div class="experiment-empty-state">Fixed protocol details have not loaded yet.</div>';
        return;
    }
    const protocol = selectedExperiment();
    const selectedIndex = Math.max(0, protocolDefinitions.findIndex(item => item.hypothesis_name === protocol.hypothesis_name));
    applyRecommendedSdDuration(protocol);
    container.innerHTML = selectedProtocolPageHtml(protocol, selectedIndex);
    refreshSidebarObservers();
    if(protocol.hypothesis_name === H1_ALIASING_HYPOTHESIS) {
        refreshAliasingSequencePreview();
    }
    renderProtocolActionControls();
}

window.selectExperimentRunTarget = function(key) {
    const match = protocolDefinitions.find(protocol => protocol.hypothesis_name === key);
    selectedExperimentKey = match ? match.hypothesis_name : null;
    renderProtocolCards();
}

window.handleProtocolStartAction = function() {
    const selected = selectedExperiment();
    if(activeProtocolRun) {
        return window.stopProtocolRun();
    }
    return window.startSelectedProtocolRun();
}

window.startSelectedProtocolRun = function() {
    const protocol = selectedExperiment();
    if(!protocol) {
        log('Cannot launch protocol: no aliasing protocol target is selected.', 'error');
        return;
    }
    if(activeProtocolRun) {
        log('A protocol is already running. Stop it before starting another.', 'warning');
        renderProtocolActionControls();
        return;
    }
    return window.startProtocolRun(protocol.hypothesis_name);
}

function operatorGateInstructionsHtml(gate = {}) {
    const instructions = (gate.instructions || []).map(item => `<li>${escapeHtml(item)}</li>`).join('');
    return instructions ? `<ol class="operator-gate-list">${instructions}</ol>` : '';
}

function operatorGateWiringHtml(gate = {}) {
    const wiring = (gate.wiring_montage || []).map(item => `
        <div class="operator-gate-wire">
            <span>${escapeHtml(item.channel)} ${escapeHtml(item.electrode)}</span>
            <span>${escapeHtml(item.wire)}/${escapeHtml(item.board)}</span>
        </div>
    `).join('');
    return wiring ? `<div class="operator-gate-wire-grid">${wiring}</div>` : '';
}

function operatorGateFailuresHtml(gate = {}) {
    const failed = (gate.failed_electrodes || []).map(item => `
        <div class="operator-gate-failed">
            ${escapeHtml(item.channel)} ${escapeHtml(item.electrode)} | ${escapeHtml(item.wire)}/${escapeHtml(item.board)} | ${escapeHtml(item.z_kohm)} kOhm | ${escapeHtml(item.operator_action)}
        </div>
    `).join('');
    return failed ? `<div>${failed}</div>` : '';
}

function operatorGateControlsHtml(gate = {}) {
    if(String(gate.phase || '').startsWith('postflight')) {
        return `
            <div class="flex-row" style="gap: 8px; flex-wrap: wrap;">
                <button class="btn btn--primary" data-protocol-impedance="post" onclick="checkImpedanceBaseline('post', this)">
                    <span class="spinner"></span><span class="btn-text">Run Post-flight Impedance</span>
                </button>
            </div>
        `;
    }
    const canContinue = gate.can_continue !== false;
    const continueLabel = 'Continue Experiment';
    const preImpedanceButton = String(gate.phase || '').includes('impedance') 
        ? `<button class="btn btn--primary" data-protocol-impedance="pre" onclick="checkImpedanceBaseline('pre', this)">
             <span class="spinner"></span><span class="btn-text">Run Pre-flight Impedance</span>
           </button>` 
        : '';
    return `
        <div class="flex-row" style="gap: 8px; flex-wrap: wrap;">
            ${preImpedanceButton}
            <button class="btn btn--primary" onclick="continueProtocolGate()" ${canContinue ? '' : 'disabled'}>${continueLabel}</button>
        </div>
    `;
}

function renderOperatorGatePanel(gate = {}) {
    const panel = document.getElementById('operatorGatePanel');
    if(!panel) return;
    if(!gate?.active && !gate?.type) {
        panel.style.display = 'none';
        panel.innerHTML = '';
        return;
    }
    panel.style.display = 'grid';
    panel.innerHTML = `
        <div class="operator-gate-title">${escapeHtml(gate.title || 'Operator gate')}</div>
        <div>${escapeHtml(gate.message || gate.issue || 'Complete the checklist before continuing.')}</div>
        ${gate.issue ? `<div class="operator-gate-failed">${escapeHtml(gate.issue)}</div>` : ''}
        ${operatorGateInstructionsHtml(gate)}
        ${operatorGateFailuresHtml(gate)}
        ${operatorGateWiringHtml(gate)}
        ${operatorGateControlsHtml(gate)}
    `;
}

// The order the Run progression panel shows: the running Run's own plan while a
// Run is active, otherwise the Main allocation preview (latestAliasingSequence).
function progressSequence() {
    return PROTOCOL_STATUS.selectProgressSequence(latestProtocolStatus, latestAliasingSequence);
}

// Planned stimulus count of the Run shown, or null when not known.
function plannedStimulusTotal() {
    const status = latestProtocolStatus || {};
    const conductor = status.conductor || status;
    const activeRun = status.active_run || null;
    const n = Number(conductor.planned_blocks || activeRun?.config?.aliasing_sequence?.epoch_count || progressSequence().length || 0);
    return n > 0 ? n : null;
}

// The status poll's view of the progression, advanced by the newest screengrab
// event so the panel and the VR Preview overlay change together.
function protocolProgressModel() {
    const model = statusProgressModel();
    const runId = (activeProtocolRun || latestProtocolStatus?.active_run || {}).run_id || null;
    if(!window.PreviewOverlay || !window.PreviewOverlay.followProgress) return model;
    return window.PreviewOverlay.followProgress(
        model,
        experimentPreviewOverlayState.followIndex ? experimentPreviewOverlayState.followIndex(runId) : null,
        plannedStimulusTotal() || 0,
    );
}

// realign G3: the marks come from the active Run only (protocol_status.js runProgressMarks); the
// allocation preview shown with no active Run, and a last_completed_run left in the status, mark nothing.
function statusProgressModel() {
    return PROTOCOL_STATUS.runProgressMarks(latestProtocolStatus || {}, progressSequence().length || 0);
}

// `scope` is the Run state panel by default; paintProtocolStatus passes its
// off-screen draft so the classes are already right before the draft is
// compared with the page.
function updateAliasingOrderProgressClasses(scope = null) {
    const progress = protocolProgressModel();
    const within = selector => scope
        ? scope.querySelectorAll(selector)
        : document.querySelectorAll(`#protocolRunState ${selector}`);
    const chips = within('[data-epoch-index]');
    chips.forEach(chip => {
        const index = Number(chip.dataset.epochIndex);
        const completed = Number.isFinite(index) && index <= progress.completedThrough;
        const active = Number.isFinite(index) && index === progress.activeIndex;
        chip.classList.toggle('aliasing-rate-chip--completed', completed);
        chip.classList.toggle('aliasing-rate-chip--active', active);
        chip.classList.toggle('aliasing-rate-chip--waiting', !completed && !active);
    });
    within('.aliasing-order-row[data-row-start]').forEach(row => {
        const start = Number(row.dataset.rowStart);
        const end = Number(row.dataset.rowEnd);
        const completed = Number.isFinite(end) && end <= progress.completedThrough;
        const active = Number.isFinite(start) && Number.isFinite(end) && progress.activeIndex !== null && progress.activeIndex >= start && progress.activeIndex <= end;
        row.classList.toggle('aliasing-order-row--completed', completed);
        row.classList.toggle('aliasing-order-row--active', active);
    });
}

function runStateSequenceProgressHtml() {
    const sequence = progressSequence();
    if(!sequence.length || typeof aliasingSequenceOrderGridHtml !== 'function') {
        return '';
    }
    const progress = protocolProgressModel();
    const planned = sequence.length;
    const activeLabel = progress.activeIndex !== null
        ? `Stim ${progress.activeIndex + 1}/${planned}`
        : `${Math.max(0, progress.completedThrough + 1)}/${planned}`;
    return `
        <div class="protocol-sequence-progress" aria-label="Current within-run stimulus progression">
            <div class="protocol-sequence-progress__header">
                <span>Run progression</span>
                <small>${escapeHtml(activeLabel)}</small>
            </div>
            ${aliasingSequenceOrderGridHtml(sequence, {
                ariaLabel: 'Current run stimulus progression',
                columnCount: 4,
            })}
        </div>
    `;
}

// The Run state panel: the protocol status card with the "Run progression"
// block inside it. Both are built together in an off-screen draft and only
// the differences reach the page (static/modules/core/no_redraw.js), so a
// poll or clock tick that brings the same state writes nothing. (The block
// used to be appended to the live panel after each write, so every write
// removed it and every append put it back: the panel was rebuilt every
// second.)
function paintProtocolStatus(el, status) {
    const noRedraw = window.NoRedraw;
    const target = noRedraw ? noRedraw.draft(el) : el;
    target.innerHTML = PROTOCOL_STATUS.renderProtocolStatusHtml(status);
    const panel = target.querySelector('.protocol-status-panel');
    const progressHtml = runStateSequenceProgressHtml();
    if(panel && progressHtml) panel.insertAdjacentHTML('beforeend', progressHtml);
    updateAliasingOrderProgressClasses(target);
    if(noRedraw) noRedraw.commit(target);
    updateAliasingOrderProgressClasses();
}

function experimentConsole() {
    return document.getElementById('experimentLogConsole');
}

function logExperimentProgress(message, level = 'info') {
    const target = experimentConsole();
    if(target) log(message, level, target);
}

let experimentFftConditionKey = null;
let experimentFftSamplesSinceConditionStart = FFT_SIZE;
let experimentFftProtocolHoldMessage = null;

function experimentFftBlockLabel(block = {}) {
    const index = Number(block.index);
    const rate = block.rate_hz ?? '--';
    return `condition ${Number.isFinite(index) ? index + 1 : '--'} (${rate} Hz)`;
}

function updateExperimentFftProtocolState(status = {}) {
    const conductor = status.conductor || status || {};
    const phase = String(conductor.phase || status.phase || '');
    const block = conductor.current_block || {};
    const blockKey = block.index !== undefined
        ? `${activeProtocolRun?.run_id || status.active_run?.run_id || 'run'}:${block.index}:${block.rate_hz ?? ''}`
        : null;
    const holdMessages = {
        preparing_block: `EEG live — filling spectrum window for ${experimentFftBlockLabel(block)}`,
        waiting_vr_ack: `EEG live — awaiting VR ack; spectrum resumes on ${experimentFftBlockLabel(block)}`,
        inter_epoch_stabilization: 'Condition transition - waiting for next FFT data',
        block_complete: 'EEG live — condition complete, holding spectrum for next condition',
    };
    experimentFftProtocolHoldMessage = holdMessages[phase] || null;
    if(phase === 'condition_running' && blockKey && blockKey !== experimentFftConditionKey) {
        experimentFftConditionKey = blockKey;
        experimentFftSamplesSinceConditionStart = 0;
        experimentFftProtocolHoldMessage = `EEG live — filling spectrum window for ${experimentFftBlockLabel(block)}`;
    }
    syncFlightdeckFftProtocolOverlay();
}

function markExperimentFftSamplesReceived(count = 0) {
    const numeric = Number(count);
    if(Number.isFinite(numeric) && numeric > 0) {
        experimentFftSamplesSinceConditionStart += numeric;
    }
    syncFlightdeckFftProtocolOverlay();
}

function experimentFftWaitingText() {
    const conditionSamplesReady = experimentFftSamplesSinceConditionStart >= FFT_SIZE;
    if(experimentFftProtocolHoldMessage && !conditionSamplesReady) {
        return `${experimentFftProtocolHoldMessage} (${Math.max(0, experimentFftSamplesSinceConditionStart)}/${FFT_SIZE})`;
    }
    return experimentFftProtocolHoldMessage;
}

function syncFlightdeckFftProtocolOverlay() {
    if(typeof window.setFlightdeckFftWaitingMessage === 'function') {
        window.setFlightdeckFftWaitingMessage(experimentFftWaitingText());
    }
}

function impedanceStatusColor(result = {}) {
    const z = Number(result.z_kohm);
    if(!Number.isFinite(z)) return 'rgba(15,23,42,0.4)';
    if(z <= 5) return '#34d399';
    if(z < 10) return '#f97316';
    return '#ef4444';
}

function ensureExperimentHeadMap() {
    const target = document.getElementById('experimentHeadMapSvg');
    if(!target || target.dataset.ready === 'true') return target;
    target.dataset.ready = 'true';
    const outline = document.createElementNS("http://www.w3.org/2000/svg", "circle");
    outline.setAttribute("cx", "50");
    outline.setAttribute("cy", "50");
    outline.setAttribute("r", "42");
    outline.setAttribute("class", "experiment-head-outline");
    target.appendChild(outline);

    chList.forEach((ch, idx) => {
        const pos = headNodes[ch];
        if(!pos) return;
        const montage = CHANNEL_MONTAGE[idx];
        const group = document.createElementNS("http://www.w3.org/2000/svg", "g");
        const circle = document.createElementNS("http://www.w3.org/2000/svg", "circle");
        circle.setAttribute("cx", pos[0]);
        circle.setAttribute("cy", pos[1]);
        circle.setAttribute("r", "5");
        circle.setAttribute("id", `experiment-node-${ch}`);
        circle.setAttribute("fill", "rgba(15,23,42,0.4)");
        circle.setAttribute("stroke", montage.color);
        circle.setAttribute("stroke-width", "1.6");
        const text = document.createElementNS("http://www.w3.org/2000/svg", "text");
        text.setAttribute("x", pos[0]);
        text.setAttribute("y", pos[1] - 8);
        text.textContent = ch;
        group.append(circle, text);
        target.appendChild(group);
    });
    return target;
}

// G7: collection finished. The head map is cleared once (the one reset) and says what happened
// until live activity or a new collection replaces the words. Which states are finished is
// pre_run_campaign.js's answer (isFinishedState, plus the Main wait for card files); only the
// words are here. The headings are that page's status line headings.
let experimentHeadMapFinishedText = '';
let headMapCampaignSource = null; // { id, source }: the EEG source seen while that campaign recorded
const HEAD_MAP_FINISHED_WORDS = {
    ended: 'Campaign ended',
    collection_ended: 'Main collection ended',
};
function headMapFinishedWords(status) {
    const campaign = window.PreRunCampaign;
    if(!status || !campaign) return '';
    const deferred = status.state === campaign.MAIN_DEFERRED_STATE;
    const source = typeof currentBoardSource === 'string' && currentBoardSource !== 'idle' ? currentBoardSource : null;
    if(!deferred && !campaign.isFinishedState(status)) {
        if(source && status.campaign_id && campaign.isRunningState(status)) headMapCampaignSource = { id: status.campaign_id, source };
        return '';
    }
    // No card file comes from a simulated board. Only a source seen while this campaign recorded
    // counts; without one the card instruction is shown.
    const seen = headMapCampaignSource && headMapCampaignSource.id === status.campaign_id ? headMapCampaignSource.source : null;
    const cards = seen !== 'emulator';
    if(deferred) return cards ? 'Collection finished: waiting for card files' : 'Collection finished';
    if(status.state === 'complete' && cards) return 'Campaign complete: import the card files on the Data Management page';
    return HEAD_MAP_FINISHED_WORDS[status.state] || 'Campaign complete';
}
document.addEventListener('campaign-status-updated', event => {
    const text = headMapFinishedWords(event.detail?.status);
    const justFinished = text && !experimentHeadMapFinishedText;
    experimentHeadMapFinishedText = text;
    // C4: every status (5 s) repaints the words, so "No new EEG samples" shows without a timer.
    if(justFinished && typeof window.resetRunHeadMapState === 'function') window.resetRunHeadMapState();
    else updateExperimentHeadMap();
});
// end G7

// realign C4 (SH5): the one head-map state. The words say whether samples are arriving; a quiet
// signal (every channel under 2.4 uV, such as a phantom) is never "waiting" and, since pm382, says
// "signal below 2.4 uV (1 s SD)" rather than looking live. During a contact
// scan the chunks already say IMPEDANCE_TEST and the channel being measured, before its result.
// The colours are unchanged. Inputs come from eeg_stream.js (headMapLast*, cleared by the one
// reset resetRunHeadMapState) and the impedance messages.
const HEAD_MAP_STALE_MS = 3000;
// pm382: the one "a channel moves" rule the node colours already used: its 1 s standard deviation
// (headHeatIntensities, uV) / 120 over 0.02, i.e. over 2.4 uV. Display only; no QC rule.
const HEAD_MAP_ACTIVITY_FLOOR = 0.02;
function headMapChannelActivity(intensityUv) {
    return clampValue((Number(intensityUv) || 0) / 120, 0, 1);
}
function headMapState({ impedanceRunning, signalState, impedanceContext, completed, total, lastChunkAt, now, finishedText, quiet } = {}) {
    const live = 'Live EEG Activity';
    if(impedanceRunning || signalState === 'IMPEDANCE_TEST') {
        const n = Number(impedanceContext?.total) || Number(total) || 16;
        const index = Number(impedanceContext?.index);
        const k = Number.isInteger(index) && index >= 1 ? index : Number(completed);
        return {
            state: 'impedance',
            title: 'Impedance Check',
            text: Number.isInteger(k) && k >= 1 ? `Impedance check running: channel ${Math.min(k, n)} of ${n}` : 'Impedance check starting',
        };
    }
    const age = Number.isFinite(lastChunkAt) ? Math.max(0, now - lastChunkAt) : null;
    if(age !== null && age <= HEAD_MAP_STALE_MS) {
        // pm382: samples arrive but no channel moves past the floor (a quiet phantom): say so.
        if(quiet === true) return { state: 'quiet', title: live, text: 'Samples arriving · signal below 2.4 µV (1 s SD) on every channel' };
        return { state: 'live', title: live, text: 'Samples arriving' };
    }
    if(finishedText) return { state: 'finished', title: live, text: finishedText };
    if(age !== null) return { state: 'no_samples', title: live, text: `No new EEG samples for ${Math.round(age / 1000)} s` };
    return { state: 'waiting', title: live, text: 'Waiting for EEG samples' };
}
// pm382: every channel under the activity floor. pm406 F3: judged only once every channel's buffer
// holds the full 1 s window (windowSamples, eeg_stream.js headHeatWindowSamples), so neither the empty
// start after a reset nor the first few samples (a tiny SD) read as quiet; never while a channel is
// railed (a railed channel is not quiet).
function headMapAllQuiet(intensities, railed, buffers, windowSamples) {
    if(!Array.isArray(intensities) || !intensities.length) return false;
    if(!Number.isFinite(windowSamples) || windowSamples <= 0) return false;
    if(!Array.isArray(buffers) || buffers.length < intensities.length) return false;
    if(!buffers.every(buffer => Array.isArray(buffer) && buffer.length >= windowSamples)) return false;
    if(Array.isArray(railed) && railed.some(Boolean)) return false;
    return intensities.every(value => headMapChannelActivity(value) <= HEAD_MAP_ACTIVITY_FLOOR);
}
// pm426: the status line must stay readable when the signal sits at the floor. A shown 'live' or
// 'quiet' line is kept for at least this long before it gives way to the other of the two. Display
// only: headMapState, and the node colours and tooltips, are not held. Every other change (samples
// stopped, waiting, impedance, finished, and back to samples) shows at once, as does `urgent`
// (a railed channel), so a problem is never delayed.
const HEAD_MAP_HOLD_MS = 5000;
let headMapShown = null; // the view on the status line, and when its state was first shown
function headMapHeldView(view, now, urgent) {
    const held = state => state === 'live' || state === 'quiet';
    const changed = !headMapShown || headMapShown.view.state !== view.state;
    if(changed && !urgent && headMapShown && held(headMapShown.view.state) && held(view.state)
        && now - headMapShown.since < HEAD_MAP_HOLD_MS) return headMapShown.view;
    headMapShown = { view, since: changed ? now : headMapShown.since };
    return view;
}
// end C4

function updateExperimentHeadMap() {
    if(!ensureExperimentHeadMap()) return;
    const title = document.getElementById('experimentHeadMapTitle');
    const view = headMapState({
        impedanceRunning: experimentImpedanceRunning,
        // typeof: a cached older eeg_stream.js has no headMapLast* (then the scan words wait for a result).
        signalState: typeof headMapLastSignalState === 'undefined' ? null : headMapLastSignalState,
        impedanceContext: typeof headMapLastImpedanceContext === 'undefined' ? null : headMapLastImpedanceContext,
        completed: impedanceCompletedCount,
        total: impedanceExpectedCount > 1 ? impedanceExpectedCount : NUM_CHANNELS,
        lastChunkAt: typeof headMapLastChunkAt === 'undefined' ? null : headMapLastChunkAt,
        now: Date.now(),
        finishedText: experimentHeadMapFinishedText,
        // typeof: as above, an older cached eeg_stream.js has no headHeatWindowSamples (then never quiet).
        quiet: typeof headHeatWindowSamples === 'function'
            && headMapAllQuiet(headHeatIntensities, headHeatRailed, headHeatBuffers, headHeatWindowSamples()),
    });
    const impedanceActive = view.state === 'impedance';
    chList.forEach((ch, idx) => {
        const node = document.getElementById(`experiment-node-${ch}`);
        if(!node) return;
        const channel = `CH${String(idx + 1).padStart(2, '0')}`;
        const result = latestImpedanceResults[channel] || null;
        const activity = impedanceActive ? 0 : headMapChannelActivity(headHeatIntensities[idx]);
        const activityColor = headHeatRailed[idx] ? '#ef4444' : CHANNEL_MONTAGE[idx].color;
        const impedanceColor = result ? impedanceStatusColor(result) : "rgba(148,163,184,0.55)";
        node.setAttribute("fill", impedanceActive
            ? (result ? impedanceColor : "rgba(15,23,42,0.36)")
            : (activity > HEAD_MAP_ACTIVITY_FLOOR ? "rgba(255,255,255,0.08)" : "rgba(15,23,42,0.18)"));
        node.setAttribute("fill-opacity", impedanceActive ? "1" : String((0.22 + activity * 0.62).toFixed(2)));
        node.setAttribute("stroke", impedanceActive ? impedanceColor : activityColor);
        node.setAttribute("stroke-width", impedanceActive ? (result ? "2.4" : "1.4") : String((1.4 + activity * 3.4).toFixed(2)));
        node.style.filter = impedanceActive ? '' : (activity > 0.08 ? `drop-shadow(0 0 ${Math.round(3 + activity * 8)}px ${activityColor})` : '');
        node.setAttribute("title", impedanceActive
            ? (result ? `${channel} ${ch}: ${Number.isFinite(Number(result.z_kohm)) ? Number(result.z_kohm).toFixed(2) : result.z_kohm} kOhm` : `${channel} ${ch}: waiting for impedance`)
            : (view.state === 'quiet' ? `${channel} ${ch}: signal below 2.4 µV (1 s SD)` : `${channel} ${ch}: live activity`));
    });
    const status = document.getElementById('experimentHeadMapStatus');
    if(title && title.textContent !== view.title) title.textContent = view.title;
    const line = headMapHeldView(view, Date.now(), typeof headHeatRailed !== 'undefined' && headHeatRailed.some(Boolean));
    if(status && status.dataset.state !== line.state) status.dataset.state = line.state; // pm433: the style wraps all but live and quiet
    if(status && status.textContent !== line.text) status.textContent = line.text;
    if(status && status.title !== line.text) status.title = line.text; // the full words when the line is cut
}

function updateExperimentPreviewOverlay(event = null) {
    const now = Date.now();
    const conductor = latestProtocolStatus?.conductor || latestProtocolStatus || {};
    const activeRun = activeProtocolRun || latestProtocolStatus?.active_run || null;
    const block = conductor.current_block || {};
    const visualState = event?.visual_state || block.visual_state || sourcePreviewState || '--';
    // This preview is condition/request state only. It never treats nominal,
    // callback, ADB, or verified evidence as the requested factor.
    const explicitRequestedRate = Number(event?.requested_target_rate_hz);
    const legacyRequestedRate = Number(event?.refresh_rate_hz);
    const blockRequestedRate = Number(block.rate_hz);
    const refresh = Number.isFinite(explicitRequestedRate) && explicitRequestedRate > 0
        ? explicitRequestedRate
        : (Number.isFinite(legacyRequestedRate) && legacyRequestedRate > 0
            ? legacyRequestedRate
            : (Number.isFinite(blockRequestedRate) && blockRequestedRate > 0
                ? blockRequestedRate
                : sourcePreviewRate || null));
    window.experimentActiveRefreshRateHz = refresh;
    const runStartedAt = activeRun?.started_at || null;
    const totalTime = runStartedAt ? formatElapsed(runStartedAt) : '00:00';

    if(event?.visual_state && event.visual_state !== experimentQuestPreviewConditionState) {
        experimentQuestPreviewConditionState = normalizeVisualLabel(event.visual_state);
        experimentQuestPreviewConditionStartedAt = now;
    } else if(block.index !== undefined && block.index !== null) {
        const nextState = normalizeVisualLabel(block.visual_state || visualState);
        if(nextState !== experimentQuestPreviewConditionState) {
            experimentQuestPreviewConditionState = nextState;
            experimentQuestPreviewConditionStartedAt = now;
        }
    }

    const conditionTime = experimentQuestPreviewConditionStartedAt
        ? formatDurationMs(now - experimentQuestPreviewConditionStartedAt)
        : '00:00';
    // Refresh, Capture and Frame come from the one frame snapshot (preview_overlay.js).
    const shown = experimentPreviewOverlayState.view({
        runId: activeRun?.run_id || null,
        commandedHz: refresh,
    });

    setText('experimentPreviewTotalTime', totalTime);
    setText('experimentPreviewConditionTime', conditionTime);
    setText('experimentPreviewState', intendedVisualLabel(visualState)); // P9 (g): intended, not measured
    setText('experimentPreviewRefresh', shown.refresh);
    setText('experimentPreviewFrameAge', shown.frame);
    setText('experimentPreviewCapture', shown.capture);
    const captureEl = document.getElementById('experimentPreviewCapture');
    if(captureEl) captureEl.title = shown.captureFile ? `File: ${shown.captureFile}` : '';
}

// B2: the Campaign page's VR preview image is fetched only while that page is open and the tab
// is visible. A capture or saved screenshot announced meanwhile is remembered (the latest only)
// and loaded once when the page is shown again (the view/visibility lifecycle event, core/ui.js).
// "Shown" is eeg_stream.js experimentRendererActive() (Campaign page open, tab visible).
// The preview's text and its epoch memory still follow every announcement.
let experimentQuestPreviewPending = null; // { live: reason } or { src: saved image URL }
window.addEventListener('flightdeck-render-lifecycle-change', () => {
    if(!experimentQuestPreviewPending || !experimentRendererActive()) return;
    const pending = experimentQuestPreviewPending;
    experimentQuestPreviewPending = null;
    if(pending.src) {
        const img = document.getElementById('experimentQuestPreviewImage');
        if(img) img.src = pending.src;
    } else {
        loadExperimentQuestPreview(pending.live);
    }
});

async function loadExperimentQuestPreview(reason = 'condition change') {
    const img = document.getElementById('experimentQuestPreviewImage');
    const placeholder = document.getElementById('experimentQuestPreviewPlaceholder');
    const status = document.getElementById('experimentQuestPreviewStatus');
    if(!img || !placeholder || !status || experimentQuestPreviewInFlight) return;
    if(!experimentRendererActive()) { experimentQuestPreviewPending = { live: reason }; return; }
    experimentQuestPreviewInFlight = true;
    try {
        const response = await fetch(`/api/quest/screenshot.png?t=${Date.now()}`, { cache: 'no-store' });
        if(!response.ok) throw new Error(`HTTP ${response.status}`);
        const blob = await response.blob();
        if(experimentQuestPreviewObjectUrl) URL.revokeObjectURL(experimentQuestPreviewObjectUrl);
        experimentQuestPreviewObjectUrl = URL.createObjectURL(blob);
        img.src = experimentQuestPreviewObjectUrl;
        img.style.display = 'block';
        placeholder.style.display = 'none';
        status.textContent = `${reason} @ ${new Date().toLocaleTimeString()}`;
        status.style.color = 'var(--text-secondary)';
        experimentQuestPreviewLastFrameAt = Date.now();
        experimentQuestPreviewCaptureLabel = reason;
        experimentPreviewOverlayState.noteFrame({
            runId: (activeProtocolRun || latestProtocolStatus?.active_run || {}).run_id || null,
            label: reason,
            commandedHz: window.experimentActiveRefreshRateHz,
            at: Date.now(),
        });
        updateExperimentPreviewOverlay();
    } catch(err) {
        img.style.display = 'none';
        placeholder.style.display = 'block';
        status.textContent = `Preview unavailable: ${err.message}`;
        status.style.color = 'var(--accent-rose)';
    } finally {
        experimentQuestPreviewInFlight = false;
    }
}

async function loadExperimentQuestPreviewFromRunScreenshot(event = {}) {
    const img = document.getElementById('experimentQuestPreviewImage');
    const placeholder = document.getElementById('experimentQuestPreviewPlaceholder');
    const status = document.getElementById('experimentQuestPreviewStatus');
    const run = activeProtocolRun || latestProtocolStatus?.active_run || {};
    const hypothesis = run.hypothesis_name || latestProtocolStatus?.hypothesis_name || 'aliasing_nyquist_proof';
    const runId = event.run_id || run.run_id;
    const filename = event.filename;
    if(!img || !placeholder || !status || !runId || !filename) return;

    const relPath = event.image_path || `${hypothesis}/${runId}/screenshots/${filename}`;
    const imageUrl = `/api/data/image?${new URLSearchParams({ path: relPath }).toString()}`;
    if(experimentRendererActive()) { img.src = imageUrl; experimentQuestPreviewPending = null; }
    else experimentQuestPreviewPending = { src: imageUrl }; // B2: loaded when the page is shown
    img.style.display = 'block';
    placeholder.style.display = 'none';
    experimentQuestPreviewLastFrameAt = Date.now();
    experimentQuestPreviewCaptureLabel = event.label || filename;
    experimentPreviewOverlayState.noteFrame({
        runId,
        label: event.label || filename,
        sequenceIndex: event.sequence_index,
        total: plannedStimulusTotal(),
        filename,
        refreshHz: event.requested_target_rate_hz ?? event.refresh_rate_hz,
        commandedHz: window.experimentActiveRefreshRateHz,
        at: Date.now(),
    });
    const shownLabel = window.PreviewOverlay
        ? window.PreviewOverlay.epochCaptureText({ label: event.label || 'Screengrab', sequenceIndex: event.sequence_index, total: plannedStimulusTotal(), filename })
        : { text: event.label || 'Screengrab', file: '' };
    status.textContent = `${shownLabel.text} saved @ ${new Date().toLocaleTimeString()}${shownLabel.file ? ` (${shownLabel.file})` : ''}`;
    status.style.color = 'var(--text-secondary)';
    updateExperimentPreviewOverlay(event);
    if(typeof repaintProtocolStatus === 'function') repaintProtocolStatus();
}

window.handleRunScreenshotPreview = function(event = {}) {
    loadExperimentQuestPreviewFromRunScreenshot(event).catch(err => {
        const status = document.getElementById('experimentQuestPreviewStatus');
        if(status) {
            status.textContent = `Saved preview unavailable: ${err.message}`;
            status.style.color = 'var(--accent-rose)';
        }
    });
};

function maybeUpdateExperimentQuestPreview(status = {}) {
    const conductor = status.conductor || status;
    const event = String(conductor.last_event || '');
    updateExperimentPreviewOverlay();
    if(activeProtocolRun) return;
    if(!['condition_start', 'inter_epoch_stabilization'].includes(event)) return;
    const block = conductor.current_block || {};
    const key = [
        activeProtocolRun?.run_id || status.active_run?.run_id || 'run',
        event,
        block.index ?? '--',
        block.rate_hz ?? '--',
    ].join(':');
    if(key === experimentQuestPreviewEventKey) return;
    experimentQuestPreviewEventKey = key;
    const reason = event === 'condition_start'
        ? `Condition ${Number(block.index ?? -1) + 1} ${block.rate_hz || '--'} Hz`
        : 'Refresh stabilization (WHITE)';
    setTimeout(() => loadExperimentQuestPreview(reason), 180);
}

// realign D1/G3: one reset keyed on the attempt. Main's run_id is the same for every attempt, so
// each memory the Run state panel keeps per Run is cleared when a new attempt starts: grid marks
// (from the status), VR Preview image and its epoch memory, ETA memory, the console step header,
// the head map with its impedance results and count (eeg_stream.js resetRunHeadMapState, SH5).
let runAttemptTracker = null;

function resetRunDisplayState() {
    if(experimentPreviewOverlayState.reset) experimentPreviewOverlayState.reset();
    const img = document.getElementById('experimentQuestPreviewImage');
    const placeholder = document.getElementById('experimentQuestPreviewPlaceholder');
    const previewStatus = document.getElementById('experimentQuestPreviewStatus');
    if(experimentQuestPreviewObjectUrl) {
        try { URL.revokeObjectURL(experimentQuestPreviewObjectUrl); } catch(_err) { /* already gone */ }
        experimentQuestPreviewObjectUrl = null;
    }
    if(img) { img.removeAttribute('src'); img.style.display = 'none'; }
    if(placeholder) placeholder.style.display = 'block';
    if(previewStatus) { previewStatus.textContent = 'New Run: waiting for the first headset image.'; previewStatus.style.color = ''; }
    experimentQuestPreviewEventKey = null;
    experimentQuestPreviewPending = null;
    experimentQuestPreviewLastFrameAt = null;
    experimentQuestPreviewCaptureLabel = '--';
    experimentQuestPreviewConditionState = '--';
    experimentQuestPreviewConditionStartedAt = null;
    experimentFftConditionKey = null;
    if(PROTOCOL_STATUS?.resetPageRunProgress) PROTOCOL_STATUS.resetPageRunProgress();
    if(typeof window.resetProtocolStepLogger === 'function') window.resetProtocolStepLogger();
    if(typeof window.resetRunHeadMapState === 'function') window.resetRunHeadMapState();
}

function noteRunAttempt(status) {
    if(!runAttemptTracker && typeof PROTOCOL_STATUS !== 'undefined' && PROTOCOL_STATUS?.createRunAttemptTracker) {
        runAttemptTracker = PROTOCOL_STATUS.createRunAttemptTracker();
    }
    if(runAttemptTracker && runAttemptTracker.observe(status)) resetRunDisplayState();
}
window.noteRunAttempt = noteRunAttempt;
// end realign D1/G3

let lastLoggedAbortReason = null;
// The one abort line, once per console: both the protocol_run_aborted message
// (eeg_stream.js) and the aborted protocol status that follows it come here.
function logRunAbortOnce(abortReason) {
    if(!abortReason || abortReason === lastLoggedAbortReason) return;
    lastLoggedAbortReason = abortReason;
    const abortHtml = PROTOCOL_STATUS?.abortLogHtml ? PROTOCOL_STATUS.abortLogHtml(abortReason) : null;
    const abortOpts = abortHtml ? { html: true } : null;
    const expTarget = experimentConsole();
    for(const target of new Set([logConsole, expTarget].filter(Boolean))) {
        log(abortHtml || `Protocol run aborted: ${abortReason}`, 'error', target, abortOpts);
    }
}
window.logRunAbortOnce = logRunAbortOnce;

function renderProtocolStatus(status = {}) {
    const el = document.getElementById('protocolStatus');
    const normalizedStatus = status.protocol && typeof status.protocol === 'object'
        ? { ...status.protocol, conductor: status.conductor, operator_gate: status.operator_gate, last_completed_run: status.last_completed_run || status.conductor?.last_completed_run }
        : status;
    noteRunAttempt(normalizedStatus);
    latestProtocolStatus = normalizedStatus;
    const active = normalizedStatus.active_run;
    activeProtocolRun = active || null;
    const conductor = normalizedStatus.conductor || normalizedStatus;
    // Surface an auto-abort prominently: without this the run dies silently
    // (the board stops, the stream ends) and the operator has no idea why.
    const abortReason = conductor?.abort_reason || active?.abort_reason;
    const isAborted = String(conductor?.phase || '') === 'aborted' || String(active?.status || '') === 'aborted';
    if(isAborted && abortReason) {
        logRunAbortOnce(abortReason);
    } else if(!isAborted) {
        lastLoggedAbortReason = null;
    }
    updateAliasingOrderProgressClasses();
    maybeUpdateExperimentQuestPreview(normalizedStatus);
    updateExperimentFftProtocolState(normalizedStatus);
    renderProtocolActionControls();
    renderOperatorGatePanel(normalizedStatus.operator_gate?.active ? normalizedStatus.operator_gate : null);
    if(!el) return;
    if(PROTOCOL_STATUS?.renderProtocolStatusHtml) {
        paintProtocolStatus(el, normalizedStatus);
        logProtocolStatusSnapshot(normalizedStatus);
        return;
    }
    el.textContent = active
        ? `${active.run_id}\n${active.status || 'active'}`
        : conductor?.phase && conductor.phase !== 'idle'
        ? `No active protocol run.\nConductor: ${conductor.phase}`
        : 'No active protocol run.';
}

// Repaints the Run state panel from the last status the server sent. Called
// when its other input changes: the Run allocation's sequence, which loads
// separately (protocols.js), and the clock below.
function repaintProtocolStatus() {
    const el = document.getElementById('protocolStatus');
    if (!el || !latestProtocolStatus || !PROTOCOL_STATUS?.renderProtocolStatusHtml) return;
    paintProtocolStatus(el, latestProtocolStatus);
}

// The one job of this 1 s timer is the "Elapsed / ETA" clock, which counts
// from the run's start time between status polls. Without a running clock
// there is nothing new to show, so it does nothing; with one, only the
// clock's text changes on the page. Everything else the panel shows is
// repainted by renderProtocolStatus when the server sends it, or by
// repaintProtocolStatus when the sequence loads.
// B2: the Run state clock ticks only while the Campaign page is open and the tab is visible;
// the view/visibility lifecycle event (core/ui.js) repaints it at once on return.
function protocolStatusClockTick() {
    if (!latestProtocolStatus || !PROTOCOL_STATUS?.hasLiveClock?.(latestProtocolStatus)) return false;
    if (!experimentRendererActive()) return false; // eeg_stream.js: Campaign page open, tab visible
    repaintProtocolStatus();
    return true;
}
setInterval(protocolStatusClockTick, 1000);
window.addEventListener('flightdeck-render-lifecycle-change', () => protocolStatusClockTick());
// end B2 Run state clock

async function loadProtocolDefinitions() {
    try {
        const res = await apiGet('/api/protocols');
        protocolDefinitions = res.protocols || [];
        renderProtocolCards();
    } catch(err) {
        protocolDefinitions = [];
        const container = document.getElementById('protocolCards');
        if(container) {
            container.innerHTML = `<div class="experiment-empty-state">Could not load aliasing protocol: ${escapeHtml(err.message)}</div>`;
        }
        const list = document.getElementById('experimentRunTargetMenu');
        if(list) {
            list.innerHTML = `<div class="sidebar-experiment-empty">Could not load aliasing protocol.</div>`;
        }
        log(`Could not load protocol definitions: ${err.message}`, 'error');
    }
}

async function refreshProtocolStatus() {
    try {
        renderProtocolStatus(await apiGet('/api/protocols/status'));
    } catch(err) {}
}

window.startProtocolRun = async function(hypothesisName) {
    if(!boardActive) {
        log('Cannot launch protocol: board is not streaming.', 'error');
        switchView('view-eeg-flightdeck');
        return null;
    }
    const protocol = protocolDefinitions.find(item => item.hypothesis_name === hypothesisName) || selectedExperiment();
    const sdDurationOverride = manualSdDurationOverride(protocol);
    const payload = {
        operator_label: document.getElementById('protocolOperatorLabel')?.value || null,
        repetition_note: document.getElementById('protocolRepetitionNote')?.value || null,
    };
    if(sdDurationOverride) payload.sd_duration = sdDurationOverride;
    const headsetModel = textOrNull(document.getElementById('vrModel')?.textContent) || textOrNull(adbHeadsetModel);
    const adbSerial = textOrNull(document.getElementById('vrSerial')?.textContent);
    const refreshRateHz = numberFromText(document.getElementById('vrRefresh')?.textContent) || numberFromText(sourcePreviewRate);
    const brightnessPercent = numberFromText(questPreviewBrightness);
    if(headsetModel) payload.headset_model = headsetModel;
    if(adbSerial) payload.adb_serial = adbSerial;
    if(Number.isFinite(refreshRateHz) && refreshRateHz > 0) payload.refresh_rate_hz = Math.round(refreshRateHz);
    if(Number.isFinite(brightnessPercent)) payload.brightness_percent = Math.max(0, Math.min(100, Math.round(brightnessPercent)));
    const mockRun = hypothesisName === H1_ALIASING_HYPOTHESIS && experimentMockRunRequested();
    // L2 U-08: this panel never starts a Main Run. Main is started only by
    // Arm and Start (/api/campaign/start), which asks the operator first.
    if(hypothesisName === H1_ALIASING_HYPOTHESIS && !mockRun) {
        const refusal = 'Not started: this panel only starts a rehearsal Mock Run. Start Main with Start at the top of the Campaign page. (main_start_not_from_this_panel)';
        log(refusal, 'warning');
        logExperimentProgress(refusal, 'warning');
        return null;
    }
    if(mockRun) {
        const mockDuration = Number(document.getElementById('mockRunEpochDuration')?.value || 1);
        payload.mock_epoch_duration_s = Number.isFinite(mockDuration) ? mockDuration : 1;
    }
    if(hypothesisName !== H1_ALIASING_HYPOTHESIS) {
        payload.auto_execute = true;
        payload.operator_gated = true;
    }
    try {
        const endpoint = hypothesisName === H1_ALIASING_HYPOTHESIS
            ? '/api/experiments/experiment1.v1/mock-run/start'
            : `/api/protocols/${encodeURIComponent(hypothesisName)}/start`;
        const res = await apiPost(endpoint, payload);
        if(res.error) {
            log(`Protocol launch failed: ${res.error}`, 'error');
            logExperimentProgress(`Protocol launch failed: ${res.error}`, 'error');
            return null;
        }
        renderProtocolStatus({ active_run: res, conductor: res.conductor, operator_gate: res.operator_gate });
        window.renderExperimentMockRunMode();
        if(hypothesisName === H1_ALIASING_HYPOTHESIS) {
            refreshAliasingHistoryViews();
        }
        log(`Protocol started: ${res.run_id}`, 'success');
        logExperimentProgress(`Protocol started: ${res.run_id}`, 'success');
        if(res.operator_gate?.active) {
            renderOperatorGatePanel(res.operator_gate);
            log('Complete the operator checklist and pre-flight impedance before timed epochs start.', 'warning');
            logExperimentProgress('Pre-flight checklist and impedance gate are waiting.', 'warning');
        }
        // Do NOT auto-open the WebXR page in a PC browser tab. The VR display is
        // driven on the REAL headset by the conductor (ADB immersive entry) or
        // synthetically by the VR emulator. A window.open tab registered as the
        // run's role="vr" client but — throttled in the background — never ACKed
        // conditions, masking the real headset ("delivered to 1 VR client" with no
        // ACK) and timing out the run. Use the flightdeck preview for a PC view.
        return res;
    } catch(err) {
        log(`Protocol launch error: ${err.message}`, 'error');
        logExperimentProgress(`Protocol launch error: ${err.message}`, 'error');
        return null;
    }
}

window.continueProtocolGate = async function() {
    try {
        const res = await apiPost('/api/protocols/continue', {});
        if(res.error) {
            log(`Continue blocked: ${res.error}`, 'error');
            renderProtocolStatus({ active_run: res.active_run, conductor: res.conductor, operator_gate: res.operator_gate });
            return;
        }
        log('Protocol gate continued.', 'success');
        logExperimentProgress('Protocol gate continued.', 'success');
        await refreshProtocolStatus();
    } catch(err) {
        log(`Continue error: ${err.message}`, 'error');
    }
}

window.stopProtocolRun = async function() {
    try {
        const res = await apiPost('/api/protocols/stop');
        if(res.error) {
            log(`Protocol stop failed: ${res.error}`, 'error');
            return;
        }
        log(`Protocol stopped: ${res.run_id || res.status}`, 'success');
        logExperimentProgress(`Protocol stopped: ${res.run_id || res.status}`, 'success');
        await refreshProtocolStatus();
        refreshAliasingHistoryViews();
        await refreshDataManagement();
        await refreshAnalysisRuns();
    } catch(err) {
        log(`Protocol stop error: ${err.message}`, 'error');
    }
}

function renderSandboxConditionResult(result) {
    const el = document.getElementById('sandboxConditionResult');
    if (!el) return;

    if (!result || result.error) {
        el.style.color = 'var(--accent-rose)';
        const reverse = result?.adb_reverse;
        el.textContent = [
            result?.error || 'Condition launch failed.',
            reverse ? `usb_reverse: ${reverse.status || '--'} ${reverse.message || ''}`.trim() : null,
        ].filter(Boolean).join('\n');
        return;
    }

    const adb = result.adb || {};
    const guardian = result.continue_without_tracking || {};
    const browserStop = result.browser_stop || {};
    const reverse = result.adb_reverse || {};
    const immersive = result.immersive || {};
    const resultRateHz = typeof positiveNumber === 'function' ? positiveNumber(result.rate_hz) : Number(result.rate_hz);
    if (typeof syncQuestPreviewFromStatus === 'function') {
        syncQuestPreviewFromStatus(result.quest_emulator ? result : {
            visual_state: result.visual_state,
            rate_hz: result.rate_hz,
        }, {
            ackLabel: result.visual_state && resultRateHz
                ? `${normalizeVisualLabel(result.visual_state)} @ ${Math.round(resultRateHz)}Hz`
                : null,
            updateSourceRate: true,
        });
    }
    el.style.color = ['launched', 'sent', 'ready', 'set'].includes(result.status) ? 'var(--accent-emerald)' : 'var(--accent-rose)';
    el.textContent = [
        `status: ${result.status}`,
        result.message || null,
        result.connection_mode ? `connection: ${result.connection_mode}` : null,
        result.visual_state ? `state: ${result.visual_state}` : null,
        result.rate_hz ? `rate_hz: ${result.rate_hz}` : null,
        result.commands_sent !== undefined ? `commands_sent: ${result.commands_sent}` : null,
        result.session ? `session: ${result.session.session_id || '--'}` : null,
        result.launch_url ? `launch_url: ${result.launch_url}` : null,
        reverse.status ? `usb_reverse: ${reverse.status || '--'} ${reverse.message || ''}`.trim() : null,
        guardian.status ? `guardian: ${guardian.status || 'skipped'} ${guardian.message || ''}`.trim() : null,
        (result.link_stop && result.link_stop.status) ? `link_stop: ${result.link_stop.status} ${result.link_stop.message || ''}`.trim() : null,
        browserStop.status ? `browser_stop: ${browserStop.status || 'skipped'} ${browserStop.message || ''}`.trim() : null,
        adb.status ? `adb: ${adb.status || '--'} ${adb.message || ''}`.trim() : null,
        immersive.status ? `immersive: ${immersive.status || 'skipped'} ${immersive.message || ''}`.trim() : null,
    ].filter(Boolean).join('\n');
}

function setRemoteStep(id, state, label) {
    const el = document.getElementById(id);
    if (!el) return;
    el.classList.remove('ok', 'warn', 'error');
    if (state) el.classList.add(state);
    const value = el.querySelector('strong');
    if (value) value.textContent = label || 'idle';
}

function resetRemoteStartSteps() {
    [
        'remoteStepReverse',
        'remoteStepGuardian',
        'remoteStepBrowser',
        'remoteStepImmersive',
        'remoteStepFocus',
        'remoteStepPreview',
    ].forEach(id => setRemoteStep(id, '', 'idle'));
}

function renderRemoteStartSteps(result) {
    if (!result) {
        resetRemoteStartSteps();
        return;
    }

    const reverse = result.adb_reverse || {};
    const adb = result.adb || {};
    const immersive = result.immersive || {};
    const browserStop = result.browser_stop || {};
    const guardian = result.continue_without_tracking || {};

    setRemoteStep(
        'remoteStepReverse',
        reverse.status === 'ok' ? 'ok' : (result.connection_mode === 'usb' ? 'error' : 'warn'),
        reverse.status === 'ok' ? 'ok' : (reverse.status || 'skipped')
    );
    setRemoteStep(
        'remoteStepGuardian',
        ['ok', 'not_present', 'fallback_tapped'].includes(guardian.status) ? 'ok' : (guardian.status ? 'error' : 'warn'),
        guardian.status || 'skipped'
    );
    setRemoteStep(
        'remoteStepBrowser',
        adb.status === 'ok' ? 'ok' : 'error',
        browserStop.status === 'ok' ? 'restarted' : (adb.status || result.status || 'error')
    );
    setRemoteStep(
        'remoteStepImmersive',
        immersive.status === 'ok' ? 'ok' : (immersive.status ? 'error' : 'warn'),
        immersive.status || 'skipped'
    );
    setRemoteStep('remoteStepFocus', 'warn', 'checking');
    setRemoteStep('remoteStepPreview', 'warn', 'queued');
}

function renderQuestFocusStatus(result) {
    const el = document.getElementById('questFocusStatus');
    if (!el) return;

    if (!result || result.status !== 'ok') {
        el.style.color = 'var(--accent-rose)';
        el.textContent = `VR focus error: ${result?.message || 'Unknown error'}`;
        setRemoteStep('remoteStepFocus', 'error', 'error');
        return;
    }

    const visible = result.browser_is_visible_vr === true;
    const linkActive = result.link_streaming_active === true;
    el.style.color = visible ? 'var(--accent-emerald)' : 'var(--accent-amber)';
    el.textContent = [
        `browser_visible_vr: ${visible ? 'yes' : 'no'}`,
        `immersive_app: ${result.immersive_app || '--'}`,
        `rendering_clients: ${result.rendering_clients || '--'}`,
        `window_focus: ${result.window_focus || '--'}`,
        `top_activity: ${result.top_activity || '--'}`,
        linkActive ? `link_streaming: active` : null,
        linkActive && result.link_streaming_hint ? result.link_streaming_hint : null,
    ].filter(Boolean).join('\n');
    setRemoteStep('remoteStepFocus', visible ? 'ok' : (linkActive ? 'error' : 'warn'), visible ? 'browser' : (linkActive ? 'link mode' : 'not browser'));
}

window.refreshQuestFocusStatus = async function(btn = null) {
    setLoading(btn, true);
    try {
        const result = await apiGet('/api/quest/vr_focus_status');
        renderQuestEmulatorFromResponse(result);
        if (typeof syncQuestPreviewFromStatus === 'function') {
            syncQuestPreviewFromStatus(result, { recordAck: false });
        }
        renderQuestFocusStatus(result);
        log(`Quest VR focus: ${result.browser_is_visible_vr ? 'Browser immersive' : (result.immersive_app || result.message || result.status)}`, result.browser_is_visible_vr ? 'success' : 'warning', vrLogConsole);
        return result;
    } catch(err) {
        const result = { status: 'error', message: err.message };
        renderQuestFocusStatus(result);
        log(`Quest VR focus error: ${err.message}`, 'error', vrLogConsole);
        return result;
    } finally {
        setLoading(btn, false);
    }
}

function sandboxConditionPayload(visualState = null) {
    return {
        color: visualState || 'WHITE',
        rate_hz: Number(document.getElementById('sandboxConditionRate')?.value || 90),
    };
}

window.launchSandboxVrClient = async function(btn = null) {
    const payload = {
        ...sandboxConditionPayload(),
        duration_s: 36000000,
        connection_mode: 'usb',
        continue_without_tracking: document.getElementById('sandboxLaunchContinueWithoutTracking')?.checked !== false,
        restart_browser: document.getElementById('sandboxLaunchRestartBrowser')?.checked !== false,
        enter_immersive: document.getElementById('sandboxLaunchEnterImmersive')?.checked !== false,
        immersive_delay_ms: 2500,
    };

    setLoading(btn, true);
    resetRemoteStartSteps();
    setRemoteStep('remoteStepReverse', 'warn', 'starting');
    try {
        const res = await apiPost('/api/sandbox/headset_launch', payload);
        renderSandboxConditionResult(res);
        if (res.emulator) renderEmulatorStatus(res.emulator);
        renderQuestEmulatorFromResponse(res);
        renderRemoteStartSteps(res);
        if (res.session) {
            setActiveSession(res.session);
        }
        if (!res.error) noteSourceCommand({ visualState: payload.color, rateHz: payload.rate_hz });
        log(`VR client launch ${payload.color}: ${res.status || res.error}`, res.status === 'launched' ? 'success' : 'error', vrLogConsole);
        if (res.status === 'launched') {
            await window.refreshQuestFocusStatus();
            await refreshQuestPreview();
            setRemoteStep('remoteStepPreview', 'ok', 'captured');
        }
    } catch(err) {
        renderSandboxConditionResult({ error: err.message });
        renderRemoteStartSteps({ status: 'error', adb: { status: 'error' } });
        log(`VR client launch error: ${err.message}`, 'error', vrLogConsole);
    } finally {
        setLoading(btn, false);
    }
}

window.switchSandboxCondition = async function(visualState, btn = null) {
    if(!activeSession || activeSession.mode !== 'sandbox') {
        renderSandboxConditionResult({ error: 'No active sandbox session. Launch the VR client once first.' });
        log('No active sandbox session for condition switch.', 'error', vrLogConsole);
        return;
    }

    const payload = {
        session_id: activeSession.session_id,
        ...sandboxConditionPayload(visualState),
    };

    setLoading(btn, true);
    try {
        const res = await apiPost('/api/sandbox/condition', payload);
        renderSandboxConditionResult(res);
        if (res.emulator) renderEmulatorStatus(res.emulator);
        renderQuestEmulatorFromResponse(res);
        if (res.session) setActiveSession(res.session);
        if (!res.error) noteSourceCommand({ visualState, rateHz: payload.rate_hz });
        log(`Sandbox condition ${visualState}: ${res.status || res.error}`, res.status === 'sent' ? 'success' : 'error', vrLogConsole);
    } catch(err) {
        renderSandboxConditionResult({ error: err.message });
        log(`Sandbox condition switch error: ${err.message}`, 'error', vrLogConsole);
    } finally {
        setLoading(btn, false);
    }
}

window.switchSandboxNoiseOff = async function(btn = null) {
    if(!activeSession || activeSession.mode !== 'sandbox') {
        renderSandboxConditionResult({ error: 'No active sandbox session. Launch the VR client once first.' });
        log('No active sandbox session for noise off.', 'error', vrLogConsole);
        return;
    }

    setLoading(btn, true);
    try {
        const res = await apiPost('/api/sandbox/command', {
            session_id: activeSession.session_id,
            action: 'stop_noise',
        });
        renderQuestEmulatorFromResponse(res);
        if (res.session) setActiveSession(res.session);
        renderSandboxConditionResult({
            status: res.error ? 'error' : 'sent',
            visual_state: 'NOISE_OFF',
            rate_hz: activeSession?.current_rate_hz || document.getElementById('sandboxConditionRate')?.value || '--',
            commands_sent: res.error ? 0 : 1,
            session: res.session,
            markers: res.markers || [],
            error: res.error,
        });
        if (!res.error) noteSourceCommand({ visualState: 'BLACK', rateHz: activeSession?.current_rate_hz || null });
        log(`Sandbox noise off: ${res.error || 'sent'}`, res.error ? 'error' : 'success', vrLogConsole);
    } catch(err) {
        renderSandboxConditionResult({ error: err.message });
        log(`Sandbox noise off error: ${err.message}`, 'error', vrLogConsole);
    } finally {
        setLoading(btn, false);
    }
}

async function loadQuestPreview(btn = null) {
    const img = document.getElementById('questPreviewImage');
    const placeholder = document.getElementById('questPreviewPlaceholder');
    const status = document.getElementById('questPreviewStatus');
    if (!img || !placeholder || !status) return;
    if (questPreviewInFlight) return;

    questPreviewInFlight = true;
    setLoading(btn, true);
    try {
        const response = await fetch(`/api/quest/screenshot.png?t=${Date.now()}`, { cache: 'no-store' });
        if (!response.ok) {
            const text = await response.text();
            throw new Error(text || `HTTP ${response.status}`);
        }
        const blob = await response.blob();
        if (questPreviewObjectUrl) URL.revokeObjectURL(questPreviewObjectUrl);
        questPreviewObjectUrl = URL.createObjectURL(blob);
        img.src = questPreviewObjectUrl;
        img.style.display = 'block';
        placeholder.style.display = 'none';
        questPreviewLastFrameAt = Date.now();
        status.style.color = 'var(--text-secondary)';
        const source = questEmulatorActive ? 'synthetic Quest emulator' : 'ADB headset';
        status.textContent = `Headset preview refreshed from ${source} ${new Date().toLocaleTimeString()}.`;
        setRemoteStep('remoteStepPreview', 'ok', 'captured');
        if (questEmulatorActive && typeof window.refreshQuestEmulatorStatus === 'function') {
            window.refreshQuestEmulatorStatus().catch(() => {});
        }
        updateQuestPreviewOverlay();
    } catch(err) {
        img.style.display = 'none';
        placeholder.style.display = 'block';
        status.style.color = 'var(--accent-rose)';
        status.textContent = `Preview error: ${err.message}`;
        setRemoteStep('remoteStepPreview', 'error', 'error');
    } finally {
        questPreviewInFlight = false;
        setLoading(btn, false);
    }
}

window.refreshQuestPreview = function(btn = null) {
    return loadQuestPreview(btn);
}




window.applySandboxRefreshRate = async function(hz, control = null) {
    const normalizedHz = Number(hz);
    const rateSelect = document.getElementById('sandboxConditionRate');
    if (rateSelect) rateSelect.value = String(normalizedHz);

    if (authoritativeDeviceState.vr?.active_source === 'none') {
        renderSandboxConditionResult({
            error: 'Select and activate a VR device mode before changing the headset refresh rate.',
        });
        return;
    }

    if (!H1_REFRESH_RATES.includes(normalizedHz)) {
        renderSandboxConditionResult({ error: `Unsupported Quest refresh rate: ${hz}` });
        return;
    }

    setLoading(control, true);
    try {
        const adb = await apiPost('/api/quest/refresh_rate', { hz: normalizedHz });
        if (adb.emulator) renderEmulatorStatus(adb.emulator);
        renderQuestEmulatorFromResponse(adb);

        const visualState = activeSession?.current_visual_state || 'WHITE';
        let vr = null;
        if (activeSession?.mode === 'sandbox') {
            vr = await apiPost('/api/sandbox/condition', {
                session_id: activeSession.session_id,
                color: visualState,
                rate_hz: normalizedHz,
            });
            renderSandboxConditionResult(vr);
            if (vr.emulator) renderEmulatorStatus(vr.emulator);
            renderQuestEmulatorFromResponse(vr);
            if (vr.session) setActiveSession(vr.session);
            if (!vr.error) noteSourceCommand({ visualState, rateHz: normalizedHz });
        } else {
            noteSourceCommand({ rateHz: normalizedHz });
            renderSandboxConditionResult({
                status: 'ready',
                message: 'Refresh rate staged for the next headset launch and pushed to the Quest/EEG emulator state.',
                visual_state: visualState,
                rate_hz: normalizedHz,
                adb,
            });
        }

        log(`Quest refresh ${normalizedHz}Hz applied.`, adb.status === 'ok' ? 'success' : 'warning', vrLogConsole);
        if (vr?.error) {
            if (/no active sandbox session/i.test(vr.error)) {
                // The hardware refresh (ADB) already applied. The WebXR notify only
                // matters while a sandbox VR client is running; a stale/expired
                // session is not a failure. Clear it so we stop poking a dead
                // session, and tell the operator plainly instead of screaming ERROR.
                setActiveSession(null);
                log(`Hardware refresh ${normalizedHz}Hz applied. No active WebXR sandbox session to update — relaunch the VR client only if you need WebXR-driven conditions.`, 'warning', vrLogConsole);
            } else {
                log(`WebXR refresh command failed: ${vr.error}`, 'error', vrLogConsole);
            }
        }
        // Re-query the headset over ADB so the Connected Headset card's Refresh
        // Rate reflects the change immediately (bypassing the 30s throttle).
        if (typeof refreshConnectedHeadsetAdbDetails === 'function') {
            refreshConnectedHeadsetAdbDetails({ force: true }).catch(() => {});
        }
    } catch(err) {
        renderSandboxConditionResult({ error: `Refresh update failed: ${err.message}` });
        log(`Quest refresh error: ${err.message}`, 'error', vrLogConsole);
    } finally {
        setLoading(control, false);
    }
}

window.updateBrightnessLabel = function(value) {
    const label = document.getElementById('questBrightnessLabel');
    if (label) label.textContent = `${Number(value)}%`;
}

function renderBrightnessStatus(result) {
    const status = document.getElementById('questBrightnessStatus');
    if (!status) return;

    if (!result || result.status !== 'ok') {
        status.style.color = 'var(--accent-rose)';
        status.textContent = `Brightness error: ${result?.message || 'Unknown error'}`;
        return;
    }

    const brightness = result.brightness || result;
    const percent = brightness.percent ?? '--';
    questPreviewBrightness = percent === '--' ? '--' : `${percent}%`;
    const slider = document.getElementById('questBrightnessSlider');
    if (slider && percent !== '--') slider.value = percent;
    window.updateBrightnessLabel(percent);
    status.style.color = 'var(--text-secondary)';
    status.textContent = [
        result.synthetic ? 'QUEST HEADSET EMULATOR ACTIVE - synthetic brightness state' : null,
        `percent: ${percent}%`,
        `screen_brightness: ${brightness.screen_brightness ?? '--'}`,
        `screen_brightness_for_vr: ${brightness.screen_brightness_for_vr ?? '--'}`,
        `mode: ${brightness.screen_brightness_mode ?? '--'}`,
    ].filter(Boolean).join('\n');
    updateQuestPreviewOverlay();
}

window.refreshQuestBrightness = async function(btn = null) {
    setLoading(btn, true);
    try {
        const result = await apiGet('/api/quest/brightness');
        renderQuestEmulatorFromResponse(result);
        renderBrightnessStatus(result);
    } catch(err) {
        renderBrightnessStatus({ status: 'error', message: err.message });
    } finally {
        setLoading(btn, false);
    }
}

// Full headset checkup for the "Check Up" button: confirm ADB/connection,
// brightness, VR focus, and capture a fresh preview frame.
window.checkUpPreview = async function(btn = null) {
    setLoading(btn, true);
    const previewStatus = document.getElementById('questPreviewStatus');
    if (previewStatus) { previewStatus.style.color = 'var(--text-muted)'; previewStatus.textContent = 'Running headset check-up...'; }
    try {
        if (typeof window.refreshSandboxQuestStatus === 'function') await window.refreshSandboxQuestStatus();
        if (typeof window.recheckAdb === 'function') await window.recheckAdb();
        if (typeof window.refreshQuestBrightness === 'function') await window.refreshQuestBrightness();
        if (typeof window.refreshQuestFocusStatus === 'function') await window.refreshQuestFocusStatus();
        let preview = null;
        if (typeof window.refreshQuestPreview === 'function') preview = await window.refreshQuestPreview();
        log('Headset check-up complete.', 'success', vrLogConsole);
        return preview;
    } catch (err) {
        if (previewStatus) { previewStatus.style.color = 'var(--accent-rose)'; previewStatus.textContent = `Check-up error: ${err.message}`; }
        log(`Headset check-up error: ${err.message}`, 'error', vrLogConsole);
    } finally {
        setLoading(btn, false);
    }
}

window.setQuestBrightness = async function(value) {
    const percent = Math.max(1, Math.min(100, Number(value)));
    window.updateBrightnessLabel(percent);
    try {
        const result = await apiPost('/api/quest/brightness', { percent });
        if (result.emulator) renderEmulatorStatus(result.emulator);
        renderQuestEmulatorFromResponse(result);
        renderBrightnessStatus(result);
        log(`Quest brightness: ${percent}%`, result.status === 'ok' ? 'success' : 'error', vrLogConsole);
    } catch(err) {
        renderBrightnessStatus({ status: 'error', message: err.message });
        log(`Quest brightness error: ${err.message}`, 'error', vrLogConsole);
    }
}

function renderQuestPowerStatus(result) {
    const el = document.getElementById('sandboxQuestStatus');
    if (!el) return;

    renderQuestEmulatorFromResponse(result);
    if (!result || result.status !== 'ok') {
        const adbMsg = result?.adb?.message ? `\nADB: ${result.adb.message}` : '';
        el.style.color = 'var(--accent-rose)';
        el.textContent = `Error: ${result?.message || 'Unknown headset status error'}${adbMsg}`;
        return;
    }

    el.style.color = 'var(--text-secondary)';
    el.textContent = [
        result.synthetic ? 'QUEST HEADSET EMULATOR ACTIVE - synthetic power state' : null,
        `serial: ${result.serial || '--'}`,
        `wakefulness: ${result.wakefulness || '--'}`,
        `stay_on: ${result.stay_on || '--'}`,
        `stay_on_while_plugged_in: ${result.stay_on_while_plugged_in || '--'}`,
        `screen_off_timeout_ms: ${result.screen_off_timeout_ms || '--'}`,
        `display_suspend_blocker: ${result.holding_display_suspend_blocker || '--'}`,
        `wake_lock_suspend_blocker: ${result.holding_wake_lock_suspend_blocker || '--'}`,
    ].filter(Boolean).join('\n');
}

function renderQuestCommandResult(result, action) {
    const el = document.getElementById('sandboxQuestStatus');
    if (!el) return;

    renderQuestEmulatorFromResponse(result);
    if (!result || result.status !== 'ok') {
        renderQuestPowerStatus(result);
        return;
    }

    if (result.power && result.power.status === 'ok') {
        renderQuestPowerStatus(result.power);
    } else {
        el.style.color = 'var(--accent-emerald)';
        el.textContent = `${action}: ${result.message || 'ok'}\nserial: ${result.serial || '--'}\n${result.details || ''}`.trim();
    }
}

window.refreshSandboxQuestStatus = async function(btn = null) {
    setLoading(btn, true);
    try {
        const result = await apiGet('/api/quest/power_status');
        renderQuestEmulatorFromResponse(result);
        renderQuestPowerStatus(result);
        log(`Quest power status: ${result.status === 'ok' ? result.wakefulness : result.message}`, result.status === 'ok' ? 'info' : 'error', vrLogConsole);
    } catch (err) {
        renderQuestPowerStatus({ status: 'error', message: err.message });
        log(`Quest power status error: ${err.message}`, 'error', vrLogConsole);
    } finally {
        setLoading(btn, false);
    }
}

window.sandboxQuestCommand = async function(action, btn = null) {
    const endpoints = {
        wake: '/api/quest/wake',
        sleep: '/api/quest/sleep',
        stop_browser: '/api/quest/stop_browser',
        continue_without_tracking: '/api/quest/continue_without_tracking',
        enter_immersive: '/api/quest/enter_immersive',
    };
    const endpoint = endpoints[action];
    if (!endpoint) return;

    setLoading(btn, true);
    try {
        const result = await apiPost(endpoint);
        renderQuestEmulatorFromResponse(result);
        if (result.emulator) renderEmulatorStatus(result.emulator);
        renderQuestCommandResult(result, action);
        log(`Quest ${action}: ${result.message || result.status}`, result.status === 'ok' ? 'success' : 'error', vrLogConsole);
        if (action === 'enter_immersive' && result.status === 'ok') {
            await window.refreshQuestFocusStatus();
            await refreshQuestPreview();
        }
        if (!result.power) await window.refreshSandboxQuestStatus();
    } catch (err) {
        renderQuestPowerStatus({ status: 'error', message: err.message });
        log(`Quest ${action} error: ${err.message}`, 'error', vrLogConsole);
    } finally {
        setLoading(btn, false);
    }
}

// ---------------------------------------------------------------------------
// Sandbox flight-deck toggles: Enter WebXR <-> Exit WebXR, Start Over USB <->
// End sandbox. State is always derived from the server (GET /api/sandbox/session:
// the sandbox session plus the headset page's own immersive self-report), never
// from a JS variable, so a page reload shows the true state. These controls only
// use page-level WebSocket commands and session bookkeeping on the server: they
// never stop or restart the headset browser, never touch power or refresh.
// ---------------------------------------------------------------------------
let sandboxServerState = { immersive: { state: 'unknown' }, end_blocked_reason: null };

window.computeSandboxControlState = function(session, serverState) {
    const running = !!(session && session.status === 'running' && !session.stopped_at);
    const immersiveActive = serverState?.immersive?.state === 'active';
    const blocked = serverState?.end_blocked_reason || null;
    const toggle = { mode: 'enter', label: 'Enter WebXR', disabled: false, reason: null };
    if (immersiveActive) {
        toggle.mode = 'exit';
        toggle.label = 'Exit WebXR';
        if (!running) {
            toggle.disabled = true;
            toggle.reason = 'Exit WebXR is unavailable: no sandbox session is running, so there is no headset page to command.';
        } else if (blocked) {
            toggle.disabled = true;
            toggle.reason = `Exit WebXR is unavailable: ${blocked}`;
        }
    }
    const startEnd = { mode: 'start', label: 'Start Over USB', disabled: false, reason: null };
    if (running) {
        startEnd.mode = 'end';
        startEnd.label = 'End sandbox';
        if (blocked) {
            startEnd.disabled = true;
            startEnd.reason = `End sandbox is unavailable: ${blocked}`;
        }
    }
    return { toggle, startEnd };
};

function renderSandboxControls() {
    const state = window.computeSandboxControlState(activeSession, sandboxServerState);
    const apply = (id, spec, endClass) => {
        const btn = document.getElementById(id);
        if (!btn) return;
        btn.dataset.sandboxMode = spec.mode;
        const label = btn.querySelector('.btn-text');
        if (label) label.textContent = spec.label;
        if (!btn.classList.contains('loading')) btn.disabled = spec.disabled;
        btn.title = spec.reason || '';
        if (endClass) {
            btn.classList.toggle('btn--danger', spec.mode === 'end' || spec.mode === 'exit');
            btn.classList.toggle(endClass.base, !(spec.mode === 'end' || spec.mode === 'exit'));
        }
    };
    apply('sandboxEnterExitBtn', state.toggle, { base: 'btn--secondary' });
    apply('sandboxStartEndBtn', state.startEnd, { base: 'btn--success' });
    const reason = document.getElementById('sandboxControlReason');
    if (reason) {
        const text = state.startEnd.reason || state.toggle.reason || '';
        reason.textContent = text;
        reason.hidden = !text;
    }
    return state;
}

let sandboxControlsInFlight = false;
window.refreshSandboxControls = async function() {
    if (sandboxControlsInFlight) return renderSandboxControls();
    sandboxControlsInFlight = true;
    try {
        const res = await apiGet('/api/sandbox/session');
        sandboxServerState = {
            immersive: res.immersive || { state: 'unknown' },
            end_blocked_reason: res.end_blocked_reason || null,
        };
        const incoming = res.active_session || null;
        if ((incoming?.session_id || null) !== (activeSession?.session_id || null)) {
            setActiveSession(incoming);
        } else if (incoming && activeSession) {
            activeSession = incoming;
        }
    } catch (_err) {
        // Server unreachable: keep the last known state rather than guessing.
    } finally {
        sandboxControlsInFlight = false;
    }
    return renderSandboxControls();
};

window.sandboxToggleImmersive = async function(btn = null) {
    if (btn?.dataset?.sandboxMode !== 'exit') {
        return window.sandboxQuestCommand('enter_immersive', btn);
    }
    setLoading(btn, true);
    try {
        const res = await apiPost('/api/sandbox/exit_immersive', { session_id: activeSession?.session_id || null });
        renderSandboxConditionResult({ status: res.status === 'sent' ? 'sent' : res.status, message: res.message || 'Exit WebXR sent to the headset page; the page and browser stay open.' });
        log(`Exit WebXR: ${res.status}${res.message ? ' - ' + res.message : ''}`, res.status === 'sent' ? 'success' : 'warning', vrLogConsole);
    } catch (err) {
        renderSandboxConditionResult({ error: `Exit WebXR failed: ${err.message}` });
        log(`Exit WebXR error: ${err.message}`, 'error', vrLogConsole);
    } finally {
        setLoading(btn, false);
        await window.refreshSandboxControls();
    }
};

window.sandboxStartOrEnd = async function(btn = null) {
    if (btn?.dataset?.sandboxMode !== 'end') {
        return window.launchSandboxVrClient(btn);
    }
    setLoading(btn, true);
    try {
        const res = await apiPost('/api/sandbox/end', { session_id: activeSession?.session_id || null });
        if (res.status === 'ended' || res.status === 'no_active_session') setActiveSession(null);
        renderSandboxConditionResult({
            status: 'ready',
            commands_sent: res.commands_sent,
            message: (res.status === 'ended' ? 'Sandbox session ended' : 'No sandbox session was running') + (res.status === 'ended' ? '; the headset page was told to leave WebXR. The headset browser was left open.' : '.'),
        });
        log(`End sandbox: ${res.status}`, 'success', vrLogConsole);
    } catch (err) {
        renderSandboxConditionResult({ error: `End sandbox failed: ${err.message}` });
        log(`End sandbox error: ${err.message}`, 'error', vrLogConsole);
    } finally {
        setLoading(btn, false);
        await window.refreshSandboxControls();
    }
};

if (typeof window !== 'undefined' && typeof setInterval === 'function') {
    window.__sandboxControlsPoll = window.__sandboxControlsPoll || setInterval(() => {
        const view = document.getElementById('view-vr-flightdeck');
        if (!document.hidden && (!view || view.classList.contains('active'))) window.refreshSandboxControls();
    }, 2000);
}

function renderQuestLinkHostStatus(lines, tone = 'var(--text-secondary)') {
    const el = document.getElementById('questLinkHostStatus');
    if (!el) return;
    el.style.color = tone;
    el.textContent = (Array.isArray(lines) ? lines.filter(Boolean) : [lines]).join('\n');
}

// Host-level Quest Link controls (disable / enable / diagnose the PC-VR
// streaming client on the headset over ADB). These act on real hardware.
window.sandboxQuestLinkControl = async function(action, btn = null) {
    const endpoints = {
        disable: '/api/quest/link_streaming/disable',
        enable: '/api/quest/link_streaming/enable',
    };
    const endpoint = endpoints[action];
    if (!endpoint) return;
    setLoading(btn, true);
    try {
        const result = await apiPost(endpoint);
        const pkgs = result.packages || [];
        const ok = result.status === 'ok';
        renderQuestLinkHostStatus([
            `${action === 'disable' ? 'Disable' : 'Re-enable'} Quest Link: ${result.status}`,
            result.serial ? `device: ${result.serial}` : null,
            result.message,
            ...pkgs.map(p => `  ${p.package}: ${p.disabled ? 'disabled' : (p.enabled ? 'enabled' : 'unchanged')} | ${p.output || '(no output)'}`),
        ], ok ? 'var(--accent-emerald)' : 'var(--accent-rose)');
        log(`Quest link ${action}: ${result.message || result.status}`, ok ? 'success' : 'error', vrLogConsole);
        await window.refreshQuestFocusStatus();
        return result;
    } catch (err) {
        renderQuestLinkHostStatus(`Quest link ${action} error: ${err.message}`, 'var(--accent-rose)');
        log(`Quest link ${action} error: ${err.message}`, 'error', vrLogConsole);
    } finally {
        setLoading(btn, false);
    }
}

window.sandboxQuestLinkDiagnostics = async function(btn = null) {
    setLoading(btn, true);
    try {
        const result = await apiGet('/api/quest/link_diagnostics');
        if (result.status !== 'ok') {
            renderQuestLinkHostStatus([`Link diagnostics: ${result.status}`, result.message], 'var(--accent-rose)');
        } else {
            renderQuestLinkHostStatus([
                `device: ${result.serial || '--'}`,
                `immersive_app: ${result.immersive_app || '--'}`,
                `top_activity: ${result.top_activity || '--'}`,
                `link_packages_disabled: ${(result.link_packages_disabled || []).join(', ') || 'none'}`,
                `candidate_packages: ${(result.candidate_packages || []).join(', ') || '--'}`,
                `running_oculus:\n  ${(result.running_oculus_processes || []).join('\n  ') || '--'}`,
            ], 'var(--text-secondary)');
        }
        log(`Quest link diagnostics: ${(result.candidate_packages || []).length} candidate package(s)`, 'info', vrLogConsole);
        return result;
    } catch (err) {
        renderQuestLinkHostStatus(`Link diagnostics error: ${err.message}`, 'var(--accent-rose)');
        log(`Quest link diagnostics error: ${err.message}`, 'error', vrLogConsole);
    } finally {
        setLoading(btn, false);
    }
}

// Actions
window.setFilterMode = function(mode) {
    return typeof window.requestEegFilterMode === 'function'
        ? window.requestEegFilterMode(mode)
        : false;
}



// ---------------------------------------------------------------------------
// explicit Connect headset / Disconnect headset. The backend prepares
// the headset itself at connect (nobody wears it) and restores it at
// disconnect; Arm only verifies. State comes from GET /api/quest/headset_state
// (no ADB) and from each response.
// ---------------------------------------------------------------------------
const QUEST_TRACKING_MESSAGE_HINT = 'The headset is showing its tracking message. Disconnect and reconnect the headset (this re-applies the preparation)';

function renderQuestHeadsetState(state, text) {
    const el = document.getElementById('questHeadsetState');
    if (!el) return;
    el.dataset.state = state;
    el.textContent = text;
    el.style.color = state === 'ready' ? 'var(--accent-emerald)'
        : (state === 'failed' ? 'var(--accent-rose)' : 'var(--text-secondary)');
}

function questHeadsetStateText(body) {
    if (body && body.connected && body.prepared) {
        return ['Headset connected and prepared for the experiment.', body.message].filter(Boolean).join('\n');
    }
    if (body && body.connected) {
        return ['Headset connected but NOT prepared. Press Connect headset (or select Real in the side panel, or Connect both devices on Preparation step 2) to prepare it.', body.message].filter(Boolean).join('\n');
    }
    return ['Headset not connected. Press Connect headset (or select Real in the side panel, or Connect both devices on Preparation step 2) before the pre-run checks.', body && body.message].filter(Boolean).join('\n');
}

function renderQuestHeadsetBody(body) {
    if (body && body.connected && body.prepared) {
        renderQuestHeadsetState('ready', questHeadsetStateText(body));
    } else {
        renderQuestHeadsetState('idle', questHeadsetStateText(body));
    }
}

async function questHeadsetRequest(method, endpoint) {
    const resp = await fetch(endpoint, { method });
    let body = {};
    try { body = await resp.json(); } catch (_err) { body = {}; }
    return { ok: resp.ok, body };
}

window.refreshQuestHeadsetState = async function() {
    try {
        const { ok, body } = await questHeadsetRequest('GET', '/api/quest/headset_state');
        if (!ok) throw new Error(body.message || body.error || 'request failed');
        renderQuestHeadsetBody(body);
        return body;
    } catch (err) {
        renderQuestHeadsetState('idle', `Headset state unavailable: ${err.message}`);
        return null;
    }
};

window.questConnectHeadset = async function(btn = null) {
    setLoading(btn, true);
    renderQuestHeadsetState('idle', 'Connecting and preparing the headset...');
    try {
        const { ok, body } = await questHeadsetRequest('POST', '/api/quest/connect');
        if (typeof window.noteHeadsetConnection === 'function') window.noteHeadsetConnection(body);
        if (ok && body.connected && body.prepared) {
            renderQuestHeadsetBody(body);
            log(`Headset connected: ${body.message || 'prepared'}`, 'success', vrLogConsole);
        } else {
            const setting = body.failed_setting || 'unknown setting';
            const lines = [`headset not prepared: ${setting}`, body.message || body.error, body.detail]
                .filter(Boolean).map(String);
            renderQuestHeadsetState('failed', [...new Set(lines)].join('\n'));
            log(`Headset connect failed: ${lines[0]}`, 'error', vrLogConsole);
        }
        return body;
    } catch (err) {
        renderQuestHeadsetState('failed', `headset not prepared: ${err.message}`);
        log(`Headset connect error: ${err.message}`, 'error', vrLogConsole);
        return null;
    } finally {
        setLoading(btn, false);
    }
};

window.questDisconnectHeadset = async function(btn = null) {
    setLoading(btn, true);
    renderQuestHeadsetState('idle', 'Disconnecting and restoring the headset...');
    try {
        const { ok, body } = await questHeadsetRequest('POST', '/api/quest/disconnect');
        if (typeof window.noteHeadsetConnection === 'function') window.noteHeadsetConnection(body);
        if (ok) {
            const restored = body.restored === false
                ? 'Headset disconnected, but some settings could NOT be restored.'
                : 'Headset disconnected and its settings restored.';
            renderQuestHeadsetState(body.restored === false ? 'failed' : 'idle',
                [restored, body.message].filter(Boolean).join('\n'));
            log(`Headset disconnected: ${body.message || restored}`, body.restored === false ? 'error' : 'success', vrLogConsole);
        } else {
            renderQuestHeadsetState('failed', `Disconnect failed: ${body.message || body.error || 'request failed'}`);
        }
        return body;
    } catch (err) {
        renderQuestHeadsetState('failed', `Disconnect failed: ${err.message}`);
        return null;
    } finally {
        setLoading(btn, false);
    }
};

if (typeof document !== 'undefined') {
    const initHeadsetState = () => { if (document.getElementById('questHeadsetState')) window.refreshQuestHeadsetState(); };
    if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', initHeadsetState);
    else setTimeout(initHeadsetState, 0);
}

window.toggleQuestDisableBrightness = function(disabled) {
    const slider = document.getElementById("questBrightnessSlider");
    if (disabled) {
        setQuestBrightness(1);
        if (slider) slider.value = 1;
        updateBrightnessLabel(1);
    } else {
        setQuestBrightness(100);
        if (slider) slider.value = 100;
        updateBrightnessLabel(100);
    }
}
