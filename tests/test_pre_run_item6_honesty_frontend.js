// Item 6 "Pre-run page honesty" (session 7, PM brief). Real static/index.html +
// real modules in JSDOM; the server is a mocked fetch.
//
//  1. ONE step numbering: the numbered checklist is the only sequence; the gate
//     list and the Seals overview strip name the page step a gate belongs to
//     (or "Checked at Arm") and never show a bare server gate number.
//  2. The Sign protocol row shows the REAL signature state, not gate 3's.
//  3. "Captured" limits show their origin and their validity apart from the
//     contact status.
//  4. Signing comes after the steps it needs, and says which they are.

const { test, after } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { JSDOM } = require('jsdom');

const root = path.join(__dirname, '..', 'static');
const read = rel => fs.readFileSync(path.join(root, rel), 'utf8');
const indexHtml = read('index.html');
const stepsJs = read('modules/features/pre_run_steps.js');
const consoleJs = read('modules/features/pre_run_console.js');
const validationJs = read('modules/features/pre_run_validation.js');
const sealsJs = read('modules/features/seals_overview.js');
const checklistJs = read('modules/features/pre_run_checklist.js');
const logSrc = read('modules/features/eeg_stream.js').match(/^function log\(msg[\s\S]*?\n}\n/m)[0];

const windows = [];
after(() => windows.forEach(w => w.close()));

function makeDom(routes = {}) {
    const dom = new JSDOM(indexHtml.replace(/<script[\s\S]*?<\/script>/g, ''), { runScripts: 'outside-only', url: 'http://localhost/' });
    const { window } = dom;
    windows.push(window);
    const calls = [];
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
        if (!resp.ok) throw new Error(`${resp.status}: ${b.error || 'request failed'}`);
        return b;
    };
    window.escapeHtml = v => String(v).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;');
    window.esc = window.escapeHtml;
    window.confirm = () => true;
    window.setInterval = () => 0;
    window.switchView = () => {};
    window.eval(logSrc);
    window.eval(stepsJs);
    window.eval(consoleJs);
    window.eval(validationJs);
    window.eval(sealsJs);
    window.eval(checklistJs);
    window.document.dispatchEvent(new window.Event('DOMContentLoaded'));
    return { window, calls };
}

const wait = ms => new Promise(resolve => setTimeout(resolve, ms));
const $ = (w, id) => w.document.getElementById(id);
const render = (w, status) => w.document.dispatchEvent(new w.CustomEvent('pre-run-validation-rendered', { detail: status }));

function gateList({ purpose = 'rehearsal', g3 = 'passed', g3Detail = {}, g3Message = 'ok', applicability } = {}) {
    return {
        purpose,
        next_action: 'Next: EEG preflight (battery) has not run yet.',
        evidence_applicability: applicability,
        gates: [
            { step: 1, name: 'Connections', status: 'passed', message: 'ok', action: null, detail: {} },
            { step: 2, name: 'Device liveness', status: 'passed', message: 'ok', action: null, detail: {} },
            { step: 3, name: 'Policy loaded & approved', status: g3, message: g3Message, action: null, detail: g3Detail },
            { step: 4, name: 'Retired step', status: 'retired', message: 'Retired', action: null, detail: { retired: true } },
            { step: 5, name: 'EEG preflight (battery)', status: 'not_yet_run', message: 'Not available', action: null, detail: {} },
            { step: 6, name: 'Protocol readiness', status: 'locked', message: 'Locked until EEG preflight (battery) passes.', action: null, detail: {} },
        ],
    };
}

// ------------------------------------------------------------ 1. numbering

