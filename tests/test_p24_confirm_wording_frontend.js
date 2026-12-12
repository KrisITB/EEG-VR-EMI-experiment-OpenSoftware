// P24 (Review U, front end only): confirm questions and honest wording, in
// jsdom against the real static/index.html and the real modules.
//   U-01  "Connect both devices" says it connects the REAL devices and asks
//         before leaving the emulators; step 2 reads "Connected (emulators)".
//   U-02  Start asks one question (purpose, Runs, devices, first scan); in a
//         rehearsal the button says where it goes.
//   U-03  (removed, phase 7 step (b): no "Un-arm and reset" button any more;
//         successor: tests/test_b_phase7b_no_arm_ui_frontend.js).
//   U-04  never "Available" beside "Pre-run is not complete" (Start row).
//   U-05  pre-run check rows: "Not checked yet: ..." / "Passed when the pre-run
//         checks last ran, at HH:MM".
//   U-06  signing overlay: a unit only on the two absolute contact limits.
//   U-07  Settings: a changed limit asks first and names the signature.
//   U-12  not Main: "Main experiment: not part of this session."

const { test, after } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { JSDOM } = require('jsdom');
const Settings = require('../static/settings.js');

const root = path.join(__dirname, '..', 'static');
const read = rel => fs.readFileSync(path.join(root, rel), 'utf8');
const indexHtml = read('index.html').replace(/<script[\s\S]*?<\/script>/g, '');
const sharedJs = read('modules/features/pre_run_shared_state.js');
const armJs = read('modules/features/arm_control.js');
const campaignJs = read('modules/features/pre_run_campaign.js');
const checklistJs = read('modules/features/pre_run_checklist.js');
const protocolsJs = read('modules/features/protocols.js');

const windows = [];
after(() => windows.forEach(w => w.close()));
const wait = ms => new Promise(resolve => setTimeout(resolve, ms));
const $ = (w, id) => w.document.getElementById(id);
const SUFFIX = '\n\nChoose OK to confirm, or Cancel to change nothing.';

const SIGNED = { complete: true, purpose: 'rehearsal', digest: 'a1b2c3d4e5f6', signature_id: 'sig1', signed_at: '2026-10-10T09:30:00Z', signed_by: 'Dr Operator', reason_code: null, reason: null, link_message: null, drift_detected: null };
const UNSIGNED = { ...SIGNED, complete: false, digest: null, reason_code: 'pre_run_signature_not_current', reason: 'The signature is no longer current.', link_message: 'Preparation not complete — open Preparation' };

function sharedBody({ purpose = 'rehearsal', readiness = SIGNED, eeg = 'emulator', quest = 'emulator', armed = false } = {}) {
    return {
        purpose: { purpose, source: 'default', locked_by_campaign: false, campaign_purpose: null, eeg_source: eeg, quest_source: quest },
        readiness_signature: readiness,
        arm: { armed, purpose: armed ? purpose : null },
    };
}

// routes: 'METHOD /path' -> {status, body} | fn() -> {status, body}
function makeDom(routes, modules, { confirmAnswer = true, helpers = null } = {}) {
    const dom = new JSDOM(indexHtml, { runScripts: 'outside-only', url: 'http://localhost/' });
    const w = dom.window;
    windows.push(w);
    const calls = [];
    const confirms = [];
    w.fetch = async (url, opts) => {
        const method = (opts && opts.method) || 'GET';
        const key = `${method} ${String(url).split('?')[0]}`;
        calls.push({ key, body: opts && opts.body ? JSON.parse(opts.body) : undefined });
        let r = routes[key];
        if (typeof r === 'function') r = await r();
        if (!r) r = { status: 200, body: {} };
        return { ok: r.status < 400, status: r.status, json: async () => JSON.parse(JSON.stringify(r.body)) };
    };
    w.apiGet = async url => (await w.fetch(url)).json();
    w.confirm = text => { confirms.push(text); return typeof confirmAnswer === 'function' ? confirmAnswer(text) : confirmAnswer; };
    w.setInterval = () => 0;
    w.switchView = () => {};
    if (helpers) Object.assign(w, helpers);
    modules.forEach(src => w.eval(src));
    w.document.dispatchEvent(new w.Event('DOMContentLoaded'));
    return { w, calls, confirms };
}
const posted = (calls, key) => calls.filter(c => c.key === key);

