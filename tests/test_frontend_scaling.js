const jsdom = require('jsdom');
const { JSDOM } = jsdom;
const fs = require('fs');

const indexHtml = fs.readFileSync('static/index.html', 'utf8');
const eegFftJs = fs.readFileSync('static/eeg_fft.js', 'utf8');
const stateJs = fs.readFileSync('static/modules/core/state.js', 'utf8');
const eegStreamJs = fs.readFileSync('static/modules/features/eeg_stream.js', 'utf8');

const dom = new JSDOM(indexHtml, { runScripts: 'dangerously' });
const window = dom.window;
window.Date.now = () => 100000;
window.fetch = async () => ({ ok: true });
// The scaling tests exercise data/range logic only; keep jsdom's unimplemented
// canvas backend from obscuring the pass/fail summary with unrelated warnings.
window.HTMLCanvasElement.prototype.getContext = () => null;

// Inject Mocks via script tag
const s0 = window.document.createElement('script');
s0.textContent = `
window.SmoothieChart = function(opts) {
    this.options = opts || {};
    this.seriesSet = [];
    this.streamTo = function() {};
    this.addTimeSeries = function(ts, opts) { this.seriesSet.push({ts, opts}); };
    this.removeTimeSeries = function() {};
    this.render = function() {};
};
window.TimeSeries = function() {
    this.data = [];
    this.append = function(time, val) { this.data.push({time, val}); };
};
`;
window.document.head.appendChild(s0);

const fftHelpers = window.document.createElement('script');
fftHelpers.textContent = eegFftJs;
window.document.head.appendChild(fftHelpers);

// Inject JS
const s1 = window.document.createElement('script');
s1.textContent = stateJs;
window.document.body.appendChild(s1);

const s2 = window.document.createElement('script');
s2.textContent = eegStreamJs;
window.document.body.appendChild(s2);

