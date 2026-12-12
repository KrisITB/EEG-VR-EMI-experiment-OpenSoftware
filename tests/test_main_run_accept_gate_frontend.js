// B3 (2026-09-29 independent review, issue #2 comment 5881762883): the
// Main operator panel's "Accept Run and Advance" button must be gated on
// the server's own reconcile/readiness signal (the Main collection
// controller's pause_reason_code / next_action, set by
// eeg.routes_protocols.reconcile_main_collection_attempt via PR #301/#302),
// not only the client's own QC-only computation. When the server reports
// reason_code "own_boundary_scan_failed_repeat_pair", the operator must
// see plain text saying both Runs of the reversal pair must be repeated,
// never an Accept button -- against the real
// static/modules/features/protocols.js in jsdom.

const { test, after } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { JSDOM } = require('jsdom');

const root = path.join(__dirname, '..', 'static');
const html = fs.readFileSync(path.join(root, 'index.html'), 'utf8');
const apiHelpSource = fs.readFileSync(path.join(root, 'modules', 'core', 'api_and_help.js'), 'utf8');
const protocolsSource = fs.readFileSync(path.join(root, 'modules', 'features', 'protocols.js'), 'utf8');

const openWindows = [];
after(() => openWindows.forEach(w => w.close()));

function loadPage() {
    const dom = new JSDOM(html, { runScripts: 'outside-only', url: 'http://localhost/' });
    const { window } = dom;
    openWindows.push(window);
    // api_and_help.js supplies escapeHtml, used by mainOperationalQcPanelHtml.
    window.eval(apiHelpSource);
    window.eval(protocolsSource);
    return window;
}

const PASSING_QC = {
    status: 'passed',
    publication: { result: { overall_status: 'passed', summary: {}, blocking_failures: [], blockers: [] } },
};

const QC_PASSED_ATTEMPT_AUTHORITY = { current_attempt: { status: 'QC_PASSED' } };

test('an ordinary accept_run_and_advance response still shows the Accept button', () => {
    const window = loadPage();
    window.mainCollectionState = {
        state: 'paused_by_gate',
        pause_reason_code: 'human_acceptance_required',
        next_action: 'accept_run_and_advance',
    };
    const html = window.mainOperationalQcPanelHtml(PASSING_QC, QC_PASSED_ATTEMPT_AUTHORITY);
    assert.match(html, /Accept Run and Advance/);
    assert.doesNotMatch(html, /reversal pair/i);
});

test('own_boundary_scan_failed_repeat_pair hides Accept and shows the repeat-pair message instead', () => {
    const window = loadPage();
    window.mainCollectionState = {
        state: 'paused_by_gate',
        pause_reason_code: 'own_boundary_scan_failed_repeat_pair',
        next_action: 'repeat_both_runs_of_reversal_pair',
        human_pause_reason: (
            "This Run's own boundary contact scan (after the Run) failed at least once; it is never "
            + "offered for hand acceptance, even if a later fresh scan cleared the block for the "
            + "next Run. This boundary scan sits in reversal pair 'RP-06' (Run slot 12); BOTH Runs "
            + "of that pair must be repeated, not only this one."
        ),
    };
    const html = window.mainOperationalQcPanelHtml(PASSING_QC, QC_PASSED_ATTEMPT_AUTHORITY);
    assert.doesNotMatch(html, /<button[^>]*>Accept Run and Advance/);
    assert.match(html, /both Runs of the reversal pair must be repeated/i);
    assert.match(html, /RP-06/);
});

test('no mainCollectionState set (e.g. first render) falls back to the ordinary QC-only computation', () => {
    const window = loadPage();
    // window.mainCollectionState is undefined here -- must not throw, and
    // must not accidentally suppress a legitimate Accept.
    const html = window.mainOperationalQcPanelHtml(PASSING_QC, QC_PASSED_ATTEMPT_AUTHORITY);
    assert.match(html, /Accept Run and Advance/);
});

test('the gate reads window.mainCollectionState live, not a snapshot taken at an earlier render', () => {
    const window = loadPage();
    window.mainCollectionState = { pause_reason_code: 'human_acceptance_required' };
    const first = window.mainOperationalQcPanelHtml(PASSING_QC, QC_PASSED_ATTEMPT_AUTHORITY);
    assert.match(first, /Accept Run and Advance/);

    // The server now reports the repeat-pair block on the very next poll;
    // nothing else about the QC/authority objects changed.
    window.mainCollectionState = {
        pause_reason_code: 'own_boundary_scan_failed_repeat_pair',
        next_action: 'repeat_both_runs_of_reversal_pair',
        human_pause_reason: 'Both Runs of the reversal pair must be repeated.',
    };
    const second = window.mainOperationalQcPanelHtml(PASSING_QC, QC_PASSED_ATTEMPT_AUTHORITY);
    assert.doesNotMatch(second, /<button[^>]*>Accept Run and Advance/);
    assert.match(second, /repeated/i);
});

test('renderMainCollectionController (aliasing.js) publishes window.mainCollectionState on every poll', () => {
    const aliasingSource = fs.readFileSync(path.join(root, 'modules', 'features', 'aliasing.js'), 'utf8');
    assert.match(aliasingSource, /window\.mainCollectionState = state;/);
});