// ------------------------------------------------------------ U-01 ----

const EMULATED = {
    eeg: { device: 'eeg', active_source: 'emulator', lifecycle_status: 'active', connected: true },
    vr: { device: 'vr', active_source: 'emulator', lifecycle_status: 'active', connected: true },
};
const REAL_OK = kind => ({ result: { device: kind, active_source: 'hardware', lifecycle_status: 'active', connected: true, hardware_identifier: 'X', headset_connection: { action: 'connect', connected: true, prepared: true } } });
function switchHelpers() {
    const seen = [];
    return {
        seen,
        helpers: {
            refreshQuestHeadsetState: async () => ({ connected: false, prepared: false }),
            setEegEmulatorSelection: async mode => { seen.push(`eeg:${mode}`); return REAL_OK('eeg'); },
            setQuestEmulatorSelection: async mode => { seen.push(`vr:${mode}`); return REAL_OK('vr'); },
        },
    };
}
const CONNECT_QUESTION = 'This leaves the emulators and connects the REAL EEG board and the REAL Quest. The session purpose will change. Continue?';

test('U-01: the step 2 button says it connects the REAL board and headset', () => {
    const { w } = makeDom({}, [checklistJs]);
    const text = $(w, 'preRunSwitchDevicesToReal').textContent;
    assert.match(text, /^Connect both devices/);
    assert.match(text, /REAL board and REAL headset/);
});

test('U-01: on emulators the press asks first; Cancel sends nothing and says so', async () => {
    const { seen, helpers } = switchHelpers();
    const { w, confirms } = makeDom({ 'GET /api/devices/state': { status: 200, body: EMULATED } }, [campaignJs, checklistJs], { confirmAnswer: false, helpers });
    $(w, 'preRunSwitchDevicesToReal').click();
    await wait(40);
    assert.deepEqual(confirms, [CONNECT_QUESTION + SUFFIX]);
    assert.deepEqual(seen, [], 'nothing was switched');
    assert.match($(w, 'preRunConnectionSwitchResult').textContent, /Nothing was changed/);
    assert.equal($(w, 'preRunSwitchDevicesToReal').disabled, false);
});

test('U-01: OK on the question switches both devices; one emulated device is enough to ask', async () => {
    const { seen, helpers } = switchHelpers();
    const mixed = { eeg: { ...EMULATED.eeg, active_source: 'hardware' }, vr: EMULATED.vr };
    const { w, confirms } = makeDom({ 'GET /api/devices/state': { status: 200, body: mixed } }, [campaignJs, checklistJs], { helpers });
    $(w, 'preRunSwitchDevicesToReal').click();
    await wait(40);
    assert.equal(confirms.length, 1);
    assert.deepEqual(seen, ['vr:real'], 'the board was already on Real; the headset was switched');
});

test('U-01: no question when neither device is on an emulator', async () => {
    const { seen, helpers } = switchHelpers();
    const off = { eeg: { device: 'eeg', active_source: 'none', lifecycle_status: 'idle' }, vr: { device: 'vr', active_source: 'none', lifecycle_status: 'idle' } };
    const { w, confirms } = makeDom({ 'GET /api/devices/state': { status: 200, body: off } }, [campaignJs, checklistJs], { helpers });
    $(w, 'preRunSwitchDevicesToReal').click();
    await wait(40);
    assert.deepEqual(confirms, []);
    assert.deepEqual(seen, ['eeg:real', 'vr:real']);
});

