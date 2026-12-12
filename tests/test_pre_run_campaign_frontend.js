// Round-33 item 1b UI proof: the Pre-run run-count field and the hidden
// speed selector, against the real static/index.html and
// static/modules/features/pre_run_campaign.js in jsdom.

const { test, after } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { JSDOM } = require('jsdom');

const root = path.join(__dirname, '..', 'static');
const html = fs.readFileSync(path.join(root, 'index.html'), 'utf8');
const moduleSource = fs.readFileSync(path.join(root, 'modules', 'features', 'pre_run_campaign.js'), 'utf8');

const openWindows = [];
after(() => openWindows.forEach(w => w.close()));

function loadPage(fetchImpl) {
    const dom = new JSDOM(html, { runScripts: 'outside-only', url: 'http://localhost/' });
    const { window } = dom;
    openWindows.push(window);
    window.fetch = fetchImpl || (async () => ({ ok: true, json: async () => ({}) }));
    window.confirm = () => true;
    window.eval(moduleSource);
    return window;
}

function selectPurpose(window, purpose) {
    window.__preRunSelectedPurpose = purpose;
    window.PreRunCampaign.syncControls();
}

test('run-count field is shown and locked at 24 for main', () => {
    const window = loadPage();
    selectPurpose(window, 'main');
    const box = window.document.getElementById('preRunCampaignControls');
    const input = window.document.getElementById('preRunCampaignRunCount');
    assert.equal(box.hidden, false);
    assert.equal(input.value, '24');
    assert.equal(input.disabled, true);
});

test('run-count field is editable 2..24 (even) for hardware_system_test', () => {
    const window = loadPage();
    selectPurpose(window, 'hardware_system_test');
    const input = window.document.getElementById('preRunCampaignRunCount');
    assert.equal(window.document.getElementById('preRunCampaignControls').hidden, false);
    assert.equal(input.disabled, false);
    assert.equal(input.min, '2');
    assert.equal(input.step, '2');
    assert.equal(input.max, '24');
});

test('rehearsal shows no campaign controls', () => {
    const window = loadPage();
    selectPurpose(window, 'rehearsal');
    assert.equal(window.document.getElementById('preRunCampaignControls').hidden, true);
});

test('run count validation: even numbers 2..24 only; main fixed at 24', () => {
    const window = loadPage();
    const { parseRunCount } = window.PreRunCampaign;
    for (const good of ['2', '12', '24', ' 8 ']) {
        assert.equal(parseRunCount('hardware_system_test', good).ok, true, good);
    }
    for (const bad of ['0', '1', '3', '7', '25', '26', '-1', '2.5', '', 'abc', '1e1']) {
        assert.equal(parseRunCount('hardware_system_test', bad).ok, false, bad);
    }
    const mainCount = parseRunCount('main', '3');
    assert.equal(mainCount.ok, true);
    assert.equal(mainCount.value, 24);
});

test('Start posts once with the run count and shows Run n of N', async () => {
    const calls = [];
    const window = loadPage(async (url, options) => {
        // P9: Start re-reads the campaign status first (no campaign yet here).
        if (String(url).startsWith('/api/campaign/status')) return { ok: true, status: 200, json: async () => ({ state: 'idle', campaign_id: null }) };
        calls.push({ url, body: options && JSON.parse(options.body) });
        return {
            ok: true,
            status: 200,
            json: async () => ({
                state: 'running', run_label: 'Run 1 of 4',
                last_boundary_verdict: { passed: true },
            }),
        };
    });
    selectPurpose(window, 'hardware_system_test');
    window.document.getElementById('preRunCampaignRunCount').value = '4';
    await window.PreRunCampaign.startCampaign();
    assert.equal(calls.length, 1);
    assert.equal(calls[0].url, '/api/campaign/start');
    assert.equal(calls[0].body.purpose, 'hardware_system_test');
    assert.equal(calls[0].body.run_count, 4);
    assert.equal(calls[0].body.campaign_id, null);
    assert.match(window.document.getElementById('preRunCampaignProgress').textContent, /Run 1 of 4/);
    assert.match(window.document.getElementById('preRunCampaignVerdict').textContent, /passed/);
});

