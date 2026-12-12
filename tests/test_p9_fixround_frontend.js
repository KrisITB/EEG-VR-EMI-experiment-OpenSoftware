// P9 fix round (reviews of 0aac3e50), the campaign panel in jsdom:
//   ui F1  Stop is never made impossible by a status read that fails or hangs:
//          each read is bounded (~3 s); on a failed read Stop still asks, about
//          the LAST-SHOWN campaign and Run and when it was shown, and sends
//          that campaign's id (the server's 409 still guards). Only a POSITIVE
//          mismatch refuses.
//   ui F3  Start / Stop / End: one press in flight at a time (no double send).
//   ui F2  the Stop question says the campaign PAUSES, the Run is recorded
//          again on Re-arm and resume, and End campaign ends it for good.
//   ui F4  the "out of date" line is styled and re-checked when the tab returns.
//   sw F1  End re-reads the status (fails closed: End is terminal) and sends the id.

const { test, after } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { JSDOM } = require('jsdom');

const root = path.join(__dirname, '..', 'static');
const html = fs.readFileSync(path.join(root, 'index.html'), 'utf8');
const css = fs.readFileSync(path.join(root, 'index.css'), 'utf8');
const campaignSource = fs.readFileSync(path.join(root, 'modules', 'features', 'pre_run_campaign.js'), 'utf8');

const openWindows = [];
after(() => openWindows.forEach(w => w.close()));

// server.status: an object (200), null (503) or 'hang' (never answers).
function loadPage(server) {
    const dom = new JSDOM(html, { runScripts: 'outside-only', url: 'http://localhost/' });
    const { window } = dom;
    openWindows.push(window);
    const calls = [];
    window.fetch = (url, options) => {
        const method = (options && options.method) || 'GET';
        const body = options && options.body ? JSON.parse(options.body) : null;
        calls.push({ url: String(url), method, body });
        if (String(url).startsWith('/api/campaign/status')) {
            const next = server.statusQueue && server.statusQueue.length ? server.statusQueue.shift() : server.status;
            if (next === 'hang') return new Promise(() => {});
            if (next === null) return Promise.resolve({ ok: false, status: 503, json: async () => ({}) });
            return Promise.resolve({ ok: true, status: 200, json: async () => JSON.parse(JSON.stringify(next)) });
        }
        const reply = (server.replies && server.replies[String(url)]) || { status: 200, body: server.status || {} };
        if (server.postGate) return server.postGate.then(() => ({ ok: reply.status < 400, status: reply.status, json: async () => reply.body }));
        return Promise.resolve({ ok: reply.status < 400, status: reply.status, json: async () => reply.body });
    };
    window.confirm = message => { (server.dialogs = server.dialogs || []).push(message); return server.accept !== false; };
    window.eval(campaignSource);
    window.PreRunCampaign.__setStatusReadTimeout?.(50);
    return { window, calls };
}

const $ = (window, id) => window.document.getElementById(id);
const posts = calls => calls.filter(c => c.method === 'POST');
function select(window, purpose) {
    window.__preRunSelectedPurpose = purpose;
    window.PreRunCampaign.syncControls();
}

const RUNNING = {
    purpose: 'hardware_system_test', state: 'running', campaign_id: 'd7f01eb9aa55cc33',
    run_count: 6, completed_runs: 2, current_run: 3, run_label: 'Run 3 of 6',
};
const PAUSED = { ...RUNNING, state: 'paused', current_run: null, run_label: 'Run 3 of 6', rearm_resume_available: true };

function shownAt(window, h, m, s) {
    const t = new window.Date(2026, 10, 10, h, m, s).getTime();
    window.Date.now = () => t;
}

for (const [name, status] of [['fails (503)', null], ['never answers', 'hang']]) {
    test(`F1: when the status read ${name}, Stop still asks about the last-shown campaign and Run and sends its id`, async () => {
        const server = { status };
        const { window, calls } = loadPage(server);
        select(window, 'hardware_system_test');
        shownAt(window, 10, 42, 13);
        window.PreRunCampaign.renderStatus(RUNNING);
        server.replies = { '/api/campaign/stop-run': { status: 200, body: { ...RUNNING, state: 'stopping' } } };
        await window.PreRunCampaign.stopCampaign();
        assert.equal(server.dialogs.length, 1);
        assert.ok(server.dialogs[0].startsWith('Stop Run 3 of 6 of campaign d7f01eb9, as shown at 10:42:13? The page could not refresh the status.\n\n'), server.dialogs[0]);
        const sent = posts(calls);
        assert.equal(sent.length, 1);
        assert.deepEqual(sent[0].body, { campaign_id: 'd7f01eb9aa55cc33' });
    });
}

