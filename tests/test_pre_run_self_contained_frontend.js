// Hardware session 7 (human researcher, 2026-10-10): "Pre-run should be
// self-contained. Flight decks are for diagnostics." Real static/index.html +
// real modules in JSDOM; the server is a mocked fetch.
//
//  A. D-50 (step 4) enters and leaves immersive itself and (D-57) includes
//     the white-screen check: the row warns, asks the CONFIRM FIRST question,
//     names the stage a failure stopped at, and follows a run that is already
//     in progress (409 reason "already_running"). There is no separate
//     "Headset immersive check" step any more.
//  B. Pre-run audit fixes (front end only): no server gate number is shown as
//     a step (item 6: the Sign row reads the real signature, and gate 3 is its
//     own line); the ASSUMED-placeholder message names the step that measures
//     the limits.
//  C. Step 2's "Connect both devices" button switches both devices to Real
//     through the sidebar's own mode-switch helpers -- and the side-panel VR
//     Real IS the headset Connect (Session 13d: the server prepares the
//     headset and answers with headset_connection), so Pre-run has no connect
//     call of its own and never calls questConnectHeadset. No Flight deck
//     visit. The headset reads Connected only when prepared; "Disconnect
//     headset" reuses questDisconnectHeadset.

const { test, after } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const { JSDOM } = require('jsdom');

const root = path.join(__dirname, '..', 'static');
const read = rel => fs.readFileSync(path.join(root, rel), 'utf8');
const indexHtml = read('index.html');
const consoleJs = read('modules/features/pre_run_console.js');
const checklistJs = read('modules/features/pre_run_checklist.js');
// P24 (U-01): step 2 asks through the page's one OK/Cancel question, which lives in the campaign module.
const campaignJs = read('modules/features/pre_run_campaign.js');
const apiHelpJs = read('modules/core/api_and_help.js');
const logSrc = read('modules/features/eeg_stream.js').match(/^function log\(msg[\s\S]*?\n}\n/m)[0];

const windows = [];
after(() => windows.forEach(w => w.close()));

function makeDom(routes = {}, { confirmAnswer = true, helpers = null } = {}) {
    const dom = new JSDOM(indexHtml.replace(/<script[\s\S]*?<\/script>/g, ''), { runScripts: 'outside-only', url: 'http://localhost/' });
    const { window } = dom;
    windows.push(window);
    const calls = [];
    const confirms = [];
    const views = [];
    window.fetch = async (url, opts) => {
        const method = (opts && opts.method) || 'GET';
        const key = `${method} ${String(url).split('?')[0]}`;
        calls.push(key);
        let r = routes[key];
        if (typeof r === 'function') r = await r();
        if (!r) r = { status: 200, body: {} };
        if (r.throws) throw new Error('network down');
        return { ok: r.status < 400, status: r.status, json: async () => r.body };
    };
    window.apiGet = async url => {
        const resp = await window.fetch(url);
        const b = await resp.json();
        if (!resp.ok) throw new Error(`${resp.status}`);
        return b;
    };
    window.confirm = text => { confirms.push(text); return confirmAnswer; };
    window.setInterval = () => 0;
    window.switchView = view => views.push(view);
    if (helpers) Object.assign(window, helpers);
    window.eval(logSrc);
    window.eval(consoleJs);
    window.eval(campaignJs);
    window.eval(checklistJs);
    window.document.dispatchEvent(new window.Event('DOMContentLoaded'));
    return { window, calls, confirms, views };
}

const wait = ms => new Promise(resolve => setTimeout(resolve, ms));
const $ = (w, id) => w.document.getElementById(id);
const entries = w => [...$(w, 'preRunLogConsole').querySelectorAll('.log-entry')].map(e => ({ cls: e.className, text: e.textContent }));
const render = (w, status) => w.document.dispatchEvent(new w.CustomEvent('pre-run-validation-rendered', { detail: status }));

// ---------------------------------------------------------------- A ----