test('an invalid count posts nothing and says why', async () => {
    let posted = 0;
    const window = loadPage(async (url, options) => {
        if (options && options.method === 'POST') posted += 1;
        return { ok: true, json: async () => ({ state: 'idle' }) };
    });
    selectPurpose(window, 'hardware_system_test');
    window.document.getElementById('preRunCampaignRunCount').value = '25';
    await window.PreRunCampaign.startCampaign();
    assert.equal(posted, 0);
    assert.match(window.document.getElementById('preRunCampaignMessage').textContent, /2 to 24/);
});

test('an odd count posts nothing and says it is odd, with the two even neighbours', async () => {
    let posted = 0;
    const window = loadPage(async (url, options) => {
        if (options && options.method === 'POST') posted += 1;
        return { ok: true, json: async () => ({ state: 'idle' }) };
    });
    selectPurpose(window, 'hardware_system_test');
    for (const odd of ['3', '13']) {
        window.document.getElementById('preRunCampaignRunCount').value = odd;
        await window.PreRunCampaign.startCampaign();
        const text = window.document.getElementById('preRunCampaignMessage').textContent;
        assert.match(text, /even number of Runs/);
        assert.match(text, new RegExp(`${odd} is odd`));
    }
    assert.equal(posted, 0);
});

test('a paused campaign shows End campaign (no Resume button); End posts once after confirming, Cancel posts nothing', async () => {
    const calls = [];
    const window = loadPage(async (url, options) => {
        // P9 fix round: End re-reads the status first (the same paused campaign here).
        if (String(url).startsWith('/api/campaign/status')) {
            return { ok: true, status: 200, json: async () => ({ purpose: 'hardware_system_test', state: 'paused', run_label: 'Run 2 of 3', completed_runs: 1, run_count: 3 }) };
        }
        calls.push({ url, body: options && JSON.parse(options.body) });
        return { ok: true, status: 200, json: async () => ({ state: 'ended', run_label: 'Run 2 of 3' }) };
    });
    selectPurpose(window, 'hardware_system_test');
    window.PreRunCampaign.renderStatus({
        purpose: 'hardware_system_test', state: 'paused', run_label: 'Run 2 of 3', completed_runs: 1, run_count: 3,
        last_boundary_verdict: { passed: false },
        human_pause_reason: 'The last boundary contact scan failed.',
    });
    assert.equal(window.document.getElementById('preRunCampaignResume'), null);
    assert.equal(window.document.getElementById('preRunCampaignEnd').hidden, false);
    assert.equal(window.document.getElementById('preRunCampaignStop').hidden, true);
    assert.match(window.document.getElementById('preRunCampaignVerdict').textContent, /FAILED/);
    let asked = '';
    window.confirm = m => { asked = m; return false; };
    await window.PreRunCampaign.endCampaign();
    assert.equal(calls.length, 0);
    assert.match(asked, /cannot be resumed/);
    assert.match(asked, /already completed are kept/);
    window.confirm = () => true;
    await window.PreRunCampaign.endCampaign();
    assert.deepEqual(calls.map(c => c.url), ['/api/campaign/end']);
    assert.equal(window.document.getElementById('preRunCampaignEnd').hidden, true);
});

test('Re-arm blocked text comes from the server refusal; confirmation names the next Run', () => {
    const window = loadPage();
    selectPurpose(window, 'hardware_system_test');
    const status = { state: 'paused', run_label: 'Run 6 of 24', completed_runs: 5, run_count: 24,
        rearm_resume_available: false, rearm_resume_refusal: 'The headset is not connected.' };
    assert.equal(window.PreRunCampaign.rearmBlockedText(status), 'The headset is not connected.');
    assert.equal(window.PreRunCampaign.rearmBlockedText({ ...status, rearm_resume_available: true, rearm_resume_refusal: null }), '');
    const text = window.PreRunCampaign.rearmConfirmText(status);
    assert.match(text, /continues at Run 6 of 24/);
    assert.match(text, /Every pre-run check will run again/);
    assert.match(text, /already completed are kept/);
});