test('U-01: step 2 reads "Connected (emulators)" on emulators and plain "Connected" on real devices', async () => {
    const gates = { purpose: 'rehearsal', gates: [{ step: 1, status: 'passed' }, { step: 2, status: 'passed' }] };
    const render = w => w.document.dispatchEvent(new w.CustomEvent('pre-run-validation-rendered', { detail: gates }));
    const emu = makeDom({ 'GET /api/pre-run/shared-state': { status: 200, body: sharedBody() } }, [sharedJs, checklistJs]);
    await wait(30);
    render(emu.w);
    assert.equal($(emu.w, 'preRunChecklistConnectionStatus').textContent, 'Connected (emulators)');
    const real = makeDom({ 'GET /api/pre-run/shared-state': { status: 200, body: sharedBody({ purpose: 'hardware_system_test', eeg: 'hardware', quest: 'hardware' }) } }, [sharedJs, checklistJs]);
    await wait(30);
    render(real.w);
    assert.equal($(real.w, 'preRunChecklistConnectionStatus').textContent, 'Connected');
    const mixed = makeDom({ 'GET /api/pre-run/shared-state': { status: 200, body: sharedBody({ eeg: 'hardware', quest: 'emulator' }) } }, [sharedJs, checklistJs]);
    await wait(30);
    render(mixed.w);
    assert.equal($(mixed.w, 'preRunChecklistConnectionStatus').textContent, 'Connected (headset on emulator)');
    // Gate 1's own detail (the same server answer that says "connected") is enough on its own.
    const own = makeDom({}, [checklistJs]);
    own.w.document.dispatchEvent(new own.w.CustomEvent('pre-run-validation-rendered', { detail: { purpose: 'rehearsal', gates: [
        { step: 1, status: 'passed', detail: { eeg: { active_source: 'emulator' }, vr: { active_source: 'emulator' } } },
        { step: 2, status: 'passed' },
    ] } }));
    assert.equal($(own.w, 'preRunChecklistConnectionStatus').textContent, 'Connected (emulators)');
});

// ------------------------------------------------------------ U-02 ----

const NO_CAMPAIGN = { purpose: 'hardware_system_test', state: 'idle', campaign_id: null, run_count: null, completed_runs: 0 };
function startDom({ purpose = 'hardware_system_test', eeg = 'hardware', quest = 'hardware', confirmAnswer = true } = {}) {
    const ctx = makeDom({
        'GET /api/pre-run/shared-state': { status: 200, body: sharedBody({ purpose, eeg, quest }) },
        'GET /api/campaign/status': { status: 200, body: { ...NO_CAMPAIGN, purpose } },
        'POST /api/campaign/start': { status: 200, body: { ...NO_CAMPAIGN, purpose, state: 'running', campaign_id: 'abc', run_count: 6 } },
    }, [sharedJs, campaignJs], { confirmAnswer });
    return ctx;
}

test('U-02: Start asks one question naming purpose, Run count, devices and the first contact scan; Cancel starts nothing', async () => {
    const { w, calls, confirms } = startDom({ confirmAnswer: false });
    await wait(30);
    $(w, 'preRunCampaignRunCount').value = '6';
    const result = await w.PreRunCampaign.startCampaign();
    assert.equal(result, null);
    assert.deepEqual(confirms, [
        'Start a new collection?\n\nPurpose: Hardware system test. Runs: 6. Devices: REAL EEG board, REAL headset. '
        // Phase 7 step (b) (old -> successor): the question also says the pre-run checks run first.
        + 'The pre-run checks run first (about 10-20 s); if one fails, nothing is started. '
        + 'Then the first contact scan (about 6 minutes) starts.' + SUFFIX,
    ]);
    assert.equal(posted(calls, 'POST /api/campaign/start').length, 0);
    assert.equal($(w, 'preRunCampaignMessage').textContent, 'Nothing was started.');
});

test('U-02: OK sends the one Start', async () => {
    const { w, calls, confirms } = startDom();
    await wait(30);
    $(w, 'preRunCampaignRunCount').value = '6';
    await w.PreRunCampaign.startCampaign();
    assert.equal(confirms.length, 1);
    assert.deepEqual(posted(calls, 'POST /api/campaign/start').map(c => c.body), [{ purpose: 'hardware_system_test', run_count: 6, campaign_id: null }]);
});

test('U-02: simulated devices are named as simulated in the question', async () => {
    const { w, confirms } = startDom({ eeg: 'emulator', quest: 'emulator', confirmAnswer: false });
    await wait(30);
    $(w, 'preRunCampaignRunCount').value = '2';
    await w.PreRunCampaign.startCampaign();
    assert.match(confirms[0], /Runs: 2\. Devices: SIMULATED EEG board \(emulator\), SIMULATED headset \(emulator\)\./);
    assert.doesNotMatch(confirms[0], /REAL/);
});

