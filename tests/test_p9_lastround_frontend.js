// P9 last fix round (re-reviews of fd44e32e), in jsdom against the real page:
//   ui F1  a Stop POST that cannot reach the server, or that fails (e.g. 500),
//          says so plainly, goes to the page console, and leaves Stop usable;
//   ui F2  "Stop sent; waiting for the server to confirm..." while the server
//          finishes the Run, and a further note if it has not answered;
//   ui F3  End: the same for a failed POST (End is final: check before
//          pressing again); End stays greyed out while its press is in flight,
//          also in the Arm area, and an ignored press says why;
//   ui F5  wording when the first read failed and the second shows another Run;
//   ui F6  the "Status last updated" line is announced politely.

const { test, after } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { JSDOM } = require('jsdom');

const root = path.join(__dirname, '..', 'static');
const html = fs.readFileSync(path.join(root, 'index.html'), 'utf8');
const campaignSource = fs.readFileSync(path.join(root, 'modules', 'features', 'pre_run_campaign.js'), 'utf8');
const armSource = fs.readFileSync(path.join(root, 'modules', 'features', 'arm_control.js'), 'utf8');

const openWindows = [];
after(() => openWindows.forEach(w => w.close()));

// server.status: object (200), null (503). server.post: { reject } | { status, body } | gate promise.
function loadPage(server) {
    const dom = new JSDOM(html, { runScripts: 'outside-only', url: 'http://localhost/' });
    const { window } = dom;
    openWindows.push(window);
    const calls = [];
    const consoleLines = [];
    window.PreRunConsole = { report: entry => consoleLines.push(entry) };
    window.fetch = async (url, options) => {
        const method = (options && options.method) || 'GET';
        calls.push({ url: String(url), method, body: options && options.body ? JSON.parse(options.body) : null });
        if (String(url).startsWith('/api/campaign/status')) {
            const next = server.statusQueue && server.statusQueue.length ? server.statusQueue.shift() : server.status;
            if (next === null) return { ok: false, status: 503, json: async () => ({}) };
            return { ok: true, status: 200, json: async () => JSON.parse(JSON.stringify(next)) };
        }
        const post = (server.postQueue && server.postQueue.length ? server.postQueue.shift() : null)
            || server.post || { status: 200, body: server.status };
        if (post.gate) await post.gate;
        if (post.reject) throw new TypeError('Failed to fetch');
        return { ok: post.status < 400, status: post.status, json: async () => post.body };
    };
    window.confirm = message => { (server.dialogs = server.dialogs || []).push(message); return true; };
    window.eval(campaignSource);
    window.PreRunCampaign.__setStatusReadTimeout(50);
    return { window, calls, consoleLines };
}

const $ = (window, id) => window.document.getElementById(id);
function select(window, purpose) {
    window.__preRunSelectedPurpose = purpose;
    window.PreRunCampaign.syncControls();
}

const RUNNING = {
    purpose: 'hardware_system_test', state: 'running', campaign_id: 'd7f01eb9aa55cc33',
    run_count: 6, completed_runs: 2, current_run: 3, run_label: 'Run 3 of 6',
};
const PAUSED = { ...RUNNING, state: 'paused', current_run: null, rearm_resume_available: true };

test('F1: a Stop that cannot reach the server says it cannot tell whether the Stop arrived, reports it, and Stop stays usable', async () => {
    const server = { status: RUNNING, post: { reject: true } };
    const { window, consoleLines } = loadPage(server);
    select(window, 'hardware_system_test');
    window.PreRunCampaign.renderStatus(RUNNING);
    const result = await window.PreRunCampaign.stopCampaign(); // resolves: no unhandled rejection
    assert.equal(result, null);
    assert.equal($(window, 'campaignBarMessage').textContent,
        'The page could not reach the server, so it cannot tell whether the Stop arrived. Check the status above; if the Run is still going, press Stop again.');
    assert.equal($(window, 'preRunCampaignStop').disabled, false);
    assert.ok(consoleLines.some(e => e.step === 'Stop' && /Could not reach the server/.test(e.reason)), JSON.stringify(consoleLines));
});

