// D-90 review R1 (UI part): a visible "Cancel automatic retry" control for a paused
// campaign with a pending automatic retry, against the real static/index.html and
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
    window.fetch = fetchImpl;
    window.confirm = () => true;
    window.eval(moduleSource);
    window.__preRunSelectedPurpose = 'main';
    window.PreRunCampaign.syncControls();
    return window;
}

const waiting = {
    purpose: 'main', state: 'paused', run_label: 'Run 3 of 24',
    human_pause_reason: 'The app will retry by itself in 60 seconds.',
    auto_retry_pending: { retry_number: 1 }, auto_retry_cancel_available: true,
};
const ids = w => ({
    btn: w.document.getElementById('preRunCampaignAutoRetryCancel'),
    // realign lane P: the button moved into the campaign bar, whose title says it is waiting.
    note: w.document.getElementById('campaignBarTitle'),
});

test('Cancel automatic retry is shown only while a retry is pending', () => {
    const window = loadPage(async () => ({ ok: true, status: 200, json: async () => ({}) }));
    const { btn } = ids(window);
    assert.ok(btn, 'button exists');
    assert.equal(btn.hidden, true);
    assert.equal(btn.textContent.trim(), 'Cancel automatic retry');
    window.PreRunCampaign.renderStatus(waiting);
    assert.equal(btn.hidden, false);
    assert.match(ids(window).note.textContent, /Waiting to retry/);
    window.PreRunCampaign.renderStatus({ ...waiting, auto_retry_pending: null, auto_retry_cancel_available: false });
    assert.equal(btn.hidden, true);
    window.PreRunCampaign.renderStatus({ purpose: 'main', state: 'running' });
    assert.equal(btn.hidden, true);
});

test('pressing it posts the cancel once, disables while in flight, hides after the cancel', async () => {
    const calls = [];
    let release;
    const gate = new Promise(r => { release = r; });
    const window = loadPage(async (url, options) => {
        calls.push({ url, method: options && options.method });
        await gate;
        return { ok: true, status: 200, json: async () => ({ ...waiting, auto_retry_pending: null, auto_retry_cancel_available: false, auto_retry_cancel: { cancelled: true, reason: 'cancelled' } }) };
    });
    window.PreRunCampaign.renderStatus(waiting);
    const { btn } = ids(window);
    const p = window.PreRunCampaign.cancelAutoRetry();
    assert.equal(btn.disabled, true);
    const second = window.PreRunCampaign.cancelAutoRetry();
    release();
    await Promise.all([p, second]);
    assert.equal(calls.length, 1);
    assert.equal(calls[0].url, '/api/campaign/auto-retry/cancel');
    assert.equal(calls[0].method, 'POST');
    assert.equal(btn.hidden, true);
    assert.equal(btn.disabled, false);
    assert.match(window.document.getElementById('campaignBarMessage').textContent, /cancelled|stopped/i);
});

test('a 409 / nothing-pending reply is shown in plain words and the button re-enables', async () => {
    const window = loadPage(async () => ({
        ok: false, status: 409,
        json: async () => ({ reason_code: 'no_auto_retry_pending', error: 'No automatic retry is waiting.' }),
    }));
    window.PreRunCampaign.renderStatus(waiting);
    await window.PreRunCampaign.cancelAutoRetry();
    const { btn } = ids(window);
    assert.equal(btn.disabled, false);
    assert.match(window.document.getElementById('campaignBarMessage').textContent, /No automatic retry is waiting/);
});

test('technical-validation Stop and End controls are unchanged by the new button', () => {
    const window = loadPage(async () => ({ ok: true, status: 200, json: async () => ({}) }));
    window.PreRunCampaign.renderStatus({ purpose: 'hardware_system_test', state: 'running', run_label: 'Run 1 of 3' });
    assert.equal(window.document.getElementById('preRunCampaignStop').hidden, false);
    assert.equal(ids(window).btn.hidden, true);
});

test('F1: a reply saying nothing was cancelled never shows the cancelled wording', async () => {
    const window = loadPage(async () => ({
        ok: true, status: 200,
        json: async () => ({ ...waiting, state: 'running', auto_retry_pending: null, auto_retry_cancel_available: false,
            auto_retry_cancel: { cancelled: false, reason: 'no_retry_pending' } }),
    }));
    window.PreRunCampaign.renderStatus(waiting);
    await window.PreRunCampaign.cancelAutoRetry();
    const text = window.document.getElementById('campaignBarMessage').textContent;
    assert.match(text, /had already started or finished before the cancel; check the campaign state/);
    assert.doesNotMatch(text, /was cancelled/);
});

test('F1: a reply without the outcome field is never read as a cancel', async () => {
    const window = loadPage(async () => ({
        ok: true, status: 200,
        json: async () => ({ ...waiting, auto_retry_pending: null, auto_retry_cancel_available: false }),
    }));
    window.PreRunCampaign.renderStatus(waiting);
    await window.PreRunCampaign.cancelAutoRetry();
    assert.doesNotMatch(window.document.getElementById('campaignBarMessage').textContent, /was cancelled/);
});

for (const pending of [null, { retry_number: 1 }]) {
    test(`F3: reason cancel_requested (pending ${pending ? 'still set' : 'empty'}) never says the retry was cancelled`, async () => {
        const window = loadPage(async () => ({
            ok: true, status: 200,
            json: async () => ({ ...waiting, auto_retry_pending: pending, auto_retry_cancel_available: Boolean(pending),
                auto_retry_cancel: { cancelled: true, reason: 'cancel_requested' } }),
        }));
        window.PreRunCampaign.renderStatus(waiting);
        await window.PreRunCampaign.cancelAutoRetry();
        const text = window.document.getElementById('campaignBarMessage').textContent;
        assert.match(text, /Cancel requested; the retry will stop at its next step\./);
        assert.doesNotMatch(text, /was cancelled/);
    });
}

test('F3: only reason cancelled shows the cancelled wording', async () => {
    const window = loadPage(async () => ({
        ok: true, status: 200,
        json: async () => ({ ...waiting, auto_retry_pending: null, auto_retry_cancel_available: false,
            auto_retry_cancel: { cancelled: true, reason: 'cancelled' } }),
    }));
    window.PreRunCampaign.renderStatus(waiting);
    await window.PreRunCampaign.cancelAutoRetry();
    assert.match(window.document.getElementById('campaignBarMessage').textContent, /The automatic retry was cancelled\./);
});