test('U-02: in a rehearsal the Start button says it goes to the rehearsal panel', async () => {
    const { w } = startDom({ purpose: 'rehearsal', eeg: 'emulator', quest: 'emulator' });
    await wait(30);
    assert.equal($(w, 'preRunGoToStart').textContent, 'Go to the rehearsal panel (Preparation)');
    const hst = startDom();
    await wait(30);
    assert.equal($(hst.w, 'preRunGoToStart').textContent, 'Start a NEW collection');
});

// ------------------------------------------------- U-03 / U-04 / U-05 ----

const FROZEN_AT = '2026-11-12T16:35:23.489832+00:00';
function hhmm(iso) {
    const d = new Date(iso);
    const pad = n => String(n).padStart(2, '0');
    return `${pad(d.getHours())}:${pad(d.getMinutes())}`;
}
function armDom({ armed = true, readiness = SIGNED, eeg = 'emulator', quest = 'emulator', confirmAnswer = true, extra = {} } = {}) {
    const state = { armed };
    const ctx = makeDom({
        'GET /api/pre-run/shared-state': () => ({ status: 200, body: sharedBody({ readiness: ctx.readiness, eeg: ctx.eeg, quest: ctx.quest, armed: state.armed }) }),
        'GET /api/arm': () => ({ status: 200, body: { armed: state.armed, manifest: state.armed ? { frozen_at_utc: FROZEN_AT } : null, warnings: [] } }),
        ...extra,
    }, [sharedJs, campaignJs, armJs, checklistJs], { confirmAnswer });
    Object.assign(ctx, { readiness, eeg, quest, state });
    return ctx;
}
const rowTexts = w => [...w.document.querySelectorAll('#armStepList .arm-step')].map(li => li.textContent.replace(/\s+/g, ' ').trim());

// U-03 (three tests: the "Un-arm and reset" name, its question, ack_warning only
// after OK) -- removed with the button (run-check redesign B, phase 7 step (b),
// PM ruling 2026-11-18: no operator Arm step, a single Resume). Successor: the
// button is gone and nothing on the page says Arm
// (tests/test_b_phase7b_no_arm_ui_frontend.js); a frozen session that no longer
// fits is dropped by the next campaign Start (tests/test_b_phase7b_stale_session_at_start.py).

test('U-05: idle rows read "Not checked yet", never "Checking…"', async () => {
    const { w } = armDom({ armed: false });
    await wait(40);
    const rows = rowTexts(w);
    assert.equal(rows.length, 8);
    for (const row of rows) {
        assert.match(row, /Not checked yet: the pre-run checks run when you press Start\.$/);
        assert.doesNotMatch(row, /Checking|Reverifying/);
    }
});

test('U-05: a session frozen on the server with no check results on this page: "Passed when the pre-run checks last ran, at HH:MM"', async () => {
    const { w } = armDom();
    await wait(40);
    const rows = rowTexts(w);
    for (const row of rows) {
        assert.ok(row.endsWith(`Passed when the pre-run checks last ran, at ${hhmm(FROZEN_AT)}`), row);
        assert.doesNotMatch(row, /Checking|Reverifying/);
    }
});

test('U-05: "Checking…" only while the pre-run checks are running', async () => {
    let release;
    const gate = new Promise(r => { release = r; });
    const { w } = armDom({ armed: false, extra: {
        'POST /api/arm': async () => { await gate; return { status: 200, body: { state: 'failed_attempt', attempts: [{ attempt: 1, passed: false, steps: [
            { name: 'connections', passed: true, message: 'Both reachable.' },
            { name: 'device_liveness', passed: false, message: 'Board configuration not yet confirmed.' },
        ] }] } }; },
    } });
    await wait(40);
    const pressed = w.pressArm();
    await wait(40);
    assert.ok(rowTexts(w).every(row => /Checking|Reverifying/.test(row)), rowTexts(w).join(' | '));
    release();
    await pressed;
    const rows = rowTexts(w);
    assert.match(rows[0], /Both reachable\./);
    assert.match(rows[1], /Board configuration not yet confirmed\./);
    for (const row of rows.slice(2)) {
        assert.match(row, /Not reached: the pre-run checks stop at the first check that fails\.$/);
        assert.doesNotMatch(row, /Checking|Reverifying/);
    }
});