test('1: the gate list names the page step (or "Checked at Arm"), never a bare server gate number', async () => {
    const { window } = makeDom({ 'GET /api/pre-run-validation': { status: 200, body: gateList() } });
    window.eval("selectedPurpose = 'rehearsal'");
    await window.refreshPreRunValidation('rehearsal');
    const labels = [...window.document.querySelectorAll('#preRunValidationList .pre-run-gate')]
        .map(li => ({ key: li.dataset.step, label: li.querySelector('.pre-run-gate-step').textContent.trim() }));
    assert.deepEqual(labels, [
        { key: '1', label: 'Step 2' },
        { key: '2', label: 'Step 2' },
        { key: '3', label: 'Config approvals' },
        { key: '5', label: 'Checked by the pre-run checks' },
        { key: '6', label: 'Checked by the pre-run checks' },
    ]);
    // server keys stay the anchor ids (unchanged), and the retired key has no row
    assert.ok($(window, 'pre-run-gate-step-6'));
    assert.equal($(window, 'pre-run-gate-step-4'), null);
});

test('1: the Seals overview strip uses the same labels as the gate list', async () => {
    const { window } = makeDom({ 'GET /api/pre-run-validation': { status: 200, body: gateList() } });
    await window.refreshPreRunValidation('rehearsal'); // pm218: the strip shows this same answer
    for (const id of ['preRunOverviewStrip']) {
        const labels = [...$(window, id).querySelectorAll('.seals-overview-step')].map(n => n.textContent.trim());
        assert.deepEqual(labels, ['Step 2', 'Step 2', 'Config approvals', 'Checked by the pre-run checks', 'Checked by the pre-run checks'], id);
    }
});

test('1: the checklist steps are numbered 1-5 (with sub-step 3b, D5) in order and nothing else on the page uses another sequence', () => {
    const { window } = makeDom();
    const nums = [...window.document.querySelectorAll('#preRunChecklistList > li .pre-run-checklist-step')].map(n => n.textContent.trim());
    // D5 (pm146): the Cyton-Daisy timing check is sub-step 3b, so steps 4 and 5 keep their numbers.
    assert.deepEqual(nums, ['1', '2', '3', '3b', '4', '5']);
    const names = [...window.document.querySelectorAll('#preRunChecklistList > li > .pre-run-checklist-row .pre-run-checklist-name')].map(n => n.textContent.trim());
    const { PAGE_STEPS } = window.PreRunSteps;
    assert.deepEqual(names, [PAGE_STEPS.purpose.name, PAGE_STEPS.devices.name, PAGE_STEPS.limits.name, PAGE_STEPS.timing.name, PAGE_STEPS.headset.name, PAGE_STEPS.sign.name]);
});

// ------------------------------------------------------- 2. real signature

const SIG = (over = {}) => ({ status: 200, body: { complete: false, purpose: 'rehearsal', digest: null, signature_id: null, signed_at: null, signed_by: null, reason_code: 'pre_run_not_signed', reason: 'The Protocol has not been signed; sign it in Preparation before arming or starting.', ...over } });

async function signRow(sig, status = gateList()) {
    const { window } = makeDom({ 'GET /api/pre-run/readiness-signature': sig });
    render(window, status);
    await wait(30);
    return {
        window,
        status: $(window, 'preRunChecklistApprovalsStatus').textContent,
        detail: $(window, 'preRunChecklistApprovalsDetail').textContent,
        tone: [...$(window, 'pre-run-step-approvals').classList].filter(c => c.startsWith('pre-run-checklist-item--')),
    };
}

test('2: gate 3 passed but the Protocol is NOT signed -> the row says Not signed (it no longer borrows gate 3)', async () => {
    const row = await signRow(SIG());
    assert.equal(row.status, 'Not signed');
    assert.deepEqual(row.tone, ['pre-run-checklist-item--not-yet-run']);
    assert.doesNotMatch(row.status, /Recorded/);
});

test('2: a current signature reads Signed with who, when and the record digest', async () => {
    const row = await signRow(SIG({ complete: true, reason_code: null, reason: null, digest: 'abcdef012345', signed_at: '2026-10-14T09:00:00Z', signed_by: 'Testing 123', signature_id: 'sig-1' }));
    assert.equal(row.status, 'Signed');
    assert.deepEqual(row.tone, ['pre-run-checklist-item--done']);
    assert.match(row.detail, /Testing 123/);
    assert.match(row.detail, /2026-10-14T09:00:00Z/);
    assert.match(row.detail, /abcdef012345/);
});

