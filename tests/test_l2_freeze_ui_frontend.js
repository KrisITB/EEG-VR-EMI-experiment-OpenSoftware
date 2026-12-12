// Lane L2 (freeze, 2026-11-13): operator UI fixes U-08, U-10 (UI part), U-11
// from the freeze triage (Review U).
//
// U-08: the old, closed "superseded" panel on the Campaign page held live Main
//       controls (Start Full Auto, Run one pair, Continue Full Auto) that
//       asked no question. No hidden live Main start may exist: Main starts
//       only from Arm and Start. The one Stop that does stay (it stops the
//       Run being recorded) lives in the visible safety dock, and the rail
//       and repeat-pair warnings are not hidden inside a closed panel.
// U-10: the recorded operator name never comes from the hidden "Run Label"
//       box. (Where it does come from is an open decision; see the lane
//       report. This file only proves the hidden box is no longer read.)
// U-11: the simulated 24-Run button says it is a simulation.

const { test, after } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { JSDOM } = require('jsdom');

const root = path.join(__dirname, '..', 'static');
const read = (...p) => fs.readFileSync(path.join(root, ...p), 'utf8');
const html = read('index.html');
const aliasingFull = read('modules', 'features', 'aliasing.js');
const campaignSource = read('modules', 'features', 'pre_run_campaign.js');
const morningAfterSource = read('modules', 'features', 'pre_run_morning_after.js');
const apiHelpSource = read('modules', 'core', 'api_and_help.js');
const aliasingSource = 'let mainCollectionState = null;\n' + aliasingFull.slice(
    aliasingFull.indexOf('const MAIN_COLLECTION_MODE_LABELS'),
    aliasingFull.indexOf('window.refreshMainCollectionController'),
);

const openWindows = [];
after(() => openWindows.forEach(w => w.close()));

function staticDoc() {
    const dom = new JSDOM(html.replace(/<script[\s\S]*?<\/script>/g, ''));
    openWindows.push(dom.window);
    return dom.window.document;
}

function page(...sources) {
    const dom = new JSDOM(html, { runScripts: 'outside-only', url: 'http://localhost/' });
    openWindows.push(dom.window);
    dom.window.fetch = async () => ({ ok: true, json: async () => ({}) });
    for (const src of sources) dom.window.eval(src);
    return dom.window;
}

// ---- U-08 -------------------------------------------------------------
test('U-08: the page has no second Main start, continue or run-one-pair control', () => {
    const d = staticDoc();
    for (const id of ['btnStartFullAuto', 'btnRunOneSlot', 'btnContinueFullAuto']) {
        assert.equal(d.getElementById(id), null, `#${id} must not exist`);
    }
    assert.doesNotMatch(html, /startMainCollection\(|continueMainCollection\(/);
    assert.doesNotMatch(aliasingFull, /window\.startMainCollection\b|window\.continueMainCollection\b/);
    // The front end never posts to the old controller start/continue routes;
    // Main starts only through Arm and Start (/api/campaign/start).
    assert.doesNotMatch(aliasingFull, /MAIN_COLLECTION_ENDPOINT\}\/start/);
    assert.doesNotMatch(aliasingFull, /MAIN_COLLECTION_ENDPOINT\}\/continue/);
    // ...and the Mock Run panel never posts a Main Run start either.
    assert.doesNotMatch(aliasingFull, /main-run\/start/);
});

