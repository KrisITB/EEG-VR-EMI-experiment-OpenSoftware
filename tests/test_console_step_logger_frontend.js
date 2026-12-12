// D1 "quiet page console": the Campaign page console writes a line only when the
// step changes (or on WARN/FAIL); live progress stays in the status panel.
const { test, describe } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { createConsoleStepLogger, snapshotFromModel, isBoardChatterLine } = require('../static/console_step_logger.js');
const { buildProtocolStatusModel } = require('../static/protocol_status.js');

function rig() {
    const lines = [];
    let now = Date.UTC(2026, 10, 21, 10, 0, 0);
    const clock = () => new Date(now);
    const logger = createConsoleStepLogger({ clock, write: (entry) => lines.push(entry) });
    return { lines, logger, tick: (s) => { now += s * 1000; } };
}
const snap = (over = {}) => ({
    runId: 'run_001', step: 'Condition running', done: 5, total: 96, status: 'PASS', level: 'info',
    header: ['Protocol: H1', 'Run dir: data/run_001', 'Settling levels: WARN above 5 ms', 'Epoch and guard levels: WARN above 1 ms'],
    fields: { 'SD handoff': 'pending' },
    ...over,
});

describe('step line carries the frequency (D-144 E1 fix 3)', () => {
    test('step 6/96 Stimulus running @ 72 Hz PASS', () => {
        const { lines, logger } = rig();
        logger.report(snap({ step: 'Stimulus running', done: 6, hz: 72, fields: {} }));
        assert.equal(lines[lines.length - 1].text, 'step 6/96 Stimulus running @ 72 Hz PASS');
    });

    test('an unknown Hz omits the @ part', () => {
        const { lines, logger } = rig();
        logger.report(snap({ step: 'Stimulus running', done: 6, fields: {} }));
        assert.equal(lines[lines.length - 1].text, 'step 6/96 Stimulus running PASS');
    });

    test('a Hz change within a step key counts as a step change', () => {
        const { lines, logger } = rig();
        logger.report(snap({ done: 6, hz: 72 }));
        const n = lines.length;
        logger.report(snap({ done: 6, hz: 72 }));
        assert.equal(lines.length, n);
        logger.report(snap({ done: 6, hz: 90 }));
        assert.equal(lines.length, n + 1);
        assert.match(lines[n].text, /@ 90 Hz/);
    });

    test('snapshotFromModel takes the Hz of the current step from the running plan', () => {
        const plan = [80, 120, 72, 90, 90, 72, 120, 80];
        const model = buildProtocolStatusModel({
            active_run: { run_id: 'r3', status: 'running', config: { aliasing_sequence: { sequence: plan } } },
            conductor: { phase: 'condition_running', planned_blocks: 96, current_block: { index: 5 } },
        });
        assert.equal(snapshotFromModel(model).hz, 72);
        const none = buildProtocolStatusModel({
            active_run: { run_id: 'r3', status: 'running', config: {} },
            conductor: { phase: 'condition_running', planned_blocks: 96, current_block: { index: 5 } },
        });
        assert.equal(snapshotFromModel(none).hz, null);
    });
});