test('2: a signature the server says is no longer current reads stale, with the server reason, and is not green', async () => {
    const row = await signRow(SIG({ reason_code: 'pre_run_signature_not_current', reason: 'The EEG board identity changed since signing.', digest: 'abcdef012345', signed_at: 'T', signed_by: 'K' }));
    assert.equal(row.status, 'Signed earlier — no longer current');
    assert.deepEqual(row.tone, ['pre-run-checklist-item--no-longer-current']);
    assert.match(row.detail, /The EEG board identity changed since signing\./);
    assert.match(row.detail, /Sign again/);
});

// T-348 (D-67): after a runtime change the signature no longer applies, but its old date was shown first
// ("Signed by K at <date>, but ..."), which reads like a current signature. The row now says it is not current
// and to sign again first; the old date comes last, as a plain past date marked as the last signature.
test('2 (T-348): a no-longer-current row leads with "not current" and shows the old date plainly, last', async () => {
    const row = await signRow(SIG({ reason_code: 'pre_run_signature_not_current', reason: 'The software identity changed since signing.', digest: 'abcdef012345', signed_at: '2026-11-10T14:05:09+00:00', signed_by: 'K' }));
    assert.equal(row.status, 'Signed earlier \u2014 no longer current');
    assert.match(row.detail, /^Not current: The software identity changed since signing\. Sign again\./);
    assert.match(row.detail, /The last signature, by K on 10 Nov 2026 at 14:05 UTC \(signature record abcdef012345\), no longer applies\.$/);
    assert.doesNotMatch(row.detail, /^Signed/);
    assert.doesNotMatch(row.detail, /2026-11-10T14:05:09/);
    assert.ok(row.detail.indexOf('Sign again') < row.detail.indexOf('10 Nov 2026'));
});

test('2 (T-348): an unreadable signed date is shown as the server sent it, never as a made-up date', async () => {
    const row = await signRow(SIG({ reason_code: 'pre_run_signature_not_current', reason: 'x.', digest: null, signed_at: 'T', signed_by: null }));
    assert.match(row.detail, /^Not current: x\. Sign again\. The last signature, on T, no longer applies\.$/);
});

test('2: a signature of the wrong scope for Main is shown as blocked', async () => {
    const row = await signRow(SIG({ reason_code: 'pre_run_signature_wrong_scope', reason: 'This signature was taken on emulators.', digest: 'abcdef012345', signed_at: 'T', signed_by: 'K' }), gateList({ purpose: 'main' }));
    assert.equal(row.status, 'Signed, but not valid for this purpose');
    assert.deepEqual(row.tone, ['pre-run-checklist-item--blocked']);
    assert.match(row.detail, /taken on emulators/);
});

// T-352 (successor of "drift advisory is shown on a current signature"): the server no longer sends a drift
// advisory; a setup change since signing arrives as pre_run_signature_not_current (test above) and a stray
// drift_detected field is ignored, so a complete signature is the plain Signed.
test('2: a complete signature is the plain Signed; a stray drift_detected field is ignored', async () => {
    const row = await signRow(SIG({ complete: true, reason_code: null, reason: null, digest: 'abcdef012345', signed_at: 'T', signed_by: 'K', drift_detected: { detected: true, reason: 'The headset identity changed since signing.' } }));
    assert.equal(row.status, 'Signed');
    assert.deepEqual(row.tone, ['pre-run-checklist-item--done']);
    assert.doesNotMatch(row.detail, /may need signing again|headset identity changed/);
});

test('2: an unreadable signature state is never shown as signed or not signed', async () => {
    const row = await signRow({ status: 500, body: {} });
    assert.equal(row.status, 'Could not read the signature state. Verify connection and retry.');
    assert.deepEqual(row.tone, ['pre-run-checklist-item--blocked']);
});