try {
    console.log("Running TDD Frontend Scaling Tests...");

    // 1. Test eegYRange with new limits
    // A 10uV signal should fill the plot with only 10% headroom.
    const range = { min: 0, max: 10 };
    const result = window.eegYRange(range, { minSpan: 8 });
    if (Math.abs(result.min - -0.5) > 1e-9 || Math.abs(result.max - 10.5) > 1e-9) {
        throw new Error(`eegYRange failed: Expected [-0.5, 10.5], got [${result.min}, ${result.max}]`);
    }
    console.log("PASS: eegYRange bounds small signals correctly.");

    // Normalization controls only whitening. They must not visually mutate or
    // send the independent backend filter selection.
    window.setNormalizationMode('strict');
    if (!window.document.querySelector('#fftNormalizationControl [data-value="strict"]').classList.contains('active')) {
        throw new Error("strict normalization button did not activate");
    }
    if (!window.document.querySelector('#filterSegmentedControl [data-value="full"]').classList.contains('active')) {
        throw new Error("normalization control changed the backend filter appearance");
    }
    window.setNormalizationMode('raw');
    console.log("PASS: FFT normalization and backend filter controls remain independent.");

    const readouts = dom.window.eval(`(() => {
        eegMainsInterferenceEnabled = false;
        return fftComponentReadoutGroups([
            { startHz: 24.8, endHz: 25.2, hz: 25, mag: 0.28 },
            { startHz: 49.8, endHz: 50.2, hz: 50, mag: 0.22 },
        ], 125, 62.5).mains;
    })()`);
    if (!readouts.title.includes('emulator source disabled')) throw new Error("disabled mains source was not disclosed");
    if (readouts.rows.length !== 2) throw new Error(`aliased duplicate probes were not consolidated: ${readouts.rows.length}`);
    if (!readouts.rows.some(row => row.label.includes('H2 100 Hz / H3 150 Hz → 25 Hz bin'))) {
        throw new Error("colliding H2/H3 alias was not explained");
    }
    if (readouts.rows.some(row => row.label.includes('EMI'))) throw new Error("spectral probe was mislabeled as detected EMI");
    if (!readouts.rows.every(row => row.value.startsWith('background bin'))) {
        throw new Error("disabled mains source bins were presented as injected line power");
    }
    console.log("PASS: line-power readouts disclose source state and consolidate aliased bins.");

    // 2. The buffered display clock was introduced in 251deee to keep live
    // rendering 500ms behind incoming samples. Changing the visible window
    // must preserve that playback position instead of clearing live history.
    dom.window.eval('resetStreamPlaybackState(true);');
    if (dom.window.eval('streamDisplayClockMs') !== 99500) throw new Error("500ms display buffer not initialized");
    dom.window.eval('streamDisplayClockMs = 50000;');
    window.setStreamWindow(5000); 
    if (dom.window.eval('streamWindowMs') !== 5000) throw new Error("streamWindowMs not updated");
    if (dom.window.eval('streamDisplayClockMs') !== 50000) throw new Error("setStreamWindow changed the playback clock");
    console.log("PASS: display buffering and window changes preserve playback position.");

    // 3. Test handleStreamSample queues items and decoupling clock
    dom.window.eval('streamDisplayClockMs = null; streamLogicalWriteClockMs = null;');
    
    // First sample arrives
    window.enqueueStreamPlaybackSample([0], 100000);
    if (dom.window.eval('streamDisplayClockMs') !== 100000) throw new Error("display clock not initialized");
    if (dom.window.eval('streamLogicalWriteClockMs') !== 100000) throw new Error("logical clock not initialized");

    // Let's run a consume step
    window.eegDisplaySampleRateHz = 250;
    window.consumeStreamPlaybackSamples();
    // The logical clock tracks the latest authoritative source timestamp; it
    // is not synthesized from the nominal sample rate during consumption.
    const finalClock = dom.window.eval('streamLogicalWriteClockMs');
    if (finalClock !== 100000) throw new Error(`Logical clock changed from source timestamp: ${finalClock}`);
    if (dom.window.eval('streamPlaybackQueue.length') !== 0) throw new Error("queued sample was not consumed");
    console.log("PASS: streamLogicalWriteClockMs retains the source timestamp.");

    // Chunk arrival jitter must not compress or stretch the EEG waveform.
    // Only the first chunk anchors to wall time; following chunks advance at
    // the source sample period unless there is a genuine long source gap.
    dom.window.eval('resetStreamPlaybackState(true);');
    const chunkTiming = dom.window.eval(`(() => {
        const first = enqueueIncomingStreamChunk([[1], [2], [3], [4], [5]], 125, 100000);
        const second = enqueueIncomingStreamChunk([[6], [7], [8]], 125, 100137);
        return {
            first,
            second,
            timestamps: streamPlaybackQueue.map(item => item.timestampMs),
        };
    })()`);
    const expectedTimestamps = [99968, 99976, 99984, 99992, 100000, 100008, 100016, 100024];
    if (JSON.stringify(chunkTiming.timestamps) !== JSON.stringify(expectedTimestamps)) {
        throw new Error(`arrival jitter changed nominal sample spacing: ${JSON.stringify(chunkTiming.timestamps)}`);
    }
    if (chunkTiming.second.reanchored) throw new Error("ordinary arrival jitter reanchored the sample clock");
    if (chunkTiming.second.arrivalDriftMs !== 113) throw new Error(`unexpected arrival drift: ${chunkTiming.second.arrivalDriftMs}`);
    const longGapTiming = dom.window.eval('enqueueIncomingStreamChunk([[9]], 125, 102500);');
    if (!longGapTiming.reanchored || longGapTiming.lastTimestampMs !== 102500) {
        throw new Error(`genuine source gap was not preserved: ${JSON.stringify(longGapTiming)}`);
    }
    console.log("PASS: WebSocket chunk jitter cannot distort live EEG sample spacing.");

    dom.window.eval('wsOutageDiagnosticLastAt = 0;');
    if (!dom.window.eval('claimWebSocketOutageDiagnostic(20000)')) {
        throw new Error("first WebSocket outage diagnostic was not claimed");
    }
    if (dom.window.eval('claimWebSocketOutageDiagnostic(20001)')) {
        throw new Error("WebSocket outage diagnostic throttle admitted a duplicate");
    }
    console.log("PASS: WebSocket outage diagnostics are throttled per outage.");

    // 4. Filter acknowledgement is UI metadata only. The FFT ring keeps the
    // arriving samples it already has and consumes subsequent `data` samples.
    dom.window.eval(`
        fftBuffer = Array.from({ length: FFT_SIZE }, () => Array(NUM_CHANNELS).fill(1));
        eegFilterMode = 'full';
        eegPendingFilterMode = null;
        ws = { readyState: WebSocket.OPEN, send: () => {} };
    `);
    window.requestEegFilterMode('notch');
    if (dom.window.eval('fftBuffer.length') !== 512) throw new Error("filter request cleared the FFT ring");
    dom.window.eval(`syncFilterMetadata({
        filter_mode: 'notch',
        filter_applied: true,
        display_mode: 'filtered',
    }, { streamPayload: true });`);
    if (dom.window.eval('fftBuffer.length') !== 512) throw new Error("filter acknowledgement cleared the FFT ring");
    if (dom.window.eval('eegFilterMode') !== 'notch') throw new Error("active filter acknowledgement was not recorded");
    if (dom.window.eval('eegPendingFilterMode') !== null) throw new Error("pending filter was not acknowledged");
    console.log("PASS: FFT remains continuous and filter-agnostic across backend filter changes.");

    console.log("ALL TESTS PASSED SUCCESSFULLY");
    dom.window.close();
} catch (e) {
    console.error("FAILED:", e.stack);
    dom.window.close();
    process.exit(1);
}
