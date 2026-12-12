// P9 (i): the headset status polls during a Run. The server answers
// GET /api/quest/link_status and /api/quest/adb_status with 200 {busy: true}
// while a Run is recorded (it does not query the headset then). The page:
//   - never reads a busy answer as "link ok" or "headset ready": the red
//     "VR connection lost" banner keeps whatever it showed, the headset card
//     says "Not checked during a Run";
//   - asks again only after retry_after_s (no request per poll during a Run);
//   - polls the link status through VisiblePoll (paused in a hidden tab).

const { test, after } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { JSDOM } = require('jsdom');

const root = path.join(__dirname, '..', 'static');
const html = fs.readFileSync(path.join(root, 'index.html'), 'utf8');
const read = rel => fs.readFileSync(path.join(root, rel), 'utf8');
const visiblePoll = read('modules/core/visible_poll.js');
const runBusyPath = path.join(root, 'modules', 'core', 'run_busy.js');
const linkLoss = read('vr_link_loss.js');
const protocolsJs = read('modules/features/protocols.js');
const hardwareJs = read('modules/features/hardware_board.js');

const openWindows = [];
after(() => openWindows.forEach(w => w.close()));

const BUSY_LINK = {
    busy: true, schema_version: 'vr_link_loss_state.v1', link_lost: null, detected: null,
    reason: 'not_checked_during_run', detail: 'Not checked: a Run is being recorded.', checked_at: 'x', raw: {},
    retained_acquisition_active: true, formal_acquisition_allowed: false, retry_after_s: 5,
};
const LOST = { schema_version: 'vr_link_loss_state.v1', link_lost: true, detected: true, reason: 'no_devices_listed', detail: '', raw: {} };
const OK = { schema_version: 'vr_link_loss_state.v1', link_lost: false, detected: false, reason: 'connected', detail: '', raw: {} };

function loadLinkLoss(answers) {
    const dom = new JSDOM(html, { runScripts: 'outside-only', url: 'http://localhost/' });
    const { window } = dom;
    openWindows.push(window);
    const requests = [];
    let t = 1_000_000;
    window.Date.now = () => t;
    window.fetch = async url => {
        requests.push(String(url));
        const body = answers.length > 1 ? answers.shift() : answers[0];
        return { ok: true, status: 200, json: async () => body };
    };
    window.eval(visiblePoll);
    window.eval(fs.readFileSync(runBusyPath, 'utf8'));
    window.eval(linkLoss);
    return { window, requests, advance: ms => { t += ms; } };
}

const flush = () => new Promise(resolve => setImmediate(resolve));

test('(i) a busy link answer never hides a lost-link banner and never shows "connected"', async () => {
    const { window } = loadLinkLoss([LOST, BUSY_LINK]);
    const banner = window.document.getElementById('vrLinkLossBanner');
    window.QuestRunBusy.clear();
    await window.VrLinkLossMonitor.pollOnce();
    assert.equal(banner.hidden, false, 'link lost before the Run: banner shown');
    window.QuestRunBusy.clear();
    await window.VrLinkLossMonitor.pollOnce();
    assert.equal(banner.hidden, false, 'a busy answer keeps the banner as it was');
    assert.equal(window.QuestRunBusy.active(), true);
});

test('(i) a busy link answer keeps a hidden banner hidden (no false alarm either)', async () => {
    const { window } = loadLinkLoss([OK, BUSY_LINK]);
    const banner = window.document.getElementById('vrLinkLossBanner');
    window.QuestRunBusy.clear();
    await window.VrLinkLossMonitor.pollOnce();
    assert.equal(banner.hidden, true);
    await window.VrLinkLossMonitor.pollOnce();
    assert.equal(banner.hidden, true);
});

test('(i) after a busy link answer the LINK poll asks again after its own ~5 s; the ADB poll stays held for 30 s', async () => {
    const { window, requests, advance } = loadLinkLoss([BUSY_LINK]);
    await flush();
    window.QuestRunBusy.clear();
    const before = requests.length;
    await window.VrLinkLossMonitor.pollOnce(); // busy
    await window.VrLinkLossMonitor.pollOnce(); // skipped
    await window.VrLinkLossMonitor.pollOnce(); // skipped
    assert.equal(requests.length - before, 1);
    advance(4_000);
    await window.VrLinkLossMonitor.pollOnce();
    assert.equal(requests.length - before, 1);
    advance(2_000);
    assert.equal(window.QuestRunBusy.active('link'), false);
    assert.equal(window.QuestRunBusy.active(), true, 'a busy link answer still holds the ADB poll off');
    await window.VrLinkLossMonitor.pollOnce();
    assert.equal(requests.length - before, 2);
    advance(31_000); // 30 s after the LAST busy answer (the second one, at 6 s)
    assert.equal(window.QuestRunBusy.active(), false);
});

test('(i) an ADB busy answer does not hold the link poll off for 30 s', () => {
    const { window, advance } = loadLinkLoss([OK]);
    const B = window.QuestRunBusy;
    B.clear();
    assert.equal(B.note({ busy: true, retry_after_s: 30 }), true); // shared (the headset card)
    assert.equal(B.active(), true);
    assert.equal(B.active('link'), false);
    B.note({ busy: true, retry_after_s: 5 }, 'link');
    assert.equal(B.active('link'), true);
    advance(6_000);
    assert.equal(B.active('link'), false);
    assert.equal(B.active(), true);
    B.note(OK, 'link'); // a real answer: the Run is over, both waits end
    assert.equal(B.active(), false);
});