test('Resume confirmation names the pair being recorded again, not a Run that does not exist', () => {
    const window = loadPage();
    selectPurpose(window, 'hardware_system_test');
    const base = { state: 'paused', completed_runs: 6, run_count: 6, run_label: 'Run 6 of 6' };
    const pair = window.PreRunCampaign.rearmConfirmText({ ...base, rerecord_slots: [1, 2] });
    assert.match(pair, /continues by recording Runs 1-2 again/);
    assert.doesNotMatch(pair, /Run 7 of 6/);
    const single = window.PreRunCampaign.rearmConfirmText({ ...base, rerecord_slots: [6] });
    assert.match(single, /continues by recording Run 6 again/);
    const unordered = window.PreRunCampaign.rearmConfirmText({ ...base, rerecord_slots: [4, 3] });
    assert.match(unordered, /recording Runs 3-4 again/);
    // no re-record queued: unchanged wording
    assert.match(window.PreRunCampaign.rearmConfirmText({ ...base, completed_runs: 5, rerecord_slots: [] }), /continues at Run 6 of 6/);
    assert.match(window.PreRunCampaign.rearmConfirmText({ ...base, completed_runs: 5 }), /continues at Run 6 of 6/);
});

test('the speed selector exists only inside the rehearsal panel section', () => {
    const dom = new JSDOM(html);
    const { document } = dom.window;
    const rehearsal = document.getElementById('preRunRehearsalPanels');
    assert.ok(rehearsal, 'rehearsal panel section present');
    for (const id of ['syntheticSingleClock', 'syntheticCampaignClock']) {
        const select = document.getElementById(id);
        assert.ok(select, id);
        assert.ok(rehearsal.contains(select), `${id} must live inside #preRunRehearsalPanels`);
    }
    const start = document.getElementById('pre-run-step-start');
    const campaign = document.getElementById('preRunCampaignControls');
    assert.ok(start.contains(campaign));
    assert.equal(campaign.querySelectorAll('select').length, 0, 'no select (speed) in the campaign controls');
    assert.equal(start.querySelectorAll('select').length, 0, 'no speed select on the Start row');
});

test('the rehearsal section (the only holder of the speed selector) is hidden for main and system test', () => {
    const source = fs.readFileSync(path.join(root, 'modules', 'features', 'pre_run_rehearsal_panels.js'), 'utf8');
    assert.match(source, /const visible = purpose === 'rehearsal';/);
    assert.match(source, /section\.hidden = !visible;/);
    const dom = new JSDOM(html);
    assert.equal(dom.window.document.getElementById('preRunRehearsalPanels').hidden, true);
});

// Option 1 (pm302, status text once): no Main-only "accepted automatically" or "Next:" line;
// a stopped campaign shows the verdict and the reason once.
test('main status has no Main-only lines; when stopped, the verdict and the reason once', () => {
    const window = loadPage();
    selectPurpose(window, 'main');
    window.PreRunCampaign.renderStatus({
        purpose: 'main', state: 'running', run_label: 'Run 3 of 24',
        last_boundary_verdict: { passed: true },
    });
    const running = window.document.getElementById('preRunCampaignVerdict').textContent;
    assert.equal(running, 'Last boundary scan: passed.');
    assert.doesNotMatch(running, /accepted automatically|Accept Run and Advance/i);

    window.PreRunCampaign.renderStatus({
        purpose: 'main', state: 'paused_by_gate', run_label: 'Run 4 of 24',
        last_boundary_verdict: { passed: false },
        pause_reason_code: 'boundary_contact_blocked',
        human_pause_reason: 'The last boundary contact scan failed (channels CH03).',
        next_action: 'resolve_boundary_contact_scan_then_resume',
    });
    const stopped = window.document.getElementById('preRunCampaignVerdict').textContent;
    assert.match(stopped, /FAILED/);
    // SH1 (realign lane P): the reason is said once, in the pause explanation at Resume.
    assert.doesNotMatch(stopped, /channels CH03/);
    assert.doesNotMatch(stopped, /Next:/);
    assert.equal(window.document.getElementById('preRunCampaignEnd').hidden, false);
});

