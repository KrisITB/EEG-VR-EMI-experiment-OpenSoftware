// VR Preview overlay snapshot (display only). The overlay's Refresh, Capture
// (epoch) and Frame fields all describe ONE thing, the frame the preview is
// showing, so they are taken from one snapshot written when that frame arrives
// and change together. A status poll between frames changes nothing.

(function attachPreviewOverlay(root, factory) {
    if (typeof module !== 'undefined' && module.exports) {
        module.exports = factory();
        return;
    }
    root.PreviewOverlay = factory();
})(typeof globalThis !== 'undefined' ? globalThis : this, function createPreviewOverlayApi() {
    const pad = n => String(n).padStart(2, '0');
    const positive = v => { const n = Number(v); return Number.isFinite(n) && n > 0 ? n : null; };
    const hzText = v => { const n = positive(v); return n === null ? '-- Hz' : `${Math.round(n)} Hz`; };

    // The backend names the screengrab of epoch block N "epoch_NNN" with N
    // counting from 0; the progression panel counts from 1. Show the operator
    // the 1-based number ("epoch 6/96"); the file name stays secondary. Only an
    // "epoch_NNN" label is renamed; any other label is shown as it is.
    const EPOCH_LABEL = /^epoch_(\d+)$/;
    function epochIndexOf({ label = '', sequenceIndex = null } = {}) {
        const m = EPOCH_LABEL.exec(String(label));
        if (!m) return null;
        const seq = sequenceIndex === null || sequenceIndex === undefined || sequenceIndex === '' ? NaN : Number(sequenceIndex);
        if (Number.isInteger(seq) && seq >= 0) return seq;
        return Number(m[1]);
    }
    function epochCaptureText({ label = '--', sequenceIndex = null, total = null, filename = '' } = {}) {
        const index = epochIndexOf({ label, sequenceIndex });
        if (index === null) return { text: String(label), file: '' };
        const n = positive(total);
        const file = filename ? String(filename) : String(label);
        return { text: `epoch ${index + 1}${n === null ? '' : `/${Math.round(n)}`}`, file };
    }

    // The panel moves on the status poll; a screengrab event for a later epoch
    // moves it at the same moment as the overlay. Newer wins; never backwards,
    // never beyond the planned count; a finished run is left alone.
    function followProgress(model, eventIndex, planned, finished = false) {
        const idx = eventIndex === null || eventIndex === undefined ? NaN : Number(eventIndex);
        const cap = Number(planned);
        if (finished || !Number.isInteger(idx) || idx < 0 || !(cap > 0)) return model;
        const target = Math.min(idx, cap - 1);
        const hasActive = model.activeIndex !== null && model.activeIndex !== undefined;
        if (hasActive ? target <= model.activeIndex : target <= model.completedThrough) return model;
        return { activeIndex: target, completedThrough: target - 1 };
    }

    function createPreviewOverlayState() {
        let snapshot = null;
        const maxEpoch = {};
        return {
            // refreshHz: the rate the frame event carried; if absent, the commanded
            // rate at that moment is frozen into the snapshot.
            noteFrame({ runId = null, label = '--', refreshHz = null, commandedHz = null, at = Date.now(), sequenceIndex = null, total = null, filename = '' } = {}) {
                const cap = epochCaptureText({ label, sequenceIndex, total, filename });
                snapshot = { runId, label, capture: cap.text, captureFile: cap.file, refreshHz: positive(refreshHz) ?? positive(commandedHz), at };
                const idx = epochIndexOf({ label, sequenceIndex });
                if (idx !== null) {
                    const key = String(runId);
                    maxEpoch[key] = Math.max(maxEpoch[key] ?? -1, idx);
                }
            },
            // realign D1/G3: a new attempt (same run_id in Main) starts with no frame and no epoch memory.
            reset() {
                snapshot = null;
                Object.keys(maxEpoch).forEach(key => { delete maxEpoch[key]; });
            },
            followIndex(runId = null) {
                const v = maxEpoch[String(runId)];
                return v === undefined ? null : v;
            },
            view({ runId = null, commandedHz = null } = {}) {
                if (!snapshot || (snapshot.runId && runId && snapshot.runId !== runId)) {
                    return { refresh: hzText(commandedHz), capture: '--', captureFile: '', frame: '--' };
                }
                const d = new Date(snapshot.at);
                return {
                    refresh: hzText(snapshot.refreshHz ?? commandedHz),
                    capture: snapshot.capture,
                    captureFile: snapshot.captureFile,
                    frame: `captured ${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`,
                };
            },
        };
    }

    return { createPreviewOverlayState, epochCaptureText, followProgress };
});