test('F1: a Stop the server fails (500) is said plainly, without codes', async () => {
    const server = { status: RUNNING, post: { status: 500, body: { detail: 'Internal Server Error' } } };
    const { window } = loadPage(server);
    select(window, 'hardware_system_test');
    window.PreRunCampaign.renderStatus(RUNNING);
    await window.PreRunCampaign.stopCampaign();
    const text = $(window, 'campaignBarMessage').textContent;
    assert.equal(text, 'The server could not carry out the Stop (error 500), so the Run may still be going. Check the status above; if the Run is still going, press Stop again.');
    assert.equal($(window, 'preRunCampaignStop').disabled, false);
});

test('F1: the server\'s own plain refusal (409) is still shown as it is', async () => {
    const server = { status: RUNNING, post: { status: 409, body: { reason_code: 'campaign_changed_since_page_loaded', error: 'Nothing was stopped. Reload the page.' } } };
    const { window } = loadPage(server);
    select(window, 'hardware_system_test');
    window.PreRunCampaign.renderStatus(RUNNING);
    await window.PreRunCampaign.stopCampaign();
    assert.equal($(window, 'campaignBarMessage').textContent, 'Nothing was stopped. Reload the page.');
});

test('F2: "Stop sent; waiting for the server to confirm..." while the server finishes, then a note if it is slow', async () => {
    let release;
    const server = { status: RUNNING, post: { status: 200, body: { ...RUNNING, state: 'paused' }, gate: new Promise(r => { release = r; }) } };
    const { window } = loadPage(server);
    window.PreRunCampaign.__setStopWaitNoteMs(30);
    select(window, 'hardware_system_test');
    window.PreRunCampaign.renderStatus(RUNNING);
    const pressed = window.PreRunCampaign.stopCampaign();
    await new Promise(r => setTimeout(r, 10));
    assert.equal($(window, 'campaignBarMessage').textContent, 'Stop sent; waiting for the server to confirm…');
    await new Promise(r => setTimeout(r, 60));
    assert.match($(window, 'campaignBarMessage').textContent, /^Stop sent; waiting for the server to confirm… The server has not answered yet/);
    release();
    await pressed;
    assert.equal($(window, 'campaignBarMessage').textContent, '');
});

test('F3: an End that cannot reach the server says to check the status before pressing again; End is usable again', async () => {
    const server = { status: PAUSED, post: { reject: true } };
    const { window, consoleLines } = loadPage(server);
    select(window, 'hardware_system_test');
    window.PreRunCampaign.renderStatus(PAUSED);
    assert.equal(await window.PreRunCampaign.endCampaign(), null);
    // pm623 lane D: End's outcome is said in the End banner, in bold red.
    assert.equal($(window, 'preRunCampaignEndBanner').textContent,
        'The page could not reach the server, so it cannot tell whether the campaign was ended. Reload the page and check the campaign status before you press End again.');
    assert.equal($(window, 'preRunCampaignEndBanner').dataset.kind, 'refused');
    assert.equal($(window, 'preRunCampaignEnd').disabled, false);
    assert.ok(consoleLines.some(e => e.step === 'End campaign' && /Could not reach the server/.test(e.reason)));
    const server500 = { status: PAUSED, post: { status: 500, body: {} } };
    const ctx = loadPage(server500);
    select(ctx.window, 'hardware_system_test');
    ctx.window.PreRunCampaign.renderStatus(PAUSED);
    await ctx.window.PreRunCampaign.endCampaign();
    assert.equal($(ctx.window, 'preRunCampaignEndBanner').textContent,
        'The server could not end the campaign (error 500). Reload the page and check the campaign status before you press End again.');
});