test('main failed_internal also shows the stop reason (no Main-only next line)', () => {
    const window = loadPage();
    selectPurpose(window, 'main');
    window.PreRunCampaign.renderStatus({
        purpose: 'main', state: 'failed_internal', run_label: 'Run 5 of 24',
        last_boundary_verdict: { passed: true },
        human_pause_reason: 'RuntimeError: unexpected problem.',
        next_action: 'continue_full_auto',
    });
    const text = window.document.getElementById('preRunCampaignVerdict').textContent;
    assert.match(text, /RuntimeError: unexpected problem/);
    assert.doesNotMatch(text, /Next:/);
    assert.doesNotMatch(text, /accepted automatically/i);
});

// B2 (2026-09-29 independent review, issue #2 comment 5881762883): a
// visible Stop control for ANY active campaign purpose -- not only Main's
// own Stop this Run now button in the safety dock, which is hidden for hardware_system_test.
test('Stop is visible and enabled while a hardware_system_test campaign is running', () => {
    const window = loadPage();
    selectPurpose(window, 'hardware_system_test');
    window.PreRunCampaign.renderStatus({
        purpose: 'hardware_system_test', state: 'running', run_label: 'Run 1 of 4',
        last_boundary_verdict: { passed: true },
    });
    const stop = window.document.getElementById('preRunCampaignStop');
    assert.equal(stop.hidden, false);
    assert.equal(stop.disabled, false);
});

test('Stop is hidden when idle/paused/complete, and shown-but-disabled while stopping', () => {
    const window = loadPage();
    selectPurpose(window, 'hardware_system_test');
    const stop = window.document.getElementById('preRunCampaignStop');

    window.PreRunCampaign.renderStatus({ purpose: 'hardware_system_test', state: 'idle' });
    assert.equal(stop.hidden, true);

    window.PreRunCampaign.renderStatus({ purpose: 'hardware_system_test', state: 'paused' });
    assert.equal(stop.hidden, true);

    window.PreRunCampaign.renderStatus({ purpose: 'hardware_system_test', state: 'complete' });
    assert.equal(stop.hidden, true);

    window.PreRunCampaign.renderStatus({ purpose: 'hardware_system_test', state: 'stopping' });
    assert.equal(stop.hidden, false);
    assert.equal(stop.disabled, true);
});

test('Stop this Run now (D-145) posts to the stop-run route and re-renders from its response', async () => {
    const calls = [];
    const window = loadPage(async (url, options) => {
        // P9: Stop re-reads the campaign status before the question and after it.
        if (String(url).startsWith('/api/campaign/status')) {
            return { ok: true, status: 200, json: async () => ({ purpose: 'hardware_system_test', state: 'running', run_label: 'Run 1 of 4' }) };
        }
        calls.push({ url, options, body: options && JSON.parse(options.body) });
        return { ok: true, status: 200, json: async () => ({ state: 'stopping', run_label: 'Run 1 of 4' }) };
    });
    selectPurpose(window, 'hardware_system_test');
    window.PreRunCampaign.renderStatus({ purpose: 'hardware_system_test', state: 'running', run_label: 'Run 1 of 4' });
    await window.PreRunCampaign.stopCampaign();
    assert.equal(calls.length, 1);
    assert.equal(calls[0].url, '/api/campaign/stop-run');
    assert.equal(calls[0].options.method, 'POST');
    assert.equal('reason' in calls[0].body, false); // D-145: the server names the stop itself
    // The abort route call is what actually stops it: the server's response
    // (state: 'stopping') is what re-renders the Stop control's own state.
    assert.equal(window.document.getElementById('preRunCampaignStop').disabled, true);
});