test('U-08: no Main control or Main warning sits inside a closed panel', () => {
    const d = staticDoc();
    for (const id of ['preRunCampaignStop', 'mainRailSafetyBanner', 'mainRepeatPairNotice']) {
        const node = d.getElementById(id);
        assert.ok(node, `#${id} exists`);
        assert.equal(node.closest('details'), null, `#${id} must not be inside a <details>`);
    }
    // realign lane P: the one Stop lives in the campaign bar (every page), not in a "home" slot elsewhere.
    assert.ok(d.getElementById('campaignBar').contains(d.getElementById('preRunCampaignStop')));
    assert.equal(d.getElementById('btnStopCurrentRun'), null);
    assert.equal(d.getElementById('btnStopCurrentRunHome'), null);
    // The closed panel, if kept, no longer calls itself a Main start.
    const det = d.getElementById('experimentRunSetupSuperseded');
    if (det) {
        assert.doesNotMatch(det.textContent, /single-slot recovery/i);
        assert.equal(det.querySelector('button[onclick*="MainCollection"]'), null);
    }
});

test('U-08 (realign lane P): the Main controller render no longer owns a Stop; the campaign bar does', () => {
    const window = page(apiHelpSource, aliasingSource);
    const d = window.document;
    window.renderMainCollectionController({ state: 'acquiring', mode: 'full_auto', current_formal_slot: 3 });
    assert.equal(d.getElementById('mainCollectionSafetyDock'), null);
    assert.equal(d.getElementById('preRunCampaignStop').hidden, true, 'the bar Stop follows the campaign status, not the controller');
});
test('U-08: the rail and repeat-pair messages name the real next control, not the removed buttons', () => {
    const window = page(apiHelpSource, aliasingSource);
    const d = window.document;
    window.renderMainCollectionController({
        state: 'paused_by_gate', mode: 'full_auto',
        live_rail_safety: { tripped: true, reason_code: 'live_wireless_rail_detected', status: 'tripped' },
    });
    assert.equal(d.getElementById('mainRailSafetyBanner').hidden, false);
    assert.match(d.getElementById('mainRailSafetyInstruction').textContent, /then press Resume\./); // Phase 7 step (a) (old -> successor): /Re-arm and resume/
    assert.doesNotMatch(d.getElementById('mainRailSafetyInstruction').textContent, /Continue Full Auto|Run one pair/);
    window.renderMainCollectionController({
        state: 'paused_by_gate', mode: 'full_auto',
        pause_reason_code: 'own_boundary_scan_failed_repeat_pair',
        next_action: 'repeat_both_runs_of_reversal_pair',
    });
    const notice = d.getElementById('mainRepeatPairNotice');
    assert.equal(notice.hidden, false);
    assert.doesNotMatch(notice.textContent, /Continue Full Auto/);
    // D-158 (Option 1, one Resume): Resume is the one action after a failed contact scan.
    assert.match(notice.textContent, /then press Resume/);
    assert.doesNotMatch(notice.textContent, /Resume will not do this/);
});

// ---- U-10 (UI part) ----------------------------------------------------
test('U-10: no recorded operator name is read from the hidden Run Label box', () => {
    const opFn = (src, name) => {
        const start = src.indexOf(name);
        assert.ok(start > -1, `${name} present`);
        return src.slice(start, src.indexOf('}', start) + 1);
    };
    assert.doesNotMatch(aliasingFull, /mainCollectionOperatorIdentity/, 'the dock Stop and its name helper are retired');
    assert.doesNotMatch(opFn(campaignSource, 'function operatorIdentity'), /protocolOperatorLabel/);
    assert.doesNotMatch(opFn(morningAfterSource, 'function operatorIdentity'), /protocolOperatorLabel/);
});

// ---- U-11 --------------------------------------------------------------
test('U-11: the simulated 24-Run button and card say they are a simulation', () => {
    const d = staticDoc();
    const button = d.getElementById('startSyntheticCampaign');
    assert.match(button.textContent, /^Simulate all 24 Runs/);
    assert.match(button.textContent, /no devices, no real data/);
    assert.equal(button.classList.contains('btn--primary'), false, 'not the most prominent style');
    const title = d.querySelector('#preRunRehearsalCampaignCard .card-title').textContent;
    assert.match(title, /^Simulate/);
    assert.doesNotMatch(html, /Run the complete 24-run experiment/);
});
