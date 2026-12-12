// P9 (pre-freeze operator UI fixes): the campaign panel on the Campaign page, in
// jsdom against the real static/index.html and the real modules.
//   (a) an ended / complete campaign shows one plain line, not the last Run's
//       progress, verdict and recovery text;
//   (b) never "generation undefined" / "generation null";
//   (c) Start is labelled by state and disabled while a campaign is running,
//       stopping or paused;
//   (d) the run-count box shows the campaign's own count and is locked while
//       it is active;
//   (e) Start and Stop re-read the server first, refuse when the campaign is
//       not the one the page showed, and send its campaign_id; the panel says
//       when it last heard from the server.

const { test, after } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { JSDOM } = require('jsdom');

const root = path.join(__dirname, '..', 'static');
const html = fs.readFileSync(path.join(root, 'index.html'), 'utf8');
const campaignSource = fs.readFileSync(path.join(root, 'modules', 'features', 'pre_run_campaign.js'), 'utf8');
const placementSource = fs.readFileSync(path.join(root, 'modules', 'features', 'run_page_placement_confirmation.js'), 'utf8');
const sharedStateSource = fs.readFileSync(path.join(root, 'modules', 'features', 'pre_run_shared_state.js'), 'utf8');
const checklistSource = fs.readFileSync(path.join(root, 'modules', 'features', 'pre_run_checklist.js'), 'utf8');

const openWindows = [];
after(() => openWindows.forEach(w => w.close()));

// A tiny stand-in server: GET /api/campaign/status answers `server.status`
// (or the next entry of `server.statusQueue`); POSTs are recorded.
function loadPage(server) {
    const dom = new JSDOM(html, { runScripts: 'outside-only', url: 'http://localhost/' });
    const { window } = dom;
    openWindows.push(window);
    const calls = [];
    window.fetch = async (url, options) => {
        const method = (options && options.method) || 'GET';
        const body = options && options.body ? JSON.parse(options.body) : null;
        calls.push({ url: String(url), method, body });
        if (String(url).startsWith('/api/campaign/status')) {
            const next = server.statusQueue && server.statusQueue.length ? server.statusQueue.shift() : server.status;
            if (next === null) return { ok: false, status: 503, json: async () => ({}) };
            return { ok: true, status: 200, json: async () => JSON.parse(JSON.stringify(next)) };
        }
        const reply = (server.replies && server.replies[String(url)]) || { status: 200, body: server.status };
        return { ok: reply.status < 400, status: reply.status, json: async () => reply.body };
    };
    window.confirm = message => { (server.dialogs = server.dialogs || []).push(message); return server.accept !== false; };
    window.eval(campaignSource);
    return { window, calls };
}

function select(window, purpose) {
    window.__preRunSelectedPurpose = purpose;
    window.PreRunCampaign.syncControls();
}

const $ = (window, id) => window.document.getElementById(id);
const posts = calls => calls.filter(c => c.method === 'POST');

const RUNNING = {
    purpose: 'hardware_system_test', state: 'running', campaign_id: 'd7f01eb9aa55cc33',
    run_count: 6, completed_runs: 2, current_run: 3, run_label: 'Run 3 of 6',
    last_boundary_verdict: { passed: true },
};

// ------------------------------------------------------------------ (a)
test('(a) an ended campaign shows "Campaign ended; N of M Runs recorded." and no stale verdict or recovery text', () => {
    const { window } = loadPage({ status: {} });
    select(window, 'hardware_system_test');
    window.PreRunCampaign.renderStatus({
        purpose: 'hardware_system_test', state: 'ended', campaign_id: 'd7f01eb9aa55cc33',
        run_count: 6, completed_runs: 3, run_label: 'Run 4 of 6',
        last_boundary_verdict: { passed: false }, human_pause_reason: 'The last boundary contact scan failed.',
        pair_recovery: { phase: 'recovered', offered: false, post_recovery: { superseded_generation: 1, active_generation: 2 } },
    });
    assert.equal($(window, 'preRunCampaignProgress').textContent, 'Campaign ended; 3 of 6 Runs recorded.');
    assert.equal($(window, 'preRunCampaignVerdict').hidden, true);
    assert.equal($(window, 'preRunCampaignVerdict').textContent, '');
    assert.equal($(window, 'preRunPairRecovery').hidden, true);
});