test('F3: End stays greyed out while its press is in flight (a poll does not re-enable it), the Arm area is told, and an ignored press says why', async () => {
    let release;
    const server = { status: PAUSED, post: { status: 200, body: { ...PAUSED, state: 'ended' }, gate: new Promise(r => { release = r; }) } };
    const { window, calls } = loadPage(server);
    select(window, 'hardware_system_test');
    window.PreRunCampaign.renderStatus(PAUSED);
    const details = [];
    window.document.addEventListener('campaign-status-updated', e => details.push(e.detail));
    const first = window.PreRunCampaign.endCampaign();
    await new Promise(r => setTimeout(r, 10));
    window.PreRunCampaign.renderStatus(PAUSED); // a poll during the press
    assert.equal($(window, 'preRunCampaignEnd').disabled, true);
    assert.equal(details[details.length - 1].endInFlight, true);
    assert.equal(window.PreRunCampaign.isEndInFlight(), true);
    assert.equal(await window.PreRunCampaign.endCampaign({ startNew: true }), null); // the Arm-area button
    assert.equal($(window, 'preRunCampaignMessage').textContent, 'End campaign is already being checked or sent. Wait for its answer before you press it again.');
    release();
    await first;
    assert.equal(calls.filter(c => c.method === 'POST').length, 1);
    assert.equal(details[details.length - 1].endInFlight, false);
    // The Arm area's "End this campaign and start a new one" follows the same flag.
    assert.match(armSource, /endNew\.disabled = endBlocked \|\| !!\(detail && detail\.endInFlight\)/);
});

test('F5: first read failed, second shows another Run: "since this page last showed it"', async () => {
    const server = { statusQueue: [null, { ...RUNNING, run_label: 'Run 4 of 6', current_run: 4 }], status: RUNNING };
    const { window, calls } = loadPage(server);
    select(window, 'hardware_system_test');
    window.PreRunCampaign.renderStatus(RUNNING);
    await window.PreRunCampaign.stopCampaign();
    assert.equal(calls.filter(c => c.method === 'POST').length, 0);
    assert.equal($(window, 'campaignBarMessage').textContent,
        'The campaign moved on to another Run since this page last showed it. Nothing was stopped. Check the Run shown above, then press Stop again if you still want to.');
});

test('F6 (revised, ui F2 of the final review): the clock line is NOT a live region; a hidden status node announces only the change into "out of date"', () => {
    assert.match(html, /id="preRunCampaignUpdated" hidden>/);
    assert.doesNotMatch(html, /id="preRunCampaignUpdated"[^>]*aria-live/);
    assert.match(html, /<p class="visually-hidden" id="preRunCampaignStaleNotice" role="status" aria-live="polite"><\/p>/);
    const { window } = loadPage({ status: RUNNING });
    let t = new window.Date(2026, 10, 10, 9, 0, 0).getTime();
    window.Date.now = () => t;
    select(window, 'hardware_system_test');
    window.PreRunCampaign.renderStatus(RUNNING);
    const notice = $(window, 'preRunCampaignStaleNotice');
    assert.equal(notice.textContent, '');
    t += 5_000;
    window.PreRunCampaign.renderStatus(RUNNING); // a fresh poll: the clock changes, the notice stays silent
    assert.equal(notice.textContent, '');
    t += 16_000;
    window.PreRunCampaign.renderFreshness();
    assert.match(notice.textContent, /more than 15 seconds ago/);
    const said = notice.textContent;
    t += 2_000;
    window.PreRunCampaign.renderFreshness();
    assert.equal(notice.textContent, said, 'said once, not repeated as the clock ticks');
    window.PreRunCampaign.renderStatus(RUNNING);
    assert.equal(notice.textContent, '');
});

// ------------------------------------------- final review ui F1: a request that is never answered
const NO_ANSWER_STOP = 'The server has not answered the Stop for 45 s. Check the status above; if the Run is still going, press Stop again or reload the page.';
// pm623 lane D: an End not answered in time is no longer just released and locked: the page reads the
// campaign status every few seconds (test_end_banner_poll_frontend.js); only when no status can be read
// for the whole poll limit does it give up, keeping End locked until a fresh status read.
const END_POLL_UNREAD = 'End campaign was sent but not answered, and the page could not read the campaign status for 5 minutes, so it cannot tell whether the campaign was ended. End stays locked. Reload the page and check the campaign status before you press End again.';

test('F1: a Stop the server never answers is released after the limit: Stop usable again, plain message, page console told', async () => {
    const server = { status: RUNNING, post: { gate: new Promise(() => {}) } };
    const { window, consoleLines } = loadPage(server);
    window.PreRunCampaign.__setNoAnswerReleaseMs(40);
    select(window, 'hardware_system_test');
    window.PreRunCampaign.renderStatus(RUNNING);
    assert.equal(await window.PreRunCampaign.stopCampaign(), null);
    assert.equal($(window, 'campaignBarMessage').textContent, NO_ANSWER_STOP);
    assert.equal($(window, 'preRunCampaignStop').disabled, false);
    assert.ok(consoleLines.some(e => e.step === 'Stop' && e.reason.includes('has not answered')));
});