test('2: the policy-and-approvals gate (gate 3) is its own labelled line, not the sign status', async () => {
    const MSG = 'Operational QC thresholds are ASSUMED placeholder values, not measured.';
    const { window } = makeDom({ 'GET /api/pre-run/readiness-signature': SIG() });
    render(window, gateList({ g3: 'blocked', g3Message: MSG }));
    await wait(30);
    assert.equal($(window, 'preRunChecklistApprovalsStatus').textContent, 'Not signed');
    const gate = $(window, 'preRunChecklistApprovalsGate').textContent;
    assert.match(gate, /Policy and approvals check/);
    assert.match(gate, /Blocked/);
    assert.match(gate, /ASSUMED placeholder values/);
    assert.match(gate, /step 3, "Set recording-quality limits"/);
});

// ------------------------------------------------------ 4. order + dependency

test('4: Sign protocol is the last checklist step and states the steps it needs first, with their state', async () => {
    const { window } = makeDom({ 'GET /api/pre-run/readiness-signature': SIG() });
    const order = [...window.document.querySelectorAll('#preRunChecklistList > li')].map(li => li.dataset.step);
    assert.equal(order[order.length - 1], 'approvals');
    // Item 3 (PM ruling 1): quality limits, then headset response check, then sign.
    assert.deepEqual(order.filter(k => ['thresholds', 'headset_response', 'approvals'].includes(k)), ['thresholds', 'headset_response', 'approvals']);
    // D5: the timing check (3b) comes after the limits and before the headset check.
    assert.deepEqual(order.filter(k => ['thresholds', 'timing', 'headset_response'].includes(k)), ['thresholds', 'timing', 'headset_response']);
    const nums = [...window.document.querySelectorAll('#preRunChecklistList > li .pre-run-checklist-step')].map(e => e.textContent);
    assert.deepEqual(nums.slice(0, 6), ['1', '2', '3', '3b', '4', '5']);
    render(window, gateList());
    await wait(30);
    const needs = $(window, 'preRunChecklistApprovalsNeeds').textContent;
    assert.match(needs, /Needs first/);
    assert.match(needs, /step 2, The two devices \(done\)/);
    assert.match(needs, /step 4, Headset response check \(not done yet\)/);
    assert.match(needs, /step 3, Set recording-quality limits \(not required for this purpose\)/);
});

test('4: the needs line follows the real state of the earlier steps', async () => {
    const { window } = makeDom({
        'GET /api/pre-run/readiness-signature': SIG(),
        'GET /api/pre-run/headset-response-check': { status: 200, body: { done: true, record: { complete: true, blocked: false, derived_window_s: 0.2, slowest_settle_s: 0.1, margin: 1.5, immersive_session: { entry_verified: true, white: { seen: true } } }, running: null } },
    });
    render(window, gateList());
    await wait(60);
    assert.match($(window, 'preRunChecklistApprovalsNeeds').textContent, /step 4, Headset response check \(done\)/);
});

test('B2: gate 3 is labelled as study configuration approvals, never with the sign step', async () => {
    const { window } = makeDom({ 'GET /api/pre-run-validation': { status: 200, body: gateList() } });
    window.eval("selectedPurpose = 'rehearsal'");
    await window.refreshPreRunValidation('rehearsal');
    const g3 = $(window, 'pre-run-gate-step-3');
    assert.doesNotMatch(g3.querySelector('.pre-run-gate-step').textContent, /Step 5/);
    assert.match(g3.querySelector('.pre-run-gate-step').getAttribute('title'), /separate from your protocol signature/);
    assert.match(g3.textContent, /Separate from your protocol signature/);
});

test('E: gate 5 placeholder says not available yet; gate 6 says it needs steps 3 and 5 first', async () => {
    const { window } = makeDom({ 'GET /api/pre-run-validation': { status: 200, body: gateList() } });
    window.eval("selectedPurpose = 'rehearsal'");
    await window.refreshPreRunValidation('rehearsal');
    assert.match($(window, 'pre-run-gate-step-5').textContent, /Not available yet in this version/);
    assert.match($(window, 'pre-run-gate-step-6').textContent, /Needs steps 3 and 5 done first/);
});

