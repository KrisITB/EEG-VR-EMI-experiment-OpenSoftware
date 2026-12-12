// Hardware session 7: the Pre-run page gets the app's standard page console
// (the same .log-console + bottom dock the Flight decks use) and every Pre-run
// step problem is written into it -- timestamp, step name, HTTP status and the
// server's own reason text -- so a failure reason survives the row's re-poll.
// Real static/index.html + real modules in JSDOM; the console line itself is
// written by the real log() from eeg_stream.js (no second console).

const { test, after } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { JSDOM } = require('jsdom');

const root = path.join(__dirname, '..', 'static');
const read = rel => fs.readFileSync(path.join(root, rel), 'utf8');
const indexHtml = read('index.html');
const uiJs = read('modules/core/ui.js');
const consoleJs = read('modules/features/pre_run_console.js');
const checklistJs = read('modules/features/pre_run_checklist.js');
const armJs = read('modules/features/arm_control.js');
const campaignJs = read('modules/features/pre_run_campaign.js');
const sharedJs = read('modules/features/pre_run_shared_state.js');
// D-57: the server's shared Pre-run state (purpose + signature) the Campaign-page buttons read.
const SHARED = { purpose: { purpose: 'main', locked_by_campaign: false }, readiness_signature: { complete: true, digest: 'abc123def456', signed_at: '2026-10-10T10:00:00Z', signed_by: 'op' }, arm: { armed: false } };
const qcJs = read('modules/features/diagnostics_calibration_qc.js');
const logSrc = read('modules/features/eeg_stream.js').match(/^function log\(msg[\s\S]*?\n}\n/m)[0];

const windows = [];
after(() => windows.forEach(w => w.close()));