test('(i) VR F5a: a busy FIRST poll after page load keeps the banner hidden and reports nothing', async () => {
    const { window } = loadLinkLoss([BUSY_LINK]);
    const reports = [];
    window.reportEegDiagnostic = (...args) => reports.push(args);
    window.QuestRunBusy.clear();
    await window.VrLinkLossMonitor.pollOnce();
    assert.equal(window.document.getElementById('vrLinkLossBanner').hidden, true);
    assert.deepEqual(reports, [], 'no "VR connection restored" (or lost) from an answer that checked nothing');
});

test('(i) VR F5b: lost, then busy, then ok: only the real ok clears the banner', async () => {
    const { window, advance } = loadLinkLoss([LOST, BUSY_LINK, OK]);
    const banner = window.document.getElementById('vrLinkLossBanner');
    const reports = [];
    window.reportEegDiagnostic = (id, level, text) => reports.push(text);
    window.QuestRunBusy.clear();
    await window.VrLinkLossMonitor.pollOnce(); // lost
    assert.equal(banner.hidden, false);
    await window.VrLinkLossMonitor.pollOnce(); // busy
    assert.equal(banner.hidden, false);
    advance(6_000);
    await window.VrLinkLossMonitor.pollOnce(); // ok
    assert.equal(banner.hidden, true);
    assert.deepEqual(reports, ['VR connection lost', 'VR connection restored']);
});

test('(i) QuestRunBusy: only an explicit busy answer counts; a normal answer ends the wait', () => {
    const { window, advance } = loadLinkLoss([OK]);
    const B = window.QuestRunBusy;
    B.clear();
    assert.equal(B.note({ status: 'ok' }), false);
    assert.equal(B.active(), false);
    assert.equal(B.note({ busy: 'yes' }), false, 'only busy === true');
    assert.equal(B.note({ busy: true, retry_after_s: 5 }), true);
    assert.equal(B.active(), true);
    advance(6_000);
    assert.equal(B.active(), false);
    B.note({ busy: true, retry_after_s: 100000 });
    advance(301_000);
    assert.equal(B.active(), false, 'the wait is capped');
    B.note({ busy: true });
    assert.equal(B.active(), true);
    B.note(OK);
    assert.equal(B.active(), false);
});

test('(i) the link status is polled through VisiblePoll; the headset card and ADB box handle a busy answer', () => {
    assert.match(linkLoss, /window\.VisiblePoll\.start\(pollOnce, POLL_INTERVAL_MS, \{ immediate: true \}\)/);
    assert.match(linkLoss, /state && state\.busy === true/);
    assert.match(html, /<script src="modules\/core\/run_busy\.js[^"]*"><\/script>[\s\S]*<script src="vr_link_loss\.js/);
    // The 5 s headset-card poll skips the request while the server said busy.
    assert.match(protocolsJs, /async function refreshConnectedHeadsetStatus\(\) \{\n\s+if \(window\.QuestRunBusy && window\.QuestRunBusy\.active\(\)\) return/);
    assert.match(protocolsJs, /if \(result && result\.busy === true\) \{[\s\S]{0,400}'Not checked during a Run'/);
    assert.match(hardwareJs, /if \(result && result\.busy === true\) \{[\s\S]{0,400}Not checked: a Run is being recorded/);
    // VR F6: the ADB check's busy answer also updates the headset card.
    assert.match(hardwareJs, /if \(result && result\.busy === true\) \{[\s\S]{0,600}renderConnectedHeadsetFromAdb\(result\)/);
    assert.match(linkLoss, /busy\.note\(state, 'link'\)/);
});

test('(i) the headset card says "Not checked during a Run" and keeps the serial it showed', () => {
    const dom = new JSDOM(html, { runScripts: 'outside-only', url: 'http://localhost/' });
    openWindows.push(dom.window);
    const w = dom.window;
    // The two helpers protocols.js uses from other modules.
    w.eval('function setText(id, v) { const n = document.getElementById(id); if (n) n.textContent = v; }');
    w.eval('var lastVrTelemetryAt = 0; var adbHeadsetModel = null; var adbHeadsetModelAt = 0;');
    const start = protocolsJs.indexOf('function renderConnectedHeadsetFromAdb(');
    const end = protocolsJs.indexOf('\nasync function refreshConnectedHeadsetStatus(');
    w.eval('function connectedHeadsetTime() { return "12:00:00"; }\n' + protocolsJs.slice(start, end));
    w.document.getElementById('vrSerial').textContent = '1WMHH000000000';
    w.renderConnectedHeadsetFromAdb({ busy: true, status: 'busy', authorized: null, devices: [], message: 'Not checked: a Run is being recorded.', retry_after_s: 30 });
    assert.equal(w.document.getElementById('vrAdbState').textContent, 'Not checked during a Run');
    assert.equal(w.document.getElementById('vrSerial').textContent, '1WMHH000000000');
});