describe('consoleStepLogger', () => {
    test('rule 1: an unchanged status writes no new line (ETA/counters never reach the log)', () => {
        const { lines, logger, tick } = rig();
        logger.report(snap());
        const n = lines.length;
        for (let i = 0; i < 30; i += 1) { tick(3); logger.report(snap({ fields: { 'SD handoff': 'pending' }, live: { eta: `${i}m` } })); }
        assert.equal(lines.length, n);
    });

    test('rule 2: a step change writes ONE line with time, step, N/96, status and only changed fields', () => {
        const { lines, logger, tick } = rig();
        logger.report(snap());
        const before = lines.length;
        tick(5);
        logger.report(snap({ done: 6, fields: { 'SD handoff': 'pending' } }));
        assert.equal(lines.length, before + 1);
        const last = lines[lines.length - 1];
        assert.equal(last.time, '10:00:05');
        assert.equal(last.text, 'step 6/96 Condition running PASS');
        tick(5);
        logger.report(snap({ done: 7, fields: { 'SD handoff': 'copied' } }));
        assert.equal(lines[lines.length - 1].text, 'step 7/96 Condition running PASS | SD handoff: copied');
        assert.doesNotMatch(lines[lines.length - 1].text, /Protocol|Run dir|levels|ETA/);
    });

    test('rule 3: WARN and FAIL pass even with no step change; an identical repeat does not flood', () => {
        const { lines, logger } = rig();
        logger.report(snap());
        const n = lines.length;
        logger.report(snap({ status: 'WARN', level: 'warning' }));
        assert.equal(lines.length, n + 1);
        assert.equal(lines[n].level, 'warning');
        logger.report(snap({ status: 'WARN', level: 'warning' }));
        assert.equal(lines.length, n + 1);
        logger.report(snap({ status: 'FAIL', level: 'error' }));
        assert.equal(lines.length, n + 2);
        assert.equal(lines[n + 1].level, 'error');
    });

    test('review: a changed field on an UNCHANGED step (SD handoff / VR ACK / Abort) is written, once', () => {
        const { lines, logger, tick } = rig();
        logger.report(snap());
        tick(3);
        logger.report(snap({ fields: { 'SD handoff': 'FAILED: card not closed' } }));
        assert.equal(lines.length, 3, 'header + step line + the changed field must not be silently dropped');
        assert.match(lines[2].text, /SD handoff: FAILED: card not closed/);
        assert.doesNotMatch(lines[2].text, /Protocol|Run dir/);
        tick(3);
        logger.report(snap({ fields: { 'SD handoff': 'FAILED: card not closed' } }));
        assert.equal(lines.length, 3, 'the same value again writes nothing');
    });

    test('rule 4: the header prints once per Run and again when the Run changes', () => {
        const { lines, logger } = rig();
        logger.report(snap());
        logger.report(snap({ done: 6 }));
        const headers = () => lines.filter(l => /Protocol: H1/.test(l.text));
        assert.equal(headers().length, 1);
        assert.match(headers()[0].text, /run_001/);
        assert.match(headers()[0].text, /Settling levels/);
        logger.report(snap({ runId: 'run_002', done: 0 }));
        assert.equal(headers().length, 2);
    });

    test('rule 5: operator messages and errors are never suppressed; board chatter is dropped', () => {
        const { lines, logger } = rig();
        for (let i = 0; i < 3; i += 1) logger.pass({ text: 'Button pressed: Abort', level: 'info' });
        assert.equal(lines.length, 3);
        assert.equal(isBoardChatterLine('sending `X to the board'), true);
        assert.equal(isBoardChatterLine('sending ~4 to the board'), true);
        assert.equal(isBoardChatterLine('Board connected on /dev/ttyUSB0'), false);
        assert.equal(isBoardChatterLine('Connection error: device lost'), false);
    });

    test('adapter: snapshotFromModel takes fixed context to the header and drops ETA', () => {
        const model = buildProtocolStatusModel({
            active_run: { run_id: 'r1', status: 'running', hypothesis_name: 'H1', run_dir: 'data/r1', planned_blocks: 96 },
            conductor: { phase: 'condition_running', planned_blocks: 96, current_block: { index: 4 } },
        });
        const s = snapshotFromModel(model);
        assert.equal(s.runId, 'r1');
        assert.equal(s.total, 96);
        assert.ok(s.header.some(l => l.startsWith('Protocol:')));
        assert.ok(s.header.some(l => l.startsWith('Run dir:')));
        assert.ok(!JSON.stringify(s.fields).includes('ETA'));
    });

    test('wiring: eeg_stream.js uses the logger, index.html loads it', () => {
        const stream = fs.readFileSync(path.join(__dirname, '../static/modules/features/eeg_stream.js'), 'utf8');
        const html = fs.readFileSync(path.join(__dirname, '../static/index.html'), 'utf8');
        assert.match(stream, /ConsoleStepLogger/);
        assert.match(html, /console_step_logger\.js/);
    });
});

