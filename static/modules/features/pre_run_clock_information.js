// Preparation step 3b, second part: the 10-minute clock-timing recording (pm235).
//
// A SECOND recording after the 25-second Cyton-Daisy timing check, with its own
// card file. It is information only: no verdict, it never sets step 3b's status
// or colour and nothing waits for it. The 25-second check (pre_run_timing_check.js)
// is untouched; this module only reads its state to name both card files and to
// know that it is recording.
//   GET/POST /api/diagnostics/testing/clock-timing-information
//   GET      .../{workflow_id}; POST .../{workflow_id}/stop and .../sd/recheck
// Everything shown is the server's, so a reload shows the same thing.
(function preRunClockInformationModule() {
    'use strict';

    const BASE = '/api/diagnostics/testing/clock-timing-information';
    const TIMING = '/api/diagnostics/testing/technical-workflows';
    const CONFIRM_IDS = {
        daisy_attached: 'preRunClockInfoDaisyConfirmed',
        sd_ready: 'preRunClockInfoSdConfirmed',
        input_confirmed: 'preRunClockInfoInputConfirmed',
    };
    const OPEN = ['queued', 'running'];
    const POLL_MS = 2000;
    const IDLE_READ_MS = 15000;
    const NAME_FAST_TRIES = 90; // then the name is still read with the slow reads
    const STATUS_TEXT = {
        queued: 'Starting', running: 'Recording', awaiting_sd: 'Waiting for the SD card',
        complete: 'Done', incomplete: 'Stopped', blocked: 'Not started', interrupted: 'Interrupted',
    };
    const BUSY_REASON = {
        start: 'The recording is starting.', stop: 'The recording is stopping.',
        recheck: 'A card file is being checked. Wait for it to finish.',
        upload: 'A card file is being copied. Wait for it to finish.',
    };

    let latest = null;          // the server's newest state of this recording, or null
    let readState = 'loading';  // 'loading' | 'ok' | 'failed'
    let lastReadAt = 0;
    let generation = 0;         // bumped by every action reply: an older read is dropped
    let busy = null;            // 'start' | 'stop' | 'recheck' | 'upload'
    let nameTries = { id: null, count: 0 };
    let first = null;           // the 25-second check: { id, status, name, attached }
    let firstNameTries = 0;
    let limitsRunning = false;

    function el(id) { return document.getElementById(id); }

    // Same text: nothing is written (a polled, politely announced region).
    function setLine(id, text) {
        const node = el(id);
        if (!node) return;
        if (node.textContent !== (text || '')) node.textContent = text || '';
        node.hidden = !text;
    }
    function setText(id, text) { const node = el(id); if (node && node.textContent !== text) node.textContent = text; }

    function trimmed(value) { return String(value || '').replace(/[.\s]+$/, ''); }
    function failure(err) { return trimmed((err && err.message) || 'no reply from the server'); }
    function ownName() { return (latest && latest.expected_sd_filename) || null; }

    // ------------------------------------------------------------------ what blocks Start

    function otherRecordingReason() {
        if (latest && OPEN.includes(latest.status)) return 'This recording is running.';
        if (first && OPEN.includes(first.status)) return 'The 25-second timing check is recording. Wait for it to finish.';
        if (limitsRunning) return 'The recording-quality limits (step 3) are being measured. Wait for it to finish.';
        const protocol = typeof latestProtocolStatus !== 'undefined' ? latestProtocolStatus : null; // eslint-disable-line no-undef
        if (protocol && protocol.active_run) return 'Another recording is running. Wait for it to finish.';
        const lock = typeof window.getDiagnosticsWorkflowLock === 'function' ? window.getDiagnosticsWorkflowLock() : null;
        // This recording and the 25-second check are known directly (above); a lock
        // read earlier must not hold Start after they ended.
        if (lock && !['clock_timing_information', 'technical_validation'].includes(lock.kind)) {
            return `${lock.title || 'A Diagnostics test'} is running. Wait for it to finish or stop it.`;
        }
        return '';
    }

    // Only what the server said: an unstated source is left to the server to refuse.
    function deviceReason() {
        const shared = window.PreRunSharedState;
        const sources = shared && shared.deviceSources ? shared.deviceSources() : {};
        if (sources.eeg === null) return 'The EEG board is not connected. Connect it first (step 2).';
        if (sources.eeg === 'emulator') return 'This recording needs the real EEG board; the emulator is connected. Connect the real EEG board (step 2).';
        return '';
    }

    function confirmations() {
        const out = {};
        Object.entries(CONFIRM_IDS).forEach(([key, id]) => { out[key] = Boolean(el(id) && el(id).checked); });
        return out;
    }

    function startReason() {
        if (busy) return BUSY_REASON[busy];
        if (readState === 'loading') return 'Reading this recording\'s state from the server.';
        if (readState === 'failed') return 'The page could not read this recording\'s state from the server; it tries again.';
        return otherRecordingReason() || deviceReason()
            || (Object.values(confirmations()).every(Boolean) ? '' : 'Tick all three confirmations first.');
    }

    // ------------------------------------------------------------------ the two card files

    function cardFilesText() {
        const lead = 'This check writes two card files';
        const ownAttached = Boolean(latest && latest.status === 'complete');
        const ownWaiting = Boolean(latest && latest.status === 'awaiting_sd');
        const firstAttached = Boolean(first && first.attached);
        const firstWaiting = Boolean(first && !first.attached && first.status === 'awaiting_sd');
        if (firstAttached && ownAttached) return `${lead}. Both are attached.`;
        if (firstAttached) {
            const name = ownName() ? `: ${ownName()}.` : ownWaiting ? ' (reading its name from the server).' : '.';
            return `${lead}. The 25-second check's file is already attached; copy only the 10-minute recording's file${name}`;
        }
        if (ownAttached) {
            if (!firstWaiting) return `${lead}. The 10-minute recording's file is already attached.`;
            return `${lead}. The 10-minute recording's file is already attached; the 25-second check's file${first.name ? ` ${first.name}` : ''} is still needed (use its own buttons above).`;
        }
        const names = [];
        if (firstWaiting) names.push(`25-second check: ${first.name || 'name not known yet'}.`);
        if (ownWaiting) names.push(`10-minute recording: ${ownName() || 'reading its name from the server'}.`);
        return names.length ? `${lead}: copy both. ${names.join(' ')}`
            : `${lead}: copy both (the 25-second check's file and this recording's file).`;
    }

    // ------------------------------------------------------------------ state lines

    function stateText() {
        if (!latest) return '';
        const reasons = (Array.isArray(latest.blocking_reasons) ? latest.blocking_reasons : []).filter(Boolean).map(trimmed).join('; ');
        const progress = latest.progress || {};
        switch (latest.status) {
        case 'queued':
            return 'Starting the recording. Do not touch the board or the phantom.';
        case 'running': {
            const elapsed = Math.floor(Number(progress.elapsed_s) || 0);
            const length = progress.duration_s == null ? 'seconds so far' : `of ${progress.duration_s} seconds`;
            const markers = latest.markers_sent != null ? ` ${latest.markers_sent} markers sent.`
                : latest.markers_planned != null ? ` ${latest.markers_planned} markers planned.` : '';
            return `Recording: ${elapsed} ${length}.${markers} Do not touch the board or the phantom.`;
        }
        case 'awaiting_sd': {
            const firstWaiting = Boolean(first && !first.attached && first.status === 'awaiting_sd');
            const files = [];
            if (firstWaiting) files.push(first.name || 'the 25-second check\'s card file');
            files.push(ownName() || 'this recording\'s card file');
            const press = firstWaiting
                ? 'each recording\'s own Recheck: "Recheck matched SD" (25-second check) and "Recheck matched SD (10-minute recording)".'
                : '"Recheck matched SD (10-minute recording)".';
            return `Recording finished. To finish: set EEG to Off; switch the board OFF; take out the SD card and copy ${files.join(' and ')} to data/sd_dropzone/; `
                + `put the card back and switch the board ON; set EEG to Real; then press ${press}`;
        }
        case 'complete':
            return `Finished. The card file${ownName() ? ` ${ownName()}` : ''} is attached.${latest.timing_information ? ' The timing information is below.' : ''}`;
        case 'incomplete':
            return `Stopped before the end${reasons ? `: ${reasons}` : ''}. This recording gives no timing information. Start it again when ready.`;
        case 'blocked':
            return `Not started${reasons ? `: ${reasons}` : ''}.`;
        case 'interrupted':
            return 'Interrupted: the server restarted during the recording. Start a new one.';
        default:
            return `State: ${String(latest.status || 'unknown').replace(/_/g, ' ')}.`;
        }
    }

    // Every way a Recheck can end, in plain words; the server's own sentence follows
    // as the detail when the file was not (fully) read.
    function recheckText() {
        const recheck = latest && latest.recheck;
        if (!recheck || !recheck.outcome) return '';
        const name = recheck.filename || ownName() || 'this recording\'s card file';
        const plain = {
            not_ready: 'Recheck: not checked, this recording is not waiting for its card file.',
            recording: 'Recheck: not checked, a recording is running. Press Recheck again when it has finished.',
            name_unavailable: 'Recheck: not checked, the board did not report this recording\'s card file name.',
            not_found: `Recheck: ${name} is not in the drop folder. Copy it from the card to data/sd_dropzone/, then press Recheck again.`,
            scan_running: 'Recheck: another card scan is running. Wait for it to finish, then press Recheck again.',
            refused: `Recheck: ${name} cannot be used.`,
            not_attached: `Recheck: ${name} was checked but not attached to this recording.`,
            computed: 'Recheck: card file attached; the timing information is below.',
            computed_with_limitations: 'Recheck: card file attached; the timing information below is incomplete (see Reason).',
            already_computed: 'Recheck: the timing information was already computed for this recording.',
            error: 'Recheck: could not finish. Press Recheck again.',
        }[recheck.outcome] || `Recheck ended: ${String(recheck.outcome).replace(/_/g, ' ')}.`;
        const done = ['computed', 'already_computed'].includes(recheck.outcome);
        return !done && recheck.message ? `${plain} Detail: ${trimmed(recheck.message)}.` : plain;
    }

    // ------------------------------------------------------------------ the figures

    const COMPARISON_TEXT = { within: 'within limits: yes', outside: 'within limits: no' };

    // A row without a verdict says why: no value ("not measured"), or a value with no
    // limit to set it against ("not compared").
    function comparisonText(metric) {
        if (COMPARISON_TEXT[metric.comparison]) return COMPARISON_TEXT[metric.comparison];
        return typeof metric.measured === 'number' && Number.isFinite(metric.measured) ? 'not compared' : 'not measured';
    }

    // Six significant figures, written out in full (residuals are small numbers of seconds).
    function figure(value, unit) {
        if (typeof value !== 'number' || !Number.isFinite(value)) return '—';
        const text = Number(value.toPrecision(6)).toLocaleString('en-US', { useGrouping: false, maximumSignificantDigits: 6 });
        return unit ? `${text} ${unit}` : text;
    }

    // One row in the step's own detail style (no state colour).
    function row(text, attribute, value) {
        const node = document.createElement('p');
        node.className = 'pre-run-checklist-detail';
        node.textContent = text;
        node.setAttribute(attribute, value || '');
        return node;
    }

    function renderFigures(info) {
        const node = el('preRunClockInfoTable');
        if (!node) return;
        const metrics = info && Array.isArray(info.metrics) ? info.metrics : null;
        const key = metrics ? JSON.stringify(info) : '';
        if ((node.dataset.rendered || '') === key) return; // polled: redraw only a change
        node.dataset.rendered = key;
        node.textContent = '';
        node.hidden = !metrics;
        if (!metrics) return;
        metrics.forEach(m => node.appendChild(row(
            `${m.label || m.key}: measured ${figure(m.measured, m.unit)}, limit ${figure(m.limit, m.unit)}, ${comparisonText(m)}`,
            'data-timing-metric', m.key)));
        if (Number.isInteger(info.anchors_matched) && Number.isInteger(info.anchors_expected)) {
            node.appendChild(row(`${info.anchors_matched} of ${info.anchors_expected} markers matched`, 'data-timing-markers'));
        }
        if (info.unavailable_reason) node.appendChild(row(`Reason: ${trimmed(info.unavailable_reason)}.`, 'data-timing-unavailable'));
        node.appendChild(row('Information only: Main applies these limits to every Run.', 'data-timing-information-only'));
    }

    // ------------------------------------------------------------------ rendering

    function renderControls() {
        const reason = startReason();
        const start = el('preRunClockInfoStart');
        if (start) start.disabled = Boolean(reason);
        setText('preRunClockInfoStartReason', reason);
        const stop = el('preRunClockInfoStop');
        if (stop) {
            stop.hidden = !(latest && OPEN.includes(latest.status));
            stop.disabled = busy === 'stop';
        }
        const waiting = Boolean(latest && latest.status === 'awaiting_sd');
        ['preRunClockInfoRecheckSd', 'preRunClockInfoChooseSd'].forEach(id => {
            const button = el(id);
            if (!button) return;
            button.hidden = !waiting;
            button.disabled = Boolean(busy);
        });
    }

    function render() {
        setText('preRunClockInfoStatus', readState === 'loading' ? 'Reading from the server…'
            : readState === 'failed' ? 'Could not read the state'
                : !latest ? 'Not recorded yet'
                    : STATUS_TEXT[latest.status] || String(latest.status || 'unknown').replace(/_/g, ' '));
        setText('preRunClockInfoCardFiles', cardFilesText());
        setLine('preRunClockInfoResult', stateText());
        setLine('preRunClockInfoRecheckResult', recheckText());
        renderFigures(latest && latest.timing_information);
        renderControls();
    }

    // ------------------------------------------------------------------ reading the server

    async function read(url, take) {
        const started = generation;
        let reply = null;
        try {
            reply = await window.apiGet(url);
        } catch (_err) {
            reply = null;
        }
        if (started !== generation) return; // an action answered meanwhile
        const state = reply ? take(reply) : undefined;
        if (state === undefined) {
            readState = 'failed';
        } else {
            latest = state;
            readState = 'ok';
        }
        render();
    }

    // The newest recording the server holds (page load, and now and then after).
    function refresh() {
        lastReadAt = Date.now();
        return read(BASE, reply => ('latest' in reply ? reply.latest || null : undefined));
    }

    function readOne(id) {
        return read(`${BASE}/${encodeURIComponent(id)}`, reply => (reply.workflow_id === id ? reply : undefined));
    }

    // The 25-second check, from the Diagnostics module's event or our own read.
    function noteFirst(state) {
        if (!state || !state.workflow_id) return;
        const same = first && first.id === state.workflow_id ? first : null;
        if (!same) firstNameTries = 0;
        const scanned = state.sd_scan && ['attached', 'already_attached'].includes(state.sd_scan.outcome);
        first = {
            id: state.workflow_id,
            status: state.status,
            name: state.expected_sd_filename || (same && same.name) || null,
            attached: Boolean(state.status === 'complete' || scanned || (same && same.attached)),
        };
        render();
    }

    // While it records, or waits for its card file without a name, read it ourselves.
    async function readFirst() {
        if (!first) return;
        const recording = OPEN.includes(first.status);
        const nameless = first.status === 'awaiting_sd' && !first.name && !first.attached && firstNameTries < NAME_FAST_TRIES;
        if (!recording && !nameless) return;
        if (nameless) firstNameTries += 1;
        const id = first.id;
        try {
            const reply = await window.apiGet(`${TIMING}/${encodeURIComponent(id)}`);
            if (reply && reply.workflow_id === id && first && first.id === id) noteFirst(reply);
        } catch (_err) { /* the next tick reads again */ }
    }

    async function tick() {
        renderControls();
        const reads = [readFirst()];
        if (busy !== 'start' && busy !== 'stop') {
            const id = latest && latest.workflow_id;
            if (nameTries.id !== id) nameTries = { id, count: 0 };
            const nameless = Boolean(latest && latest.status === 'awaiting_sd' && !latest.expected_sd_filename && nameTries.count < NAME_FAST_TRIES);
            // After a failed read, ask for the latest: the record being read may be gone.
            if (readState === 'ok' && latest && (OPEN.includes(latest.status) || nameless)) {
                if (nameless) nameTries.count += 1;
                reads.push(readOne(id));
            } else if (readState !== 'ok' || Date.now() - lastReadAt >= IDLE_READ_MS) {
                reads.push(refresh());
            }
        }
        await Promise.all(reads);
    }

    // ------------------------------------------------------------------ actions

    function begin(kind) {
        busy = kind;
        renderControls();
    }

    function answered(state) {
        generation += 1;
        latest = state;
        readState = 'ok';
    }

    function elapsedSince(startedAt) { return `${Math.max(0, Math.round((Date.now() - startedAt) / 1000))} s`; }

    // A line that counts up while a long request runs.
    function counting(id, textFor) {
        const startedAt = Date.now();
        const show = () => setLine(id, textFor(elapsedSince(startedAt)));
        show();
        const timer = window.setInterval(show, 1000);
        return () => { window.clearInterval(timer); return elapsedSince(startedAt); };
    }

    async function start() {
        if (startReason()) return;
        begin('start');
        setLine('preRunClockInfoSdFileResult', '');
        setLine('preRunClockInfoActionResult', 'Starting the 10-minute recording...');
        let refused = false;
        try {
            // As the 25-second check: the press is the operator's confirmation, the
            // three others are this block's own ticks.
            answered(await window.apiPost(BASE, { operator_confirmed: true, ...confirmations() }));
            setLine('preRunClockInfoActionResult', '');
        } catch (err) {
            refused = true;
            setLine('preRunClockInfoActionResult', `Not started: ${failure(err)}.`);
        }
        busy = null;
        render();
        if (refused) await refresh();
    }

    async function stop() {
        if (!latest || busy) return;
        const id = latest.workflow_id;
        begin('stop');
        try {
            answered(await window.apiPost(`${BASE}/${encodeURIComponent(id)}/stop`, {}));
            setLine('preRunClockInfoActionResult', '');
        } catch (err) {
            setLine('preRunClockInfoActionResult', `Could not stop the recording: ${failure(err)}. It may still be running.`);
        }
        busy = null;
        render();
    }

    async function recheck() {
        if (!latest || busy) return;
        const id = latest.workflow_id;
        begin('recheck');
        const done = counting('preRunClockInfoActionResult',
            elapsed => `Reading the card file; this can take tens of seconds. Elapsed: ${elapsed}.`);
        try {
            const state = await window.apiPost(`${BASE}/${encodeURIComponent(id)}/sd/recheck`, {});
            done();
            answered(state);
            setLine('preRunClockInfoActionResult', '');
        } catch (err) {
            done();
            setLine('preRunClockInfoActionResult', `Recheck could not finish: ${failure(err)}. Press it again.`);
        }
        busy = null;
        render();
    }

    // The same upload as Data Management (only the chosen file is checked), for this
    // recording's own file name only, then this recording's Recheck.
    async function chooseFile(file) {
        if (!file || !latest || busy || typeof window.streamSdFileToDropzone !== 'function') return;
        const expected = ownName();
        if (expected && file.name.toLowerCase() !== expected.toLowerCase()) {
            setLine('preRunClockInfoSdFileResult', `Nothing was copied: you chose ${file.name}, but this recording's card file is ${expected}.`);
            return;
        }
        begin('upload');
        const done = counting('preRunClockInfoSdFileResult',
            elapsed => `Copying ${file.name} into the SD drop zone... Elapsed: ${elapsed}.`);
        let error = null;
        try {
            if (typeof window.assertSdFileFitsInlineUpload === 'function') await window.assertSdFileFitsInlineUpload(file);
            const reply = await window.streamSdFileToDropzone(file);
            if (!reply || reply.error) throw new Error((reply && reply.error) || 'no reply from the server');
        } catch (err) {
            error = err;
        }
        const elapsed = done();
        busy = null;
        setLine('preRunClockInfoSdFileResult', error
            ? `Could not copy ${file.name}: ${failure(error)}. Nothing was attached.`
            : `Copied ${file.name} into the SD drop zone (${elapsed}).`);
        render();
        if (!error) await recheck();
    }

    function init() {
        if (!el('preRunClockInfo')) return;
        Object.values(CONFIRM_IDS).forEach(id => el(id) && el(id).addEventListener('change', renderControls));
        const on = (id, handler) => { const node = el(id); if (node) node.addEventListener('click', () => { handler(); }); };
        on('preRunClockInfoStart', start);
        on('preRunClockInfoStop', stop);
        on('preRunClockInfoRecheckSd', recheck);
        const input = el('preRunClockInfoChooseSdInput');
        on('preRunClockInfoChooseSd', () => { if (input) input.click(); });
        if (input) input.addEventListener('change', () => {
            const file = input.files && input.files[0];
            chooseFile(file).finally(() => { try { input.value = ''; } catch (_err) { /* read-only in tests */ } });
        });
        window.addEventListener('cyton-daisy-timing-state', event => noteFirst(event.detail));
        document.addEventListener('pre-run-quality-limits-running', event => {
            limitsRunning = Boolean(event.detail && event.detail.running);
            renderControls();
        });
        ['pre-run-devices-changed', 'pre-run-validation-rendered'].forEach(name => document.addEventListener(name, renderControls));
        render();
        refresh();
        if (window.VisiblePoll) window.VisiblePoll.start(() => tick(), POLL_MS, { views: ['view-pre-run-validation'] });
        else window.setInterval(() => { tick(); }, POLL_MS);
    }

    // figure is shared with the card panel (pre_run_morning_after.js, realign F2).
    window.PreRunClockInformation = { tick, refresh, start, stop, recheck, chooseFile, startReason, figure };
    if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', init, { once: true });
    else init();
})();
