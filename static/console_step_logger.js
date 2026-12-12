// Quiet page console (D1). The Campaign page console gets ONE line per step
// change, plus WARN/FAIL lines; the fixed context (protocol, run directory,
// settling and epoch levels) is written once per Run as a header, and live
// progress (ETA, counters) stays in the status panel. Display only.

(function attachConsoleStepLogger(root, factory) {
    if (typeof module !== 'undefined' && module.exports) {
        module.exports = factory();
        return;
    }
    root.ConsoleStepLogger = factory();
})(typeof globalThis !== 'undefined' ? globalThis : this, function createConsoleStepLoggerApi() {
    const HEADER_PREFIXES = ['Protocol:', 'Run dir:', 'Settling levels:', 'Epoch and guard levels:', 'Timing levels:'];
    // Status-panel rows whose change is worth a line; live ones are not listed.
    const FIELD_ROWS = ['Pre-flight', 'Post-flight impedance', 'SD handoff', 'Analysis readiness'];
    const FIELD_DETAILS = [['VR ACK:', 'VR ACK'], ['Abort:', 'Abort'], ['Action:', 'Action']];

    function clockText(date) {
        const pad = n => String(n).padStart(2, '0');
        return `${pad(date.getHours())}:${pad(date.getMinutes())}:${pad(date.getSeconds())}`;
    }

    // BrainFlow / board command chatter ("sending `X to the board") is not for the operator.
    function isBoardChatterLine(text) {
        return /^\s*sending\s+\S+\s+to the board\b/i.test(String(text ?? ''));
    }

    function createConsoleStepLogger({ clock = () => new Date(), write } = {}) {
        let runId = null;
        let stepKey = null;
        let lastFields = {};
        let lastWarnText = null;
        let lastCounts = null;
        const out = (text, level) => write({ time: clockText(clock()), text, level });

        function report(snapshot) {
            if (!snapshot) return;
            let level = snapshot.level || 'info';
            let status = snapshot.status;
            const fields = snapshot.fields || {};
            if (snapshot.runId !== runId) {
                runId = snapshot.runId;
                stepKey = null;
                lastFields = {};
                lastWarnText = null;
                lastCounts = null;
                const header = Array.isArray(snapshot.header) ? snapshot.header.filter(Boolean) : [];
                out(`Run ${runId || '(none)'}${header.length ? ` | ${header.join(' | ')}` : ''}`, 'info');
            }
            // Timing: a line is raised only when a count of this run goes up.
            const counts = snapshot.timingCounts;
            if (counts) {
                const rose = name => counts[name] > (lastCounts ? lastCounts[name] : 0);
                const raised = rose('critical') ? 'CRITICAL' : (rose('warning') || rose('sequence') ? 'WARN' : '');
                if (raised) {
                    status = `${raised} timing (run so far: ${counts.text})`;
                    level = raised === 'CRITICAL' || level === 'error' ? 'error' : 'warning';
                } else {
                    status = counts.critical || counts.warning || counts.sequence ? '' : 'PASS';
                }
                lastCounts = counts;
            }
            const hasCount = Number.isFinite(snapshot.done) && Number.isFinite(snapshot.total) && snapshot.total > 0;
            const hz = Number.isFinite(snapshot.hz) && snapshot.hz > 0 ? snapshot.hz : null;
            const key = `${snapshot.step}|${hasCount ? snapshot.done : ''}|${hz ?? ''}`;
            const stepChanged = key !== stepKey;
            const warn = level === 'warning' || level === 'error';
            const changed = Object.keys(fields).filter(name => lastFields[name] !== fields[name]);
            const text = `${hasCount ? `step ${snapshot.done}/${snapshot.total} ` : 'step '}${snapshot.step}`
                + `${hz !== null ? ` @ ${Math.round(hz)} Hz` : ''}`
                + `${status ? ` ${status}` : ''}`
                + changed.map(name => ` | ${name}: ${fields[name]}`).join('');
            if (stepChanged) {
                stepKey = key;
                lastFields = { ...fields };
                lastWarnText = warn ? text : null;
                out(text, level);
                return;
            }
            if (warn && text !== lastWarnText) {
                lastWarnText = text;
                lastFields = { ...fields };
                out(text, level);
                return;
            }
            if (!warn) lastWarnText = null;
            if (changed.length) {
                // Review (D1): a tracked field (SD handoff, VR ACK, Abort, ...) changed while the step did not.
                lastFields = { ...fields };
                out(text, level);
            }
        }

        // Operator-initiated and device/connection messages: never suppressed.
        function pass(entry) {
            write({ time: clockText(clock()), text: entry.text, level: entry.level || 'info' });
        }

        // realign D1/G3: a new attempt of the same run_id prints its own Run header.
        function reset() {
            runId = undefined;
            stepKey = null;
            lastFields = {};
            lastWarnText = null;
            lastCounts = null;
        }

        return { report, pass, reset };
    }

    function snapshotFromModel(model) {
        const run = model.activeRun || model.lastCompletedRun || {};
        const row = label => (model.rows || []).find(r => r.label === label)?.value;
        const details = Array.isArray(model.details) ? model.details : [];
        const stim = /^(\d+)\/(\d+)/.exec(String(row('Stimulus') || ''));
        // With counts, report() decides the timing word and level from what is new.
        // A summary without counts keeps the level word shown in the panel row.
        const counts = model.timingCounts || null;
        const timing = counts ? '' : String(row('Timing QC') || '').split('|')[0].trim().toUpperCase();
        const status = ['WARN', 'FAIL', 'CRITICAL'].includes(timing) ? timing : (timing === 'PASS' ? 'PASS' : '');
        const level = timing === 'WARN' ? 'warning' : (['FAIL', 'CRITICAL'].includes(timing) ? 'error' : 'info');
        const fields = {};
        FIELD_ROWS.forEach(label => { const v = row(label); if (v) fields[label] = v; });
        FIELD_DETAILS.forEach(([prefix, name]) => {
            const d = details.find(line => line.startsWith(prefix));
            if (d) fields[name] = d.slice(prefix.length).trim();
        });
        return {
            runId: run.run_id || '',
            step: row('Current step') || '',
            done: stim ? Number(stim[1]) : NaN,
            total: stim ? Number(stim[2]) : NaN,
            hz: Number.isFinite(model.currentRateHz) && model.currentRateHz > 0 ? model.currentRateHz : null,
            status,
            timingCounts: counts,
            level: level === 'info' && model.badgeTone === 'warning' ? 'warning' : level,
            header: details.filter(line => HEADER_PREFIXES.some(p => line.startsWith(p))),
            fields,
        };
    }

    return { createConsoleStepLogger, snapshotFromModel, isBoardChatterLine, clockText };
});