test('Stop asks for confirmation in plain language before posting, and posts nothing on cancel', async () => {
    let posted = 0;
    const window = loadPage(async (url, options) => {
        if (options && options.method === 'POST') posted += 1;
        return { ok: true, json: async () => ({ purpose: 'hardware_system_test', state: 'running' }) };
    });
    let confirmMessage = null;
    window.confirm = (message) => { confirmMessage = message; return false; };
    selectPurpose(window, 'hardware_system_test');
    window.PreRunCampaign.renderStatus({ purpose: 'hardware_system_test', state: 'running' });
    await window.PreRunCampaign.stopCampaign();
    assert.equal(posted, 0, 'a cancelled confirmation must not post the abort');
    assert.match(confirmMessage, /stop/i);
    assert.doesNotMatch(confirmMessage, /abort-current|POST|reason_code/i, 'wording must be plain, not jargon');
});

test('the campaign Stop button click is wired to stopCampaign', () => {
    const source = fs.readFileSync(path.join(root, 'modules', 'features', 'pre_run_campaign.js'), 'utf8');
    assert.match(source, /el\('preRunCampaignStop'\)\?\.addEventListener\('click', stopCampaign\)/);
});

test('non-main purposes do not claim automatic acceptance', () => {
    const window = loadPage();
    selectPurpose(window, 'hardware_system_test');
    window.PreRunCampaign.renderStatus({
        purpose: 'hardware_system_test', state: 'running', run_label: 'Run 1 of 4',
        last_boundary_verdict: { passed: true },
    });
    assert.doesNotMatch(window.document.getElementById('preRunCampaignVerdict').textContent, /automatically/i);
});

// Dead-ends plan item 11 (2026-11-15): while a campaign Run is running, the Run
// page's pre-run checks area shows ONE plain status line (Run, condition, next
// step) and no control. Phase 7 step (b) (old -> successor): the Arm, Resume-
// readiness, "Un-arm and reset" and "Go to Start" buttons and the armed banner are
// gone; the controls left are Resume and "End this campaign and start a new one",
// shown only for a paused campaign, and the line holds across a re-read of the
// session from the server.
const armSource = fs.readFileSync(path.join(root, 'modules', 'features', 'arm_control.js'), 'utf8');
const RUNNING = {
    purpose: 'hardware_system_test', state: 'running', run_count: 6, completed_runs: 2, current_run: 3,
    run_label: 'Run 3 of 6', pause_after_pair_requested: false,
};

function loadRunPage(routes) {
    const dom = new JSDOM(html.replace(/<script[\s\S]*?<\/script>/g, ''), { runScripts: 'outside-only', url: 'http://localhost/' });
    const { window } = dom;
    openWindows.push(window);
    window.fetch = async url => {
        const key = String(url).split('?')[0];
        const body = typeof routes[key] === 'function' ? routes[key]() : routes[key];
        return { ok: true, status: 200, json: async () => JSON.parse(JSON.stringify(body || {})) };
    };
    window.confirm = () => true;
    window.setInterval = () => 0;
    window.eval(armSource);
    window.eval(moduleSource);
    window.document.dispatchEvent(new window.Event('DOMContentLoaded'));
    return window;
}
const tick = () => new Promise(r => setTimeout(r, 20));