// T-352 (successor of "a current signature with a drift advisory is not the plain green Signed"): a signature
// that no longer applies is never green -- it now comes from the server as pre_run_signature_not_current.
test('F: a signature the server says no longer applies is not the plain green Signed', async () => {
    const row = await signRow(SIG({ reason_code: 'pre_run_signature_not_current', reason: 'x', digest: 'abcdef012345', signed_at: 'T', signed_by: 'K' }));
    assert.notEqual(row.status, 'Signed');
    assert.deepEqual(row.tone, ['pre-run-checklist-item--no-longer-current']);
});

// ------------------------------------------------- 3. limits: origin/validity

const QC_RECORD = {
    available: true,
    path: 'records/qc/limits_2026-10-14.json',
    digest: '0123456789abcdef0123456789abcdef',
    source: 'technical_validation',
    status: 'recorded',
    derived_at: '2026-10-14T08:30:00Z',
    contact_record: { id: 'contact-77', digest: 'fedcba9876543210', measured_at: '2026-10-14T08:28:00Z' },
    device_identity: { board_identity: '/dev/ttyUSB0', quest_serial: '1WMHH0', commit_sha: 'abc123' },
    thresholds: {},
};

async function limitsRow({ record = QC_RECORD, qcStatus = 200, applicability = { quality_limits: { applicable: true, reason: null, changed: [] } }, contact = null } = {}) {
    const routes = {
        'GET /api/pre-run/readiness-signature': SIG(),
        'GET /api/pre-run/hardware-system-test/qc-thresholds': { status: qcStatus, body: record },
    };
    if (contact) routes['GET /api/pre-run/contact-check'] = { status: 200, body: contact };
    const { window, calls } = makeDom(routes);
    render(window, gateList({ purpose: 'hardware_system_test', g3Detail: { operational_qc_thresholds: 'present' }, applicability }));
    await wait(60);
    const t = id => $(window, id).textContent;
    return { window, calls, status: t('preRunChecklistThresholdsStatus'), origin: t('preRunQcOriginLine'), validity: t('preRunQcValidityLine'), item: $(window, 'pre-run-step-thresholds') };
}

test('3: captured limits show origin (source, time, record, contact check) separately from validity', async () => {
    const row = await limitsRow();
    assert.equal(row.status, 'Captured — current');
    assert.match(row.origin, /^Origin:/);
    assert.match(row.origin, /technical_validation/);
    assert.match(row.origin, /2026-10-14T08:30:00Z/);
    assert.match(row.origin, /records\/qc\/limits_2026-10-14\.json/);
    assert.match(row.origin, /0123456789ab\b/);
    assert.match(row.origin, /contact-77/);
    assert.match(row.validity, /^Validity: nothing that WAS compared has changed/);
    assert.match(row.validity, /fingerprint is not stored in this record/);
    assert.match(row.validity, /a configuration change cannot be checked against it/);
    assert.doesNotMatch(row.validity, /D-61/);
    assert.doesNotMatch(row.validity, /^Validity: current/);
    assert.ok(row.item.classList.contains('pre-run-checklist-item--done'));
});

test('A: a fact the record never stored is named as not compared, and identity is not claimed matched', async () => {
    const row = await limitsRow({ record: { ...QC_RECORD, device_identity: { board_identity: '/dev/ttyUSB0', commit_sha: 'abc123' } } });
    assert.match(row.validity, /this record stores no headset, so that was not compared/);
    assert.match(row.validity, /headset that is unplugged \u2014 is skipped, not matched/);
    assert.doesNotMatch(row.validity, /are the ones these limits were measured on/);
});

// PM pm106 (2026-11-23): the standalone contact row is gone; the limits verdict
// still never depends on a separate contact-check read (contact is checked inside
// the press itself).
test('3: the limits verdict does not read a separate contact status (the contact row is gone)', async () => {
    const row = await limitsRow({ contact: { done: false, message: 'No electrode-contact check has been run on this connection.', detail: { contact_status: 'missing' } } });
    assert.equal($(row.window, 'preRunChecklistContactStatus'), null);
    assert.ok(!row.calls.includes('GET /api/pre-run/contact-check'));
    assert.equal(row.status, 'Captured — current');
});