test('A: D-50 row warns that it puts the headset into immersive and checks the screen is white', () => {
    const { window } = makeDom();
    const warning = $(window, 'preRunHeadsetResponseWarning');
    assert.ok(warning, '#preRunHeadsetResponseWarning exists');
    assert.match(warning.textContent, /THIS SENDS REAL COMMANDS OVER THE USB CABLE TO THE QUEST 2/);
    assert.match(warning.textContent, /IMMERSIVE VIEW/);
    assert.match(warning.textContent, /CONFIRM FIRST: THE QUEST IS ON, ON THE USB CABLE, AND NOBODY IS WEARING IT\./);
    assert.match(warning.textContent, /CHECKS THE SCREEN IS WHITE/);
    assert.match($(window, 'preRunChecklistHeadsetResponseDetail').textContent, /enters the experiment's immersive view, checks the screen is white/i);
    // D-57: one button; the separate immersive step and button are gone.
    assert.equal($(window, 'pre-run-step-headset-immersive'), null);
    assert.equal($(window, 'preRunRunHeadsetImmersiveCheck'), null);
});

test('A: pressing D-50 asks CONFIRM FIRST; declining sends nothing to the headset', async () => {
    const { window, calls, confirms } = makeDom({}, { confirmAnswer: false });
    $(window, 'preRunRunHeadsetResponseCheck').click();
    await wait(30);
    assert.equal(confirms.length, 1);
    assert.match(confirms[0], /CONFIRM FIRST: THE QUEST IS ON, ON THE USB CABLE, AND NOBODY IS WEARING IT\./);
    assert.match(confirms[0], /TWELVE REFRESH-RATE CHANGES/);
    assert.match(confirms[0], /CHECKS THE SCREEN IS WHITE/);
    assert.ok(!calls.includes('POST /api/pre-run/headset-response-check'), calls.join(','));
});

test('A: an entry failure keeps the named stage on the row and in the console', async () => {
    const error = "Headset response check stopped before any refresh-rate change (immersive entry failed at stage 'permission_prompt'): no verified immersive session -- the headset did not enter immersive mode";
    const { window } = makeDom({
        'POST /api/pre-run/headset-response-check': { status: 409, body: { error, failed_stage: "immersive entry failed at stage 'permission_prompt'", record: { complete: false, measurements: [] } } },
        'GET /api/pre-run/headset-response-check': { status: 200, body: { done: false, record: null } },
    });
    $(window, 'preRunRunHeadsetResponseCheck').click();
    await wait(700);
    assert.match($(window, 'preRunChecklistHeadsetResponseStatus').textContent, /Blocked — stopped at: immersive entry failed at stage 'permission_prompt'/);
    assert.match($(window, 'preRunChecklistHeadsetResponseDetail').textContent, /Stopped at: immersive entry failed at stage 'permission_prompt'/);
    const log = entries(window);
    assert.equal(log.length, 1);
    assert.match(log[0].text, /failed stage: immersive entry failed at stage 'permission_prompt'/);
});

test('A (P15/D-130): a mid-sequence failure reports the partial record against the full twelve-change total', async () => {
    const seq = [72, 80, 72, 90, 72, 120, 80, 90, 80, 120, 90, 120, 72];
    const measurements = seq.slice(1, 6).map((to, i) => ({ from_hz: seq[i], to_hz: to, settle_s: 0.5 }));
    const { window } = makeDom({
        'POST /api/pre-run/headset-response-check': { status: 409, body: { error: 'Headset response check failed on transition 120->80 Hz', failed_stage: 'no report within the bounded window', record: { complete: false, sequence_hz: seq, measurements } } },
        'GET /api/pre-run/headset-response-check': { status: 200, body: { done: false, record: null } },
    });
    $(window, 'preRunRunHeadsetResponseCheck').click();
    await wait(700);
    const log = entries(window);
    assert.equal(log.length, 1);
    assert.match(log[0].text, /partial record saved \(5 of 12 changes measured\)/);
    assert.doesNotMatch(log[0].text, /of 7 /);
});

test('A: a white-screen failure is named as its stage on the row and in the console', async () => {
    const error = 'Headset response check stopped before any refresh-rate change (white-screen check): The headset did not show the WHITE stimulus: 0.02 of pixels were white (needs 0.6).';
    const { window } = makeDom({
        'POST /api/pre-run/headset-response-check': { status: 409, body: { error, failed_stage: 'white-screen check', record: { complete: false, measurements: [] } } },
        'GET /api/pre-run/headset-response-check': { status: 200, body: { done: false, record: null } },
    });
    $(window, 'preRunRunHeadsetResponseCheck').click();
    await wait(700);
    assert.equal($(window, 'preRunChecklistHeadsetResponseStatus').textContent, 'Blocked — stopped at: white-screen check');
    assert.match($(window, 'preRunChecklistHeadsetResponseDetail').textContent, /Stopped at: white-screen check\./);
    assert.match($(window, 'preRunChecklistHeadsetResponseDetail').textContent, /did not show the WHITE stimulus/);
    const log = entries(window);
    assert.equal(log.length, 1);
    assert.match(log[0].text, /Stopped at: white-screen check/);
    assert.match(log[0].text, /failed stage: white-screen check/);
});

test('A: a 409 already_running is followed, not shown as a failure', async () => {
    const running = { stage: 'making the twelve refresh-rate changes', changes_done: 3, changes_total: 12, elapsed_s: 41, estimated_total_s: null, estimated_remaining_s: null };
    const { window } = makeDom({
        'POST /api/pre-run/headset-response-check': { status: 409, body: { error: 'A headset response check is already running.', reason: 'already_running' } },
        'GET /api/pre-run/headset-response-check': { status: 200, body: { done: false, record: null, running } },
    });
    $(window, 'preRunRunHeadsetResponseCheck').click();
    await wait(900);
    assert.match($(window, 'preRunChecklistHeadsetResponseStatus').textContent, /^Running… making the twelve refresh-rate changes/);
    assert.doesNotMatch($(window, 'preRunChecklistHeadsetResponseStatus').textContent, /Blocked/);
    const log = entries(window);
    assert.equal(log.length, 1);
    assert.match(log[0].cls, /info/);
    assert.match(log[0].text, /Following that run instead/);
});

test('A (D-57 1b): a reloaded or second browser shows the server-held stage, n of 12, elapsed and "no estimate yet"', async () => {
    const running = { stage: 'checking the screen is white', changes_done: 0, changes_total: 12, elapsed_s: 12.4, estimated_total_s: null, estimated_remaining_s: null, estimated_finish_at: null };
    const { window } = makeDom({ 'GET /api/pre-run/headset-response-check': { status: 200, body: { done: false, record: null, running } } });
    await window.refreshHeadsetResponseStatus();
    assert.equal($(window, 'preRunChecklistHeadsetResponseStatus').textContent, 'Running… checking the screen is white');
    const progress = $(window, 'preRunHeadsetResponseProgress');
    assert.equal(progress.hidden, false);
    assert.doesNotMatch(progress.textContent, /checking the screen is white/, 'the stage is named once, on the status label');
    assert.match(progress.textContent, /Refresh-rate changes done: 0 of 12\./);
    assert.match(progress.textContent, /Elapsed: 1[2-3] s\./);
    assert.match(progress.textContent, /Estimated finish: no estimate yet/);
    assert.ok($(window, 'pre-run-step-headset-response').classList.contains('pre-run-checklist-item--running'));
});

test('A (D-57 1b): with a last successful duration the row shows an estimated finish', async () => {
    const running = { stage: 'making the twelve refresh-rate changes', changes_done: 4, changes_total: 12, elapsed_s: 30, estimated_total_s: 75, estimated_remaining_s: 45 };
    const { window } = makeDom({ 'GET /api/pre-run/headset-response-check': { status: 200, body: { done: false, record: null, running } } });
    await window.refreshHeadsetResponseStatus();
    const text = $(window, 'preRunHeadsetResponseProgress').textContent;
    assert.match(text, /Refresh-rate changes done: 4 of 12\./);
    assert.match(text, /Estimated finish in about 4[4-5] s \(about \d{2}:\d{2}:\d{2}\), from the last successful check \(1 min 15 s\)\./);
    assert.doesNotMatch(text, /no estimate yet/);
});

test('A (D-57 1b): after a reload the newest failed attempt is shown with its stage', async () => {
    const { window } = makeDom({ 'GET /api/pre-run/headset-response-check': { status: 200, body: { done: false, record: null, running: null, last_failure: { failed_stage: 'white-screen check', error: 'The headset did not show the WHITE stimulus', measured_at: 't', changes_measured: 0 } } } });
    await window.refreshHeadsetResponseStatus();
    assert.equal($(window, 'preRunChecklistHeadsetResponseStatus').textContent, 'Blocked — stopped at: white-screen check');
    assert.match($(window, 'preRunChecklistHeadsetResponseDetail').textContent, /stopped at: white-screen check/);
});

test('A (D-50 + D-57): a passing row states "derived wait X s — this is the value you sign"', async () => {
    const record = { complete: true, blocked: false, derived_window_s: 0.195, slowest_settle_s: 0.13, margin: 1.5, immersive_session: { entry_verified: true, white: { seen: true } } };
    const { window } = makeDom({ 'GET /api/pre-run/headset-response-check': { status: 200, body: { done: true, record, running: null } } });
    await window.refreshHeadsetResponseStatus();
    assert.equal($(window, 'preRunChecklistHeadsetResponseStatus').textContent, 'Passed');
    const derived = $(window, 'preRunHeadsetResponseDerived');
    assert.equal(derived.hidden, false);
    assert.match(derived.textContent, /derived wait 0\.195 s — this is the value you sign/);
    assert.match($(window, 'preRunChecklistHeadsetResponseDetail').textContent, /Immersive view entered and the screen seen as white/);
    assert.doesNotMatch($(window, 'pre-run-step-headset-response').textContent, /1\.5 seconds|fixed 1\.5/i);
});

// ---------------------------------------------------------------- B ----

function gates({ g1 = 'passed', g2 = 'passed', g3 }) {
    return {
        purpose: 'rehearsal',
        gates: [
            { step: 1, name: 'Connections', status: g1, message: g1 === 'passed' ? 'ok' : 'EEG board is not reachable', detail: {} },
            { step: 2, name: 'Device liveness', status: g2, message: g2 === 'passed' ? 'ok' : (g2 === 'locked' ? 'Locked until Connections passes.' : 'Board configuration not yet confirmed'), detail: {} },
            g3,
        ],
    };
}

test('B (item 6): the sign row no longer reads gate 3; a locked gate 3 is its own line and names the gate, not a server number', () => {
    const { window } = makeDom();
    render(window, gates({ g1: 'blocked', g2: 'locked', g3: { step: 3, name: 'Policy loaded & approved', status: 'locked', message: 'Locked until Connections passes.', detail: {} } }));
    assert.equal($(window, 'preRunChecklistApprovalsGate').textContent, 'Policy and approvals check: Locked until Connections passes.');
    assert.doesNotMatch($(window, 'preRunChecklistApprovalsStatus').textContent, /waiting on step|Locked/);
    assert.equal(entries(window).filter(e => /Policy and approvals/.test(e.text)).length, 0, 'a locked gate is not a refusal');
});

test('B: the ASSUMED-placeholder message names the step that measures the limits', () => {
    const MSG = 'Operational QC thresholds are ASSUMED placeholder values, not measured \u2014 they cannot be used for hardware or Main-experiment readiness. Replace them from the technical-validation session.';
    const { window } = makeDom();
    render(window, gates({ g3: { step: 3, name: 'Policy loaded & approved', status: 'blocked', message: MSG, detail: {} } }));
    const detail = $(window, 'preRunChecklistApprovalsGate').textContent;
    assert.match(detail, /ASSUMED placeholder values/);
    assert.match(detail, /step 3, "Set recording-quality limits"/);
    assert.match(detail, /Hardware system test/);
    const log = entries(window);
    assert.equal(log.length, 1);
    assert.match(log[0].text, /step 3, "Set recording-quality limits"/);
});

// ---------------------------------------------------------------- C ----

const DEVICES_EMULATED = {
    eeg: { device: 'eeg', active_source: 'emulator', lifecycle_status: 'active', connected: true },
    vr: { device: 'vr', active_source: 'emulator', lifecycle_status: 'active', connected: true },
};

const PREPARED = { connected: true, prepared: true, message: 'headset prepared' };

// ``headsetConnection`` is what the server's side-panel Real answer carries
// (``headset_connection``) when the VR switch reached the hardware.
function modeHelpers(eegOutcome, vrOutcome, headsetConnection = PREPARED, headsetState = { connected: false, prepared: false }) {
    const seen = { eeg: [], vr: [], connect: 0, disconnect: 0 };
    const vrResult = vrOutcome && vrOutcome.result;
    if (vrResult && vrResult.active_source === 'hardware' && vrResult.lifecycle_status === 'active') {
        vrOutcome = { result: { ...vrResult, headset_connection: { action: 'connect', ...headsetConnection } } };
    }
    return {
        seen,
        helpers: {
            refreshQuestHeadsetState: async () => headsetState,
            questConnectHeadset: async () => { seen.connect += 1; return PREPARED; },
            questDisconnectHeadset: async () => { seen.disconnect += 1; return { connected: false, restored: true, message: 'restored' }; },
            setEegEmulatorSelection: async mode => { seen.eeg.push(mode); return eegOutcome; },
            setQuestEmulatorSelection: async mode => { seen.vr.push(mode); return vrOutcome; },
        },
    };
}

test('C: step 2 button connects both devices (Real + headset prepared); it never opens the Flight deck', async () => {
    const { seen, helpers } = modeHelpers(
        { result: { device: 'eeg', active_source: 'hardware', lifecycle_status: 'active', connected: true, hardware_identifier: '/dev/ttyUSB0' } },
        { result: { device: 'vr', active_source: 'hardware', lifecycle_status: 'active', connected: true, hardware_identifier: '1WMHH000000000' } },
    );
    const { window, calls, views } = makeDom({ 'GET /api/devices/state': { status: 200, body: DEVICES_EMULATED } }, { helpers });
    const button = $(window, 'preRunSwitchDevicesToReal');
    assert.ok(button, '#preRunSwitchDevicesToReal exists');
    assert.equal($(window, 'preRunGoToConnection'), null, 'the old Flight deck link button is gone');
    assert.match(button.textContent, /^Connect both devices \(REAL board and REAL headset\)$/);
    button.click();
    await wait(60);
    assert.deepEqual(seen, { eeg: ['real'], vr: ['real'], connect: 0, disconnect: 0 }, 'the side-panel Real is the one connect; no separate connect call');
    assert.deepEqual(views, [], 'no Flight deck (or any other view) is opened');
    const result = $(window, 'preRunConnectionSwitchResult');
    assert.equal(result.hidden, false);
    assert.match(result.textContent, /EEG board: switched to Real/);
    assert.match(result.textContent, /Quest headset: switched to Real/);
    assert.match(result.textContent, /Quest headset: connected and prepared/);
    const log = entries(window);
    assert.equal(log.length, 3);
    assert.ok(log.every(e => /log-entry success/.test(e.cls)), JSON.stringify(log));
    // Nothing beyond the sidebar's own mode switch: no contact scan, no impedance, no board command.
    assert.ok(!calls.some(c => /impedance|contact-check|\/api\/board|\/api\/arm/.test(c) && c.startsWith('POST')), calls.join(','));
    assert.equal(button.disabled, false);
});

test('C: EEG succeeds, VR refused: each result shown separately, the EEG switch is left as is, no retry', async () => {
    const { seen, helpers } = modeHelpers(
        { result: { device: 'eeg', active_source: 'hardware', lifecycle_status: 'active', connected: true } },
        { error: '409: No authorized USB ADB headset found.' },
    );
    const { window } = makeDom({ 'GET /api/devices/state': { status: 200, body: DEVICES_EMULATED } }, { helpers });
    $(window, 'preRunSwitchDevicesToReal').click();
    await wait(60);
    assert.deepEqual(seen, { eeg: ['real'], vr: ['real'], connect: 0, disconnect: 0 }, 'each switched exactly once, no automatic retry; no connect after a failed VR switch');
    const text = $(window, 'preRunConnectionSwitchResult').textContent;
    assert.match(text, /EEG board: switched to Real/);
    assert.match(text, /Quest headset: could not switch to Real — HTTP 409: No authorized USB ADB headset found\./);
    const log = entries(window);
    assert.equal(log.length, 2);
    assert.match(log[0].cls, /success/);
    assert.match(log[1].cls, /error/);
    assert.match(log[1].text, /HTTP 409/);
    assert.match(log[1].text, /No authorized USB ADB headset found\./);
    await wait(20);
    assert.deepEqual(seen, { eeg: ['real'], vr: ['real'], connect: 0, disconnect: 0 });
});

test('C: a switch that answers but leaves the device unavailable reports the server reason', async () => {
    const { helpers } = modeHelpers(
        { result: { device: 'eeg', active_source: 'none', lifecycle_status: 'unavailable', connected: false, last_error: 'No OpenBCI dongle found on any serial port.' } },
        { result: { device: 'vr', active_source: 'hardware', lifecycle_status: 'starting', connected: false } },
    );
    const { window } = makeDom({ 'GET /api/devices/state': { status: 200, body: DEVICES_EMULATED } }, { helpers });
    $(window, 'preRunSwitchDevicesToReal').click();
    await wait(60);
    const text = $(window, 'preRunConnectionSwitchResult').textContent;
    assert.match(text, /EEG board: could not switch to Real — No OpenBCI dongle found on any serial port\./);
    assert.match(text, /Quest headset: Real selected, still starting/);
});

test('C: a device already active on Real is left alone (nothing is sent for it)', async () => {
    const { seen, helpers } = modeHelpers(
        { result: { device: 'eeg', active_source: 'hardware', lifecycle_status: 'active', connected: true } },
        { result: {} },
        PREPARED, { connected: true, prepared: true },
    );
    const state = {
        eeg: { device: 'eeg', active_source: 'hardware', lifecycle_status: 'active', connected: true },
        vr: { device: 'vr', active_source: 'hardware', lifecycle_status: 'active', connected: true },
    };
    const { window } = makeDom({ 'GET /api/devices/state': { status: 200, body: state } }, { helpers });
    $(window, 'preRunSwitchDevicesToReal').click();
    await wait(60);
    assert.deepEqual(seen, { eeg: [], vr: [], connect: 0, disconnect: 0 }, 'already on Real and prepared: nothing is sent');
    const text = $(window, 'preRunConnectionSwitchResult').textContent;
    assert.match(text, /EEG board: already on Real/);
    assert.match(text, /Quest headset: already on Real, connected and prepared — nothing redone/);
});

test('C: a headset on Real but not prepared is "Real pressed again" through the side-panel switch', async () => {
    const { seen, helpers } = modeHelpers(
        { result: { device: 'eeg', active_source: 'hardware', lifecycle_status: 'active', connected: true } },
        { result: { device: 'vr', active_source: 'hardware', lifecycle_status: 'active', connected: true } },
    );
    const state = { eeg: { ...DEVICES_EMULATED.eeg }, vr: { device: 'vr', active_source: 'hardware', lifecycle_status: 'active', connected: true } };
    const { window } = makeDom({ 'GET /api/devices/state': { status: 200, body: state } }, { helpers });
    $(window, 'preRunSwitchDevicesToReal').click();
    await wait(60);
    assert.deepEqual(seen, { eeg: ['real'], vr: ['real'], connect: 0, disconnect: 0 });
    assert.match($(window, 'preRunConnectionSwitchResult').textContent, /Quest headset: connected and prepared/);
});

test('C: the step never calls the flightdeck connect directly (one connect path)', () => {
    assert.doesNotMatch(checklistJs, /questConnectHeadset\(/);
    assert.match(checklistJs, /window\.setQuestEmulatorSelection/);
});

test('C: a connect that is not prepared says so, names why, and the step is not done', async () => {
    const { helpers } = modeHelpers(
        { result: { device: 'eeg', active_source: 'hardware', lifecycle_status: 'active', connected: true } },
        { result: { device: 'vr', active_source: 'hardware', lifecycle_status: 'active', connected: true } },
        { connected: false, prepared: false, failed_setting: 'stay_on_while_plugged_in', message: 'headset not prepared: stay_on_while_plugged_in', detail: 'read back 0, wanted 3' },
    );
    const { window } = makeDom({ 'GET /api/devices/state': { status: 200, body: DEVICES_EMULATED } }, { helpers });
    $(window, 'preRunSwitchDevicesToReal').click();
    await wait(60);
    const text = $(window, 'preRunConnectionSwitchResult').textContent;
    assert.match(text, /Quest headset: Headset found but not prepared: stay_on_while_plugged_in/);
    assert.match(text, /read back 0, wanted 3/);
    assert.ok(entries(window).some(e => /error/.test(e.cls) && /Headset found but not prepared/.test(e.text)));
    // Even with the server's gates 1-2 passed, the step is not done.
    render(window, gates({ g3: { step: 3, name: 'Policy loaded & approved', status: 'passed', message: 'ok', detail: {} } }));
    assert.notEqual($(window, 'preRunChecklistConnectionStatus').textContent, 'Connected');
    assert.match($(window, 'preRunChecklistConnectionDetail').textContent, /Headset found but not prepared: stay_on_while_plugged_in/);
    assert.match($(window, 'pre-run-step-connection').className, /blocked/);
});

test('C: headset prepared from the flightdeck after a failed press clears the not-prepared note on the next poll', async () => {
    const { helpers } = modeHelpers(
        { result: { device: 'eeg', active_source: 'hardware', lifecycle_status: 'active', connected: true } },
        { result: { device: 'vr', active_source: 'hardware', lifecycle_status: 'active', connected: true } },
        { connected: false, prepared: false, failed_setting: 'x', message: 'bad' },
    );
    const { window } = makeDom({ 'GET /api/devices/state': { status: 200, body: DEVICES_EMULATED } }, { helpers });
    $(window, 'preRunSwitchDevicesToReal').click();
    await wait(60);
    const poll = { gates: gates({ g3: { step: 3, name: 'Policy loaded & approved', status: 'passed', message: 'ok', detail: {} } }) };
    window.refreshQuestHeadsetState = async () => ({ connected: false, prepared: false });
    render(window, poll.gates);
    await wait(30);
    assert.match($(window, 'pre-run-step-connection').className, /blocked/);
    // The operator now prepares the headset on the VR flightdeck.
    window.refreshQuestHeadsetState = async () => ({ connected: true, prepared: true });
    render(window, poll.gates);
    await wait(30);
    assert.equal($(window, 'preRunChecklistConnectionStatus').textContent, 'Connected');
});

test('C: Disconnect headset reuses the flightdeck disconnect and clears the not-prepared note', async () => {
    const { seen, helpers } = modeHelpers(
        { result: { device: 'eeg', active_source: 'hardware', lifecycle_status: 'active', connected: true } },
        { result: { device: 'vr', active_source: 'hardware', lifecycle_status: 'active', connected: true } },
        { connected: false, prepared: false, failed_setting: 'x', message: 'bad' },
    );
    const { window } = makeDom({ 'GET /api/devices/state': { status: 200, body: DEVICES_EMULATED } }, { helpers });
    $(window, 'preRunSwitchDevicesToReal').click();
    await wait(60);
    $(window, 'preRunDisconnectHeadset').click();
    await wait(30);
    assert.equal(seen.disconnect, 1);
    assert.match($(window, 'preRunConnectionSwitchResult').textContent, /Quest headset: disconnected and its settings restored/);
    render(window, gates({ g3: { step: 3, name: 'Policy loaded & approved', status: 'passed', message: 'ok', detail: {} } }));
    assert.equal($(window, 'preRunChecklistConnectionStatus').textContent, 'Connected');
});

test('C: the sidebar mode helpers return the server answer so Preparation can report it', async () => {
    const eegSrc = apiHelpJs.match(/window\.setEegEmulatorSelection = async function[\s\S]*?\n};\n/)[0];
    const vrSrc = apiHelpJs.match(/window\.setQuestEmulatorSelection = async function[\s\S]*?\n};\n/)[0];
    const plain = value => JSON.parse(JSON.stringify(value)); // objects come from another vm realm
    const make = post => {
        const ctx = {
            window: {},
            pendingDeviceModeRequests: { eeg: null, vr: null },
            syncSidebarEmulatorSwitches: () => {},
            applyAuthoritativeDeviceState: () => {},
            log: () => {},
            vrLogConsole: null,
            apiPost: post,
            Symbol, Date, Math,
        };
        ctx.window.refreshEmulatorUi = async () => {};
        ctx.window.refreshBoardConfigurationAuthority = async () => {};
        ctx.window.refreshQuestEmulatorStatus = async () => {};
        vm.createContext(ctx);
        vm.runInContext(eegSrc, ctx);
        vm.runInContext(vrSrc, ctx);
        return ctx;
    };
    const ok = make(async () => ({ device: 'eeg', active_source: 'hardware', lifecycle_status: 'active' }));
    assert.deepEqual(plain(await ok.window.setEegEmulatorSelection('real')), { result: { device: 'eeg', active_source: 'hardware', lifecycle_status: 'active' } });
    const refused = make(async () => { throw new Error('409: Device source changes are blocked while a protocol is active'); });
    assert.deepEqual(plain(await refused.window.setQuestEmulatorSelection('real')), { error: '409: Device source changes are blocked while a protocol is active' });
});