test('F1: a failed read AFTER the question does not block Stop either; the shown id is sent', async () => {
    const server = { statusQueue: [RUNNING, null], status: RUNNING };
    const { window, calls } = loadPage(server);
    select(window, 'hardware_system_test');
    window.PreRunCampaign.renderStatus(RUNNING);
    await window.PreRunCampaign.stopCampaign();
    assert.ok(server.dialogs[0].startsWith('Stop Run 3 of 6 of campaign d7f01eb9?\n\n'), server.dialogs[0]);
    assert.equal(posts(calls).length, 1);
    assert.equal(posts(calls)[0].body.campaign_id, 'd7f01eb9aa55cc33');
});

test('F1: only a POSITIVE mismatch refuses Stop (another campaign, not running, another Run after the question)', async () => {
    for (const fresh of [{ ...RUNNING, campaign_id: 'feedbeef00112233' }, { ...RUNNING, state: 'paused' }]) {
        const server = { status: fresh };
        const { window, calls } = loadPage(server);
        select(window, 'hardware_system_test');
        window.PreRunCampaign.renderStatus(RUNNING);
        await window.PreRunCampaign.stopCampaign();
        assert.equal((server.dialogs || []).length, 0);
        assert.equal(posts(calls).length, 0);
        assert.match($(window, 'campaignBarMessage').textContent, /Nothing was stopped/);
    }
    const server = { statusQueue: [RUNNING, { ...RUNNING, run_label: 'Run 4 of 6', current_run: 4 }], status: RUNNING };
    const { window, calls } = loadPage(server);
    select(window, 'hardware_system_test');
    window.PreRunCampaign.renderStatus(RUNNING);
    await window.PreRunCampaign.stopCampaign();
    assert.equal(posts(calls).length, 0);
    assert.match($(window, 'campaignBarMessage').textContent, /another Run while the question was open/);
});

test('F1/F3: a Stop press says "Checking which campaign is running..." at once, disables Stop, and a second press sends nothing', async () => {
    let release;
    const server = { status: RUNNING, postGate: new Promise(r => { release = r; }) };
    const { window, calls } = loadPage(server);
    select(window, 'hardware_system_test');
    window.PreRunCampaign.renderStatus(RUNNING);
    const stop = $(window, 'preRunCampaignStop');
    const first = window.PreRunCampaign.stopCampaign();
    assert.match($(window, 'campaignBarMessage').textContent, /^Checking which campaign is running/);
    assert.equal(stop.disabled, true);
    const second = await window.PreRunCampaign.stopCampaign(); // double-click
    assert.equal(second, null);
    await new Promise(r => setTimeout(r, 20));
    window.PreRunCampaign.renderStatus(RUNNING); // a poll during the press must not re-enable it
    assert.equal(stop.disabled, true);
    release();
    await first;
    assert.equal(posts(calls).length, 1);
    assert.equal(server.dialogs.length, 1);
});

test('F3: a double-click on Start sends one Start', async () => {
    let release;
    const idle = { purpose: 'hardware_system_test', state: 'idle', campaign_id: null };
    const server = { status: idle, postGate: new Promise(r => { release = r; }) };
    const { window, calls } = loadPage(server);
    select(window, 'hardware_system_test');
    window.PreRunCampaign.renderStatus(idle);
    $(window, 'preRunCampaignRunCount').value = '2';
    const first = window.PreRunCampaign.startCampaign();
    assert.equal(await window.PreRunCampaign.startCampaign(), null);
    assert.equal($(window, 'preRunGoToStart').disabled, true);
    release();
    await first;
    assert.equal(posts(calls).filter(c => c.url === '/api/campaign/start').length, 1);
});

test('F1: Start still fails closed when the status read fails or hangs', async () => {
    for (const status of [null, 'hang']) {
        const { window, calls } = loadPage({ status });
        select(window, 'hardware_system_test');
        window.PreRunCampaign.renderStatus({ purpose: 'hardware_system_test', state: 'idle' });
        await window.PreRunCampaign.startCampaign();
        assert.equal(posts(calls).length, 0);
        assert.match($(window, 'preRunCampaignMessage').textContent, /nothing was started/);
    }
});