test('(a) a complete campaign says so in one line; a running one still shows its Run and verdict', () => {
    const { window } = loadPage({ status: {} });
    select(window, 'hardware_system_test');
    window.PreRunCampaign.renderStatus({ purpose: 'hardware_system_test', state: 'complete', run_count: 6, completed_runs: 6, last_boundary_verdict: { passed: true } });
    assert.equal($(window, 'preRunCampaignProgress').textContent, 'Campaign complete; 6 of 6 Runs recorded.');
    assert.equal($(window, 'preRunCampaignVerdict').hidden, true);
    window.PreRunCampaign.renderStatus(RUNNING);
    assert.match($(window, 'preRunCampaignProgress').textContent, /^Run 3 of 6 \(running\) · campaign d7f01eb9$/);
    assert.equal($(window, 'preRunCampaignVerdict').hidden, false);
    assert.match($(window, 'preRunCampaignVerdict').textContent, /passed/);
});

// ------------------------------------------------------------------ (b)
test('(b) a recovered pair with unknown generations never prints undefined or null', () => {
    const { window } = loadPage({ status: {} });
    const view = window.PreRunCampaign.pairRecoveryView({
        state: 'paused',
        pair_recovery: { phase: 'recovered', offered: false, affected_attempts: [], post_recovery: {} },
    });
    assert.equal(view.show, true);
    assert.doesNotMatch(view.superseded, /undefined|null/);
    assert.match(view.superseded, /^The failed pair is superseded: it is kept in the records, not deleted\. Use Resume to record both Runs again\.$/);
    const known = window.PreRunCampaign.pairRecoveryView({
        state: 'paused',
        pair_recovery: { phase: 'recovered', offered: false, affected_attempts: [], post_recovery: { superseded_generation: 1, active_generation: 2 } },
    });
    assert.match(known.superseded, /The failed pair \(generation 1\) is superseded.*again as generation 2\./);
});

// ------------------------------------------------------------------ (c)
test('(c) Start is labelled by state and disabled while running, stopping or paused', () => {
    const { window } = loadPage({ status: {} });
    select(window, 'hardware_system_test');
    const start = $(window, 'preRunGoToStart');
    const note = $(window, 'preRunGoToStartLockNote');
    assert.equal(start.textContent, 'Start a NEW collection');
    for (const [state, label] of [['running', 'Collection in progress'], ['stopping', 'Collection in progress'], ['paused', 'Paused: use Resume']]) {
        window.PreRunCampaign.renderStatus({ ...RUNNING, state });
        assert.equal(start.textContent, label, state);
        assert.equal(start.disabled, true, state);
        assert.equal(start.dataset.campaignLocked, 'true', state);
        assert.equal(note.hidden, false, state);
        assert.doesNotMatch(start.textContent, /^Start collection$/);
    }
    assert.match(note.textContent, /continues only through Resume/); // Phase 7 step (a) (old -> successor): /Re-arm and resume/
    for (const state of ['idle', 'ended', 'complete']) {
        window.PreRunCampaign.renderStatus({ ...RUNNING, state });
        assert.equal(start.textContent, 'Start a NEW collection', state);
        assert.equal(start.disabled, false, state);
        assert.equal(start.dataset.campaignLocked, undefined, state);
        assert.equal(note.hidden, true, state);
    }
});