test('3: a record that is no longer current says so, with the server reason, and is not green', async () => {
    const row = await limitsRow({ applicability: { quality_limits: { applicable: false, reason: 'no longer current — board identity changed', changed: ['board_identity'] } } });
    assert.equal(row.status, 'Captured — no longer current, press again');
    assert.match(row.validity, /^Validity: NOT current/);
    assert.match(row.validity, /NOT current \u2014 board identity changed\./);
    assert.doesNotMatch(row.validity, /no longer current/);
    assert.match(row.validity, /Record and calculate limits/);
    assert.ok(row.item.classList.contains('pre-run-checklist-item--no-longer-current'));
    assert.ok(!row.item.classList.contains('pre-run-checklist-item--done'));
});

test('3: nothing captured yet', async () => {
    const row = await limitsRow({ record: { available: false } });
    assert.equal(row.status, 'Not yet captured');
    assert.match(row.origin, /No quality-limits record/);
    assert.ok(row.item.classList.contains('pre-run-checklist-item--not-yet-run'));
});

test('3: a record the server refuses to read is shown as refused with its reason', async () => {
    const row = await limitsRow({ qcStatus: 409, record: { error: 'Quality-limits record device identity does not match the live setup.' } });
    assert.match(row.status, /^Captured record refused/);
    assert.ok(row.item.classList.contains('pre-run-checklist-item--blocked'));
});

test('3: a purpose that does not need the limits makes no request for them', async () => {
    const { window, calls } = makeDom({ 'GET /api/pre-run/readiness-signature': SIG() });
    render(window, gateList({ purpose: 'rehearsal' }));
    await wait(40);
    assert.equal($(window, 'preRunChecklistThresholdsStatus').textContent, 'Not required for this purpose');
    assert.ok(!calls.includes('GET /api/pre-run/hardware-system-test/qc-thresholds'));
});

test('item 3: a headset check recorded before the limits press reads "Not current", not Passed', async () => {
    const { window } = makeDom({
        'GET /api/pre-run/headset-response-check': { status: 200, body: { done: false, record: null, running: null, not_current: { measured_at: '2026-10-14T10:00:00Z', reason: 'No longer current \u2014 the study configuration changed after this check. Run the headset response check again.' } } },
    });
    render(window, gateList());
    await wait(60);
    assert.match($(window, 'preRunChecklistHeadsetResponseStatus').textContent, /Not current/);
    assert.ok($(window, 'pre-run-step-headset-response').classList.contains('pre-run-checklist-item--no-longer-current'));
    assert.ok(!$(window, 'pre-run-step-headset-response').classList.contains('pre-run-checklist-item--done'));
    assert.match($(window, 'preRunChecklistHeadsetResponseDetail').textContent, /Run the headset response check again.*last measured 2026-10-14T10:00:00Z/);
    assert.match($(window, 'preRunChecklistApprovalsNeeds').textContent, /step 4, Headset response check \(not done yet\)/);
});

test('D-63: the Sign row states the hardware-system-test-only scope in plain words', async () => {
    const { window } = makeDom({
        'GET /api/pre-run/readiness-signature': SIG({ complete: true, reason_code: null, reason: null, signed_by: 'Test', signed_at: 'T' }),
        'GET /api/protocol/signing-snapshot': { status: 200, body: { signature_state: { status: 'signed' }, content: { device_provenance: { emulator_sourced: false, main_eligible: false, signature_scope: 'hardware_system_test_only' } } } },
    });
    render(window, gateList({ purpose: 'hardware_system_test' }));
    await wait(80);
    assert.match($(window, 'preRunChecklistApprovalsDetail').textContent, /Signed on real hardware .* hardware system test only, not Main\./);
});