test('F2: the Stop question says what happens next (pauses, recorded again, End campaign for good); the labels match', () => {
    const { window } = loadPage({ status: RUNNING });
    const P = window.PreRunCampaign;
    const text = P.stopConfirmText(RUNNING);
    assert.match(text, /The campaign then PAUSES; it does not end\./);
    assert.match(text, /kept in the records as an aborted attempt \(nothing is deleted\)/);
    assert.match(text, /recorded again when you press Resume/);
    assert.match(text, /To end the campaign for good, press End campaign once it has paused\./);
    assert.doesNotMatch(P.stopConfirmText({ ...RUNNING, purpose: 'main' }), /End campaign/, 'End is not offered for Main');
    select(window, 'hardware_system_test');
    P.renderStatus(RUNNING);
    assert.equal($(window, 'preRunCampaignStop').textContent, 'Stop this Run now');
    assert.match(html, /id="preRunCampaignStop" hidden>Stop this Run now<\/button>/);
    assert.equal(P.startButtonView(RUNNING).note, 'A campaign is running. A new collection can be started only after this campaign has finished or been ended.');
});

test('F4: the out-of-date line is styled, and re-checked when the tab is shown again', () => {
    assert.match(css, /#preRunCampaignUpdated\[data-stale="true"\]\s*\{[^}]*font-weight:\s*(600|700|bold)[^}]*\}/);
    assert.match(css, /#preRunCampaignUpdated\[data-stale="true"\]\s*\{[^}]*color:\s*var\(--accent-amber\)/);
    const { window } = loadPage({ status: RUNNING });
    let t = new window.Date(2026, 10, 10, 9, 0, 0).getTime();
    window.Date.now = () => t;
    select(window, 'hardware_system_test');
    window.PreRunCampaign.renderStatus(RUNNING);
    t += 20_000;
    window.document.dispatchEvent(new window.Event('visibilitychange'));
    assert.equal($(window, 'preRunCampaignUpdated').dataset.stale, 'true');
});

// ------------------------------------------------------------------ End (sw F1)
test('sw F1: End re-reads the status and sends the paused campaign\'s id', async () => {
    const server = { status: PAUSED };
    const { window, calls } = loadPage(server);
    select(window, 'hardware_system_test');
    window.PreRunCampaign.renderStatus(PAUSED);
    server.replies = { '/api/campaign/end': { status: 200, body: { ...PAUSED, state: 'ended' } } };
    await window.PreRunCampaign.endCampaign();
    const sent = posts(calls);
    assert.equal(sent.length, 1);
    assert.deepEqual(sent[0].body, { reason: 'operator_end', campaign_id: 'd7f01eb9aa55cc33' });
    assert.equal(calls[0].url, '/api/campaign/status?purpose=hardware_system_test');
});

test('sw F1: End from a page showing another (or no longer paused) campaign ends nothing; a failed read ends nothing', async () => {
    for (const fresh of [{ ...PAUSED, campaign_id: 'feedbeef00112233' }, { ...PAUSED, state: 'running' }]) {
        const server = { status: fresh };
        const { window, calls } = loadPage(server);
        select(window, 'hardware_system_test');
        window.PreRunCampaign.renderStatus(PAUSED);
        await window.PreRunCampaign.endCampaign();
        assert.equal(posts(calls).length, 0);
        assert.equal((server.dialogs || []).length, 0);
        assert.match($(window, 'preRunCampaignEndBanner').textContent, /^Not sent — .*Nothing was ended/); // pm623 lane D: the End banner
    }
    for (const status of [null, 'hang']) {
        const server = { status };
        const { window, calls } = loadPage(server);
        select(window, 'hardware_system_test');
        window.PreRunCampaign.renderStatus(PAUSED);
        await window.PreRunCampaign.endCampaign();
        assert.equal(posts(calls).length, 0);
        assert.match($(window, 'preRunCampaignEndBanner').textContent, /^Not sent — .*could not read the campaign status.*nothing was ended/);
    }
});

test('sw F1/F3: a double press of End sends one End', async () => {
    let release;
    const server = { status: PAUSED, postGate: new Promise(r => { release = r; }) };
    const { window, calls } = loadPage(server);
    select(window, 'hardware_system_test');
    window.PreRunCampaign.renderStatus(PAUSED);
    const first = window.PreRunCampaign.endCampaign();
    assert.equal(await window.PreRunCampaign.endCampaign(), null);
    release();
    await first;
    assert.equal(posts(calls).length, 1);
});
