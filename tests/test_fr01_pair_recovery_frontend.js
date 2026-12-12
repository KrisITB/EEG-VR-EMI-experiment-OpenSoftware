// FR-01 (final freeze review 2026-09-29): jsdom proofs for the Pre-run
// panel's one-action failed-boundary recovery. Real static/ files; the
// browser-level proof (four failure cases + refresh) is
// tests/e2e/pre_run_pair_recovery.spec.js.

const { test, after } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { JSDOM } = require('jsdom');

const root = path.join(__dirname, '..', 'static');
const html = fs.readFileSync(path.join(root, 'index.html'), 'utf8');
const campaignSource = fs.readFileSync(path.join(root, 'modules', 'features', 'pre_run_campaign.js'), 'utf8');

const openWindows = [];
after(() => openWindows.forEach(w => w.close()));

function page(fetchImpl, confirmImpl) {
    const dom = new JSDOM(html, { runScripts: 'outside-only', url: 'http://localhost/' });
    openWindows.push(dom.window);
    dom.window.fetch = fetchImpl || (async () => ({ ok: true, json: async () => ({}) }));
    dom.window.confirm = confirmImpl || (() => true);
    dom.window.eval(campaignSource);
    return dom.window;
}

function recovery(overrides = {}) {
    return {
        offered: true, phase: 'recovery_offered', reason_code: 'own_boundary_scan_failed_repeat_pair',
        reversal_pair_id: 3, failed_pair_generation: 1, next_pair_generation: 2,
        failed_member: 'even', is_final_boundary: false,
        affected_attempts: [
            { member: 'odd', label: 'Run 5, attempt_01', failed_boundary_scan: false },
            { member: 'even', label: 'Run 6, attempt_02', failed_boundary_scan: true },
        ],
        action: { id: 'fresh_contact_scan_and_repeat_pair', label: 'Fresh contact scan and repeat the pair' },
        post_recovery: null,
        ...overrides,
    };
}

function status(pr, extra = {}) {
    return {
        purpose: 'main', state: 'paused_by_gate',
        pause_reason_code: 'own_boundary_scan_failed_repeat_pair',
        next_action: 'repeat_both_runs_of_reversal_pair',
        pair_recovery: pr, ...extra,
    };
}

const $ = (w, id) => w.document.getElementById(id);

// D-158 (pm298, one Resume): only a not-valid end-of-Run check (board fault) keeps a button.
function notValid(overrides = {}) {
    return recovery({ block_kind: 'post_scan_not_valid', action: { id: 'repeat_pair', label: 'Repeat the pair', takes_scan: false }, ...overrides });
}

// D-158 (pm298): a contact failure names both attempts and says "Re-gel and press Resume"; no separate button.
test('FR-01: offered state names both attempts, shows no separate button, and leaves Resume to the server', () => {
    const w = page();
    w.PreRunCampaign.renderStatus(status(recovery()));
    assert.equal($(w, 'preRunPairRecovery').hidden, false);
    const box = $(w, 'preRunPairRecovery').textContent;
    assert.match(box, /Run 5, attempt_01/);
    assert.match(box, /Run 6, attempt_02/);
    assert.match(box, /generation 1/);
    assert.match(box, /Re-gel and press Resume/);
    assert.equal($(w, 'preRunPairRecoveryAction').hidden, true);
    assert.equal(w.PreRunCampaign.rearmBlockedText(w.PreRunCampaign.__last()), '');
    const failed = w.document.querySelectorAll('#preRunPairRecoveryAttempts li.pair-recovery-failed-member');
    assert.equal(failed.length, 1);
    assert.match(failed[0].textContent, /Run 6/);
});

test('FR-01: final boundary is stated; not-offered "none" hides the panel', () => {
    const w = page();
    w.PreRunCampaign.renderStatus(status(recovery({ is_final_boundary: true })));
    assert.match($(w, 'preRunPairRecovery').textContent, /after Run 24/);
    w.PreRunCampaign.renderStatus({ purpose: 'main', state: 'running', pair_recovery: { offered: false, phase: 'none' } });
    assert.equal($(w, 'preRunPairRecovery').hidden, true);
    assert.equal($(w, 'preRunPairRecoveryAction').hidden, true);
});

test('FR-01: recovered state shows superseded (kept), no button, and Resume despite the repeat-pair reason code', () => {
    const w = page();
    w.PreRunCampaign.renderStatus(status(recovery({
        offered: false, phase: 'recovered',
        post_recovery: { phase: 'recovered', superseded_generation: 1, active_generation: 2, next_action: 'resume_to_recollect_both_runs' },
    })));
    const box = $(w, 'preRunPairRecovery').textContent;
    assert.match(box, /superseded/);
    assert.match(box, /not deleted/);
    assert.match(box, /generation 2/);
    assert.equal($(w, 'preRunPairRecoveryAction').hidden, true);
    assert.equal(w.PreRunCampaign.rearmBlockedText(w.PreRunCampaign.__last()), '');
});

