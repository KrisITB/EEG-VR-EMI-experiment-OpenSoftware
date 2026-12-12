// End of Run display (Run 6, 2026-11-15): the stimulus count reads N/N once the stimulus is complete
// (including Sleep settle and Post baseline), the time estimate includes the post-flight scan, and an
// abort shows the plain cause and next step instead of the internal error text.
const { test, describe } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const PS = require('../static/protocol_status.js');

const root = path.join(__dirname, '..', 'static');
const eegStreamJs = fs.readFileSync(path.join(root, 'modules', 'features', 'eeg_stream.js'), 'utf8');
const aliasingJs = fs.readFileSync(path.join(root, 'modules', 'features', 'aliasing.js'), 'utf8');

const stimulusRow = model => model.rows.find(row => row.label === 'Stimulus').value;
const status = (phase, extra = {}) => ({
    active_run: { run_id: 'run-6', status: 'recording', started_at: '2026-11-15T04:16:00Z' },
    conductor: { phase, planned_blocks: 96, current_block: { index: 0 }, ...extra },
});

describe('stimulus count', () => {
    for (const phase of ['vr_sleep_post_settle', 'baseline_post_running']) {
        test(`${phase}: stimulus_complete shows 96/96 complete`, () => {
            const model = PS.buildProtocolStatusModel(
                status(phase, { stimulus_complete: true, conditions_completed: 96 }),
                { nowMs: Date.parse('2026-11-15T04:58:19Z'), progress: PS.createRunProgressMemory() });
            assert.equal(stimulusRow(model), '96/96 complete');
        });
    }
    test('an aborted Run keeps how far it got', () => {
        const model = PS.buildProtocolStatusModel(
            status('aborted', { stimulus_complete: false, conditions_completed: 40 }),
            { nowMs: Date.parse('2026-11-15T04:58:19Z'), progress: PS.createRunProgressMemory() });
        assert.equal(stimulusRow(model), '40/96 in progress');
    });
    test('without the new fields the old behaviour stays', () => {
        const model = PS.buildProtocolStatusModel(status('condition_running', { current_block: { index: 4 } }),
            { nowMs: Date.parse('2026-11-15T04:30:00Z'), progress: PS.createRunProgressMemory() });
        assert.equal(stimulusRow(model), '5/96 in progress');
    });
});

describe('time estimate includes the post-flight scan', () => {
    const base = { planned_blocks: 96, estimated_total_duration_s: 1592.58, estimated_duration_breakdown: { stimulus: 1500, pre: 92.58 } };
    test('remaining time at Sleep settle covers the post-flight scan (about 4.5 min)', () => {
        const nowMs = Date.parse('2026-11-15T04:58:19Z');
        const run = { run_id: 'run-6', started_at: '2026-11-15T04:16:34Z' };
        const withScan = PS.projectRunTiming({ conductor: { ...base, phase: 'vr_sleep_post_settle', stimulus_complete: true }, run, nowMs, progress: PS.createRunProgressMemory() });
        assert.ok(withScan.remainingS >= 267, `remaining ${withScan.remainingS}`);
    });
    test('the Run details name the scan', () => {
        const model = PS.buildProtocolStatusModel(status('vr_sleep_post_settle', { ...base, stimulus_complete: true, conditions_completed: 96 }),
            { nowMs: Date.parse('2026-11-15T04:58:19Z'), progress: PS.createRunProgressMemory() });
        assert.ok(model.details.some(line => /post-flight scan/i.test(line)), model.details.join('|'));
    });
});

describe('abort message', () => {
    const RECOVERY = 'Physical semantic transmission requires current-generation marker-mode authority; physical_sd_close_failed: board configuration recovery was required (x), which withdrew the marker-mode authority';
    test('recovery cause becomes the plain cause and next step', () => {
        const out = PS.plainAbortMessage(RECOVERY);
        assert.ok(out.plain.startsWith('The Run was aborted at its end. Board configuration recovery was required'), out.plain);
        assert.match(out.plain, /Switch EEG Off, switch the board off and on, set EEG back to Real, then continue from the campaign page\./);
        assert.doesNotMatch(out.plain, /semantic transmission/);
        assert.equal(out.raw, RECOVERY);
    });
    test('unknown text gets a generic plain sentence and keeps the raw text under details', () => {
        const out = PS.plainAbortMessage('weird_internal_thing <b>');
        assert.match(out.plain, /^The Run was aborted\./);
        assert.doesNotMatch(out.plain, /weird_internal_thing/);
        const html = PS.abortLogHtml('weird_internal_thing <b>');
        assert.match(html, /<details><summary>details<\/summary>weird_internal_thing &lt;b&gt;<\/details>/);
    });
    test('the page uses it for the abort line', () => {
        assert.match(aliasingJs, /abortLogHtml\(abortReason\)/);
        // The abort line is written once, by aliasing.js; eeg_stream.js hands it the reason.
        assert.match(eegStreamJs, /logRunAbortOnce\(data\.abort_reason/);
    });
});
