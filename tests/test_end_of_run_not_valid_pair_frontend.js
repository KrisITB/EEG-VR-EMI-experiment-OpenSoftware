// A not-valid end-of-Run contact check repeats the pair (the human researcher's
// decision, 2026-11-15): no re-check box or button any more; the pair-repeat panel
// shows "Repeat the pair" (no scan) for a block of kind post_scan_not_valid, and a
// real contact failure keeps "Fresh contact scan and repeat the pair". Real static/
// files in jsdom; no server.

const { test, after } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { JSDOM } = require('jsdom');

const root = path.join(__dirname, '..', 'static');
const html = fs.readFileSync(path.join(root, 'index.html'), 'utf8');
const campaignSource = fs.readFileSync(path.join(root, 'modules', 'features', 'pre_run_campaign.js'), 'utf8');

const REASON = "End-of-Run contact check not valid (board fault). Reset the board (EEG Off, board off "
    + "and on, EEG Real), then press 'Repeat the pair'";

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

function recovery(kind, overrides = {}) {
    const notValid = kind === 'post_scan_not_valid';
    return {
        offered: true, phase: 'recovery_offered', reason_code: 'own_boundary_scan_failed_repeat_pair',
        reason: notValid ? `${REASON}. This pair is recorded again from Run 5.` : 'The boundary contact scan after Run 5 failed (channels [\'CH01\']). This pair is recorded again from Run 5.',
        block_kind: notValid ? kind : null,
        reversal_pair_id: 3, failed_pair_generation: 1, next_pair_generation: 2,
        failed_member: 'odd', is_final_boundary: false,
        affected_attempts: [
            { member: 'odd', label: 'Run 5, attempt_01', failed_boundary_scan: true },
            { member: 'even', label: 'Run 6 (not started)', failed_boundary_scan: false },
        ],
        action: {
            id: 'fresh_contact_scan_and_repeat_pair',
            label: notValid ? 'Repeat the pair' : 'Fresh contact scan and repeat the pair',
            takes_scan: !notValid,
        },
        post_recovery: null,
        ...overrides,
    };
}

function status(pr, extra = {}) {
    return {
        purpose: 'main', state: 'paused_by_gate', pause_reason_code: 'boundary_contact_blocked',
        next_action: 'resolve_boundary_contact_scan_then_resume', pair_recovery: pr,
        boundary_block: pr && pr.block_kind ? { kind: pr.block_kind, blocked_after_run_id: 'run_005' } : null,
        ...extra,
    };
}

const $ = (w, id) => w.document.getElementById(id);

test('the re-check box, button and route are gone from the page and the module', () => {
    assert.equal(html.includes('preRunContactRecheck'), false);
    assert.equal(campaignSource.includes('end-of-run-contact/recheck'), false);
    assert.equal(campaignSource.includes("Re-check this Run's contact"), false);
    const w = page();
    assert.equal(typeof w.PreRunCampaign.runContactRecheckAction, 'undefined');
});

test('a not-valid block shows "Repeat the pair", the board reset and no scan', () => {
    const w = page();
    w.PreRunCampaign.renderStatus(status(recovery('post_scan_not_valid')));
    const action = $(w, 'preRunPairRecoveryAction');
    assert.equal(action.hidden, false);
    assert.equal(action.textContent, 'Repeat the pair');
    const box = $(w, 'preRunPairRecovery').textContent;
    assert.match(box, /board fault/);
    assert.match(box, /This pair is recorded again from Run 5\./);
    assert.match(box, /switch EEG Off, switch the board off and on, set EEG back to Real/);
    assert.match(box, /takes no scan/);
    assert.doesNotMatch(box, /WATERMELON|re-gel/i);
    const verdict = w.document.body.textContent;
    assert.match(verdict, /Repeat the pair/);
});

// D-158 (pm298, one Resume): a real contact failure has no separate button; it says re-gel and Resume.
test('regression: a real contact failure shows "Re-gel and press Resume" and no separate button', () => {
    const w = page();
    w.PreRunCampaign.renderStatus(status(recovery(null)));
    assert.equal($(w, 'preRunPairRecoveryAction').hidden, true);
    const box = $(w, 'preRunPairRecovery').textContent;
    assert.match(box, /Re-gel and press Resume/);
    assert.doesNotMatch(box, /Fresh contact scan|board fault/);
});