test('FR-01: blocked / unreadable phases give no button and no Resume', () => {
    for (const phase of ['recovery_blocked', 'unreadable']) {
        const w = page();
        w.PreRunCampaign.renderStatus(status(recovery({ offered: false, phase, reason: 'The record could not be read.' })));
        assert.equal($(w, 'preRunPairRecoveryAction').hidden, true, phase);
        assert.notEqual(w.PreRunCampaign.rearmBlockedText(w.PreRunCampaign.__last()), '', phase);
        assert.match($(w, 'preRunPairRecovery').textContent, /Stop here and note the time; everything recorded so far is kept\./);
    }
});

// D-158 (pm298): the page no longer holds Resume back on the repeat-pair stop; the server's own refusal shows.
test('FR-01: a server without pair_recovery shows no panel; Resume follows the server', () => {
    const w = page();
    const stop = {
        purpose: 'main', state: 'paused_by_gate',
        pause_reason_code: 'own_boundary_scan_failed_repeat_pair', next_action: 'repeat_both_runs_of_reversal_pair',
    };
    w.PreRunCampaign.renderStatus(stop);
    assert.equal($(w, 'preRunPairRecovery').hidden, true);
    assert.equal(w.PreRunCampaign.rearmBlockedText(w.PreRunCampaign.__last()), '');
    assert.equal(w.PreRunCampaign.rearmBlockedText({ ...stop, rearm_resume_available: false, rearm_resume_refusal: 'Server text.' }), 'Server text.');
});

test('FR-01: pressing the button confirms first, POSTs the resolve route with the operator, never Accept/Resume', async () => {
    const calls = [];
    const w = page(async (url, init) => {
        calls.push({ url, init });
        if (String(url).startsWith('/api/campaign/status')) {
            return { ok: true, json: async () => status(recovery({ offered: false, phase: 'recovered', post_recovery: { superseded_generation: 1, active_generation: 2 } })) };
        }
        return { ok: true, status: 200, json: async () => ({ resolved: true, pair_repeat_scheduled: true, pair_recovery: { performed: true } }) };
    }, message => { calls.push({ confirm: message }); return true; });
    w.__preRunSelectedPurpose = 'main';
    // D-158: a contact failure has no button; the action does nothing for it.
    w.PreRunCampaign.renderStatus(status(recovery()));
    assert.equal(await w.PreRunCampaign.runPairRecoveryAction(), null);
    assert.equal(calls.length, 0);
    w.PreRunCampaign.renderStatus(status(notValid()));
    await w.PreRunCampaign.runPairRecoveryAction();
    const post = calls.find(c => c.url === '/api/experiments/experiment1.v1/boundary-contact/resolve');
    assert.ok(post, 'resolve route called');
    assert.equal(JSON.parse(post.init.body).operator_identity, 'experiment1_operator');
    assert.match(calls.find(c => c.confirm).confirm, /BOARD FAULT/);
    assert.equal(calls.filter(c => /resume|accept/i.test(String(c.url))).length, 0);
    assert.match($(w, 'preRunPairRecoveryMessage').textContent, /superseded/);
    assert.equal(w.PreRunCampaign.rearmBlockedText(w.PreRunCampaign.__last()), '');
});

test('FR-01: declining the confirmation sends nothing', async () => {
    const calls = [];
    const w = page(async url => { calls.push(url); return { ok: true, json: async () => ({}) }; }, () => false);
    w.PreRunCampaign.renderStatus(status(recovery()));
    const result = await w.PreRunCampaign.runPairRecoveryAction();
    assert.equal(result, null);
    assert.equal(calls.length, 0);
});

test('FR-01: not resolved (200 resolved:false) keeps the block and wording says nothing changed', async () => {
    const w = page(async url => {
        if (String(url).startsWith('/api/campaign/status')) return { ok: true, json: async () => status(notValid()) };
        return { ok: true, status: 200, json: async () => ({ resolved: false }) };
    });
    w.PreRunCampaign.renderStatus(status(notValid()));
    await w.PreRunCampaign.runPairRecoveryAction();
    const text = $(w, 'preRunPairRecoveryMessage').textContent;
    assert.match(text, /Nothing was changed/);
    assert.equal($(w, 'preRunPairRecoveryAction').hidden, false);
    assert.notEqual(w.PreRunCampaign.rearmBlockedText(w.PreRunCampaign.__last()), '');
});