// U-04 (old -> successor): the '#armStatusBanner' "Armed ..." lines are gone
// (phase 7 step (b)); the rule is kept on the one line that still says whether
// Start is available, the Start row.
test('U-04: Preparation complete: the Start row says Start is available and the pre-run checks run at Start', async () => {
    const { w } = armDom();
    await wait(40);
    assert.equal($(w, 'preRunChecklistStartStatus').textContent, 'Available: the pre-run checks run when you press Start.');
    assert.equal($(w, 'preRunGoToStart').hidden, false);
});

test('U-04: a device is disconnected: never "Available" beside "Preparation is not complete"', async () => {
    const ctx = armDom();
    const { w } = ctx;
    await wait(40);
    ctx.readiness = UNSIGNED;
    ctx.eeg = null;
    await w.PreRunSharedState.load();
    await wait(20);
    assert.match($(w, 'runPageGateStatus').textContent, /Preparation is not complete/);
    assert.equal($(w, 'preRunChecklistStartStatus').textContent, 'Not available: Preparation is not complete.');
    assert.doesNotMatch(w.document.getElementById('view-experiments').textContent, /Start is (now )?available/);
    assert.equal($(w, 'preRunGoToStart').disabled, true);
    // Back to complete: Start is available again.
    ctx.readiness = SIGNED;
    ctx.eeg = 'emulator';
    await w.PreRunSharedState.load();
    await wait(20);
    assert.equal($(w, 'preRunChecklistStartStatus').textContent, 'Available: the pre-run checks run when you press Start.');
});

test('U-04: Preparation no longer complete with both devices still connected: the Start row says so', async () => {
    const ctx = armDom();
    const { w } = ctx;
    await wait(40);
    ctx.readiness = UNSIGNED;
    await w.PreRunSharedState.load();
    await wait(20);
    assert.equal($(w, 'preRunChecklistStartStatus').textContent, 'Not available: Preparation is not complete.');
});

// ------------------------------------------------------------ U-12 ----

// U-12 and F7 (the one-line "Main experiment: not part of this session." note) went with the Main
// study block when the Campaign page's sequence preview kept only its appendix link (pm303 (A)).

// ------------------------------------------------------------ U-06 ----

test('U-06: contact limits on the signed text: a unit only on the two absolute limits, ratios and the rule in words', () => {
    const dom = new JSDOM('<!doctype html><body><div id="body"></div></body>');
    windows.push(dom.window);
    const { document } = dom.window;
    const content = {
        frozen_contact_policy: { policy_id: 'p', digest: 'sha256:x', units: 'kOhm', limits: {
            preflight_absolute_max: 500, postflight_absolute_max: 500,
            within_scan_max_to_median_ratio: 3, postflight_to_preflight_max_ratio: 2,
            rail_and_saturation_rule: 'fail_if_any_railing_or_saturation',
        } },
    };
    const body = document.getElementById('body');
    Settings.renderSignOverlayBody(document, body, { snapshot: { snapshot_id: 's', content, signature_state: { status: 'unsigned' } } }, {});
    const row = [...body.querySelectorAll('.protocol-sign-plain-row')].find(r => /Electrode contact limits/.test(r.textContent));
    assert.ok(row, 'the contact-limits row is shown');
    const text = row.querySelector('.protocol-sign-plain-head').textContent;
    assert.equal(text, 'Electrode contact limits: '
        + 'Largest contact resistance allowed before a run 500 kOhm; '
        + 'Largest contact resistance allowed after a run 500 kOhm; '
        + 'Highest channel within one scan: at most 3 times the median of the scan; '
        + 'Each channel after a run: at most 2 times its value before the run; '
        + 'Rail and saturation: any channel at the rail or saturated fails');
    assert.equal((text.match(/kOhm/g) || []).length, 2);
});

test('U-06: a limit the page does not know is shown without a unit', () => {
    assert.equal(Settings.contactLimitText('some_new_limit_max', 5, 'kOhm'), 'some new limit max 5');
});

// ------------------------------------------------------------ U-07 ----