// routes: { 'POST /api/x': {status, body} | () => ({status, body}) | {throws:true} }
function makeDom(routes = {}, { modules = [checklistJs] } = {}) {
    const dom = new JSDOM(indexHtml.replace(/<script[\s\S]*?<\/script>/g, ''), { runScripts: 'outside-only', url: 'http://localhost/' });
    const { window } = dom;
    windows.push(window);
    const calls = [];
    window.fetch = async (url, opts) => {
        const method = (opts && opts.method) || 'GET';
        const key = `${method} ${String(url).split('?')[0]}`;
        calls.push(key);
        (window.__bodies = window.__bodies || {})[key] = opts && opts.body;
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
    window.confirm = () => true;
    window.setInterval = () => 0;
    window.eval(logSrc);
    window.eval(consoleJs);
    routes['GET /api/pre-run/shared-state'] = routes['GET /api/pre-run/shared-state'] || { status: 200, body: SHARED };
    window.eval(sharedJs);
    modules.forEach(src => window.eval(src));
    window.document.dispatchEvent(new window.Event('DOMContentLoaded'));
    return { window, calls };
}

const wait = ms => new Promise(resolve => setTimeout(resolve, ms));
const $ = (w, id) => w.document.getElementById(id);
const entries = w => [...$(w, 'preRunLogConsole').querySelectorAll('.log-entry')].map(e => ({ cls: e.className, text: e.textContent }));

test('Preparation has its own standard page console and docks it like the Flight decks', () => {
    const { window } = makeDom();
    const consoleEl = $(window, 'preRunLogConsole');
    assert.ok(consoleEl, '#preRunLogConsole exists');
    assert.ok(consoleEl.classList.contains('log-console'), 'it is the standard .log-console component');
    assert.ok(consoleEl.closest('#view-pre-run-validation'), 'it lives in the Preparation view');
    assert.match(uiJs, /'view-pre-run-validation':\s*'preRunLogConsole'/, 'ui.js docks it on the Preparation view');
});

test('report() writes timestamp, step, HTTP status and reason through the real log(), escaping server text', () => {
    const { window } = makeDom();
    window.PreRunConsole.report({ step: 'Headset response check', httpStatus: 409, reason: 'bad <img src=x onerror=alert(1)> thing', extra: ['failed stage: no verified immersive session'] });
    const [e] = entries(window);
    assert.match(e.cls, /log-entry error/);
    assert.match(e.text, /^\[\d{2}:\d{2}:\d{2}\]/);
    assert.match(e.text, /Headset response check/);
    assert.doesNotMatch(e.text, /D-50/);
    assert.match(e.text, /HTTP 409/);
    assert.match(e.text, /bad <img src=x onerror=alert\(1\)> thing/);
    assert.match(e.text, /failed stage: no verified immersive session/);
    assert.equal($(window, 'preRunLogConsole').querySelector('img'), null, 'server text is never parsed as HTML');
});

test('D-68: the real log() escapes its message by default, so server error text never becomes HTML', () => {
    const { window } = makeDom();
    const target = $(window, 'preRunLogConsole');
    window.log('Start failed: <img src=x onerror=alert(1)> & "q"', 'error', target);
    assert.equal(target.querySelector('img'), null, 'markup in a log message is text, not HTML');
    assert.match(target.textContent, /Start failed: <img src=x onerror=alert\(1\)> & "q"/);
});

const NO_IMMERSIVE ='no verified immersive session: run the headset launch first';

test('D-50 refusal: the reason stays on the row after the 0.5 s re-poll, and is in the console', async () => {
    const { window } = makeDom({
        'POST /api/pre-run/headset-response-check': { status: 409, body: { error: `Headset response check stopped at stage "no verified immersive session": ${NO_IMMERSIVE}`, failed_stage: 'no verified immersive session' } },
        'GET /api/pre-run/headset-response-check': { status: 200, body: { done: false, record: null } },
    });
    $(window, 'preRunRunHeadsetResponseCheck').click();
    await wait(800);
    assert.notEqual($(window, 'preRunChecklistHeadsetResponseStatus').textContent, 'Not yet run');
    assert.match($(window, 'preRunChecklistHeadsetResponseStatus').textContent, /Blocked — stopped at: no verified immersive session/);
    assert.match($(window, 'preRunChecklistHeadsetResponseDetail').textContent, /no verified immersive session: run the headset launch first/);
    await window.refreshHeadsetResponseStatus();
    assert.match($(window, 'preRunChecklistHeadsetResponseDetail').textContent, /run the headset launch first/, 'a later poll does not erase it either');
    const log = entries(window);
    assert.equal(log.length, 1, JSON.stringify(log));
    assert.match(log[0].text, /Headset response check/);
    assert.doesNotMatch(log[0].text, /D-50/);
    assert.match(log[0].text, /HTTP 409/);
    assert.match(log[0].text, /run the headset launch first/);
    assert.match(log[0].text, /failed stage: no verified immersive session/);
});

test('Audit row 5 "B": a check not yet run says Arm does not need it and signing does', async () => {
    const role = 'Not needed by the pre-run checks: each Run checks the headset at its start. Signing (step 5) still needs a passing check.';
    const { window } = makeDom({
        'GET /api/pre-run/headset-response-check': { status: 200, body: { done: false, record: null, arm_role: role } },
    });
    await window.refreshHeadsetResponseStatus();
    assert.equal($(window, 'preRunChecklistHeadsetResponseStatus').textContent, 'Not yet run');
    const detail = $(window, 'preRunChecklistHeadsetResponseDetail').textContent;
    assert.match(detail, /Not needed by the pre-run checks: each Run checks the headset at its start\./);
    assert.match(detail, /Signing \(step 5\) still needs a passing check/);
    // An older server without the field still gets the same honest line.
    const old = makeDom({ 'GET /api/pre-run/headset-response-check': { status: 200, body: { done: false, record: null } } });
    await old.window.refreshHeadsetResponseStatus();
    assert.match($(old.window, 'preRunChecklistHeadsetResponseDetail').textContent, /each Run checks the headset at its start/);
});

test('D-50: a later pass replaces the kept failure; a new press clears it while running', async () => {
    let get = { status: 200, body: { done: false, record: null } };
    const { window } = makeDom({
        'POST /api/pre-run/headset-response-check': { status: 409, body: { error: NO_IMMERSIVE } },
        'GET /api/pre-run/headset-response-check': () => get,
    });
    $(window, 'preRunRunHeadsetResponseCheck').click();
    await wait(700);
    assert.match($(window, 'preRunChecklistHeadsetResponseStatus').textContent, /Blocked/);
    get = { status: 200, body: { done: true, record: { derived_window_s: 1.5, slowest_settle_s: 1.0, margin: 1.5 } } };
    await window.refreshHeadsetResponseStatus();
    assert.equal($(window, 'preRunChecklistHeadsetResponseStatus').textContent, 'Passed');
});

test('D-50: network failure on the press is logged too', async () => {
    const { window } = makeDom({
        'POST /api/pre-run/headset-response-check': { throws: true },
        'GET /api/pre-run/headset-response-check': { status: 200, body: { done: false, record: null } },
    });
    $(window, 'preRunRunHeadsetResponseCheck').click();
    await wait(700);
    const log = entries(window);
    assert.equal(log.length, 1);
    assert.match(log[0].text, /Headset response check.*could not reach the server.*network down/i);
    assert.match($(window, 'preRunChecklistHeadsetResponseDetail').textContent, /network down/);
});

test('Quality-limits capture refusal goes to the Preparation console', async () => {
    const { window } = makeDom({
        'POST /api/pre-run/hardware-system-test/qc-thresholds': { status: 409, body: { error: 'Quality-limits capture requires a other refusal text from the server.' } },
    }, { modules: [checklistJs, qcJs] });
    $(window, 'btnCaptureQcThresholds').click();
    await wait(50);
    const log = entries(window);
    assert.equal(log.length, 1, JSON.stringify(log));
    assert.match(log[0].text, /Quality-limits capture.*HTTP 409.*other refusal text from the server\./);
});

test('D-56: the quality-limits recording length is static text (30 s), not an input, and no duration is sent', async () => {
    const { window } = makeDom({
        'POST /api/pre-run/hardware-system-test/qc-thresholds': { status: 409, body: { error: 'stop here' } },
    }, { modules: [checklistJs, qcJs] });
    const length = $(window, 'preRunQcThresholdsDuration');
    assert.ok(length, 'the length is shown');
    assert.notEqual(length.tagName, 'INPUT');
    assert.equal(window.document.querySelector('#preRunThresholdsCaptureCard input'), null, 'no input in the capture card');
    assert.match(length.textContent, /fixed at 30 seconds/);
    $(window, 'btnCaptureQcThresholds').click();
    await wait(50);
    const body = window.__bodies['POST /api/pre-run/hardware-system-test/qc-thresholds'];
    assert.deepEqual(JSON.parse(body || '{}'), {}, 'the client sends no duration; the server uses the config value');
});

// Phase 7 step (b) (old -> successor): the only operator press of the pre-run checks
// on this page is Resume (a paused campaign); the console lines say Resume / pre-run check.
test('Resume: a failed run of the pre-run checks writes all eight check results; a 409 refusal is logged', async () => {
    let post = { status: 200, body: { state: 'idle', attempts: [{ attempt: 1, steps: [
        { name: 'connections', passed: true, message: 'Both devices connected.' },
        { name: 'device_liveness', passed: true, message: 'Live.' },
        { name: 'impedance', passed: false, message: 'CH03 contact over limit.' },
    ] }] } };
    const { window } = makeDom({
        'POST /api/arm': () => post,
        'GET /api/arm': { status: 200, body: { armed: false, manifest: null, warnings: [], firmware_identity: { status: 'established', identity: 'v3' } } },
    }, { modules: [armJs, checklistJs] });
    await window.pressArm();
    await wait(20);
    // pm383: Resume is pressed on the Campaign page; its lines are in that page's console.
    const campaignEntries = w => [...$(w, 'experimentLogConsole').querySelectorAll('.log-entry')].map(e => ({ cls: e.className, text: e.textContent }));
    assert.equal(entries(window).length, 0, 'nothing on the Preparation console');
    let log = campaignEntries(window);
    // Hardware session 8 (b2): one line when the press starts, one when it finishes.
    assert.equal(log.length, 11, JSON.stringify(log));
    assert.match(log[0].text, /Resume pressed at \d\d:\d\d:\d\d.*all eight pre-run checks/i);
    assert.match(log[1].text, /Resume.*The pre-run checks did not pass/i);
    assert.match(log[2].text, /Pre-run check 1 of 8 · Connections.*passed.*Both devices connected\./);
    assert.match(log[4].cls, /error/);
    assert.match(log[4].text, /Pre-run check 3 of 8 · Contact \/ impedance.*FAILED.*CH03 contact over limit\./);
    assert.match(log[9].text, /Pre-run check 8 of 8 · Protocol readiness.*not reached/);
    assert.match(log[10].text, /Resume from \d\d:\d\d:\d\d finished after \d+ s — a pre-run check failed/);
    post = { status: 409, body: { error: 'The pre-run checks are already in progress -- wait for them to finish.' } };
    await window.pressArm();
    log = campaignEntries(window);
    assert.ok(log.some(e => /Resume.*HTTP 409.*The pre-run checks are already in progress/.test(e.text)), JSON.stringify(log));
    assert.match(log[log.length - 1].text, /Resume from .* refused by the server \(HTTP 409\)/);
});

test('Start: a refused campaign start is logged with HTTP status, reason code and reason', async () => {
    const { window } = makeDom({
        'POST /api/campaign/start': { status: 409, body: { reason_code: 'collection_start_blocked', error: 'Arm first.' } },
    }, { modules: [campaignJs] });
    window.__preRunSelectedPurpose = 'main';
    await window.PreRunCampaign.startCampaign();
    const log = entries(window);
    assert.equal(log.length, 1, JSON.stringify(log));
    assert.match(log[0].text, /Start.*HTTP 409.*Arm first\..*collection_start_blocked/);
});

test('Policy and approvals check blocked message is logged once, not on every 5 s poll (item 6: gate 3 is not the signature)', () => {
    const { window } = makeDom();
    const status = { purpose: 'hardware_system_test', gates: [{ step: 3, status: 'blocked', message: 'The protocol is not signed yet. Review and sign it on the Protocol page.' }] };
    window.document.dispatchEvent(new window.CustomEvent('pre-run-validation-rendered', { detail: status }));
    window.document.dispatchEvent(new window.CustomEvent('pre-run-validation-rendered', { detail: status }));
    const log = entries(window).filter(e => /Policy and approvals check/.test(e.text));
    assert.equal(log.length, 1, JSON.stringify(entries(window)));
    assert.match(log[0].text, /Policy and approvals check.*not signed yet/);
});

test('item 4(e): a blocked connection step is not worded "Blocked —" again in the console', () => {
    const { window } = makeDom();
    const status = { purpose: 'rehearsal', gates: [{ step: 1, status: 'blocked', message: 'The EEG board is not connected.' }] };
    window.document.dispatchEvent(new window.CustomEvent('pre-run-validation-rendered', { detail: status }));
    const log = entries(window).filter(e => /The two devices/.test(e.text));
    assert.equal(log.length, 1, JSON.stringify(entries(window)));
    assert.match(log[0].text, /The EEG board is not connected\./);
    assert.doesNotMatch(log[0].text, /Blocked/);
    assert.equal($(window, 'preRunChecklistConnectionStatus').textContent, 'Blocked');
});

test('item 4(d): the unsigned step 5 detail does not repeat its "Not signed" label', async () => {
    const { window } = makeDom({ 'GET /api/pre-run/readiness-signature': { status: 200, body: { complete: false, reason_code: 'pre_run_not_signed' } } });
    window.document.dispatchEvent(new window.CustomEvent('pre-run-validation-rendered', { detail: { purpose: 'rehearsal', gates: [] } }));
    await wait(50);
    assert.equal($(window, 'preRunChecklistApprovalsStatus').textContent, 'Not signed');
    assert.doesNotMatch($(window, 'preRunChecklistApprovalsDetail').textContent, /Nothing has been signed yet/);
});

test('D-64 F3: with nothing connected the shared state says so, and a half-connected setup does not', () => {
    const { window } = makeDom({ 'GET /api/pre-run/shared-state': { status: 200, body: SHARED } });
    const s = window.PreRunSharedState;
    s.state.purposeBody = { purpose: 'rehearsal', eeg_source: null, quest_source: null };
    assert.equal(s.nothingConnected(), true);
    s.state.purposeBody = { purpose: null, eeg_source: 'hardware', quest_source: null };
    assert.equal(s.nothingConnected(), false);
    s.state.purposeBody = { purpose: 'rehearsal' };
    assert.equal(s.nothingConnected(), false, 'older servers that send no sources never claim nothing is connected');
});

// ---- D-58: contact then record, one press ----
const KOHM = {}; for (let i = 1; i <= 16; i++) KOHM[`CH${String(i).padStart(2, '0')}`] = i === 3 || i === 11 ? 900 : 12.5;

test('D-58: Preparation has no separate contact button; one press posts once to the pre-run route with an empty body', async () => {
    const { window, calls } = makeDom({
        'POST /api/pre-run/hardware-system-test/qc-thresholds': { status: 409, body: { error: 'x' } },
    }, { modules: [checklistJs, qcJs] });
    assert.equal($(window, 'preRunRunContactCheck'), null, 'the separate contact button is gone');
    $(window, 'btnCaptureQcThresholds').click();
    await wait(50);
    assert.equal(calls.filter(c => c.startsWith('POST')).length, 1);
    assert.deepEqual(JSON.parse(window.__bodies['POST /api/pre-run/hardware-system-test/qc-thresholds']), {});
});

test('D-58: contact failure shows 16 values, names each failed channel as re-gel CH n in the row and the console', async () => {
    const { window } = makeDom({
        'POST /api/pre-run/hardware-system-test/qc-thresholds': { status: 409, body: {
            error: 'Quality-limits capture refused: the fresh contact check did not pass. Re-gel CH03; re-gel CH11.',
            contact_passed: false, recorded: false, limits_written: false,
            channels_kohm: KOHM, failed_channels: ['CH03', 'CH11'], re_gel: ['re-gel CH03', 're-gel CH11'] } },
    }, { modules: [checklistJs, qcJs] });
    $(window, 'btnCaptureQcThresholds').click();
    await wait(50);
    assert.match($(window, 'preRunQcThresholdsStatus').textContent, /re-gel CH03; re-gel CH11.*Nothing recorded/);
    assert.equal(window.document.querySelectorAll('#preRunQcContactValues li').length, 16);
    // One statement of the failure: the live line names the channels, the box only says what to do.
    const boxText = $(window, 'preRunQcContactFailure').textContent;
    assert.doesNotMatch(boxText, /re-gel CH03; re-gel CH11/);
    assert.match(boxText, /Re-gel the channels named, then press the button again/);
    const log = entries(window);
    assert.equal(log.length, 1, JSON.stringify(log));
    assert.match(log[0].text, /re-gel CH03; re-gel CH11/);
    assert.match(log[0].text, /HTTP 409/);
});

test('item 4: a board communication fault names the channel, says it is not the electrode, and never advises re-gel', async () => {
    const { window } = makeDom({
        'POST /api/pre-run/hardware-system-test/qc-thresholds': { status: 409, body: {
            error: 'x', contact_passed: false, recorded: false, limits_written: false,
            channels_kohm: KOHM, failed_channels: ['CH11'], re_gel: [], board_fault_channels: ['CH11'],
            transport: { polluted_replies: 2, retries: 1 } } },
    }, { modules: [checklistJs, qcJs] });
    $(window, 'btnCaptureQcThresholds').click();
    await wait(50);
    const status = $(window, 'preRunQcThresholdsStatus').textContent;
    assert.match(status, /Board communication fault on CH11/);
    assert.match(status, /not an electrode problem/);
    assert.match(status, /2 polluted replies, 1 retry/);
    assert.doesNotMatch(status, /Contact failed/);
    const box = $(window, 'preRunQcContactFailure').textContent;
    assert.match($(window, 'preRunQcContactValues').textContent, /CH11.*board fault/);
    assert.match(box, /[Dd]o not re-gel for the board fault/);
    assert.doesNotMatch(box, /Re-gel the channel/);
    assert.doesNotMatch(box, /— \./);
});

test('item 4: a mixed failure keeps electrode wording for the electrode channel and the board wording for the other', async () => {
    const { window } = makeDom({
        'POST /api/pre-run/hardware-system-test/qc-thresholds': { status: 409, body: {
            error: 'x', contact_passed: false, recorded: false, limits_written: false,
            channels_kohm: KOHM, failed_channels: ['CH03', 'CH11'], re_gel: ['re-gel CH03'], board_fault_channels: ['CH11'] } },
    }, { modules: [checklistJs, qcJs] });
    $(window, 'btnCaptureQcThresholds').click();
    await wait(50);
    const status = $(window, 'preRunQcThresholdsStatus').textContent;
    assert.match(status, /Contact failed: re-gel CH03/);
    assert.match(status, /Board communication fault on CH11/);
});

test('D-58: a reloaded page / second browser shows both parts, elapsed and ETA from the shared server state', async () => {
    const { window } = makeDom({}, { modules: [checklistJs, qcJs] });
    const op = { state: 'running', running: true, stage: 'contact', elapsed_s: 65, eta_s: 95,
        contact: { channels_total: 16, channels_done: 4, channel: 5 }, recording: null };
    window.document.dispatchEvent(new window.CustomEvent('pre-run-validation-rendered', { detail: { quality_limits_operation: op } }));
    const line = $(window, 'preRunQcThresholdsStatus').textContent;
    assert.match(line, /Step 1 of 2.*channel 5 of 16/);
    assert.match(line, /elapsed 1:0[5-9]/);
    assert.match(line, /about 1:[23]\d left/);
    assert.equal($(window, 'btnCaptureQcThresholds').disabled, true, 'a second browser cannot start a second one');
    window.__diagnosticsCalibrationQc.renderOperation({ ...op, stage: 'recording', elapsed_s: 100, eta_s: 40, recording: { duration_s: 30 } });
    assert.match($(window, 'preRunQcThresholdsStatus').textContent, /Step 2 of 2.*recording 30 s/);
});

test('D-58: a finished contact failure is still shown after a reload (state contact_failed)', async () => {
    const { window } = makeDom({}, { modules: [checklistJs, qcJs] });
    const channels = {}; Object.entries(KOHM).forEach(([k, v]) => { channels[k] = { kohm: v }; });
    window.__diagnosticsCalibrationQc.renderOperation({ state: 'contact_failed', running: false, stage: 'done',
        contact: { channels, failed_channels: ['CH03', 'CH11'], re_gel: ['re-gel CH03', 're-gel CH11'] } });
    assert.match($(window, 'preRunQcThresholdsStatus').textContent, /^Last press: .*re-gel CH03; re-gel CH11/);
    assert.equal(window.document.querySelectorAll('#preRunQcContactValues li').length, 16);
    assert.equal($(window, 'btnCaptureQcThresholds').disabled, false);
});

test('item 4(c): a reloaded page prefixes the earlier press with its clock time', async () => {
    const { window } = makeDom({}, { modules: [checklistJs, qcJs] });
    const finished = new Date(2026, 9, 17, 9, 5, 0).toISOString();
    window.__diagnosticsCalibrationQc.renderOperation({ state: 'contact_failed', running: false, stage: 'done', finished_at: finished,
        contact: { channels: {}, failed_channels: ['CH03'], re_gel: ['re-gel CH03'] } });
    assert.match($(window, 'preRunQcThresholdsStatus').textContent, /^Last press \(09:05\): Contact failed: re-gel CH03\. Nothing recorded\.$/);
});

test('item 4(b): the dead contact-refusal latch is gone', () => {
    assert.doesNotMatch(checklistJs, /contactLastRefusal|showContactRefusal/);
});

// ---- D-58 operator feedback: plain refusal summary, raw response collapsed under Details ----
const BIG_BODY = (extra = {}) => ({
    error: 'Recording refused: the stream changed state during capture.',
    contact_passed: true, channels_kohm: KOHM, contact_record: { id: 'abc', digest: 'abc' },
    operation: { state: 'failed', running: false }, ...extra,
});

async function press(responses) {
    const ctx = makeDom(responses, { modules: [checklistJs, qcJs] });
    $(ctx.window, 'btnCaptureQcThresholds').click();
    await wait(60);
    return ctx.window;
}

function assertCollapsedDetails(window, expectRaw) {
    const details = window.document.querySelector('#preRunQcThresholdsResult details#preRunQcRefusalDetails');
    assert.ok(details, 'a Details disclosure exists');
    assert.equal(details.open, false, 'Details is closed by default');
    assert.equal(details.querySelector('summary').textContent, 'Details');
    assert.match(details.querySelector('pre').textContent, expectRaw, 'raw response is kept inside Details');
    const visible = $(window, 'preRunQcRefusalSummary').textContent;
    assert.ok(visible.length < 400, `summary is short (${visible.length})`);
    assert.doesNotMatch(visible, /contact_record|channels_kohm|operation|\{|\}/, 'no raw JSON in the visible summary');
}

test('Refusal 409 after a passing contact check: plain summary, raw JSON collapsed under Details', async () => {
    const window = await press({ 'POST /api/pre-run/hardware-system-test/qc-thresholds': { status: 409, body: BIG_BODY() } });
    const s = $(window, 'preRunQcRefusalSummary').textContent;
    assert.match(s, /^Contact check passed on all 16 channels\. Recording refused: .*stream changed state during capture\..*Press the button again\.$/);
    assertCollapsedDetails(window, /"channels_kohm"[\s\S]*"contact_record"[\s\S]*"operation"/);
    assert.equal(window.document.querySelectorAll('#preRunQcContactValues li').length, 0, 'no 16-value contact list for a non-contact refusal');
    assert.match($(window, 'preRunQcThresholdsStatus').textContent, /Contact check passed on all 16 channels/);
});

test('Refusal 409 without contact info (e.g. board not streaming) gets a what-to-do line', async () => {
    const window = await press({ 'POST /api/pre-run/hardware-system-test/qc-thresholds': { status: 409, body: { error: 'Board not streaming -- the contact check cannot run.' } } });
    assert.match($(window, 'preRunQcRefusalSummary').textContent, /Board not streaming.*Nothing was recorded\..*press the button again/i);
    assertCollapsedDetails(window, /Board not streaming/);
});

test('Refusal that already says to stop gets no "press the button again" after it', async () => {
    const stop = 'Stop here and note the time; everything recorded so far is kept';
    const error = `Signed Main clock-timing limits file 'decision' must name the signed decision on Main's limits. ${stop}`;
    for (const [body, lead] of [
        [{ error, contact_passed: true, channels_kohm: KOHM }, /^Contact check passed on all 16 channels\. Recording refused: .*kept\. No limits were written\.$/],
        [{ error }, /^Refused: .*kept\. Nothing was recorded\.$/],
    ]) {
        const window = await press({ 'POST /api/pre-run/hardware-system-test/qc-thresholds': { status: 409, body } });
        const s = $(window, 'preRunQcRefusalSummary').textContent;
        assert.match(s, lead);
        assert.doesNotMatch(s, /press the button again|Fix what it names/i);
    }
});

test('Refusal 422: plain summary, Details kept', async () => {
    const window = await press({ 'POST /api/pre-run/hardware-system-test/qc-thresholds': { status: 422, body: { error: "'sample_path' is no longer accepted: the quality-limits recording is made by this press itself." } } });
    assert.match($(window, 'preRunQcRefusalSummary').textContent, /not accepted.*Reload the page/);
    assertCollapsedDetails(window, /sample_path/);
});

test('Refusal 500 with a non-error JSON body: plain summary, Details kept', async () => {
    const window = await press({ 'POST /api/pre-run/hardware-system-test/qc-thresholds': { status: 500, body: { detail: 'Traceback boom', trail: KOHM } } });
    assert.match($(window, 'preRunQcRefusalSummary').textContent, /internal error.*Nothing was written/);
    assertCollapsedDetails(window, /Traceback boom/);
});

test('Refusal with an empty body: still a plain summary naming the HTTP status', async () => {
    const window = await press({ 'POST /api/pre-run/hardware-system-test/qc-thresholds': { status: 409, body: null } });
    assert.match($(window, 'preRunQcRefusalSummary').textContent, /HTTP 409.*no reason/);
});

test('Network failure: plain summary, Details holds the error', async () => {
    const window = await press({ 'POST /api/pre-run/hardware-system-test/qc-thresholds': { throws: true } });
    assert.match($(window, 'preRunQcRefusalSummary').textContent, /Could not reach the server.*press the button again/i);
    assertCollapsedDetails(window, /network_error/);
});

test('Contact failure display is unchanged by the summary work (no Details, still 16 values)', async () => {
    const window = await press({ 'POST /api/pre-run/hardware-system-test/qc-thresholds': { status: 409, body: {
        error: 'x', contact_passed: false, channels_kohm: KOHM, failed_channels: ['CH03'], re_gel: ['re-gel CH03'] } } });
    assert.equal(window.document.querySelectorAll('#preRunQcContactValues li').length, 16);
    assert.equal(window.document.querySelector('#preRunQcRefusalDetails'), null);
});

test('an identical problem line is written once, with a repeat count and the time of the last repeat', async () => {
    const { window } = makeDom();
    const problem = { step: 'Quality limits', httpStatus: 409, reason: 'board not streaming' };
    window.PreRunConsole.report(problem);
    assert.equal(entries(window).length, 1);
    const firstStamp = entries(window)[0].text.match(/^\[(\d{2}:\d{2}:\d{2})\]/)[1];
    assert.doesNotMatch(entries(window)[0].text, /×|repeated/);
    for (let i = 0; i < 4; i += 1) window.PreRunConsole.report(problem);
    const [only] = entries(window);
    assert.equal(entries(window).length, 1, 'five identical reports are one line');
    assert.match(only.text, /board not streaming/);
    assert.match(only.text, /repeated 5 times/);
    assert.match(only.text, /last at \d{2}:\d{2}:\d{2}/);
    assert.ok(only.text.startsWith(`[${firstStamp}]`), 'the first-seen time stays at the front');
});

test('a different problem, or the same one after another line, is a new line', () => {
    const { window } = makeDom();
    const a = { step: 'Quality limits', httpStatus: 409, reason: 'one' };
    const b = { step: 'Quality limits', httpStatus: 409, reason: 'two' };
    window.PreRunConsole.report(a);
    window.PreRunConsole.report(b);
    window.PreRunConsole.report(a);
    assert.equal(entries(window).length, 3, 'only consecutive repeats are folded');
});

test('the count line keeps server text escaped', () => {
    const { window } = makeDom();
    const p = { step: 'S', httpStatus: 500, reason: '<img src=x onerror=alert(1)>' };
    window.PreRunConsole.report(p);
    window.PreRunConsole.report(p);
    assert.equal($(window, 'preRunLogConsole').querySelector('img'), null);
    assert.match(entries(window)[0].text, /repeated 2 times/);
});

test('a line another writer put after ours ends the run of repeats', () => {
    const { window } = makeDom();
    const p = { step: 'S', httpStatus: 500, reason: 'same' };
    window.PreRunConsole.report(p);
    window.log('something else', 'info', $(window, 'preRunLogConsole'));
    window.PreRunConsole.report(p);
    assert.equal(entries(window).length, 3);
});
