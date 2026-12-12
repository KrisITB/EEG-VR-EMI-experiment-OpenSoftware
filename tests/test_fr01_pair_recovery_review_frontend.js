// FR-01 integration-round review findings F1-F4 (page). jsdom, real static files.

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
        offered: true, phase: 'recovery_offered', reversal_pair_id: 3, failed_pair_generation: 1,
        next_pair_generation: 2, failed_member: 'even', is_final_boundary: false,
        affected_attempts: [
            { member: 'odd', label: 'Run 5, attempt_01', failed_boundary_scan: false },
            { member: 'even', label: 'Run 6, attempt_02', failed_boundary_scan: true },
        ],
        post_recovery: null, ...overrides,
    };
}

function status(pr, extra = {}) {
    return {
        purpose: 'main', state: 'paused_by_gate', pause_reason_code: 'own_boundary_scan_failed_repeat_pair',
        next_action: 'repeat_both_runs_of_reversal_pair', pair_recovery: pr, ...extra,
    };
}

const $ = (w, id) => w.document.getElementById(id);
// D-158 (pm298, one Resume): only a not-valid end-of-Run check (board fault) keeps a button.
function notValid(overrides = {}) {
    return recovery({ block_kind: 'post_scan_not_valid', action: { label: 'Repeat the pair', takes_scan: false }, ...overrides });
}
const OTHER_REASON = /already (been )?(marked|scheduled)[^.]*another (technical )?reason/i;

// D-158 (pm298): a contact failure (recovery_offered) no longer holds Resume back on the page.
test('F1: Resume is held back for any pair_recovery phase other than none/recovered/recovery_offered, whatever the pause reason', () => {
    for (const phase of ['recovery_blocked', 'unreadable', 'some_future_phase']) {
        const w = page();
        w.PreRunCampaign.renderStatus({
            purpose: 'main', state: 'paused_by_gate', pause_reason_code: 'boundary_scan_required',
            next_action: 'resolve_boundary_contact_scan_then_resume',
            pair_recovery: recovery({ offered: false, phase }),
        });
        assert.notEqual(w.PreRunCampaign.rearmBlockedText(w.PreRunCampaign.__last()), '', phase);
    }
    const offered = page();
    offered.PreRunCampaign.renderStatus({
        purpose: 'main', state: 'paused_by_gate', pause_reason_code: 'boundary_scan_required',
        pair_recovery: recovery({ phase: 'recovery_offered' }),
    });
    assert.equal(offered.PreRunCampaign.rearmBlockedText(offered.PreRunCampaign.__last()), '');
    const w = page();
    w.PreRunCampaign.renderStatus({
        purpose: 'main', state: 'paused_by_gate', pause_reason_code: 'boundary_scan_required',
        pair_recovery: { offered: false, phase: 'none' },
    });
    assert.equal(w.PreRunCampaign.rearmBlockedText(w.PreRunCampaign.__last()), '');
});

test('F2: the real recovered state (no attempts, null generations, post_recovery only) never prints "null"', () => {
    const w = page();
    w.PreRunCampaign.renderStatus(status({
        offered: false, phase: 'recovered', reversal_pair_id: null, failed_pair_generation: null,
        next_pair_generation: null, affected_attempts: [], action: null,
        post_recovery: { reversal_pair_id: 4, superseded_generation: 2, active_generation: 3, phase: 'recovered', next_action: 'resume_to_recollect_both_runs' },
    }));
    const text = $(w, 'preRunPairRecovery').textContent;
    assert.doesNotMatch(text, /null|undefined/);
    assert.match(text, /generation 2/);
    assert.match(text, /generation 3/);
    assert.equal(w.PreRunCampaign.rearmBlockedText(w.PreRunCampaign.__last()), '');
});

test('F2: already superseded for another reason is explained in plain English (offered and overlap-recovered)', () => {
    const w = page();
    w.PreRunCampaign.renderStatus(status(recovery({ already_superseded_by: 'qc_failed' })));
    let text = $(w, 'preRunPairRecovery').textContent;
    assert.match(text, OTHER_REASON);
    assert.doesNotMatch(text, /qc_failed/);
    w.PreRunCampaign.renderStatus(status({
        offered: false, phase: 'recovered', affected_attempts: [], failed_pair_generation: null,
        post_recovery: { superseded_generation: 1, active_generation: 2, phase: 'recovered', already_superseded_by: 'qc_failed', next_action: 'resume_to_recollect_both_runs' },
        already_superseded_recoveries: [{ already_superseded_by: 'qc_failed' }],
    }));
    text = $(w, 'preRunPairRecovery').textContent;
    assert.match(text, OTHER_REASON);
    assert.doesNotMatch(text, /qc_failed/);
    assert.equal(w.PreRunCampaign.rearmBlockedText(w.PreRunCampaign.__last()), '');
});

test('F2: no_boundary_contact_block_active (stale second tab) has plain wording', async () => {
    const w = page(async url => {
        if (String(url).startsWith('/api/campaign/status')) return { ok: true, json: async () => status(notValid()) };
        return { ok: false, status: 409, json: async () => ({ reason_code: 'no_boundary_contact_block_active' }) };
    });
    w.PreRunCampaign.renderStatus(status(notValid()));
    await w.PreRunCampaign.runPairRecoveryAction();
    const text = $(w, 'preRunPairRecoveryMessage').textContent;
    assert.match(text, /no failed contact scan/i);
    assert.doesNotMatch(text, /_/);
});

test('F3: success text is keyed on pair_recovery.performed; resolved without it does not claim superseded', async () => {
    const run = async body => {
        const w = page(async url => {
            if (String(url).startsWith('/api/campaign/status')) return { ok: true, json: async () => status(notValid()) };
            return { ok: true, status: 200, json: async () => body };
        });
        w.PreRunCampaign.renderStatus(status(notValid()));
        await w.PreRunCampaign.runPairRecoveryAction();
        return $(w, 'preRunPairRecoveryMessage').textContent;
    };
    assert.match(await run({ resolved: true, pair_recovery: { performed: true } }), /superseded/);
    const bare = await run({ resolved: true });
    assert.doesNotMatch(bare, /superseded/);
    assert.match(bare, /use Resume/); // Phase 7 step (a) (old -> successor): /Re-arm and resume/
});

test('F4: the repeat-the-pair confirmation says it takes no scan and deletes nothing, and Re-arm warns that recording starts for real', async () => {
    const messages = [];
    const w = page(async () => ({ ok: true, status: 200, json: async () => ({ resolved: false }) }), m => { messages.push(m); return false; });
    w.PreRunCampaign.renderStatus(status(notValid()));
    await w.PreRunCampaign.runPairRecoveryAction();
    assert.match(messages[0], /takes no scan/i);
    assert.match(messages[0], /nothing is deleted/);
    w.PreRunCampaign.renderStatus(status(recovery({ offered: false, phase: 'recovered' })));
    await w.PreRunCampaign.rearmAndResume();
    assert.match(messages[1], /recording starts for real/);
    assert.match(messages[1], /Every pre-run check will run again/);
});