test('the not-valid press asks about the board reset, posts once and reports the pair repeat', async () => {
    const posts = [];
    let asked = '';
    const fetchImpl = async (url, init) => {
        if (init && init.method === 'POST') {
            posts.push({ url, body: JSON.parse(init.body) });
            return { ok: true, status: 200, json: async () => ({ resolved: true, verdict: null, pair_recovery: { performed: true } }) };
        }
        return { ok: true, status: 200, json: async () => status(recovery('post_scan_not_valid')) };
    };
    const w = page(fetchImpl, text => { asked = text; return true; });
    w.PreRunCampaign.renderStatus(status(recovery('post_scan_not_valid')));
    await w.PreRunCampaign.runPairRecoveryAction();
    assert.match(asked, /NOT VALID \(BOARD FAULT\)/);
    assert.match(asked, /takes no scan/);
    assert.doesNotMatch(asked, /THIS TAKES A REAL CONTACT SCAN/);
    assert.equal(posts.length, 1);
    assert.equal(posts[0].url, '/api/experiments/experiment1.v1/boundary-contact/resolve');
    assert.match($(w, 'preRunPairRecoveryMessage').textContent, /record the pair again from its first Run/);
});

test('Re-arm stays blocked while the not-valid pair repeat is offered', () => {
    const w = page();
    const text = w.PreRunCampaign.rearmBlockedText(status(recovery('post_scan_not_valid')));
    assert.ok(text.length > 0);
    assert.doesNotMatch(text, /Re-check/);
});

// ---------------------------------------------------------------------------
// Block-kind texts (PM, 2026-11-15): the two Main panels that hardcoded the
// contact-failure wording now branch on the block kind the server puts on the
// collection state (pause_block_kind / pause_block_repeat_from_run) and on the
// Main status (own_boundary_scan_failed.kind / repeat_from_run). For a not-valid
// end-of-Run check no panel text says "contact failed", "own boundary contact
// scan failed", "re-gel" or "Both Runs of the reversal pair must be repeated".

const apiHelpSource = fs.readFileSync(path.join(root, 'modules', 'core', 'api_and_help.js'), 'utf8');
const protocolsSource = fs.readFileSync(path.join(root, 'modules', 'features', 'protocols.js'), 'utf8');
const aliasingFull = fs.readFileSync(path.join(root, 'modules', 'features', 'aliasing.js'), 'utf8');
// Only the Main-collection controller section of aliasing.js (as test_prd_front_end_majors.js).
const aliasingSource = 'let mainCollectionState = null;\n' + aliasingFull.slice(
    aliasingFull.indexOf('const MAIN_COLLECTION_MODE_LABELS'),
    aliasingFull.indexOf('window.refreshMainCollectionController'),
);

const FORBIDDEN = [/contact failed/i, /own boundary contact scan failed/i, /re-gel/i,
    /Both Runs of the reversal pair must be repeated/i];
const NOT_VALID_PAUSE_REASON = `${REASON}. This pair is recorded again from Run 5. This Run is never offered for hand acceptance.`;

function mainPanels(...sources) {
    const dom = new JSDOM(html, { runScripts: 'outside-only', url: 'http://localhost/' });
    openWindows.push(dom.window);
    dom.window.fetch = async () => ({ ok: true, json: async () => ({}) });
    for (const src of sources) dom.window.eval(src);
    return dom.window;
}

function repeatState(kind, repeatFrom) {
    return {
        state: 'paused_by_gate', mode: 'full_auto',
        pause_reason_code: 'own_boundary_scan_failed_repeat_pair',
        next_action: 'repeat_both_runs_of_reversal_pair',
        human_pause_reason: kind ? NOT_VALID_PAUSE_REASON : "This Run's own boundary contact scan (after the Run) failed at least once.",
        pause_block_kind: kind, pause_block_repeat_from_run: repeatFrom,
    };
}

const PASSING_QC = { status: 'passed', publication: { result: { overall_status: 'passed', summary: {}, blocking_failures: [], blockers: [] } } };