function editableRow(confirmAnswer) {
    const dom = new JSDOM('<!doctype html><body></body>', { url: 'http://localhost/settings.html' });
    windows.push(dom.window);
    const confirms = [];
    dom.window.confirm = text => { confirms.push(text); return confirmAnswer; };
    const saves = [];
    const row = Settings.buildEditableRow(dom.window.document, 'Maximum residual RMS (s)',
        'operational_qc_thresholds.thresholds.residual_rms_max_s', 0.002, 'number',
        async (p, v, statusEl) => { saves.push([p, v]); statusEl.textContent = Settings.COPY.savedOk; });
    dom.window.document.body.appendChild(row);
    return { row, confirms, saves, input: row.querySelector('input'), save: row.querySelector('.settings-save'), status: row.querySelector('.settings-row-status') };
}
const LIMIT_QUESTION = 'Change Maximum residual RMS (s) from 0.002 to 0.005? Runs are accepted or rejected against this limit. '
    + 'Your signature will stop counting and you must sign again.' + SUFFIX;

test('U-07: saving a changed quality limit asks first; Cancel saves nothing', async () => {
    const h = editableRow(false);
    h.input.value = '0.005';
    h.save.click();
    await wait(10);
    assert.deepEqual(h.confirms, [LIMIT_QUESTION]);
    assert.deepEqual(h.saves, []);
    assert.equal(h.status.textContent, 'Nothing was saved.');
});

test('U-07: OK saves the value, and the saved line says the signature must be made again', async () => {
    const h = editableRow(true);
    h.input.value = '0.005';
    h.save.click();
    await wait(10);
    assert.deepEqual(h.saves, [['operational_qc_thresholds.thresholds.residual_rms_max_s', 0.005]]);
    assert.match(Settings.COPY.savedOk, /sign the protocol again/i);
});

test('U-07: an unchanged value asks nothing and saves nothing', async () => {
    const h = editableRow(true);
    h.save.click();
    await wait(10);
    assert.deepEqual(h.confirms, []);
    assert.deepEqual(h.saves, []);
    assert.match(h.status.textContent, /already 0\.002\. Nothing was saved\./);
});

// ------------------------------------------- PR #634 fix-forward (S1-S7) ----

// S1 (Cancel on "Un-arm and reset" keeps the armed line live), S7 (the
// Resume-readiness line follows the gate) and S6 (a second "Un-arm and reset"
// press while pending) -- removed with the button, the Resume-readiness button and
// the armed line (phase 7 step (b)); successor for S3's rule below and for the
// removal: tests/test_b_phase7b_no_arm_ui_frontend.js.

test('S3: while the page cannot tell whether Preparation is complete, the Start row never says Start is available', async () => {
    const ctx = armDom();
    const { w } = ctx;
    await wait(40);
    assert.equal($(w, 'preRunChecklistStartStatus').textContent, 'Available: the pre-run checks run when you press Start.');
    w.PreRunSharedState.state.unreachable = true; // the last re-read failed: gateComplete() is null
    w.PreRunSharedState.applyGate();
    await wait(20);
    assert.equal(w.PreRunSharedState.gateComplete(), null);
    assert.equal($(w, 'preRunChecklistStartStatus').textContent, 'Not available yet: the page cannot tell whether Preparation is complete.');
});

const STATE_UNREAD = 'The page could not read the device state, so nothing was sent. Check the connection to the server, then press the button again.';
const COULD_NOT_ASK = 'The page could not ask the question, so nothing was sent. Reload the page and try again.';

test('S2: when the device state cannot be read, step 2 sends nothing and says so (never switches unasked)', async () => {
    for (const route of [{ status: 503, body: {} }, { status: 200, body: { eeg: EMULATED.eeg } }, { status: 200, body: {} }]) {
        const { seen, helpers } = switchHelpers();
        const { w, confirms } = makeDom({ 'GET /api/devices/state': route }, [campaignJs, checklistJs], { helpers });
        w.apiGet = async url => { const r = await w.fetch(url); if (!r.ok) throw new Error(String(r.status)); return r.json(); };
        $(w, 'preRunSwitchDevicesToReal').click();
        await wait(40);
        assert.deepEqual(seen, [], JSON.stringify(route));
        assert.deepEqual(confirms, []);
        assert.equal($(w, 'preRunConnectionSwitchResult').textContent, STATE_UNREAD);
        assert.ok($(w, 'preRunConnectionSwitchResult').querySelector('.pre-run-checklist-error-text'));
        assert.equal($(w, 'preRunSwitchDevicesToReal').disabled, false);
    }
});