test('FR-01: every 409 reason code has plain wording with no raw code, and unknown codes fall back safely', async () => {
    const codes = Object.keys(require('../static/modules/features/pre_run_campaign.js').PAIR_CONFLICT_TEXT);
    assert.equal(codes.length, 8);
    for (const code of [...codes, 'something_new']) {
        const w = page(async url => {
            if (String(url).startsWith('/api/campaign/status')) return { ok: true, json: async () => status(notValid()) };
            return { ok: false, status: 409, json: async () => ({ reason_code: code, error: 'RAW ' + code }) };
        });
        w.PreRunCampaign.renderStatus(status(notValid()));
        await w.PreRunCampaign.runPairRecoveryAction();
        const text = $(w, 'preRunPairRecoveryMessage').textContent;
        assert.ok(text.length > 40, code);
        assert.doesNotMatch(text, /RAW|_/, code);
        assert.match(text, /Nothing was changed|stays stopped/, code);
        assert.equal($(w, 'preRunPairRecoveryAction').hidden, false, code);
    }
});

test('FR-01: Re-arm and resume after recovery goes through Arm (pressArm), never a resume route', async () => {
    const calls = [];
    const w = page(async (url, init) => {
        calls.push({ url, body: init && init.body });
        return { ok: true, status: 200, json: async () => status(recovery({ offered: false, phase: 'recovered' })) };
    });
    let armPressed = 0;
    w.pressArm = () => { armPressed += 1; };
    w.PreRunCampaign.renderStatus(status(recovery({ offered: false, phase: 'recovered' })));
    await w.PreRunCampaign.rearmAndResume();
    assert.equal(armPressed, 1);
    assert.equal(calls.filter(c => /resume/.test(String(c.url))).length, 0);
});


test('Block ownership: a block of another campaign says so in plain words, never "could not be read" or "generation undefined"', () => {
    const w = page();
    const view = w.PreRunCampaign.pairRecoveryView(status(recovery({
        offered: false, phase: 'recovery_blocked', reason: null,
        reason_code: 'block_belongs_to_another_purpose_or_state',
        failed_pair_generation: null, reversal_pair_id: null, affected_attempts: [],
    })));
    assert.match(view.superseded, /another campaign/);
    assert.match(view.superseded, /End the previous campaign/);
    assert.doesNotMatch(view.superseded, /could not be read/);
    const all = `${view.title} ${view.explain} ${view.physical} ${view.superseded}`;
    assert.doesNotMatch(all, /undefined|null/);
});

test('Block ownership: an offered pair with an unknown generation omits the generation text', () => {
    const w = page();
    const view = w.PreRunCampaign.pairRecoveryView(status(recovery({ failed_pair_generation: null, reversal_pair_id: null })));
    const all = `${view.explain} ${view.superseded}`;
    assert.doesNotMatch(all, /generation|undefined|null/);
});

test('Block ownership: only a genuinely unreadable record (no reason, no known code) keeps "could not be read"', () => {
    const w = page();
    const view = w.PreRunCampaign.pairRecoveryView(status(recovery({
        offered: false, phase: 'unreadable', reason: null, reason_code: 'something_unknown',
    })));
    assert.match(view.superseded, /could not be read/);
});

test('Block ownership: the another-campaign sentence reads sensibly with its suffix', () => {
    for (const reason of [null, 'The failed contact scan belongs to another campaign. End the previous campaign first, then start a new one.']) {
        const w = page();
        const view = w.PreRunCampaign.pairRecoveryView(status(recovery({
            offered: false, phase: 'recovery_blocked', reason,
            reason_code: 'block_belongs_to_another_purpose_or_state',
        })));
        assert.doesNotMatch(view.superseded, /campaign stays stopped\. Stop here/);
        assert.match(view.superseded, /End the previous campaign first/);
        assert.match(view.superseded, /Nothing is started until then\./);
    }
});

// Main planned Run count (pm162, fix lane 1, F3): the final contact check names the LAST
// PLANNED Run, not a literal Run 24; 24 when an older server omits the count.
test('FR-01 / pm162: final boundary names the planned Run count', () => {
    const w = page();
    w.PreRunCampaign.renderStatus(status(recovery({ is_final_boundary: true }), { planned_run_count: 4 }));
    assert.match($(w, 'preRunPairRecovery').textContent, /after Run 4\./);
    assert.doesNotMatch($(w, 'preRunPairRecovery').textContent, /after Run 24/);
    w.PreRunCampaign.renderStatus(status(recovery({ is_final_boundary: true }), { planned_run_count: 24 }));
    assert.match($(w, 'preRunPairRecovery').textContent, /This was the final contact check, after Run 24\./);
    w.PreRunCampaign.renderStatus(status(recovery({ is_final_boundary: true }), {
        purpose: 'hardware_system_test', run_count: 6,
    }));
    assert.match($(w, 'preRunPairRecovery').textContent, /after Run 6\./);
});