// 2026-11-20: "already on Real — nothing sent" kept a dead session after a board power cycle.
test('C: an EEG board on Real whose stream is lost is reconnected, not skipped as "already on Real"', async () => {
    const { seen, helpers } = modeHelpers(
        { result: { device: 'eeg', active_source: 'hardware', lifecycle_status: 'active', connected: true, hardware_identifier: '/dev/ttyUSB0' } },
        { result: {} },
        PREPARED, { connected: true, prepared: true },
    );
    const state = {
        eeg: { device: 'eeg', active_source: 'hardware', lifecycle_status: 'active', connected: true },
        vr: { device: 'vr', active_source: 'hardware', lifecycle_status: 'active', connected: true },
        eeg_stream: { lost: true },
    };
    const { window } = makeDom({ 'GET /api/devices/state': { status: 200, body: state } }, { helpers });
    $(window, 'preRunSwitchDevicesToReal').click();
    await wait(60);
    assert.deepEqual(seen.eeg, ['real'], 'the Real press is sent for a board whose stream is lost');
    assert.deepEqual(seen.vr, [], 'the prepared headset is still left alone');
    const text = $(window, 'preRunConnectionSwitchResult').textContent;
    assert.doesNotMatch(text, /EEG board: already on Real/);
    assert.match(text, /EEG board: switched to Real/);
});

