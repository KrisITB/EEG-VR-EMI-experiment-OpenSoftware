// D-144 E1 fix 2: the VR Preview overlay's Refresh, Capture (epoch) and Frame
// fields come from ONE snapshot (the frame the preview shows), so they change
// together and never disagree; Frame no longer ticks with every status poll.
const { test, describe } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { createPreviewOverlayState, epochCaptureText, followProgress } = require('../static/preview_overlay.js');

const at = (h, m, s) => new Date(2026, 10, 21, h, m, s).getTime();

describe('previewOverlayState', () => {
    test('before any frame: commanded rate from the status block, no capture, no frame', () => {
        const st = createPreviewOverlayState();
        assert.deepEqual(st.view({ runId: 'r3', commandedHz: 72 }), { refresh: '72 Hz', capture: '--', captureFile: '', frame: '--' });
    });

    test('Refresh, epoch and frame time come from the same snapshot', () => {
        const st = createPreviewOverlayState();
        st.noteFrame({ runId: 'r3', label: 'epoch_005', refreshHz: 72, at: at(10, 3, 41) });
        const v = st.view({ runId: 'r3', commandedHz: 90 });
        assert.equal(v.refresh, '72 Hz');
        assert.equal(v.capture, 'epoch 6');
        assert.equal(v.captureFile, 'epoch_005');
        assert.equal(v.frame, 'captured 10:03:41');
    });

    test('status polls between frames change nothing (no flicker, no drift)', () => {
        const st = createPreviewOverlayState();
        st.noteFrame({ runId: 'r3', label: 'epoch_005', refreshHz: 72, at: at(10, 3, 41) });
        const first = st.view({ runId: 'r3', commandedHz: 90, now: at(10, 3, 42) });
        for (let i = 0; i < 10; i += 1) {
            assert.deepEqual(st.view({ runId: 'r3', commandedHz: i % 2 ? 80 : 90, now: at(10, 3, 43 + i) }), first);
        }
    });

    test('a new frame moves all three together', () => {
        const st = createPreviewOverlayState();
        st.noteFrame({ runId: 'r3', label: 'epoch_005', refreshHz: 72, at: at(10, 3, 41) });
        st.noteFrame({ runId: 'r3', label: 'epoch_006', refreshHz: 120, at: at(10, 4, 1) });
        assert.deepEqual(st.view({ runId: 'r3', commandedHz: 72 }), { refresh: '120 Hz', capture: 'epoch 7', captureFile: 'epoch_006', frame: 'captured 10:04:01' });
    });

    test('a frame from another Run is never shown', () => {
        const st = createPreviewOverlayState();
        st.noteFrame({ runId: 'r1', label: 'epoch_005', refreshHz: 90, at: at(9, 0, 0) });
        assert.deepEqual(st.view({ runId: 'r3', commandedHz: 72 }), { refresh: '72 Hz', capture: '--', captureFile: '', frame: '--' });
    });

    test('a frame without a rate uses the commanded rate once, frozen with the snapshot', () => {
        const st = createPreviewOverlayState();
        st.noteFrame({ runId: 'r3', label: 'session_start', refreshHz: null, commandedHz: 72, at: at(10, 0, 0) });
        assert.equal(st.view({ runId: 'r3', commandedHz: 120 }).refresh, '72 Hz');
    });
});

describe('epochCaptureText (0-based file label -> 1-based operator number)', () => {
    test('label epoch_005 shows epoch 6, total shown when known', () => {
        assert.deepEqual(epochCaptureText({ label: 'epoch_005', total: 96 }), { text: 'epoch 6/96', file: 'epoch_005' });
    });
    test('total omitted when unknown', () => {
        assert.equal(epochCaptureText({ label: 'epoch_000' }).text, 'epoch 1');
        assert.equal(epochCaptureText({ label: 'epoch_000', total: 0 }).text, 'epoch 1');
    });
    test('sequence_index is used when the event carries it; filename is the file', () => {
        const r = epochCaptureText({ label: 'epoch_095', sequenceIndex: 95, total: 96, filename: 'epoch_095.png' });
        assert.deepEqual(r, { text: 'epoch 96/96', file: 'epoch_095.png' });
    });
    test('non-epoch labels are unchanged', () => {
        assert.deepEqual(epochCaptureText({ label: 'session_start', sequenceIndex: null, total: 96 }), { text: 'session_start', file: '' });
        assert.deepEqual(epochCaptureText({ label: 'condition change' }), { text: 'condition change', file: '' });
    });
});

describe('followProgress (panel follows the screengrab event, never back, never past planned)', () => {
    const base = { activeIndex: 4, completedThrough: 3 };
    test('event for a later epoch advances the panel', () => {
        assert.deepEqual(followProgress(base, 5, 96), { activeIndex: 5, completedThrough: 4 });
    });
    test('event not newer than the status keeps the status', () => {
        assert.deepEqual(followProgress(base, 4, 96), base);
        assert.deepEqual(followProgress(base, 2, 96), base);
    });
    test('no regress: status already ahead of the event', () => {
        assert.deepEqual(followProgress({ activeIndex: 7, completedThrough: 6 }, 5, 96), { activeIndex: 7, completedThrough: 6 });
    });
    test('never beyond planned', () => {
        assert.deepEqual(followProgress(base, 500, 96), { activeIndex: 95, completedThrough: 94 });
        assert.deepEqual(followProgress(base, 5, 0), base);
    });
    test('no event index, or a finished run, changes nothing', () => {
        assert.deepEqual(followProgress(base, null, 96), base);
        assert.deepEqual(followProgress({ activeIndex: null, completedThrough: 95 }, 3, 96, true), { activeIndex: null, completedThrough: 95 });
    });
    test('between epochs (no active index): event ahead of completed advances', () => {
        assert.deepEqual(followProgress({ activeIndex: null, completedThrough: 4 }, 6, 96), { activeIndex: 6, completedThrough: 5 });
        assert.deepEqual(followProgress({ activeIndex: null, completedThrough: 4 }, 4, 96), { activeIndex: null, completedThrough: 4 });
    });
    test('state keeps the highest epoch seen per run', () => {
        const st = createPreviewOverlayState();
        st.noteFrame({ runId: 'r3', label: 'epoch_005', sequenceIndex: 5, at: 1 });
        st.noteFrame({ runId: 'r3', label: 'session_start', at: 2 });
        st.noteFrame({ runId: 'r3', label: 'epoch_003', sequenceIndex: 3, at: 3 });
        assert.equal(st.followIndex('r3'), 5);
        assert.equal(st.followIndex('r4'), null);
    });
});

describe('page wiring', () => {
    const root = path.join(__dirname, '..', 'static');
    test('index.html loads the module and labels the field as commanded', () => {
        const html = fs.readFileSync(path.join(root, 'index.html'), 'utf8');
        assert.match(html, /preview_overlay\.js/);
        assert.match(html, /<span>Refresh \(commanded\)<\/span>/);
    });
    test('aliasing.js writes the three fields from the one snapshot', () => {
        const src = fs.readFileSync(path.join(root, 'modules', 'features', 'aliasing.js'), 'utf8');
        assert.match(src, /experimentPreviewOverlayState\.view\(/);
        assert.doesNotMatch(src, /s ago`/);
    });
    test('aliasing.js shows 1-based epoch and lets the panel follow the event', () => {
        const src = fs.readFileSync(path.join(root, 'modules', 'features', 'aliasing.js'), 'utf8');
        assert.match(src, /epochCaptureText/);
        assert.match(src, /followProgress/);
    });
});