function assertNoContactFailureWording(text) {
    for (const pattern of FORBIDDEN) assert.doesNotMatch(text, pattern);
}

test('block kind: the Main collection notice for a not-valid check names the board reset and "Repeat the pair"', () => {
    const window = mainPanels(apiHelpSource, aliasingSource);
    window.mainExperimentAuthority = { start_allowed: true };
    window.renderMainCollectionController(repeatState('post_scan_not_valid', 5));
    const d = window.document;
    const notice = d.getElementById('mainRepeatPairNotice');
    assert.equal(notice.hidden, false);
    assert.match(notice.textContent, /This pair is recorded again from Run 5\./);
    assert.match(notice.textContent, /Reset the board \(EEG Off, board off and on, EEG Real\)/);
    assert.match(notice.textContent, /press "Repeat the pair"/);
    assert.doesNotMatch(notice.textContent, /Fresh contact scan/);
    assertNoContactFailureWording(notice.textContent);
    const status = d.getElementById('mainCollectionStatus').textContent;
    assert.match(status, /This pair is recorded again from Run 5 — reset the board/);
    assert.doesNotMatch(status, /Fresh contact scan/);
    assertNoContactFailureWording(status);
});

// D-158 (Option 1, one Resume): the notice says re-gel and Resume, not a separate button.
test('block kind guard: the Main collection notice for a real contact failure says re-gel and Resume', () => {
    const window = mainPanels(apiHelpSource, aliasingSource);
    window.mainExperimentAuthority = { start_allowed: true };
    window.renderMainCollectionController(repeatState(null, null));
    const notice = window.document.getElementById('mainRepeatPairNotice');
    assert.match(notice.textContent, /Both Runs of its reversal pair are recorded again/);
    assert.match(notice.textContent, /Re-gel the failed electrode\(s\), then press Resume/);
    assert.doesNotMatch(notice.textContent, /Fresh contact scan|board fault/);
});

test('block kind: the Main QC panel for a not-valid check (collection state) says "This pair is recorded again from Run N"', () => {
    const window = mainPanels(apiHelpSource, protocolsSource);
    window.mainCollectionState = repeatState('post_scan_not_valid', 3);
    const out = window.mainOperationalQcPanelHtml(PASSING_QC, { current_attempt: { status: 'QC_PASSED' } });
    assert.doesNotMatch(out, /<button[^>]*>Accept Run and Advance/);
    assert.match(out, /<strong>This pair is recorded again from Run 3\.<\/strong>/);
    assert.match(out, /press &quot;Repeat the pair&quot;/);
    assert.doesNotMatch(out, /Fresh contact scan/);
    assertNoContactFailureWording(out);
});

test('block kind: the Main QC panel reads the kind from the Main status too (no collection state)', () => {
    const window = mainPanels(apiHelpSource, protocolsSource);
    const out = window.mainOperationalQcPanelHtml(PASSING_QC, {
        current_attempt: { status: 'QC_PASSED' },
        own_boundary_scan_failed: {
            run_id: 'run_004', attempt_id: 'attempt_01', reason_code: 'own_boundary_scan_failed_repeat_pair',
            next_action: 'repeat_both_runs_of_reversal_pair', reversal_pair: null,
            kind: 'post_scan_not_valid', repeat_from_run: 3,
        },
    });
    assert.match(out, /<strong>This pair is recorded again from Run 3\.<\/strong>/);
    assertNoContactFailureWording(out);
});

test('block kind guard: the Main QC panel for a real contact failure keeps its heading and button name', () => {
    const window = mainPanels(apiHelpSource, protocolsSource);
    window.mainCollectionState = repeatState(null, null);
    const out = window.mainOperationalQcPanelHtml(PASSING_QC, { current_attempt: { status: 'QC_PASSED' } });
    assert.match(out, /Both Runs of the reversal pair must be repeated/);
    // D-158 (pm298): Resume is the one action after a failed contact scan.
    assert.match(out, /Re-gel the failed electrode\(s\), then press Resume/);
    assert.doesNotMatch(out, /Fresh contact scan and repeat the pair/);
});
