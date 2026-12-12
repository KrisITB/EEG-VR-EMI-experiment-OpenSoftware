// D-144 E1 fix 1: the "Run progression" panel shows the order of the Run that is
// actually running, never the Main experiment's current allocation (Run 1's order).
const { test, describe } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { buildProtocolStatusModel, selectProgressSequence } = require('../static/protocol_status.js');

const RUN1 = [72, 120, 90, 80, 80, 90, 120, 72, 90, 80, 72, 120];
const RUN3 = [80, 120, 72, 90, 90, 72, 120, 80, 72, 90, 80, 120];
const full = plan => Array.from({ length: 8 }, () => plan).flat();

function runStatus(plan, index = 5) {
    return {
        active_run: { run_id: 'run_003', config: { aliasing_sequence: { epoch_count: 96, sequence: plan } } },
        conductor: { phase: 'condition_running', planned_blocks: 96, current_block: { index } },
    };
}

describe('selectProgressSequence', () => {
    test('active Run 3: its own order wins over the Main allocation (Run 1)', () => {
        const status = runStatus(full(RUN3));
        const seq = selectProgressSequence(status, full(RUN1));
        assert.deepEqual(seq.slice(0, 12), RUN3);
        assert.equal(seq.length, 96);
        // Stim 6/96 is index 5: Run 3 says 72, Run 1's order would say 90.
        assert.equal(seq[5], 72);
        assert.equal(full(RUN1)[5], 90);
    });

    test('nested protocol status shape (status.protocol.active_run) is read too', () => {
        const inner = runStatus(full(RUN3));
        const seq = selectProgressSequence({ protocol: { active_run: inner.active_run }, conductor: inner.conductor }, full(RUN1));
        assert.equal(seq[0], 80);
    });

    test('no active Run: the Main allocation preview is kept', () => {
        assert.deepEqual(selectProgressSequence({ conductor: { phase: 'idle' } }, RUN1), RUN1);
        assert.deepEqual(selectProgressSequence(null, RUN1), RUN1);
    });

    test('active Run whose plan is missing never borrows another Run: empty, not Run 1', () => {
        const status = { active_run: { run_id: 'run_003', config: {} }, conductor: { phase: 'condition_running' } };
        assert.deepEqual(selectProgressSequence(status, RUN1), []);
    });

    test('falls back to presentation_order_rates when sequence is absent', () => {
        const status = { active_run: { run_id: 'r', config: { presentation_order_rates: RUN3 } } };
        assert.deepEqual(selectProgressSequence(status, RUN1), RUN3);
    });

    test('model exposes the current step Hz from the active plan', () => {
        const model = buildProtocolStatusModel(runStatus(full(RUN3)));
        assert.equal(model.currentRateHz, 72);
    });
});

describe('page wiring', () => {
    const src = fs.readFileSync(path.join(__dirname, '..', 'static', 'modules', 'features', 'aliasing.js'), 'utf8');
    test('the panel and the planned count use the selector, not latestAliasingSequence directly', () => {
        assert.match(src, /function progressSequence\(/);
        // each body runs from its own `function` line to the next top-level `function` line (code, not comments)
        const body = (name) => {
            const start = src.indexOf(`function ${name}(`);
            const next = src.indexOf('\nfunction ', start + 1);
            return src.slice(start, next === -1 ? undefined : next);
        };
        const panel = body('runStateSequenceProgressHtml');
        assert.doesNotMatch(panel, /latestAliasingSequence/);
        const model = body('protocolProgressModel');
        assert.doesNotMatch(model, /latestAliasingSequence/);
    });
});