test('F1: a late answer to a released Stop is shown only if no newer press happened, and never overwrites a newer message', async () => {
    let releaseFirst;
    const late = new Promise(r => { releaseFirst = r; });
    const server = { status: RUNNING, postQueue: [{ status: 500, body: {}, gate: late }, { status: 200, body: { ...RUNNING, state: 'stopping' } }] };
    const { window, calls } = loadPage(server);
    window.PreRunCampaign.__setNoAnswerReleaseMs(40);
    select(window, 'hardware_system_test');
    window.PreRunCampaign.renderStatus(RUNNING);
    await window.PreRunCampaign.stopCampaign(); // released, no answer
    await window.PreRunCampaign.stopCampaign(); // the operator presses again: answered at once
    assert.equal($(window, 'campaignBarMessage').textContent, '');
    assert.equal(calls.filter(c => c.method === 'POST').length, 2);
    releaseFirst(); // the first (500) answer arrives late
    await new Promise(r => setTimeout(r, 20));
    assert.equal($(window, 'campaignBarMessage').textContent, '', 'the old answer does not overwrite the newer result');
    assert.equal($(window, 'preRunCampaignStop').textContent, 'Stopping…');
});

test('F1: a late answer with no newer press is shown (once)', async () => {
    let releaseFirst;
    const late = new Promise(r => { releaseFirst = r; });
    const server = { status: RUNNING, post: { status: 200, body: { ...RUNNING, state: 'paused' }, gate: late } };
    const { window } = loadPage(server);
    window.PreRunCampaign.__setNoAnswerReleaseMs(40);
    select(window, 'hardware_system_test');
    window.PreRunCampaign.renderStatus(RUNNING);
    await window.PreRunCampaign.stopCampaign();
    assert.equal($(window, 'campaignBarMessage').textContent, NO_ANSWER_STOP);
    releaseFirst();
    await new Promise(r => setTimeout(r, 20));
    assert.equal($(window, 'campaignBarMessage').textContent, '');
    assert.equal($(window, 'preRunCampaignStop').hidden, true, 'the paused status from the late answer is shown');
});

test('F1: an End the server never answers, with no status readable for the poll limit, stays greyed out until a fresh status is read (End is final)', async () => {
    const server = { statusQueue: [PAUSED], status: null, post: { gate: new Promise(() => {}) } };
    const { window, calls } = loadPage(server);
    window.PreRunCampaign.__setNoAnswerReleaseMs(40);
    window.PreRunCampaign.__setEndPoll(10, 60);
    select(window, 'hardware_system_test');
    window.PreRunCampaign.renderStatus(PAUSED);
    const details = [];
    window.document.addEventListener('campaign-status-updated', e => details.push(e.detail));
    assert.equal(await window.PreRunCampaign.endCampaign(), null);
    assert.match($(window, 'preRunCampaignEndBanner').textContent, /^End campaign is still working/);
    await new Promise(r => setTimeout(r, 400)); // the poll limit passes with no status read
    assert.equal($(window, 'preRunCampaignEndBanner').textContent, END_POLL_UNREAD);
    assert.equal(window.PreRunCampaign.isEndInFlight(), true, 'held: still counts as in flight');
    assert.equal($(window, 'preRunCampaignEnd').disabled, true);
    assert.equal(details[details.length - 1].endInFlight, true, 'the Arm area keeps its End greyed too');
    window.PreRunCampaign.renderStatus(PAUSED); // a reply-shaped render is not a fresh read
    assert.equal($(window, 'preRunCampaignEnd').disabled, true);
    assert.equal(await window.PreRunCampaign.endCampaign(), null);
    assert.equal(calls.filter(c => c.method === 'POST').length, 1);
    server.status = PAUSED;
    await window.PreRunCampaign.refreshStatus(); // the next status read releases it
    assert.equal(window.PreRunCampaign.isEndInFlight(), false);
    assert.equal($(window, 'preRunCampaignEnd').disabled, false);
});