test('C: a board connect whose request the browser lost is judged by the server state it settles in', async () => {
    const { helpers } = modeHelpers(
        { error: 'NetworkError when attempting to fetch resource.' },
        { result: { device: 'vr', active_source: 'hardware', lifecycle_status: 'active', connected: true } },
    );
    const seenStates = [
        { eeg: { ...DEVICES_EMULATED.eeg, transition_revision: 1 }, vr: DEVICES_EMULATED.vr },
        { eeg: { ...DEVICES_EMULATED.eeg, transition_revision: 1 }, vr: DEVICES_EMULATED.vr },
        { eeg: { device: 'eeg', active_source: 'none', lifecycle_status: 'starting', connected: false, transition_revision: 2 }, vr: DEVICES_EMULATED.vr },
        { eeg: { device: 'eeg', active_source: 'hardware', lifecycle_status: 'active', connected: true, hardware_identifier: '/dev/ttyUSB0', transition_revision: 3 }, vr: DEVICES_EMULATED.vr },
    ];
    let reads = 0;
    const { window } = makeDom({ 'GET /api/devices/state': () => ({ status: 200, body: seenStates[Math.min(reads++, seenStates.length - 1)] }) }, { helpers });
    window.PRE_RUN_SETTLE_POLL_MS = 5;
    $(window, 'preRunSwitchDevicesToReal').click();
    await wait(200);
    const text = $(window, 'preRunConnectionSwitchResult').textContent;
    assert.match(text, /EEG board: switched to Real \(\/dev\/ttyUSB0\)\./);
    assert.doesNotMatch(text, /NetworkError/);
});

