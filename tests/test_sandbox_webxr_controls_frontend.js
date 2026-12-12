// Sandbox flight-deck toggles: Enter WebXR <-> Exit WebXR and
// Start Over USB <-> End sandbox. Real static/ files: the pure state function
// is lifted out of aliasing.js (a large browser script with unrelated
// top-level globals), the DOM comes from the real index.html, and the headset
// page's exit handler is lifted out of the real vr.html. The browser-level
// proof is tests/e2e/sandbox_webxr_controls.spec.js.

const { test, after } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const { JSDOM } = require('jsdom');

const root = path.join(__dirname, '..', 'static');
const aliasing = fs.readFileSync(path.join(root, 'modules', 'features', 'aliasing.js'), 'utf8');
const indexHtml = fs.readFileSync(path.join(root, 'index.html'), 'utf8');
const vrHtml = fs.readFileSync(path.join(root, 'vr.html'), 'utf8');

function sliceBetween(source, startMarker, endMarker) {
    const start = source.indexOf(startMarker);
    assert.notEqual(start, -1, `missing ${startMarker}`);
    const end = source.indexOf(endMarker, start);
    assert.notEqual(end, -1, `missing ${endMarker}`);
    return source.slice(start, end);
}

const sandbox = { window: {} };
vm.createContext(sandbox);
vm.runInContext(sliceBetween(aliasing, 'window.computeSandboxControlState', 'function renderSandboxControls'), sandbox);
const compute = sandbox.window.computeSandboxControlState;

const RUNNING = { session_id: 'sandbox-1', status: 'running', stopped_at: null };

test('idle: Enter WebXR and Start Over USB, both enabled', () => {
    const s = compute(null, { immersive: { state: 'unknown' }, end_blocked_reason: null });
    assert.deepEqual([s.toggle.label, s.toggle.mode, s.toggle.disabled], ['Enter WebXR', 'enter', false]);
    assert.deepEqual([s.startEnd.label, s.startEnd.mode, s.startEnd.disabled], ['Start Over USB', 'start', false]);
});

test('immersive active with a running session: Exit WebXR enabled, End sandbox enabled', () => {
    const s = compute(RUNNING, { immersive: { state: 'active' }, end_blocked_reason: null });
    assert.deepEqual([s.toggle.label, s.toggle.mode, s.toggle.disabled], ['Exit WebXR', 'exit', false]);
    assert.deepEqual([s.startEnd.label, s.startEnd.mode, s.startEnd.disabled], ['End sandbox', 'end', false]);
});

test('immersive ended again: back to Enter WebXR while the sandbox is still running', () => {
    const s = compute(RUNNING, { immersive: { state: 'inactive' }, end_blocked_reason: null });
    assert.equal(s.toggle.label, 'Enter WebXR');
    assert.equal(s.startEnd.label, 'End sandbox');
});

test('session ended (stopped_at / ENDED) returns the button to Start Over USB', () => {
    const s = compute({ ...RUNNING, status: 'ENDED', stopped_at: '2026-10-07T10:00:00+00:00' }, { immersive: { state: 'inactive' } });
    assert.equal(s.startEnd.label, 'Start Over USB');
    assert.equal(s.startEnd.disabled, false);
});

test('Exit WebXR is disabled with a plain reason when there is no session to command', () => {
    const s = compute(null, { immersive: { state: 'active' } });
    assert.equal(s.toggle.label, 'Exit WebXR');
    assert.equal(s.toggle.disabled, true);
    assert.match(s.toggle.reason, /no sandbox session is running/i);
});

test('both controls are disabled with the server reason while a Main/Preparation/protocol run is active', () => {
    const reason = 'A Main collection is active; the sandbox controls are inert.';
    const s = compute(RUNNING, { immersive: { state: 'active' }, end_blocked_reason: reason });
    assert.equal(s.toggle.disabled, true);
    assert.equal(s.startEnd.disabled, true);
    assert.ok(s.toggle.reason.includes(reason) && s.startEnd.reason.includes(reason));
});

test('index.html wires the two real buttons to the toggle handlers', () => {
    const dom = new JSDOM(indexHtml, { runScripts: 'outside-only', url: 'http://localhost/' });
    after(() => dom.window.close());
    const enter = dom.window.document.getElementById('sandboxEnterExitBtn');
    const start = dom.window.document.getElementById('sandboxStartEndBtn');
    assert.equal(enter.querySelector('.btn-text').textContent, 'Enter WebXR');
    assert.equal(start.querySelector('.btn-text').textContent, 'Start Over USB');
    assert.match(enter.getAttribute('onclick'), /sandboxToggleImmersive\(this\)/);
    assert.match(start.getAttribute('onclick'), /sandboxStartOrEnd\(this\)/);
});

test('headset page: exit_immersive ends the XRSession only, never reloads or closes the page', () => {
    const block = sliceBetween(vrHtml, "if (data.action === 'exit_immersive')", "if (data.action === 'set_color'");
    assert.doesNotMatch(block, /location|window\.close|history|reload/);
    let ended = 0;
    const scene = { renderer: { xr: { getSession: () => ({ end: () => { ended += 1; return Promise.resolve(); } }) } } };
    vm.runInNewContext(block, { data: { action: 'exit_immersive' }, scene, Promise });
    assert.equal(ended, 1);
    // no XR session: nothing to end, no throw
    vm.runInNewContext(block, { data: { action: 'exit_immersive' }, scene: { renderer: { xr: { getSession: () => null } } }, Promise });
});

test('new sandbox-control code issues no force-stop / am start / KEYCODE / power / refresh command', () => {
    const code = sliceBetween(aliasing, 'let sandboxServerState', 'function renderQuestLinkHostStatus');
    for (const banned of [/force-stop/, /force_stop/, /stop_browser/, /am start/, /KEYCODE/, /keyevent/, /\/api\/quest\//, /sleep/, /brightness/, /refresh_rate/]) {
        assert.doesNotMatch(code.replace(/\/\/.*$/gm, ''), banned);
    }
    const exitBlock = sliceBetween(vrHtml, "if (data.action === 'exit_immersive')", "if (data.action === 'set_color'");
    assert.doesNotMatch(exitBlock, /force|KEYCODE|am start/);
});
