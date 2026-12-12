// During a real-board contact check the board stops streaming between channels,
// so the server's gate 2 reads "blocked". The connection step must show a steady
// "Contact check in progress" instead of flipping Blocked/Connected, but only
// when the board itself says an impedance operation is active and nothing else
// is wrong.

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

function makeDom() {
    const dom = new JSDOM(indexHtml.replace(/<script[\s\S]*?<\/script>/g, ''), { runScripts: 'outside-only', url: 'http://localhost/' });
    const { window } = dom;
    windows.push(window);
    window.fetch = async () => ({ ok: true, status: 200, json: async () => ({}) });
    window.apiGet = async url => (await window.fetch(url)).json();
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
    const reports = [];
    const orig = window.PreRunConsole.reportOnChange;
    window.PreRunConsole.reportOnChange = (slot, key, entry) => { reports.push({ slot, key, entry }); return orig(slot, key, entry); };
    window.document.dispatchEvent(new window.Event('DOMContentLoaded'));
    return { window, reports };
}

const $ = (w, id) => w.document.getElementById(id);
const render = (w, status) => w.document.dispatchEvent(new w.CustomEvent('pre-run-validation-rendered', { detail: status }));

const BOARD_OK = { impedance_operation_active: true, recovery_required: false, recovery_reason: '', physical_streaming: false, configuration: { known: true } };
function status({ g1 = 'passed', g2 = 'blocked', board = BOARD_OK } = {}) {
    return {
        purpose: 'rehearsal',
        gates: [
            { step: 1, name: 'Connections', status: g1, message: g1 === 'blocked' ? 'No board' : 'ok', detail: {} },
            { step: 2, name: 'Device liveness', status: g2, message: g2 === 'blocked' ? 'Board configuration not yet confirmed' : 'ok', detail: { board } },
            { step: 3, name: 'Policy loaded & approved', status: 'passed', message: 'ok', detail: {} },
            { step: 4, name: 'Retired step', status: 'retired', message: 'Retired', detail: { retired: true } },
        ],
    };
}
const label = w => $(w, 'preRunChecklistConnectionStatus').textContent;
const detail = w => $(w, 'preRunChecklistConnectionDetail').textContent;
const tone = w => [...$(w, 'pre-run-step-connection').classList].filter(c => c.startsWith('pre-run-checklist-item--'));

test('contact check active: steady "Contact check in progress", not Blocked, no warning', () => {
    const { window, reports } = makeDom();
    render(window, status());
    assert.match(label(window), /Contact check in progress/);
    assert.doesNotMatch(label(window), /Blocked/);
    assert.equal(detail(window), 'Contact check in progress \u2014 the board pauses its stream between channels; this is expected.');
    assert.doesNotMatch(detail(window), /\bD-\d+/);
    assert.deepEqual(tone(window), ['pre-run-checklist-item--running']);
    assert.equal(reports.filter(r => r.slot === 'connection').length, 0);
});

test('alternating blocked/passed payloads never render Blocked during the check', () => {
    const { window, reports } = makeDom();
    const seen = [];
    for (let i = 0; i < 4; i++) {
        render(window, status());
        seen.push(label(window));
        render(window, status({ g2: 'passed' }));
        seen.push(label(window));
    }
    assert.ok(seen.every(s => !/Blocked/.test(s)), seen.join(' | '));
    assert.equal(reports.filter(r => r.slot === 'connection').length, 0);
});

const NEGATIVES = {
    'impedance flag false': { opts: { board: { ...BOARD_OK, impedance_operation_active: false } } },
    'impedance flag absent': { opts: { board: { recovery_required: false, configuration: { known: true } } } },
    'recovery_required true during contact check': { opts: { board: { ...BOARD_OK, recovery_required: true } } },
    'recovery_reason set': { opts: { board: { ...BOARD_OK, recovery_reason: 'port lost' } } },
    'configuration.known false': { opts: { board: { ...BOARD_OK, configuration: { known: false } } } },
    'configuration missing': { opts: { board: { impedance_operation_active: true, recovery_required: false } } },
    'gate 1 blocked': { opts: { g1: 'blocked' } },
};
for (const [name, { opts }] of Object.entries(NEGATIVES)) {
    test(`still Blocked: ${name}`, () => {
        const { window, reports } = makeDom();
        render(window, status(opts));
        assert.equal(label(window), 'Blocked');
        assert.deepEqual(tone(window), ['pre-run-checklist-item--blocked']);
        assert.ok(reports.some(r => r.slot === 'connection' && r.entry.level === 'warning'));
    });
}

test('both gates passed is still Connected', () => {
    const { window } = makeDom();
    render(window, status({ g2: 'passed' }));
    assert.equal(label(window), 'Connected');
});

// PM pm106 (2026-11-23): the standalone "Contact check now" row is removed from
// Preparation (contact is checked inside "Record and calculate limits" and at
// every Run start). Rendering the checklist, paused campaign or not, makes no
// contact-check read and writes no contact-row console line. (The paused-row
// wording this test used to pin went with the row; the route's paused answer is
// still pinned by tests/test_pre_run_contact_check_paused.py.)
test('the removed contact row is not read, not rendered and not logged', async () => {
    const { window, reports } = makeDom();
    const calls = [];
    window.fetch = async url => { calls.push(String(url)); return { ok: true, status: 200, json: async () => ({}) }; };
    render(window, status({ g2: 'passed' }));
    await new Promise(r => setTimeout(r, 20));
    assert.equal($(window, 'preRunContactSubstep'), null);
    assert.equal($(window, 'preRunChecklistContactStatus'), null);
    assert.ok(!calls.some(u => u.startsWith('/api/pre-run/contact-check')), calls.join(', '));
    assert.equal(reports.filter(r => r.slot === 'contact').length, 0);
});