test('pm177: the Sign row on real hardware never says "valid for Main"; unsigned and not covering Main names step 3b', async () => {
    const provenance = { emulator_sourced: false, main_eligible: true, signature_scope: 'main_and_hardware_system_test' };
    const signedDom = makeDom({
        'GET /api/pre-run/readiness-signature': SIG({ complete: true, reason_code: null, reason: null, signed_by: 'Test', signed_at: 'T' }),
        'GET /api/protocol/signing-snapshot': { status: 200, body: { signature_state: { status: 'signed' }, scope_if_signed: { covers_main: true }, content: { device_provenance: provenance } } },
    });
    render(signedDom.window, gateList({ purpose: 'hardware_system_test' }));
    await wait(80);
    const signedText = $(signedDom.window, 'preRunChecklistApprovalsDetail').textContent;
    assert.match(signedText, /Signed on real hardware \u2014 eligible for Main \(Main still needs its own authorisation\) and hardware system test\./);
    assert.doesNotMatch(signedText, /valid for Main/);

    const unsignedDom = makeDom({
        'GET /api/pre-run/readiness-signature': SIG({ complete: true, reason_code: null, reason: null, signed_by: 'Test', signed_at: 'T' }),
        'GET /api/protocol/signing-snapshot': { status: 200, body: { signature_state: { status: 'stale' }, scope_if_signed: { covers_main: false }, content: { device_provenance: provenance } } },
    });
    render(unsignedDom.window, gateList({ purpose: 'hardware_system_test' }));
    await wait(80);
    assert.match($(unsignedDom.window, 'preRunChecklistApprovalsDetail').textContent, /Will be signed on real hardware \u2014 can cover Main only after the timing check \(step 3b\) reads Done\./);
});

// ------------------------------------------- 3a. quality-limits step never sticks on "Running…"

const running = (w, flag) => w.document.dispatchEvent(new w.CustomEvent('pre-run-quality-limits-running', { detail: { running: flag } }));

test('3a: when the press ends the step leaves "Running…" on its own, without waiting for the page poll', async () => {
    const { window } = makeDom({
        'GET /api/pre-run/readiness-signature': SIG(),
        'GET /api/pre-run/hardware-system-test/qc-thresholds': { status: 200, body: QC_RECORD },
    });
    window.refreshPreRunValidation = async () => {}; // the 5 s poll has not come round yet
    const status = gateList({ purpose: 'hardware_system_test', g3Detail: { operational_qc_thresholds: 'present' }, applicability: { quality_limits: { applicable: true, reason: null, changed: [] } } });
    render(window, status);
    await wait(40);
    running(window, true);
    assert.equal($(window, 'preRunChecklistThresholdsStatus').textContent, 'Running…');
    running(window, false);
    await wait(60);
    assert.equal($(window, 'preRunChecklistThresholdsStatus').textContent, 'Captured — current');
});

test('3a: a slow record read is not starved by newer polls that start before it answers', async () => {
    const { window } = makeDom({
        'GET /api/pre-run/readiness-signature': SIG(),
        'GET /api/pre-run/hardware-system-test/qc-thresholds': async () => { await wait(120); return { status: 200, body: QC_RECORD }; },
    });
    const status = gateList({ purpose: 'hardware_system_test', g3Detail: { operational_qc_thresholds: 'present' }, applicability: { quality_limits: { applicable: true, reason: null, changed: [] } } });
    for (let i = 0; i < 6; i++) { render(window, status); await wait(50); } // a new poll every 50 ms, each read takes 120 ms
    assert.equal($(window, 'preRunChecklistThresholdsStatus').textContent, 'Captured — current');
    await wait(250); // let the reads still in flight answer before the window is closed
});

// ------------------------------------------------- pm229: the pm226 clock-timing display is dropped

test('pm229: step 3 shows no Main clock-timing comparison, even when the server sends one', async () => {
    const row = await limitsRow({ record: { ...QC_RECORD, main_clock_timing_comparison: { available: true, metrics: [{ key: 'k', label: 'Clock drift', unit: 'ppm', limit: 1, measured: 2, within_limit: false }], note: 'n' } } });
    assert.equal($(row.window, 'preRunMainClockTiming'), null);
    assert.doesNotMatch(row.item.textContent, /clock-timing limits|within limits/i);
    assert.equal(row.status, 'Captured — current');
    assert.doesNotMatch(checklistJs, /main_clock_timing_comparison|MainClockTiming/);
});
