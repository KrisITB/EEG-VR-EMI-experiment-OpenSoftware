// Preparation step 3b: the Cyton-Daisy timing check (D5, pm146).
//
// A Main-scoped protocol signature needs an eligible Cyton-Daisy timing
// result; signed without one on real hardware, the signature silently covers
// hardware system tests only (eeg/protocol_signing.py). The check used to be
// reachable only from Diagnostics. This step runs the SAME check: the press
// calls window.startDiagnosticsCytonDaisyTiming (diagnostics_testing.js), which
// posts the Diagnostics route
//   POST /api/diagnostics/testing/technical-workflows/technical_validation_cyton_daisy_timing.v1
// and polls it; this module never posts the route itself. It shows the run
// state from the 'cyton-daisy-timing-state' event that module dispatches, and
// the step's own status from the signing snapshot the overlay reads
//   GET /api/protocol/signing-snapshot  (content.evidence.timing_verdict, scope_if_signed)
(function preRunTimingCheckModule() {
    'use strict';

    const CONFIRM_IDS = {
        daisy_attached: 'preRunTimingDaisyConfirmed',
        sd_ready: 'preRunTimingSdConfirmed',
        input_confirmed: 'preRunTimingInputConfirmed',
    };
    const TONES = ['done', 'blocked', 'not-yet-run', 'na', 'running', 'no-longer-current'];
    const NOT_DONE_DETAIL = 'A Main signature needs this check. Without it, signing (step 5) covers hardware system tests only, not Main. It is the same check as Diagnostics, "Measure Cyton-Daisy Wireless timing".';
    const SNAPSHOT_MIN_INTERVAL_MS = 15000;
    const WAITING_FOR_CARD_STATUS = 'Waiting for its card file';

    let purpose = null;
    let running = false;
    let lastSnapshot = null;
    let lastSnapshotAt = 0;
    let snapshotSeq = 0;
    let currentWorkflowId = null;
    // The step's state as the signing snapshot last said (renderStep): null until it is read.
    // #812 review F5: the "Available once..." helper follows it when no run state is known.
    let stepState = null;

    function el(id) { return document.getElementById(id); }
    function setText(id, text) { const node = el(id); if (node) node.textContent = text; }

    function setTone(tone) {
        const item = el('pre-run-step-timing');
        if (!item) return;
        TONES.forEach(t => item.classList.remove(`pre-run-checklist-item--${t}`));
        if (tone) item.classList.add(`pre-run-checklist-item--${tone}`);
        if (typeof window.renderPreRunSignNeeds === 'function') window.renderPreRunSignNeeds();
    }

    function payload() {
        const out = {};
        Object.entries(CONFIRM_IDS).forEach(([key, id]) => { out[key] = Boolean(el(id) && el(id).checked); });
        return {
            // The server still requires operator_confirmed (technical_workflows.py
            // begin). Pressing Start is that confirmation: the page has no separate
            // checkbox for it (pm190 item 2), so it is sent as a constant.
            operator_confirmed: true,
            daisy_attached: out.daisy_attached,
            sd_ready: out.sd_ready,
            input_confirmed: out.input_confirmed,
        };
    }

    function allConfirmed() {
        return Object.values(payload()).every(Boolean);
    }

    function updateButton() {
        const button = el('preRunStartTimingCheck');
        if (!button) return;
        const available = typeof window.startDiagnosticsCytonDaisyTiming === 'function';
        button.disabled = running || !available || !allConfirmed() || purpose === 'rehearsal';
        button.title = !available ? 'The timing check is not available on this page; use Diagnostics, "Measure Cyton-Daisy Wireless timing".'
            : purpose === 'rehearsal' ? 'Not used in a rehearsal.'
            : !allConfirmed() ? 'Tick all three confirmations first.' : '';
    }

    // A step that ended failed, incomplete, refused or stopped is shown bold red
    // (css .pre-run-failure-line); `failed` only picks the class, never the text.
    function setResult(text, failed) {
        const node = el('preRunTimingResult');
        if (!node) return;
        node.textContent = text || '';
        node.hidden = !text;
        node.classList.toggle('pre-run-failure-line', Boolean(failed && text));
    }

    function plain(text) {
        return window.PreRunConsole && window.PreRunConsole.plainReason ? window.PreRunConsole.plainReason(text) : String(text ?? '');
    }
    function consoleFailure(slot, key, reason) {
        if (window.PreRunConsole) window.PreRunConsole.reportOnChange(slot, key, { step: 'Timing check (3b)', level: 'error', reason });
    }
    const SUCCESS_STATUSES = ['complete', 'completed', 'passed'];

    function words(value) { return String(value || '').replace(/_/g, ' '); }

    // pm203: the card file this check wrote (the name the board reported at the SD
    // open), and the steps that bring it to the drop folder. "Recheck matched SD"
    // then scans the drop folder for that file itself.
    function sdFileName(state) {
        const name = state && state.expected_sd_filename;
        return name ? String(name) : 'OBCI_xx.TXT';
    }

    function awaitingSdText(state) {
        const name = sdFileName(state);
        const known = Boolean(state && state.expected_sd_filename);
        // T-450: the board's name is saved when the card file closes, a few seconds
        // after the state turns awaiting_sd; while the page is still reading it, say so.
        const pending = !known && namePoll.workflowId && state && namePoll.workflowId === state.workflow_id && namePoll.active;
        const why = known ? ''
            : pending ? ' (reading the name the board reported for it...)'
            : ' (the board did not report its number; it is the newest OBCI file on the card, or the one before it if you have already run the second recording)';
        return `Live recording complete. This check's card file is ${name}${why}. `
            + `If you will also run the second recording below, do that first and leave the card in. `
            + `To finish: set EEG to Off; switch the board OFF; take out the SD card and copy ${name} to data/sd_dropzone/; `
            + `put the card back and switch the board ON; set EEG to Real; then press "Recheck matched SD".`;
    }

    // "<status>: <reason>" for a check on record that is not usable: the server's
    // own text when it sends one, else the same fields it is built from.
    function stopText(timing, scope) {
        if (scope && scope.timing_check_stop) return String(scope.timing_check_stop);
        const status = String(timing.workflow_status || timing.verdict || 'unknown');
        const reason = String(timing.stop_reason || timing.reason || 'no reason was recorded').replace(/[.\s]+$/, '');
        return `${status}: ${reason}`;
    }

    // The run state, from the start reply or the Diagnostics module's event.
    let lastRunState = null;

    // T-450: the card file name. Whichever route supplied the state (start reply,
    // Diagnostics list or summary, status poll), an awaiting_sd state without the name
    // is followed by status reads of THIS check until the name is saved (the SD close
    // writes it ~10 s after the state turned awaiting_sd), bounded. A name once read is
    // kept for that check, so a later state without it does not blank it.
    //   GET /api/diagnostics/testing/technical-workflows/{workflow_id}
    const WORKFLOW_ROUTE = '/api/diagnostics/testing/technical-workflows';
    const NAME_POLL = { intervalMs: 2000, maxTries: 90 };
    const namePoll = { workflowId: null, tries: 0, timer: null, active: false };
    const knownNames = new Map();

    function stopNamePoll() {
        if (namePoll.timer) clearTimeout(namePoll.timer);
        namePoll.timer = null;
        namePoll.active = false;
    }

    function scheduleNamePoll(workflowId) {
        if (namePoll.workflowId !== workflowId) {
            stopNamePoll();
            namePoll.workflowId = workflowId;
            namePoll.tries = 0;
        }
        if (namePoll.timer || namePoll.tries >= NAME_POLL.maxTries || typeof window.apiGet !== 'function') {
            namePoll.active = Boolean(namePoll.timer);
            return;
        }
        namePoll.active = true;
        namePoll.timer = setTimeout(() => { namePoll.timer = null; readName(workflowId); }, NAME_POLL.intervalMs);
    }

    async function readName(workflowId) {
        namePoll.tries += 1;
        let reply = null;
        try {
            reply = await window.apiGet(`${WORKFLOW_ROUTE}/${encodeURIComponent(workflowId)}`);
        } catch (_err) {
            reply = null;
        }
        const current = lastRunState;
        if (!current || current.workflow_id !== workflowId || current.status !== 'awaiting_sd') { stopNamePoll(); return; }
        if (reply && reply.workflow_id === workflowId && typeof reply.status === 'string') {
            if (reply.status !== 'awaiting_sd' || reply.expected_sd_filename) {
                stopNamePoll();
                renderRunState({ ...current, ...reply });
                return;
            }
        }
        if (namePoll.tries >= NAME_POLL.maxTries) {
            stopNamePoll();
            renderRunState(current);
            return;
        }
        scheduleNamePoll(workflowId);
    }

    function renderRunState(state) {
        if (!state) return;
        if (state.workflow_id && state.expected_sd_filename) knownNames.set(state.workflow_id, String(state.expected_sd_filename));
        else if (state.workflow_id && state.status === 'awaiting_sd' && knownNames.has(state.workflow_id)) {
            state = { ...state, expected_sd_filename: knownNames.get(state.workflow_id) };
        }
        lastRunState = state;
        waitingReadFailed = false;
        const recheck = el('preRunTimingRecheckSd');
        if (recheck) recheck.hidden = state.status !== 'awaiting_sd';
        const stopButton = el('preRunStopTimingCheck');
        if (stopButton) stopButton.hidden = !['queued', 'running'].includes(state.status);
        if (state.workflow_id) currentWorkflowId = state.workflow_id;
        const status = state.status;
        const reasons = (Array.isArray(state.blocking_reasons) ? state.blocking_reasons : []).filter(Boolean);
        if (status === 'blocked' && state.error) {
            running = false;
            // pm408: a refused start names no check, so a check still waiting for its card may be read again.
            if (!state.workflow_id) workflowReads.clear();
            setResult(`Not started: ${plain(state.error)}`, true);
            consoleFailure('timing', `refused|${state.error}`, `Not started: ${state.error}`);
        } else if (status === 'queued' || status === 'running') {
            running = true;
            const progress = state.progress || {};
            setText('preRunChecklistTimingStatus', 'Running');
            setTone('running');
            setResult(`Recording: ${progress.elapsed_s ?? 0} of ${progress.duration_s ?? 25} seconds. Do not touch the board or the phantom.`);
        } else if (status === 'awaiting_sd') {
            running = false;
            setText('preRunChecklistTimingStatus', WAITING_FOR_CARD_STATUS);
            setTone('not-yet-run');
            if (!state.expected_sd_filename && state.workflow_id) scheduleNamePoll(state.workflow_id);
            else stopNamePoll();
            const scanLine = state.sd_scan && state.sd_scan.message ? `Recheck: ${state.sd_scan.message}. ` : '';
            const refused = state.start_refused ? `Not started: ${String(state.start_refused).replace(/[.\s]+$/, '')}. ` : '';
            setResult(plain(refused) + scanLine + awaitingSdText(state), Boolean(refused));
        } else {
            running = false;
            stopNamePoll();
            const classification = state.result && state.result.classification;
            const failed = !SUCCESS_STATUSES.includes(status);
            const parts = [];
            // A failed step names its cause first, in plain words; the other lines follow.
            if (failed) reasons.forEach(reason => parts.push(plain(reason)));
            if (state.sd_scan && state.sd_scan.message) parts.push(`Recheck: ${state.sd_scan.message}.`);
            parts.push(`Finished: ${words(status || 'unknown')}.`);
            if (classification) parts.push(`Result: ${words(classification)}.`);
            if (!failed) reasons.forEach(reason => parts.push(String(reason)));
            setResult(parts.join(' '), failed);
            if (failed) consoleFailure('timing', `${state.workflow_id || ''}|${status}`, parts.join(' '));
            refreshSnapshot(true);
        }
        updateButton();
        updateChooseSd();
    }

    // The step's own status: from the signing snapshot (the same content the
    // Sign press binds), never from this page's memory.
    function renderStep(snapshot) {
        if (running) return;
        renderStepRow(snapshot);
        updateChooseSd();
        readCheckNoLongerWaiting(snapshot);
    }

    function renderStepRow(snapshot) {
        el('preRunChecklistTimingDetail')?.classList.remove('pre-run-failure-line');
        if (purpose === 'rehearsal') {
            stepState = 'na';
            setText('preRunChecklistTimingStatus', 'Not required for this purpose');
            setText('preRunChecklistTimingDetail', 'A rehearsal does not use the timing check.');
            setTone('na');
            return;
        }
        if (!snapshot || !snapshot.content) {
            stepState = 'unread';
            setText('preRunChecklistTimingStatus', 'Could not read the timing state');
            setText('preRunChecklistTimingDetail', 'The page could not read the signing snapshot from the server. Reload the page.');
            setTone('blocked');
            return;
        }
        const evidence = snapshot.content.evidence || {};
        const timing = evidence.timing_verdict || {};
        const scope = snapshot.scope_if_signed || {};
        if (timing.evidence_id && timing.eligible === true) {
            stepState = 'done';
            setText('preRunChecklistTimingStatus', 'Done');
            setText('preRunChecklistTimingDetail', `A usable timing check result is on record.${scope.covers_main ? ' A signature made now covers Main.' : ''}`);
            setTone('done');
        } else if (timing.evidence_id && timing.workflow_status === 'awaiting_sd') {
            // pm376: the recording is done and the check waits only for its card file; that is
            // not "did not finish". Read from the snapshot, so a reload or a second screen says so.
            setText('preRunChecklistTimingStatus', WAITING_FOR_CARD_STATUS);
            stepState = 'awaiting';
            setText('preRunChecklistTimingDetail', 'The 25-second recording is done and the check is waiting for its card file. Copy the file to the drop folder, then press "Recheck matched SD" (or "Choose SD file"). Sign (step 5) waits until this reads Done.');
            setTone('not-yet-run');
            // #812 review F2: those two buttons need the check's run state, which otherwise comes
            // only from a start reply or the Diagnostics event (not on a reload or a second screen).
            readWaitingWorkflow(timing.evidence_id);
        } else if (timing.evidence_id) {
            stepState = 'not_usable';
            // pm156 (D-WALK-2 fix (c)): how the last check ended, from the server's
            // scope_if_signed.timing_check_stop ("<status>: <reason>"), and that Sign
            // refuses until a new check reads Done.
            setText('preRunChecklistTimingStatus', 'Not usable');
            setText('preRunChecklistTimingDetail', `The last timing check did not finish (${plain(stopText(timing, scope))}). Sign (step 5) is blocked until this reads Done. Run it again.`);
            el('preRunChecklistTimingDetail')?.classList.add('pre-run-failure-line');
            setTone('blocked');
        } else {
            stepState = 'not_done';
            setText('preRunChecklistTimingStatus', 'Not done yet');
            setText('preRunChecklistTimingDetail', NOT_DONE_DETAIL);
            setTone('not-yet-run');
        }
    }

    // #812 review F2: a check waiting for its card, seen only in the snapshot, is read once with the
    // status route readName uses. Until the card file is attached the snapshot's evidence_id is the
    // workflow id (eeg/protocol_signing.py _timing_verdict: timing_evidence is written only when the
    // check completes). A live state that arrives meanwhile wins; a failed read is tried again at
    // the next snapshot render. No read is made while a Run records (the card panel's own test).
    const workflowReads = new Set();
    let waitingReadFailed = false;
    async function readCheckOnce(workflowId, key, stillWanted) {
        if (workflowReads.has(key) || typeof window.apiGet !== 'function' || !stillWanted()) return null;
        if (window.PreRunMorningAfter?.campaignRecording?.()) return null;
        workflowReads.add(key);
        let reply = null;
        try {
            reply = await window.apiGet(`${WORKFLOW_ROUTE}/${encodeURIComponent(workflowId)}`);
        } catch (_err) {
            reply = null;
        }
        if (!reply || reply.workflow_id !== workflowId || typeof reply.status !== 'string') {
            workflowReads.delete(key);
            waitingReadFailed = true;
            updateChooseSd();
            return null;
        }
        return !running && stillWanted() ? reply : null;
    }

    async function readWaitingWorkflow(workflowId) {
        const id = String(workflowId || '');
        const unknown = () => !(lastRunState && lastRunState.workflow_id === id);
        if (!id) return;
        const reply = await readCheckOnce(id, id, unknown);
        if (!reply) return;
        const refused = lastRunState && lastRunState.status === 'blocked' && !lastRunState.workflow_id && lastRunState.error;
        renderRunState(refused ? { ...reply, start_refused: refused } : reply);
    }

    // pm408: a check this page shows as waiting for its card may be finished from another screen. When
    // a snapshot no longer reports it as waiting, it is read again, once per such answer; only the
    // check's own reply changes the page.
    async function readCheckNoLongerWaiting(snapshot) {
        const timing = snapshot?.content?.evidence?.timing_verdict;
        const id = lastRunState && lastRunState.workflow_id;
        if (!timing || !id || sdFileBusy) return;
        if (timing.workflow_status === 'awaiting_sd' && timing.evidence_id === id) return;
        const stillShownWaiting = () => Boolean(lastRunState && lastRunState.workflow_id === id && lastRunState.status === 'awaiting_sd');
        const reply = await readCheckOnce(id, JSON.stringify([id, timing.evidence_id, timing.workflow_status]), stillShownWaiting);
        if (reply && reply.status !== 'awaiting_sd') renderRunState(reply);
    }

    async function refreshSnapshot(force) {
        const now = Date.now();
        if (!force && lastSnapshot && now - lastSnapshotAt < SNAPSHOT_MIN_INTERVAL_MS) {
            renderStep(lastSnapshot);
            return;
        }
        const seq = ++snapshotSeq;
        let snapshot = null;
        try {
            snapshot = await window.apiGet('/api/protocol/signing-snapshot');
        } catch (_err) {
            snapshot = null;
        }
        if (seq !== snapshotSeq) return;
        lastSnapshot = snapshot;
        lastSnapshotAt = Date.now();
        renderStep(snapshot);
    }

    async function start() {
        if (running || !allConfirmed() || typeof window.startDiagnosticsCytonDaisyTiming !== 'function') return;
        running = true;
        updateButton();
        setResult('Starting the timing check...');
        const chosen = el('preRunTimingSdFileResult');
        if (chosen) { chosen.textContent = ''; chosen.hidden = true; }
        let state;
        try {
            state = await window.startDiagnosticsCytonDaisyTiming(payload());
        } catch (err) {
            state = { status: 'blocked', error: (err && err.message) || 'the server refused' };
        }
        running = false;
        renderRunState(state || { status: 'blocked', error: 'no reply from the server' });
    }

    // Stop: same stop route Diagnostics used, posted by diagnostics_testing.js.
    async function stop() {
        const stopButton = el('preRunStopTimingCheck');
        if (!currentWorkflowId || typeof window.stopDiagnosticsCytonDaisyTiming !== 'function') {
            setResult('Could not stop the recording: the stop control is not available on this page. It may still be running.', true);
            return;
        }
        if (stopButton) stopButton.disabled = true;
        try {
            await window.stopDiagnosticsCytonDaisyTiming(currentWorkflowId);
        } catch (err) {
            if (stopButton) stopButton.disabled = false;
            setResult(`Could not stop the recording: ${(err && err.message) || 'the server refused'}. It may still be running.`, true);
            return;
        }
        running = false;
        if (stopButton) { stopButton.disabled = false; stopButton.hidden = true; }
        setText('preRunChecklistTimingStatus', 'Stopped');
        setTone('not-yet-run');
        setResult('Stopped. The recording was cut short and gives no timing result. Start it again when ready.', true);
        updateButton();
    }

    // The server scans the drop folder for this check's own card file, attaches only
    // that file, then rechecks (no scan happens on page open). The one-line result
    // ("attached OBCI_xx.TXT", "OBCI_xx.TXT not found in the drop folder", a refusal)
    // comes back as state.sd_scan and is shown by renderRunState.
    async function recheckSd() {
        if (!currentWorkflowId || typeof window.recheckDiagnosticsTechnicalSd !== 'function') return;
        const button = el('preRunTimingRecheckSd');
        if (button) button.disabled = true;
        setResult(`Scanning the drop folder for ${sdFileName(lastRunState)}...`);
        let state = null;
        try {
            state = await window.recheckDiagnosticsTechnicalSd(currentWorkflowId);
        } finally {
            if (button) button.disabled = false;
        }
        // A failed recheck is answered without a workflow_id (diagnostics_testing.js): laid over
        // the previous state it keeps the check, so a later snapshot can still re-read it.
        if (state && !state.workflow_id) renderRunState({ ...lastRunState, ...state });
        else if (state) renderRunState(state);
        else if (lastRunState) renderRunState(lastRunState);
    }

    // pm224 S2: "Choose SD file". The same upload Data Management uses
    // (window.streamSdFileToDropzone, data_library.js -> POST /api/data/sd_dropzone/upload-stream:
    // the server copies the file into the drop zone and checks ONLY that file), then the
    // existing recheck above, which finds this check's card file in the drop zone. Its own
    // result line stays until the next choice or a new check (later ticks never overwrite it).
    const CHOOSE_SD_WAIT_REASON = 'Available once the 25-second recording has finished and the step is waiting for the SD card file.';
    const READ_FAILED_REASON = 'The page could not read this check from the server, so its card file buttons are off. It tries again by itself; if this stays, reload the page.';
    let sdFileBusy = false;

    function updateChooseSd() {
        const button = el('preRunTimingChooseSd');
        if (!button) return;
        const waiting = Boolean(lastRunState && lastRunState.status === 'awaiting_sd' && currentWorkflowId);
        const available = typeof window.streamSdFileToDropzone === 'function'
            && typeof window.recheckDiagnosticsTechnicalSd === 'function';
        // pm380: the helper explains the button before and during a recording only; once the
        // check has ended (complete, failed, stopped...) it would be stale beside the result.
        // #812 review F5: with no run state on this page (a reload or a second screen) the snapshot
        // decides: the helper only when no usable check is on record, never beside Done.
        const beforeOrDuring = lastRunState
            ? ['queued', 'running'].includes(lastRunState.status)
            : ['not_done', 'not_usable'].includes(stepState);
        button.disabled = sdFileBusy || !waiting || !available;
        setText('preRunTimingChooseSdReason', sdFileBusy ? ''
            : !waiting ? (waitingReadFailed && stepState === 'awaiting' ? READ_FAILED_REASON : beforeOrDuring ? CHOOSE_SD_WAIT_REASON : '')
            : !available ? 'Choosing a file is not available on this page. Reload the page.'
            : '');
    }

    function elapsedText(startedAt) {
        const seconds = Math.max(0, Math.round((Date.now() - startedAt) / 1000));
        return seconds >= 60 ? `${Math.floor(seconds / 60)} min ${seconds % 60} s` : `${seconds} s`;
    }

    function chosenFileLines(res) {
        const files = (res && Array.isArray(res.files)) ? res.files : [];
        return files.map(file => {
            const name = String(file.filename || file.name || 'the file');
            if (file.action === 'attached') {
                const signature = file.run_signature_match || {};
                const run = file.attached_run_id || signature.canonical_run_id || 'its Run';
                return `${name}: attached to ${run}.`;
            }
            const signature = file.run_signature_match || {};
            const reason = String(file.reason || signature.reason || plainAction(file, signature)).replace(/[.\s]+$/, '');
            return `${name}: not attached to a Run (${reason}.)`;
        }).join(' ');
    }

    // The Data Management page's plain label for a file the server did not attach
    // (window.dropzoneReviewLabel, data_library.js); never the raw action code.
    function plainAction(file, signature) {
        const action = String(file.action || '');
        if (typeof window.dropzoneReviewLabel === 'function') {
            const label = window.dropzoneReviewLabel(action, signature, file);
            if (label && label !== action) return label;
        }
        return ['no_confident_match', 'unmatched'].includes(action) ? 'No safe automatic match' : 'not matched to a Run';
    }

    function finishedText(startedAt, res, fileName) {
        if (typeof window.sdScanFinishedText === 'function') return window.sdScanFinishedText(startedAt, res, fileName);
        const scope = res && res.scan_scope === 'chosen_file'
            ? ` Only the chosen file (${fileName}) was checked; the rest of the drop zone was not scanned.` : '';
        return `Finished (${elapsedText(startedAt)}).${scope}`;
    }

    async function chooseSdFile(file) {
        if (!file || sdFileBusy || !currentWorkflowId || typeof window.streamSdFileToDropzone !== 'function') return;
        sdFileBusy = true;
        updateChooseSd();
        const out = el('preRunTimingSdFileResult');
        const show = text => { if (out) { out.hidden = false; out.textContent = text; } };
        const startedAt = Date.now();
        const progress = () => show(`Copying ${file.name} into the SD drop zone and checking only that file... Elapsed: ${elapsedText(startedAt)}.`);
        progress();
        const timer = setInterval(progress, 1000);
        let res = null;
        let error = null;
        try {
            if (typeof window.assertSdFileFitsInlineUpload === 'function') await window.assertSdFileFitsInlineUpload(file);
            res = await window.streamSdFileToDropzone(file);
        } catch (err) {
            error = err;
        }
        clearInterval(timer);
        sdFileBusy = false;
        if (error || !res || res.error) {
            const message = String((error && error.message) || (res && res.error) || 'no reply from the server').replace(/[.\s]+$/, '');
            show(`Could not copy and check ${file.name}: ${message}. Nothing was attached.`);
            updateChooseSd();
            return;
        }
        const lines = chosenFileLines(res);
        show(finishedText(startedAt, res, file.name) + (lines ? ` ${lines}` : ''));
        updateChooseSd();
        await recheckSd();
    }

    function init() {
        Object.values(CONFIRM_IDS).forEach(id => el(id) && el(id).addEventListener('change', updateButton));
        const button = el('preRunStartTimingCheck');
        if (button) button.addEventListener('click', () => { start(); });
        const stopBtn = el('preRunStopTimingCheck');
        if (stopBtn) stopBtn.addEventListener('click', () => { stop(); });
        const recheck = el('preRunTimingRecheckSd');
        if (recheck) recheck.addEventListener('click', () => { recheckSd(); });
        const chooseButton = el('preRunTimingChooseSd');
        const chooseInput = el('preRunTimingChooseSdInput');
        if (chooseButton && chooseInput) chooseButton.addEventListener('click', () => { if (!chooseButton.disabled) chooseInput.click(); });
        if (chooseInput) chooseInput.addEventListener('change', () => {
            const file = chooseInput.files && chooseInput.files[0];
            chooseSdFile(file).finally(() => { try { chooseInput.value = ''; } catch (_err) { /* read-only in tests */ } });
        });
        window.addEventListener('cyton-daisy-timing-state', event => renderRunState(event.detail));
        document.addEventListener('pre-run-validation-rendered', event => {
            purpose = (event.detail && event.detail.purpose) || purpose;
            updateButton();
            refreshSnapshot(false);
        });
        // pm379: a fresh page reads the step's state once as soon as the purpose is known,
        // not only after the (slower) validation answer; the 15 s reuse covers the follow-up.
        let earlyRead = false;
        document.addEventListener('pre-run-purpose-changed', event => {
            const named = event.detail && event.detail.purpose;
            if (earlyRead || !named || event.detail.source === 'server') return;
            earlyRead = true;
            purpose = named;
            updateButton();
            refreshSnapshot(false);
        });
        updateButton();
        updateChooseSd();
    }

    window.PreRunTimingCheck = { NAME_POLL, payload, renderStep, renderRunState, refreshSnapshot, start, stop, updateButton, recheckSd, chooseSdFile, updateChooseSd, awaitingSdText };
    if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', init);
    else init();
})();