test('running campaign: Campaign page shows one status line and no control', async () => {
    const routes = {
        '/api/arm': { armed: true, manifest: {} },
        '/api/campaign/status': RUNNING,
        '/api/protocols/status': { conductor: { phase: 'condition_running', current_block: { index: 3 }, planned_blocks: 12 } },
    };
    const window = loadRunPage(routes);
    await tick();
    const $ = id => window.document.getElementById(id);
    for (const id of ['armResumeButton', 'armRestartButton', 'armGoToStart', 'armButton', 'armStatusBanner']) {
        assert.equal($(id), null, `#${id} is gone (phase 7 step (b))`);
    }

    selectPurpose(window, 'hardware_system_test');
    await window.PreRunCampaign.refreshStatus();
    await tick();
    const shown = () => ['armRearmResumeButton', 'armEndNewButton'].filter(id => !$(id).hidden);
    assert.deepEqual(shown(), []);
    const note = $('armCampaignPausedNote');
    assert.equal(note.hidden, false);
    assert.equal(note.textContent,
        'The campaign is running: Run 3 of 6, epoch 4 of 12. Nothing to press here. '
        + 'Next: Run 4 starts by itself when this Run ends (its pre-run checks run first). To pause when this pair ends, press "Pause after this pair" in the bar at the top of the page.');
    // ONE line: the pre-run checks result line is not shown beside it.
    assert.equal($('preRunChecksResult').hidden, true);

    // A later re-read of the session must not bring a control back.
    await window.refreshArmControl();
    assert.deepEqual(shown(), []);

    // Last Run, pause pending (D-145: after this pair, which is the last), contact scan phase.
    routes['/api/campaign/status'] = { ...RUNNING, current_run: 6, completed_runs: 5, run_label: 'Run 6 of 6', pause_after_pair_requested: true };
    routes['/api/protocols/status'] = { conductor: { phase: 'pre_impedance_running', current_block: null, planned_blocks: 12 } };
    await window.PreRunCampaign.refreshStatus();
    assert.equal(note.textContent,
        'The campaign is running: Run 6 of 6, checking electrode contact before the stimulus. Nothing to press here. '
        + 'Next: the campaign finishes when this pair ends.');

    // The campaign finishes: the running line goes; nothing is paused, so no Resume.
    routes['/api/campaign/status'] = { ...RUNNING, state: 'complete', completed_runs: 6, current_run: null };
    await window.PreRunCampaign.refreshStatus();
    assert.equal(note.hidden, true);
    assert.deepEqual(shown(), []);
});

test('F2: the close-campaign warning asks once, then re-sends Start with the confirmation; cancel sends nothing more', () => {
    assert.match(moduleSource, /reason_code === 'campaign_close_needs_confirmation'/);
    assert.match(moduleSource, /askConfirm\(closeCampaignConfirmText\(result\.data\)\)\) return startRefused\(START_CANCELLED_TEXT\)/);
    assert.match(moduleSource, /postJson\('\/api\/campaign\/start', \{ \.\.\.body, confirm_closes_campaign: true \}\)/);
    assert.ok(moduleSource.indexOf('closeCampaignConfirmText(result.data)') < moduleSource.indexOf('confirm_closes_campaign: true'));
});

test('F2 behavioural: Cancel on the close-campaign warning sends no second Start; Confirm re-sends the same body plus the confirmation', async () => {
    for (const confirmSecond of [false, true]) {
        const posts = [];
        const window = loadPage(async (url, options) => {
            if (String(url).startsWith('/api/campaign/status')) return { ok: true, status: 200, json: async () => ({ state: 'idle', campaign_id: null }) };
            posts.push({ url, body: JSON.parse(options.body) });
            if (posts.length === 1) {
                return { ok: false, status: 409, json: async () => ({
                    reason_code: 'campaign_close_needs_confirmation', campaign_id: 'aaaa1111bbbb', waiting_count: 3,
                    warning: 'Campaign aaaa1111bbbb still has 3 run(s) waiting for their SD card files. Starting a new campaign closes it: those files can no longer be attached.',
                    error: 'x',
                }) };
            }
            return { ok: true, status: 200, json: async () => ({ state: 'running', run_label: 'Run 1 of 4' }) };
        });
        let asked = 0;
        window.confirm = () => { asked += 1; return asked === 1 ? true : confirmSecond; };
        selectPurpose(window, 'hardware_system_test');
        window.document.getElementById('preRunCampaignRunCount').value = '4';
        await window.PreRunCampaign.startCampaign();
        assert.equal(asked, 2);
        assert.equal(posts[0].body.confirm_closes_campaign, undefined);
        if (confirmSecond) {
            assert.equal(posts.length, 2);
            assert.deepEqual(posts[1].body, { ...posts[0].body, confirm_closes_campaign: true });
        } else {
            assert.equal(posts.length, 1);
        }
    }
});