test('(c) the Preparation gate never re-enables a Start the campaign has locked; the Start row never says Available then', () => {
    assert.match(sharedStateSource, /node\.dataset\.requiresPrerun === 'gate-only' && !node\.dataset\.campaignLocked\) node\.disabled = false/);
    // P24 (U-04): "Available" also needs the server's gate to say Pre-run is complete.
    // B phase 7b (old -> successor): 'Available' -> START_AVAILABLE_TEXT ("Available: the pre-run checks run when you press Start.").
    assert.match(checklistSource, /campaignLocked \? 'Not available while a campaign is running or paused\.'\s*: \(gateOpen \? START_AVAILABLE_TEXT : \(gate === false \? 'Not available: Preparation is not complete\.'/);
    assert.match(checklistSource, /const START_AVAILABLE_TEXT = 'Available: /);
    // B phase 7b (old -> successor): mirrorArmBanner() -> renderStartRow() (no Armed banner).
    assert.match(checklistSource, /addEventListener\('campaign-status-updated', \(\) => renderStartRow\(\)\)/);
    assert.match(html, /id="preRunGoToStart"[^>]*>Start a NEW collection<\/button>/);
});

test('(c) the placement block offers Re-arm and resume, never Start, for a paused campaign', () => {
    const dom = new JSDOM(html, { runScripts: 'outside-only', url: 'http://localhost/' });
    openWindows.push(dom.window);
    dom.window.fetch = async () => ({ ok: false, json: async () => ({}) });
    dom.window.eval(placementSource);
    const { statusText } = dom.window.RunPagePlacementConfirmation;
    for (const campaign_state of ['paused', 'interrupted', 'restart_recovery']) {
        const text = statusText({ applicable: true, statement: 's', campaign_state, confirmed_for_next_start: false, last_confirmation: null });
        assert.match(text, /Resume is locked until you confirm/, campaign_state);
        assert.doesNotMatch(text, /Start/, campaign_state);
    }
    const idle = statusText({ applicable: true, statement: 's', campaign_state: 'idle', confirmed_for_next_start: false, last_confirmation: null });
    assert.match(idle, /Start a NEW collection is locked until you confirm/);
});

// ------------------------------------------------------------------ (d)
test('(d) the run-count box shows the campaign\'s own count and is locked while it is active', () => {
    const { window } = loadPage({ status: {} });
    select(window, 'hardware_system_test');
    const input = $(window, 'preRunCampaignRunCount');
    const note = $(window, 'preRunCampaignRunCountNote');
    assert.equal(input.value, '24'); // the page default before any status
    for (const state of ['running', 'stopping', 'paused']) {
        window.PreRunCampaign.renderStatus({ ...RUNNING, state });
        assert.equal(input.value, '6', state);
        assert.equal(input.disabled, true, state);
        assert.equal(note.hidden, false, state);
        assert.equal(note.textContent, 'Fixed for this campaign.', state);
    }
    window.PreRunCampaign.renderStatus({ ...RUNNING, state: 'ended' });
    assert.equal(input.disabled, false);
    assert.equal(note.hidden, true);
    select(window, 'main');
    assert.equal(input.value, '24');
    assert.equal(input.disabled, true);
});

// ------------------------------------------------------------------ (e) Stop
test('(e) Stop re-reads the server, names the campaign and Run, and sends the campaign id', async () => {
    const server = { status: RUNNING };
    const { window, calls } = loadPage(server);
    select(window, 'hardware_system_test');
    window.PreRunCampaign.renderStatus(RUNNING);
    server.replies = { '/api/campaign/stop-run': { status: 200, body: { ...RUNNING, state: 'stopping' } } };
    await window.PreRunCampaign.stopCampaign();
    assert.equal(server.dialogs.length, 1);
    assert.ok(server.dialogs[0].startsWith('Stop Run 3 of 6 of campaign d7f01eb9?\n\nThis stops the Run in progress right away. The campaign then PAUSES; it does not end.'), server.dialogs[0]);
    const sent = posts(calls);
    assert.equal(sent.length, 1);
    assert.equal(sent[0].url, '/api/campaign/stop-run');
    assert.deepEqual(sent[0].body, { campaign_id: 'd7f01eb9aa55cc33' });
    // The status was read BEFORE the question and again after it, before the POST.
    const order = calls.map(c => `${c.method} ${c.url.split('?')[0]}`);
    assert.deepEqual(order, ['GET /api/campaign/status', 'GET /api/campaign/status', 'POST /api/campaign/stop-run']);
});

test('(e) a page still showing an earlier campaign cannot stop the current one: nothing is sent, the page updates', async () => {
    const current = { ...RUNNING, campaign_id: 'feedbeef00112233', run_label: 'Run 1 of 2', run_count: 2 };
    const server = { status: current };
    const { window, calls } = loadPage(server);
    select(window, 'hardware_system_test');
    window.PreRunCampaign.renderStatus(RUNNING); // the page is frozen on the earlier campaign
    await window.PreRunCampaign.stopCampaign();
    assert.equal((server.dialogs || []).length, 0, 'no Stop question for a campaign the page did not show');
    assert.equal(posts(calls).length, 0);
    assert.match($(window, 'campaignBarMessage').textContent, /Nothing was stopped/);
    assert.match($(window, 'preRunCampaignProgress').textContent, /Run 1 of 2 .*campaign feedbeef/);
});

test('(e) Stop refuses when the campaign is no longer running, or moved to another Run while the question was open', async () => {
    const paused = { ...RUNNING, state: 'paused' };
    let ctx = loadPage({ status: paused });
    select(ctx.window, 'hardware_system_test');
    ctx.window.PreRunCampaign.renderStatus(RUNNING);
    await ctx.window.PreRunCampaign.stopCampaign();
    assert.equal(posts(ctx.calls).length, 0);

    const server = { statusQueue: [RUNNING, { ...RUNNING, run_label: 'Run 4 of 6', current_run: 4, completed_runs: 3 }], status: RUNNING };
    ctx = loadPage(server);
    select(ctx.window, 'hardware_system_test');
    ctx.window.PreRunCampaign.renderStatus(RUNNING);
    await ctx.window.PreRunCampaign.stopCampaign();
    assert.equal(server.dialogs.length, 1);
    assert.equal(posts(ctx.calls).length, 0);
    assert.match($(ctx.window, 'campaignBarMessage').textContent, /another Run while the question was open\. Nothing was stopped/);

    // Fix round (ui F1): a status that cannot be read never blocks Stop; see
    // tests/test_p9_fixround_frontend.js for the question it then asks.
});

test('(e) the server\'s own refusal (409, campaign changed) is shown and the panel re-reads the status', async () => {
    const server = { status: RUNNING };
    const { window, calls } = loadPage(server);
    select(window, 'hardware_system_test');
    window.PreRunCampaign.renderStatus(RUNNING);
    server.replies = { '/api/campaign/stop-run': { status: 409, body: { reason_code: 'campaign_changed_since_page_loaded', error: 'Nothing was stopped. Reload the page.' } } };
    await window.PreRunCampaign.stopCampaign();
    assert.match($(window, 'campaignBarMessage').textContent, /Nothing was stopped/);
    assert.equal(calls.filter(c => c.url.startsWith('/api/campaign/status')).length, 3);
});

// ------------------------------------------------------------------ (e) Start
test('(e) Start re-reads the server and sends the shown campaign\'s id', async () => {
    const ended = { purpose: 'hardware_system_test', state: 'ended', campaign_id: 'd7f01eb9aa55cc33', run_count: 6, completed_runs: 6 };
    const server = { status: ended };
    const { window, calls } = loadPage(server);
    select(window, 'hardware_system_test');
    window.PreRunCampaign.renderStatus(ended);
    $(window, 'preRunCampaignRunCount').value = '4';
    server.replies = { '/api/campaign/start': { status: 200, body: { ...RUNNING, run_count: 4, campaign_id: 'cccc0000dddd1111' } } };
    await window.PreRunCampaign.startCampaign();
    const sent = posts(calls);
    assert.equal(sent.length, 1);
    assert.deepEqual(sent[0].body, { purpose: 'hardware_system_test', run_count: 4, campaign_id: 'd7f01eb9aa55cc33' });
    assert.equal(calls[0].url, '/api/campaign/status?purpose=hardware_system_test');
});

test('(e) a page showing an earlier campaign cannot start: nothing is sent, the page updates', async () => {
    const shown = { purpose: 'hardware_system_test', state: 'ended', campaign_id: 'd7f01eb9aa55cc33', run_count: 6, completed_runs: 6 };
    const now = { ...shown, campaign_id: 'feedbeef00112233', run_count: 2, completed_runs: 2 };
    const { window, calls } = loadPage({ status: now });
    select(window, 'hardware_system_test');
    window.PreRunCampaign.renderStatus(shown);
    await window.PreRunCampaign.startCampaign();
    assert.equal(posts(calls).length, 0);
    assert.match($(window, 'preRunCampaignMessage').textContent, /Nothing was started/);
    assert.equal($(window, 'preRunCampaignProgress').textContent, 'Campaign ended; 2 of 2 Runs recorded.');
});

test('(e) Start sends nothing while the server says a campaign is running or paused, or when the status cannot be read', async () => {
    for (const state of ['running', 'paused']) {
        const { window, calls } = loadPage({ status: { ...RUNNING, state } });
        select(window, 'hardware_system_test');
        await window.PreRunCampaign.startCampaign();
        assert.equal(posts(calls).length, 0, state);
        assert.equal($(window, 'preRunGoToStart').disabled, true, state);
    }
    const { window, calls } = loadPage({ status: null });
    select(window, 'hardware_system_test');
    await window.PreRunCampaign.startCampaign();
    assert.equal(posts(calls).length, 0);
    assert.match($(window, 'preRunCampaignMessage').textContent, /could not read the campaign status.*nothing was started/);
});

// ------------------------------------------------------------------ (e) freshness
test('(e) the panel says when it last heard from the server, and marks itself out of date after about 15 s', () => {
    const { window } = loadPage({ status: RUNNING });
    let t = new window.Date(2026, 10, 10, 14, 3, 22).getTime();
    window.Date.now = () => t;
    select(window, 'hardware_system_test');
    const line = $(window, 'preRunCampaignUpdated');
    assert.equal(line.hidden, true, 'nothing to say before the first status');
    window.PreRunCampaign.renderStatus(RUNNING);
    assert.equal(line.hidden, false);
    assert.equal(line.textContent, 'Status last updated 14:03:22.');
    assert.equal(line.dataset.stale, undefined);
    t += 10_000;
    window.PreRunCampaign.renderFreshness();
    assert.equal(line.dataset.stale, undefined);
    t += 6_000;
    window.PreRunCampaign.renderFreshness();
    assert.equal(line.dataset.stale, 'true');
    assert.equal($(window, 'preRunCampaignControls').dataset.stale, 'true');
    assert.match(line.textContent, /^Status last updated 14:03:22\. That is more than 15 seconds ago/);
    window.PreRunCampaign.renderStatus(RUNNING);
    assert.equal(line.dataset.stale, undefined);
    assert.equal($(window, 'preRunCampaignControls').dataset.stale, undefined);
});

test('operator-facing wording added here carries no ticket ids, decision numbers or file names', () => {
    const { window } = loadPage({ status: {} });
    const P = window.PreRunCampaign;
    const texts = [
        P.finishedText({ state: 'ended', run_count: 6, completed_runs: 3 }),
        P.stopConfirmText(RUNNING),
        ...['running', 'paused', 'idle'].map(state => P.startButtonView({ state }).note),
        ...['running', 'paused', 'idle'].map(state => P.startButtonView({ state }).label),
    ];
    for (const text of texts) {
        assert.doesNotMatch(text, /\b[DT]-\d+|\.js\b|\.py\b|reason_code|campaign_id/, text);
    }
});

// ------------------------------------------------------------------ (g)
test('(g) the preview overlays say the state is the INTENDED one ("intended: WHITE"), no behaviour change', () => {
    const protocolsJs = fs.readFileSync(path.join(root, 'modules', 'features', 'protocols.js'), 'utf8');
    const aliasingJs = fs.readFileSync(path.join(root, 'modules', 'features', 'aliasing.js'), 'utf8');
    const dom = new JSDOM('<!doctype html><body></body>', { runScripts: 'outside-only' });
    openWindows.push(dom.window);
    const pick = name => {
        const start = protocolsJs.indexOf(`function ${name}(`);
        return protocolsJs.slice(start, protocolsJs.indexOf('\n}\n', start) + 3);
    };
    dom.window.eval([pick('stateFromColor'), pick('normalizeVisualLabel'), pick('intendedVisualLabel')].join('\n'));
    assert.equal(dom.window.intendedVisualLabel('white'), 'intended: WHITE');
    assert.equal(dom.window.intendedVisualLabel('#ffffff'), 'intended: WHITE');
    assert.equal(dom.window.intendedVisualLabel(''), '--');
    assert.match(aliasingJs, /setText\('experimentPreviewState', intendedVisualLabel\(visualState\)\)/);
    assert.match(protocolsJs, /setText\('questPreviewCondition', intendedVisualLabel\(questPreviewConditionState\)\)/);
});

// ------------------------------------------------------------------ (j)
test('(j) the Refresh H1 caption is short and live; the full explanation sits behind an (i) with an accessible name', () => {
    const fft = require('../static/eeg_fft.js');
    const ok = {
        status: 'ok', rule: 'first_safe_control', currentRateHz: 90, currentFoldHz: 35, rateHz: 120, contrastFoldHz: 5,
        previousRateHz: 80,
    };
    assert.equal(fft.refreshContrastCaptionText(ok), 'Now 90 Hz → 35 Hz (red) · contrast 120 Hz → 5 Hz (green, dashed; same live window)');
    // Numbers are the live values, never fixed text.
    const other = { ...ok, currentRateHz: 80, currentFoldHz: 45, rateHz: 72, contrastFoldHz: 53 };
    assert.equal(fft.refreshContrastCaptionText(other), 'Now 80 Hz → 45 Hz (red) · contrast 72 Hz → 53 Hz (green, dashed; same live window)');
    // The full text (still available) is unchanged and is what the (i) shows.
    assert.match(fft.refreshContrastLegendText(ok), /80 Hz, is not a safe contrast for 90 Hz/);
    // Not-shown / waiting lines are already short: caption = legend.
    assert.equal(fft.refreshContrastCaptionText({ status: 'waiting' }), fft.refreshContrastLegendText({ status: 'waiting' }));
    assert.match(html, /<details class="experiment-polar-compare-info" id="experimentPolarRefreshCompareInfo">\s*<summary aria-label="Explain the red and green traces">/);
    assert.match(html, /id="experimentPolarRefreshCompareDetail"/);
    const eegStreamJs = fs.readFileSync(path.join(root, 'modules', 'features', 'eeg_stream.js'), 'utf8');
    assert.match(eegStreamJs, /setExperimentRefreshCompareNote\(caption, note\)/);
    assert.match(eegStreamJs, /refreshContrastCaptionText\(contrast/);
    const fftSource = fs.readFileSync(path.join(root, 'eeg_fft.js'), 'utf8');
    const fn = fftSource.slice(fftSource.indexOf('function refreshContrastCaptionText('), fftSource.indexOf('function spectrogramFilterViewText('));
    assert.doesNotMatch(fn, /\b(90|35|120)\b/, 'no hard-coded rates in the caption');
});