test('C: a lost browser request for a board that ends in an error still reports the server reason', async () => {
    const { helpers } = modeHelpers(
        { error: 'NetworkError when attempting to fetch resource.' },
        { result: { device: 'vr', active_source: 'hardware', lifecycle_status: 'active', connected: true } },
    );
    const failed = { eeg: { device: 'eeg', active_source: 'none', lifecycle_status: 'error', connected: false, last_error: 'dongle not found', transition_revision: 2 }, vr: DEVICES_EMULATED.vr };
    const before = { eeg: { ...DEVICES_EMULATED.eeg, transition_revision: 1 }, vr: DEVICES_EMULATED.vr };
    let reads = 0;
    const { window } = makeDom({ 'GET /api/devices/state': () => ({ status: 200, body: reads++ < 2 ? before : failed })  /* two reads precede the press: the first and the fresh one after the OK/Cancel question */ }, { helpers });
    window.PRE_RUN_SETTLE_POLL_MS = 5;
    $(window, 'preRunSwitchDevicesToReal').click();
    await wait(200);
    assert.match($(window, 'preRunConnectionSwitchResult').textContent, /EEG board: could not switch to Real — dongle not found/);
});

// Review P2-2: a poll that reads the OLD dead session must not report "switched to Real".
test('C: after a lost browser request, an unchanged stream-lost session is not reported as switched', async () => {
    const { helpers } = modeHelpers(
        { error: 'NetworkError when attempting to fetch resource.' },
        { result: { device: 'vr', active_source: 'hardware', lifecycle_status: 'active', connected: true } },
    );
    const stale = {
        eeg: { device: 'eeg', active_source: 'hardware', lifecycle_status: 'active', connected: true, hardware_identifier: '/dev/ttyUSB0', transition_revision: 5 },
        vr: { device: 'vr', active_source: 'hardware', lifecycle_status: 'active', connected: true },
        eeg_stream: { lost: true },
    };
    const { window } = makeDom({ 'GET /api/devices/state': { status: 200, body: stale } }, { helpers });
    window.PRE_RUN_SETTLE_POLL_MS = 5;
    window.PRE_RUN_SETTLE_WAIT_MS = 60;
    $(window, 'preRunSwitchDevicesToReal').click();
    await wait(300);
    const text = $(window, 'preRunConnectionSwitchResult').textContent;
    assert.doesNotMatch(text, /EEG board: switched to Real/);
    assert.match(text, /EEG board: could not switch to Real — NetworkError/);
});
