// End on a paused Main collection (human researcher, 2026-11-15): End ends the
// collection as FINISHED behind a confirm step; accepted Runs are kept and the
// ended collection cannot be resumed or started again. Against the real
// static/index.html and static/modules/features/pre_run_campaign.js in jsdom.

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

const PAUSED_MAIN = {
    purpose: 'main', state: 'paused_by_gate', campaign_id: 'main-collection-abc123',
    run_count: 24, completed_runs: 7, accepted_runs: 6, run_label: 'Run 8 of 24',
    pause_reason_code: 'operational_qc_failed', human_pause_reason: 'QC failed.',
    end_signer: { name: 'Ada Lovelace', signature_id: 'sig-7' },
};
const ENDED_MAIN = {
    ...PAUSED_MAIN, state: 'collection_ended', pause_reason_code: null, human_pause_reason: null,
    collection_ended: { accepted_count: 6, ended_by: 'campaign_operator' },
};

function loadPage({ confirmAnswer = true, endReply = ENDED_MAIN } = {}) {
    const dom = new JSDOM(html, { runScripts: 'outside-only', url: 'http://localhost/' });
    const { window } = dom;
    openWindows.push(window);
    const calls = [];
    const dialogs = [];
    window.fetch = async (url, options) => {
        calls.push({ url, method: (options && options.method) || 'GET', body: options && options.body });
        if (String(url).startsWith('/api/campaign/status')) {
            return { ok: true, status: 200, json: async () => PAUSED_MAIN };
        }
        if (url === '/api/campaign/end') return { ok: true, status: 200, json: async () => endReply };
        return { ok: true, status: 200, json: async () => ({}) };
    };
    window.confirm = (text) => { dialogs.push(text); return confirmAnswer; };
    window.eval(moduleSource);
    window.__preRunSelectedPurpose = 'main';
    window.PreRunCampaign.syncControls();
    return { window, calls, dialogs };
}

test('a paused Main collection offers End campaign (no longer greyed out)', () => {
    const { window } = loadPage();
    window.PreRunCampaign.renderStatus(PAUSED_MAIN);
    const end = window.document.getElementById('preRunCampaignEnd');
    assert.equal(end.hidden, false);
    assert.equal(end.disabled, false);
});

// D-156 (Option 1): End asks "End as <signer>? Press only if you are <signer>." with the signer the
// server names; there is no typed name box.
test('End asks one question naming the signer and the accepted count; Cancel sends nothing', async () => {
    const { window, calls, dialogs } = loadPage({ confirmAnswer: false });
    window.PreRunCampaign.renderStatus(PAUSED_MAIN);
    await window.PreRunCampaign.endCampaign();
    assert.equal(dialogs.length, 1);
    assert.equal(dialogs[0].split('\n')[0], 'End as Ada Lovelace? Press only if you are Ada Lovelace.');
    assert.match(dialogs[0], /6 of 24 Runs accepted/);
    assert.match(dialogs[0], /kept/);
    assert.match(dialogs[0], /cannot be resumed/);
    assert.doesNotMatch(dialogs[0], /\bD-\d+|api\/|_|undefined|null|POST|HTTP/);
    assert.equal(calls.filter(c => c.url === '/api/campaign/end').length, 0);
});

test('OK sends End with confirm, confirmed_in_end_dialog, the signature id and the campaign id, then shows the finished text', async () => {
    const { window, calls } = loadPage();
    window.PreRunCampaign.renderStatus(PAUSED_MAIN);
    await window.PreRunCampaign.endCampaign();
    const posts = calls.filter(c => c.url === '/api/campaign/end');
    assert.equal(posts.length, 1);
    const body = JSON.parse(posts[0].body);
    assert.equal(body.confirm, true);
    assert.equal(body.confirmed_in_end_dialog, true);
    assert.equal(body.signature_id, 'sig-7');
    assert.equal(body.campaign_id, 'main-collection-abc123');
    assert.equal('operator_identity' in body, false);
    assert.equal(window.document.getElementById('preRunCampaignProgress').textContent,
        'Main collection ended: finished with 6 of 24 Runs accepted.');
    assert.equal(window.document.getElementById('preRunCampaignEnd').hidden, true);
});