test('S4: "could not ask" is told apart from "answered Cancel"', async () => {
    // No campaign module on the page: the question cannot be asked.
    const a = switchHelpers();
    const noModule = makeDom({ 'GET /api/devices/state': { status: 200, body: EMULATED } }, [checklistJs], { helpers: a.helpers });
    $(noModule.w, 'preRunSwitchDevicesToReal').click();
    await wait(40);
    assert.deepEqual(a.seen, []);
    assert.equal($(noModule.w, 'preRunConnectionSwitchResult').textContent, COULD_NOT_ASK);
    // No window.confirm: the same.
    const b = switchHelpers();
    const noConfirm = makeDom({ 'GET /api/devices/state': { status: 200, body: EMULATED } }, [campaignJs, checklistJs], { helpers: b.helpers });
    noConfirm.w.confirm = undefined;
    $(noConfirm.w, 'preRunSwitchDevicesToReal').click();
    await wait(40);
    assert.deepEqual(b.seen, []);
    assert.equal($(noConfirm.w, 'preRunConnectionSwitchResult').textContent, COULD_NOT_ASK);
});

test('S5: step 2 re-reads the device state after OK and acts on the fresh answer', async () => {
    const { seen, helpers } = switchHelpers();
    let reads = 0;
    const real = { device: 'eeg', active_source: 'hardware', lifecycle_status: 'active', connected: true };
    const { w, confirms } = makeDom({
        // While the question was open the board was switched to Real elsewhere.
        'GET /api/devices/state': () => { reads += 1; return { status: 200, body: reads === 1 ? EMULATED : { eeg: real, vr: EMULATED.vr } }; },
    }, [campaignJs, checklistJs], { helpers });
    $(w, 'preRunSwitchDevicesToReal').click();
    await wait(40);
    assert.equal(confirms.length, 1);
    assert.equal(reads, 2);
    assert.deepEqual(seen, ['vr:real'], 'the board, already on Real in the fresh read, is not switched again');
    // A fresh read that fails after OK sends nothing.
    const again = switchHelpers();
    let n = 0;
    const failing = makeDom({ 'GET /api/devices/state': () => { n += 1; return n === 1 ? { status: 200, body: EMULATED } : { status: 200, body: {} }; } },
        [campaignJs, checklistJs], { helpers: again.helpers });
    $(failing.w, 'preRunSwitchDevicesToReal').click();
    await wait(40);
    assert.deepEqual(again.seen, []);
    assert.equal($(failing.w, 'preRunConnectionSwitchResult').textContent, STATE_UNREAD);
});

test('S6: Settings Save is disabled while its save is pending; a second press asks nothing more', async () => {
    const dom = new JSDOM('<!doctype html><body></body>', { url: 'http://localhost/settings.html' });
    windows.push(dom.window);
    const confirms = [];
    dom.window.confirm = text => { confirms.push(text); return true; };
    let release;
    const gate = new Promise(r => { release = r; });
    let saves = 0;
    const row = Settings.buildEditableRow(dom.window.document, 'Maximum residual RMS (s)',
        'operational_qc_thresholds.thresholds.residual_rms_max_s', 0.002, 'number',
        async (p, v, statusEl) => { saves += 1; await gate; statusEl.textContent = Settings.COPY.savedOk; });
    const save = row.querySelector('.settings-save');
    row.querySelector('input').value = '0.005';
    save.click();
    await wait(10);
    assert.equal(save.disabled, true);
    save.disabled = false;
    save.click();
    await wait(10);
    assert.equal(confirms.length, 1);
    assert.equal(saves, 1);
    release();
    await wait(10);
    assert.equal(save.disabled, false);
});

// ------------------------------------------- PR #634 ui-ux review (F5, F7) ----

// F5 (the "Un-arm and reset" question) -- removed with the button (phase 7 step (b)).
