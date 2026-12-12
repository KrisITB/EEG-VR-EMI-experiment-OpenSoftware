// The "Sign protocol" link on the Pre-run page (PM, 2026-11-14): a blocked or locked gate never switches it
// off (only a failed read of the Pre-run validation does), and it is never dead without a visible reason.
// Real static/index.html + real modules in JSDOM; the server is a mocked fetch.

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
    const dom = new JSDOM(indexHtml.replace(/<script[\s\S]*?<\/script>/g, ''), {
        runScripts: 'outside-only', url: 'http://192.168.0.210:8000/',
    });
    const { window } = dom;
    windows.push(window);
    window.fetch = async () => ({ ok: true, status: 200, json: async () => ({}) });
    window.apiGet = async () => ({});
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
    return window;
}

const $ = (w, id) => w.document.getElementById(id);
const render = (w, status) => w.document.dispatchEvent(new w.CustomEvent('pre-run-validation-rendered', { detail: status }));

const BLOCKED_STATUS = {
    purpose: 'hardware_system_test',
    ready: false,
    next_action: 'Next: fix Policy loaded & approved.',
    gates: [
        { step: 1, name: 'Connections', status: 'passed', message: 'EEG board and Quest headset are both reachable.', detail: {} },
        { step: 2, name: 'Device liveness', status: 'passed', message: 'EEG channel configuration is acknowledged; Quest is live.', detail: {} },
        { step: 3, name: 'Policy loaded & approved', status: 'blocked', message: 'Operational QC threshold record content is unsuitable', detail: {} },
        { step: 4, name: 'Retired step', status: 'retired', message: 'Retired.', detail: {} },
        { step: 5, name: 'EEG preflight (battery)', status: 'locked', message: 'Locked until Policy loaded & approved passes.', detail: {} },
        { step: 6, name: 'Protocol readiness', status: 'locked', message: 'Locked until Policy loaded & approved passes.', detail: {} },
    ],
};

test('a blocked policy gate and locked later gates do NOT switch the Sign protocol link off', () => {
    const w = makeDom();
    render(w, BLOCKED_STATUS);
    const link = $(w, 'preRunGoToApprovals');
    assert.ok(link, 'the Sign protocol link exists');
    assert.equal(link.classList.contains('disabled'), false);
    assert.equal(link.getAttribute('aria-disabled'), null);
    assert.equal($(w, 'preRunApprovalsLinkNote').hidden, true);
    assert.equal(link.getAttribute('href'), '/settings.html');
});

test('a failed read of the Preparation validation switches the link off and says why, in words', () => {
    const w = makeDom();
    render(w, BLOCKED_STATUS);
    w.document.dispatchEvent(new w.CustomEvent('pre-run-validation-failed', { detail: { error: new Error('network down') } }));
    const link = $(w, 'preRunGoToApprovals');
    assert.equal(link.classList.contains('disabled'), true);
    const note = $(w, 'preRunApprovalsLinkNote');
    assert.equal(note.hidden, false);
    assert.match(note.textContent, /could not read the Preparation state from the server/);
    assert.match(note.textContent, /Reload the page/);
    assert.ok(link.title.length > 20, 'the link carries the reason as its title too');
    // the next good read switches it on again and hides the reason
    render(w, BLOCKED_STATUS);
    assert.equal(link.classList.contains('disabled'), false);
    assert.equal($(w, 'preRunApprovalsLinkNote').hidden, true);
});

test('the page prints the direct Settings address as a fallback', () => {
    const w = makeDom();
    const hint = $(w, 'preRunApprovalsDirectHint');
    assert.ok(hint, 'the hint element exists');
    assert.match(hint.textContent, /http:\/\/192\.168\.0\.210:8000\/settings\.html/);
});

test('the Sign protocol step says where to click and what to type', () => {
    const w = makeDom();
    const text = $(w, 'preRunChecklistApprovalsDetail').textContent;
    assert.match(text, /Settings in a new tab/);
    assert.match(text, /Review and sign/);
    assert.match(text, /tick the box/);
});