// B3: a step line's level is about what is new, not the worst level of the whole run.
describe('timing level on step lines', () => {
    const model = (phase, index, timing) => buildProtocolStatusModel({
        active_run: { run_id: 'r1', status: 'running', planned_blocks: 96 },
        conductor: { phase, planned_blocks: 96, current_block: { index }, timing_qc: timing },
    });
    const qc = (critical, warning, extra = {}) => ({
        overall_qc_level: critical ? 'CRITICAL' : (warning || extra.sequence_qc_level === 'WARN' ? 'WARN' : 'PASS'),
        sequence_qc_level: 'PASS', interval_count: 1 + critical + warning,
        critical_count: critical, warning_count: warning, ...extra,
    });
    const run = steps => {
        const lines = [];
        const logger = createConsoleStepLogger({ write: e => lines.push(e), clock: () => new Date(0) });
        steps.forEach(([phase, index, timing]) => logger.report(snapshotFromModel(model(phase, index, timing))));
        return lines.filter(l => !l.text.startsWith('Run '));
    };

    test('after one critical interval, later steps are info and do not repeat the word', () => {
        const lines = run([
            ['condition_running', 0, qc(0, 0)],
            ['condition_running', 1, qc(1, 0)],
            ['condition_running', 2, qc(1, 0)],
            ['inter_epoch_stabilization', 3, qc(1, 0)],
        ]);
        assert.deepEqual(lines.map(l => l.level), ['info', 'error', 'info', 'info']);
        assert.match(lines[0].text, / PASS/);
        assert.match(lines[1].text, /CRITICAL timing \(run so far: 1 critical, 0 warnings\)/);
        assert.doesNotMatch(lines[2].text + lines[3].text, /CRITICAL|PASS/);
    });

    test('a further critical or warning raises its own line, also within the same step', () => {
        const lines = run([
            ['condition_running', 1, qc(1, 0)],
            ['condition_running', 1, qc(2, 0)],
            ['condition_running', 1, qc(2, 0)],
            ['condition_running', 1, qc(2, 1)],
        ]);
        assert.deepEqual(lines.map(l => l.level), ['error', 'error', 'warning']);
        assert.match(lines[1].text, /2 critical/);
        assert.match(lines[2].text, /WARN timing \(run so far: 2 critical, 1 warning\)/);
    });

    test('the whole-sequence total going over its limit warns once', () => {
        const over = qc(0, 0, { sequence_qc_level: 'WARN' });
        const lines = run([['condition_running', 1, over], ['condition_running', 2, over]]);
        assert.deepEqual(lines.map(l => l.level), ['warning', 'info']);
        assert.match(lines[0].text, /whole-sequence total over its limit/);
    });

    test('the panel row says the counts are for the run so far', () => {
        const row = timing => model('condition_running', 1, timing).rows.find(r => r.label === 'Timing QC');
        assert.equal(row(qc(0, 0)).value, 'PASS');
        assert.equal(row(qc(1, 2)).value, 'Run so far: 1 critical, 2 warnings');
        assert.equal(row(qc(1, 2)).tone, 'critical');
        assert.equal(row(qc(0, 0, { sequence_qc_level: 'WARN' })).value,
            'Run so far: 0 critical, 0 warnings, whole-sequence total over its limit');
    });

    test('the worst interval error shows the level of that interval, and no recorded field changes', () => {
        const timing = qc(1, 0, {
            worst_interval_abs_duration_error_ms: 900,
            worst_interval: { interval_type: 'refresh_stabilization', qc_level: 'WARNING', duration_error_ms: 900 },
        });
        const before = JSON.stringify(timing);
        const details = model('condition_running', 1, timing).details;
        assert.ok(details.includes('Worst interval error: +900.0 ms (largest error; level of that interval: WARN)'), details.join('\n'));
        assert.equal(JSON.stringify(timing), before);
    });
});