test('an ended Main collection locks Start with a plain reason and is not active', () => {
    const { window } = loadPage();
    window.PreRunCampaign.renderStatus(ENDED_MAIN);
    assert.equal(window.PreRunCampaign.isFinishedState(ENDED_MAIN), true);
    assert.equal(window.PreRunCampaign.isActiveCampaign(ENDED_MAIN), false);
    assert.equal(window.PreRunCampaign.isPausedState(ENDED_MAIN), false);
    const view = window.PreRunCampaign.startButtonView(ENDED_MAIN);
    assert.equal(view.locked, true);
    assert.match(view.note, /cannot be resumed or started again/);
    assert.equal(window.PreRunCampaign.finishedText(ENDED_MAIN), 'Main collection ended: finished with 6 of 24 Runs accepted.');
});

test('technical-validation End is unchanged: its own wording and no confirm field', async () => {
    const pausedTv = { purpose: 'hardware_system_test', state: 'paused', campaign_id: 'tv-1', run_count: 4, completed_runs: 2 };
    const { window, calls, dialogs } = loadPage({ endReply: { ...pausedTv, state: 'ended' } });
    window.__preRunSelectedPurpose = 'hardware_system_test';
    window.fetch = async (url, options) => {
        calls.push({ url, method: (options && options.method) || 'GET', body: options && options.body });
        if (String(url).startsWith('/api/campaign/status')) return { ok: true, status: 200, json: async () => pausedTv };
        return { ok: true, status: 200, json: async () => ({ ...pausedTv, state: 'ended' }) };
    };
    window.PreRunCampaign.renderStatus(pausedTv);
    await window.PreRunCampaign.endCampaign();
    assert.match(dialogs[0], /^End this campaign\?/);
    const body = JSON.parse(calls.find(c => c.url === '/api/campaign/end').body);
    assert.equal('confirm' in body, false);
});

// D-70 kept (the human researcher, via PM 6903093879, 2026-11-15): a paused campaign
// resumes on the same hardware; the paused panel says so (TV and Main).
const SAME_HARDWARE_NOTE = 'Resume with the same EEG board and VR headset as the campaign started with.';

test('a paused campaign (TV and Main) shows the same-hardware note; a running or ended one does not', () => {
    const { window } = loadPage();
    const P = window.PreRunCampaign;
    const pausedTv = { purpose: 'hardware_system_test', state: 'paused', campaign_id: 'tv-1', run_count: 4, completed_runs: 2 };
    for (const status of [pausedTv, PAUSED_MAIN]) {
        assert.ok(P.startButtonView(status).note.includes(SAME_HARDWARE_NOTE), status.purpose);
        P.renderStatus(status);
        const note = window.document.getElementById('preRunGoToStartLockNote');
        assert.equal(note.hidden, false);
        assert.ok(note.textContent.includes(SAME_HARDWARE_NOTE), note.textContent);
    }
    assert.ok(!P.startButtonView({ ...pausedTv, state: 'running' }).note.includes(SAME_HARDWARE_NOTE));
    assert.ok(!P.startButtonView(ENDED_MAIN).note.includes(SAME_HARDWARE_NOTE));
});

// D-156 (Option 1): no typed name box on the page; no signer from the server means no End.
test('there is no Operator box for End, for Main or technical validation', () => {
    const { window } = loadPage();
    window.PreRunCampaign.renderStatus(PAUSED_MAIN);
    assert.equal(window.document.getElementById('preRunCampaignEndOperator'), null);
    assert.equal(window.document.getElementById('preRunCampaignEndOperatorRow'), null);
});

test('technical-validation End still sends no operator field', async () => {
    const pausedTv = { purpose: 'hardware_system_test', state: 'paused', campaign_id: 'tv-1', run_count: 4, completed_runs: 2 };
    const { window, calls } = loadPage();
    window.__preRunSelectedPurpose = 'hardware_system_test';
    window.fetch = async (url, options) => {
        calls.push({ url, method: (options && options.method) || 'GET', body: options && options.body });
        if (String(url).startsWith('/api/campaign/status')) return { ok: true, status: 200, json: async () => pausedTv };
        return { ok: true, status: 200, json: async () => ({ ...pausedTv, state: 'ended' }) };
    };
    window.PreRunCampaign.renderStatus(pausedTv);
    await window.PreRunCampaign.endCampaign();
    const body = JSON.parse(calls.find(c => c.url === '/api/campaign/end').body);
    assert.equal('operator_identity' in body, false);
});
