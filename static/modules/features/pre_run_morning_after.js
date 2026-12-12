(function preRunMorningAfterModule(root) {
    'use strict';

    // (UI half) the morning-after path for a Main campaign. A Main Run
    // on the real board ends "awaiting card import"; the operator moves the
    // card's files into the drop zone and presses one button. This module only
    // shows what the server reports and sends that one request:
    //   GET /api/morning-after/status (Runs, drop zone, action)
    //   POST /api/morning-after/import-and-check ({operator_identity, run_id})
    // It decides nothing: import matching, QC and acceptance are the
    // server's. A Run whose own post-scan failed is never offered acceptance
    // by the server, and this page has no Accept control at all.

    const STATUS_ROUTE = '/api/morning-after/status';
    const IMPORT_ROUTE = '/api/morning-after/import-and-check';
    const SD_UNUSABLE_ROUTE = '/api/morning-after/sd-file-unusable';

    const STATE_TEXT = {
        not_started: 'Not started',
        recording: 'Recording now',
        acquired: 'Waiting for card import',
        imported: 'Card imported, not accepted yet',
        accepted: 'Accepted',
        superseded: 'Superseded (kept, replaced by a repeat)',
        aborted: 'Stopped before finishing',
        rejected: 'Rejected',
        unknown: 'State not known',
    };

    const NEXT_ACTION_TEXT = {
        copy_card_files_then_import_or_press_sd_file_unusable:
            'Copy the card files into the drop-zone folder and press "Import and check card data" again. If the file is gone or cannot be used, use "SD file missing or unusable" below to record the pair again.',
        copy_card_files_to_drop_zone_then_import:
            'Copy the card files into the drop-zone folder, then press "Import and check card data" again.',
        review_import_error_then_retry:
            'The card file could not be brought in. Read the message above, fix the cause, then press the button again.',
        not_attachable_campaign_closed:
            'This Run belongs to a campaign that has ended, or whose state cannot be read, so no card file is attached to it. Pressing the button again will not change this.',
        review_failed_checks_then_repeat_run:
            'Review the failed checks above. A Run that fails its quality checks is not accepted and has to be repeated.',
        resolve_qc_blocker_outside_this_page:
            'This Run cannot be checked from this page. The quality-check blocker has to be resolved elsewhere first. Pressing the button again will not change the result, and this Run is not accepted.',
        repeat_both_runs_of_reversal_pair:
            'Repeat BOTH Runs of the reversal pair. This Run is kept for the record but is never accepted.',
        resolve_boundary_contact_scan_then_resume:
            'Resolve the contact scan problem first, then resume the campaign.',
        operator_review_required: 'Stop here and note the time; everything recorded so far is kept.',
        // F1 (lane S): the existing slot order, named instead of hidden.
        complete_earlier_pair_first: 'Nothing to do for this Run now: it is checked again once the earlier pair is accepted. Import and check the earlier pair first.',
        import_pair_partner_first: 'Import and check its pair partner first; this Run is checked again after that.',
        import_pair_partner: 'Import and check its pair partner; both are accepted together.',
        // Finding 5: the hand route the server names.
        accept_run_and_advance: 'This Run is accepted by hand: open the Operational QC panel on this page, review the Run, then press Accept Run and Advance.',
    };
    // Q9: where no safe step exists.
    const NO_SAFE_STEP_TEXT = 'Stop here and note the time; everything recorded so far is kept.';

    const ERROR_TEXT = {
        collection_in_progress: 'A Run is still being collected. Import the card after the campaign has stopped.',
        run_not_found: 'That Run was not found.',
        run_not_awaiting_card: 'That Run is not waiting for its card.',
        // Item B4: the server's own reason is shown when it gives one (refusalText); this is the fallback.
        morning_after_blocked: 'The import could not go ahead.',
        analysis_already_started: 'The analysis has already started, so no pair can be recorded again.',
        file_now_imports: 'This Run\'s card file can be imported now. Use "Import and check card data" instead.',
        reason_required: 'Write a short reason first.',
        pair_in_flight: 'Another pair is being recorded right now. Let that pair finish, then press the button.',
        operator_required: 'Enter your name first.',
        unknown_reason_code: 'Choose what is wrong with the file.',
        sd_button_not_offered: 'That Run is not waiting for its card, so the button does not apply to it.',
    };

    const IMPORT_REASON_TEXT = {
        no_file_in_drop_zone: 'No card file is in the drop zone. Copy the card\'s files there, then try again.',
        filename_mismatch: 'No file in the drop zone has the filename the board reported for this Run. Nothing was imported.',
        marker_mismatch: 'A file with the right name is there, but it cannot be tied to this Run. Nothing was imported. If it is the wrong file or cannot be fixed, use "SD file missing or unusable" below.',
        sd_file_unreadable: 'A file with the right name is there, but the software could not read it. Nothing was imported. If it cannot be repaired, use "SD file missing or unusable" below.',
        sd_file_full: 'The card file is full (it reached the card\'s capacity), so it is not used. Use "SD file missing or unusable" below to record the pair again.',
        ambiguous_match: 'More than one file in the drop zone matches this Run. Nothing was imported.',
        match_refused: 'The file in the drop zone was refused. Nothing was imported.',
    };

    // Plain wording for the server's acceptance-refusal codes (eeg/main_auto_accept.py,
    // eeg/morning_after.py). Unknown codes fall back to a generic sentence; the raw
    // server text is never shown.
    const ACCEPTANCE_REFUSED_TEXT = {
        own_boundary_scan_failed_repeat_pair: 'the contact scan right after it failed.',
        boundary_contact_blocked: 'the contact scan around it found a problem.',
        boundary_scan_not_recorded: 'no passing contact scan is recorded for it yet.',
        boundary_state_unreadable: 'the saved contact scan result could not be read.',
        qc_publication_missing: 'its quality check result is missing.',
        auto_accept_refused: 'the system refused to accept it automatically.',
        qc_not_passed: 'its quality checks did not pass.',
        // Item B4: without the server's pair context (acceptance.pair_set_aside).
        superseded_generation: 'its pair was set aside, so it never counts; its recording is kept.',
    };
    const ACCEPTANCE_REFUSED_FALLBACK = 'the system could not accept it automatically. Nothing was changed.';
    const CHECK_STATUS_TEXT = { passed: 'Passed', failed: 'FAILED' };

    let lastStatus = null;
    let inFlight = false;

    // Item B4 / eeg-review F2: a refused press in plain words. A blocked import carries the server's real
    // error; when the Run's pair is set aside, the server's reason and next step follow it (never instead).
    function refusalText(data) {
        const d = data || {};
        const pair = d.pair_set_aside && d.pair_set_aside.text ? d.pair_set_aside : null;
        const context = pair ? ` ${[pair.text, pair.next].filter(Boolean).join(' ')}` : '';
        if (d.reason_code === 'morning_after_blocked' && d.error) return `The import could not go ahead: ${d.error}.${context}`;
        return (ERROR_TEXT[d.reason_code] || 'The import was refused. Nothing was changed.') + context;
    }

    // Item B2: each press, Run, card file, folder and error is on record in the browser console and in
    // the page console (eeg_stream.js log, where the page has it). Display only.
    const LOG_LEVEL = { info: 'info', success: 'info', warning: 'warn', error: 'error' };
    function importLog(text, level = 'info') {
        const c = root.console;
        const write = c && c[LOG_LEVEL[level] || 'info'];
        if (typeof write === 'function') write.call(c, `[card import] ${text}`);
        if (typeof root.log === 'function') {
            try { root.log(`Card import: ${text}`, level); } catch (err) { /* the browser console has it */ }
        }
    }
    const RESULT_LOG_LEVEL = {
        accepted: 'success', accepted_pending_partner: 'success', already_accepted: 'success', qc_passed_waiting: 'info',
    };
    function resultLog(result, folder) {
        const imp = (result && result.import) || {};
        const card = imp.filename || imp.expected_filename;
        const where = [
            card ? `card file ${card}` : 'card file not known',
            `drop-zone folder ${imp.dropzone_dir || folder || 'not known'}`,
            imp.run_dir ? `imported into ${imp.run_dir}` : null,
        ].filter(Boolean).join('; ');
        const level = RESULT_LOG_LEVEL[result && result.status] || 'warning';
        importLog(`${outcomeLongLine(result)} [${where}]`, level);
        // The long detail lives here (and in the server log), not on the page.
        const list = result && result.qc && Array.isArray(result.qc.checks) ? result.qc.checks : [];
        if (list.length) {
            importLog(`Quality checks for ${runLabel(result.run_id)} (${checksSummaryText(list)}):\n${list.map(checkLine).join('\n')}`);
            const judged = policyText(result.qc);
            if (judged) importLog(`${runLabel(result.run_id)}: ${judged}`);
        }
    }

    // E1: card import progress. The server reports each step of each Run (morning_after_progress on
    // the WebSocket, and import_progress in the status for a reload). This page adds its own
    // "k of n" while its press runs. Display only.
    const IMPORT_STEP_TEXT = {
        matching: 'finding its card file',
        attaching: 'bringing the card file in',
        quality_check: 'running its quality checks',
        acceptance: 'checking acceptance',
    };
    let lastProgress = null;
    let pressPosition = null; // { runId, index, total } while this page's press runs
    let progressTimer = null;

    function progressText(p, position, nowMs = Date.now()) {
        if (!p || !p.run_id) return '';
        const ofN = position && position.runId === p.run_id
            ? ` (${position.index} of ${position.total})`
            : (Number(p.batch_index) > 0 && Number(p.batch_total) > 0 ? ` (${p.batch_index} of ${p.batch_total})` : '');
        const steps = Math.max(1, (Number(p.step_count) || 5) - 1);
        const index = Number(p.step_index);
        const step = IMPORT_STEP_TEXT[p.step]
            ? `${IMPORT_STEP_TEXT[p.step]}${Number.isInteger(index) && index >= 0 ? ` (step ${index + 1} of ${steps})` : ''}`
            : 'starting';
        const startedMs = Date.parse(p.started_at || '');
        const ps = root.ProtocolStatus;
        const elapsed = Number.isFinite(startedMs) && ps && ps.elapsedWords
            ? ` Elapsed: ${ps.elapsedWords((nowMs - startedMs) / 1000)}.` : '';
        return `Importing ${runLabel(p.run_id)}${ofN}: ${step}.${elapsed}`;
    }

    // An import that ended without finishing: the server sends active false, failed true, step
    // "failed" and failed_step (the last step reached). Anything inactive short of "done" counts too.
    function importStopped(p) {
        return Boolean(p && p.run_id && p.active === false && (p.failed || p.step !== 'done'));
    }

    function stoppedText(p) {
        const last = IMPORT_STEP_TEXT[p.failed_step || p.step];
        const during = last ? ` while ${last}` : '';
        const button = el('preRunMorningAfterImport')?.textContent || 'Import and check card data';
        return `The import of ${runLabel(p.run_id)} stopped${during} before it finished. Press "${button}" again. `
            + 'The stopped import may still finish on its own; check the Run list below.';
    }

    function renderProgress() {
        const line = el('preRunMorningAfterProgress');
        if (!line) return;
        const stopped = importStopped(lastProgress);
        const p = lastProgress && lastProgress.active !== false ? lastProgress : null;
        const shown = stopped ? null
            : p || (pressPosition ? { run_id: pressPosition.runId, step: null, started_at: pressPosition.startedAt } : null);
        line.textContent = stopped ? stoppedText(lastProgress) : shown ? progressText(shown, pressPosition) : '';
        line.hidden = !shown && !stopped;
        const ticking = Boolean(shown);
        if (ticking && !progressTimer && typeof root.setInterval === 'function') {
            progressTimer = root.setInterval(renderProgress, 1000);
        } else if (!ticking && progressTimer) {
            root.clearInterval(progressTimer);
            progressTimer = null;
        }
    }

    function handleProgress(progress) {
        lastProgress = progress && typeof progress === 'object' ? progress : null;
        renderProgress();
    }

    function el(id) {
        return root.document ? root.document.getElementById(id) : null;
    }

    function currentPurpose() {
        return root.__preRunSelectedPurpose || null; // the server's purpose
    }

    function runLabel(runId) {
        const m = /(\d+)$/.exec(String(runId || ''));
        return m ? `Run ${Number(m[1])}` : String(runId || 'Run');
    }

    // L2 U-10: never read from the hidden Run Label box. This flow has no
    // visible name field yet (open decision, freeze triage U-10), so the
    // literal placeholder is sent, as it was whenever that box was empty.
    function operatorIdentity() {
        return 'experiment1_operator';
    }

    function runStateText(run) {
        // FR-02: a Run that failed its own checks is never described as a pass
        // just because its partner has not come in yet. Q12: the true state, never "refused".
        if (run.state === 'imported' && run.pair_staged_awaiting_partner
            && !run.own_post_scan_failed && run.qc_overall_status !== 'failed') {
            return 'QC passed, waiting for its partner Run of the pair';
        }
        const outcome = run.last_acceptance_outcome || {};
        if (run.state === 'imported' && (run.acceptance_waiting_for_run != null || outcome.status === 'qc_passed_waiting')) {
            return `QC passed, waiting for the earlier pair${outcome.reason ? `: ${outcome.reason}` : ''}`;
        }
        let text = STATE_TEXT[run.state] || STATE_TEXT.unknown;
        if (run.own_post_scan_failed && run.state !== 'superseded') {
            text += ' - its own post-scan failed, so it will not be accepted';
        }
        return text;
    }

    function make(tag, text, attrs) {
        const node = root.document.createElement(tag);
        if (text !== undefined) node.textContent = text;
        for (const [k, v] of Object.entries(attrs || {})) node.setAttribute(k, v);
        return node;
    }

    // F1: what one press processes: the server's runs_to_process (Runs waiting for their card, plus
    // imported QC-passed Runs whose acceptance a retry can change); an older server: the awaiting list.
    function runsToProcess(s) {
        if (s && Array.isArray(s.runs_to_process)) return s.runs_to_process.slice();
        return s && Array.isArray(s.awaiting_card_run_ids) ? s.awaiting_card_run_ids.slice() : [];
    }

    // G10: a saved refusal for this attempt (last_acceptance_outcome), in plain words with the next step.
    function savedRefusalText(run) {
        const outcome = run && run.last_acceptance_outcome;
        if (!outcome || run.state === 'accepted' || outcome.status !== 'acceptance_refused') return '';
        const why = ACCEPTANCE_REFUSED_TEXT[outcome.reason_code] || ACCEPTANCE_REFUSED_FALLBACK;
        const next = NEXT_ACTION_TEXT[outcome.next_action] || NO_SAFE_STEP_TEXT;
        return `Not accepted: ${why} ${next}`;
    }

    // The Runs still waiting for their card. The server's list, minus any Run whose own row in the same
    // status already says it is past that (imported, accepted ...): a line never says "waiting" for a Run
    // the page itself shows as imported. Display only.
    function waitingIds(s) {
        const ids = Array.isArray(s && s.awaiting_card_run_ids) ? s.awaiting_card_run_ids : [];
        const runs = (s && s.runs) || [];
        return ids.filter(id => {
            const run = runs.find(r => r.run_id === id);
            return !run || !run.state || run.state === 'acquired';
        });
    }

    // #812 review F7: inside the folded summary the Run rows are not "below" (they are hidden in
    // the fold), so the summary points to them by name.
    function awaitingText(s, { summary = false } = {}) {
        const awaiting = waitingIds(s);
        const retry = Array.isArray(s.retry_acceptance_run_ids) ? s.retry_acceptance_run_ids : [];
        const listed = Array.isArray(s.awaiting_card_listed_run_ids) ? s.awaiting_card_listed_run_ids : [];
        const notPrompted = listed.filter(id => !awaiting.includes(id));
        const parts = [];
        if (awaiting.length) parts.push(`Waiting for card import: ${awaiting.map(runLabel).join(', ')}.`);
        if (retry.length) parts.push(`Ready to be checked for acceptance again: ${retry.map(runLabel).join(', ')}.`);
        for (const id of notPrompted) {
            parts.push(`${runLabel(id)} is not checked for import: its own end-of-Run contact check failed, so it cannot be accepted. ${summary ? 'Its row under "The Runs" in this section' : 'Its row below'} says what happens next.`);
        }
        return parts.length ? parts.join(' ') : 'No Run is waiting for its card.';
    }

    // G8: the expected card file of a waiting Run, as the server reports it (name check only; the
    // expected size is not recorded, so none is shown). Absent field (older server): no line.
    function recordedText(card) {
        const clock = root.ProtocolStatus && root.ProtocolStatus.formatClock;
        const start = Date.parse(card.record_start_time || '');
        const stop = Date.parse(card.record_stop_time || '');
        if (!clock || !Number.isFinite(start)) return '';
        return Number.isFinite(stop) ? `, recorded ${clock(start)} to ${clock(stop)}` : `, recorded from ${clock(start)}`;
    }

    function cardFileText(run) {
        if (run.state !== 'acquired' || run.card_file === undefined) return '';
        const card = run.card_file || {};
        if (!card.expected_filename) {
            const why = card.reason_code === 'no_board_reported_filename'
                ? 'the board reported no file name for this Run' : 'this Run\'s record could not be read';
            return `Expected card file: not known, because ${why}.`;
        }
        // A Run whose own post-scan failed is not checked for import, so no copy step is asked for it.
        const step = text => (run.own_post_scan_failed ? '' : ` ${text}`);
        const found = card.name_found ? 'name found in the drop folder.'
            : card.reason_code === 'card_file_empty'
                ? `a file with this name is in the drop folder but it is empty.${step('Copy it from the card again.')}`
                : `name not found in the drop folder.${step('Copy it from the card into the drop-zone folder.')}`;
        return `Expected card file ${card.expected_filename}${recordedText(card)}: ${found}`;
    }

    // G8: the drop folder shows the expected files by name; everything else is folded.
    function renderFiles(files, s) {
        const list = (s.drop_zone && s.drop_zone.files) || [];
        const fileLine = f => {
            const kb = typeof f.size_bytes === 'number' ? ` (${Math.max(1, Math.round(f.size_bytes / 1024))} KB)` : '';
            return make('li', `${f.filename}${kb}`);
        };
        files.replaceChildren();
        if (!list.length) {
            files.appendChild(make('li', 'No files in the drop zone yet.'));
            return;
        }
        const waiting = (s.runs || []).filter(run => run.state === 'acquired');
        if (waiting.some(run => run.card_file === undefined)) { // older server: no expected names
            for (const f of list) files.appendChild(fileLine(f));
            return;
        }
        const expected = new Map();
        for (const run of waiting) {
            const name = run.card_file && run.card_file.expected_filename;
            const key = String(name || '').toLowerCase();
            if (key) expected.set(key, [...(expected.get(key) || []), runLabel(run.run_id)]);
        }
        const others = [];
        for (const f of list) {
            const runs = expected.get(String(f.filename).toLowerCase());
            if (!runs) { others.push(f); continue; }
            const empty = f.size_bytes === 0 ? 'name found but the file is empty' : 'name found';
            files.appendChild(make('li', `${f.filename}: ${empty} for ${runs.join(', ')}`));
        }
        if (waiting.length && others.length === list.length) {
            files.appendChild(make('li', 'No expected card file is in the drop folder yet.'));
        }
        if (others.length) {
            const li = make('li', undefined, { 'data-key': 'preRunMorningAfterOtherFiles' });
            const fold = make('details');
            fold.appendChild(make('summary', `Other files in the drop folder (${others.length})`));
            const ul = make('ul');
            for (const f of others) ul.appendChild(fileLine(f));
            fold.appendChild(ul);
            li.appendChild(fold);
            files.appendChild(li);
        }
    }

    // G8 / R2: one line near Start naming the awaited card files, with a link to the card panel.
    // The only re-record control stays the Start button itself.
    function syncStartCardWait() {
        const line = el('preRunStartCardWait');
        const target = el('preRunStartCardWaitText');
        if (!line || !target) return;
        const s = lastStatus || {};
        const ids = waitingIds(s);
        const parts = ids.map(id => {
            const run = (s.runs || []).find(r => r.run_id === id);
            if (!run || run.card_file === undefined) return runLabel(id);
            return `${runLabel(id)} (${(run.card_file && run.card_file.expected_filename) || 'file name not known'})`;
        });
        const text = parts.length ? `Waiting for card import: ${parts.join(', ')}.` : '';
        if (target.textContent !== text) target.textContent = text;
        // The server refuses every import while a campaign records, so the line waits until it stops.
        line.hidden = !text || currentPurpose() !== 'main' || campaignRecording();
    }

    // pm382 decision: the card panel is folded at the end of the Campaign page and
    // unfolds and scrolls into view by itself when a Run is awaiting card import. Per open page
    // (operate or watch): once per Run that newly starts waiting, so a fold the operator closes
    // stays closed until another Run waits; while a campaign records nothing moves (the server
    // refuses imports then). Off the Campaign page the fold opens and the scroll waits for the page.
    // #812 review F3: nothing opens or scrolls until this page has actually read a campaign status
    // (before that "not recording" is only a default), and a scroll still waiting is held while a
    // campaign records and made when it stops (campaign-status-updated). F4: it is dropped as soon
    // as no Run waits any more.
    let waitingSeen = new Set();
    let pendingScroll = false;
    function runPageShown() {
        const view = el('view-experiments');
        return Boolean(view && view.classList.contains('active'));
    }
    function campaignStatusRead() {
        const campaign = root.PreRunCampaign;
        return Boolean(campaign && typeof campaign.__last === 'function' && campaign.__last());
    }
    function scrollToCardPanel() {
        // pm408: a held scroll is dropped once the operator has closed the fold.
        const fold = el('preRunMorningAfterFold');
        if (fold && !fold.open) pendingScroll = false;
        if (!pendingScroll || !runPageShown() || !campaignStatusRead() || campaignRecording()) return;
        pendingScroll = false;
        const panel = el('preRunMorningAfter');
        if (panel && typeof panel.scrollIntoView === 'function') panel.scrollIntoView({ behavior: 'smooth', block: 'start' });
    }
    function syncFold(s) {
        const summary = el('preRunMorningAfterFoldSummary');
        if (summary) {
            const text = awaitingText(s, { summary: true });
            if (summary.textContent !== text) summary.textContent = text;
        }
        const ids = Array.isArray(s.awaiting_card_run_ids) ? s.awaiting_card_run_ids.map(String) : [];
        if (!ids.length) pendingScroll = false;
        const fold = el('preRunMorningAfterFold');
        if (!fold || currentPurpose() !== 'main' || !campaignStatusRead() || campaignRecording()) return;
        const fresh = ids.filter(id => !waitingSeen.has(id));
        waitingSeen = new Set(ids); // a Run that stops waiting and waits again counts as new
        if (!fresh.length) return;
        fold.open = true;
        pendingScroll = true;
        scrollToCardPanel();
    }

    function goToCardPanel(event) {
        event?.preventDefault();
        const fold = el('preRunMorningAfterFold');
        if (fold) fold.open = true;
        const panel = el('preRunMorningAfter');
        if (panel && typeof panel.scrollIntoView === 'function') panel.scrollIntoView({ behavior: 'smooth', block: 'start' });
        el('preRunMorningAfterImport')?.focus();
    }

    function renderStatus(status) {
        lastStatus = status || null;
        const s = status || {};
        const path = el('preRunMorningAfterDropPath');
        if (path) path.textContent = s.drop_zone && s.drop_zone.path ? `Drop-zone folder: ${s.drop_zone.path}` : '';
        // Lists are built off-screen; only the differences reach the page
        // (static/modules/core/no_redraw.js).
        const NR = root.NoRedraw || { draft: n => n, commit: () => {} };
        const files = NR.draft(el('preRunMorningAfterFiles'));
        if (files) {
            renderFiles(files, s);
            NR.commit(files);
        }
        syncStartCardWait();
        syncFold(s);
        const note = el('preRunMorningAfterAwaiting');
        if (note) note.textContent = awaitingText(s);
        const button = el('preRunMorningAfterImport');
        if (button) {
            const pending = runsToProcess(s);
            button.disabled = inFlight || pending.length === 0;
            // F1 retry: when the press only re-checks imported, QC-passed Runs, the button says so.
            const awaiting = Array.isArray(s.awaiting_card_run_ids) ? s.awaiting_card_run_ids : [];
            const retry = Array.isArray(s.retry_acceptance_run_ids) ? s.retry_acceptance_run_ids : [];
            const retryOnly = pending.length > 0 && !pending.some(id => awaiting.includes(id))
                && pending.every(id => retry.includes(id));
            button.textContent = retryOnly ? 'Check acceptance again' : 'Import and check card data';
        }
        // E1: a press still running (seen after a reload or from another page) shows its step.
        if (!inFlight) handleProgress(s.import_progress);
        const runs = NR.draft(el('preRunMorningAfterRuns'));
        if (runs) {
            runs.replaceChildren();
            // Option 1 (pm302): the list shows the planned Runs only, when the server gives the
            // planned count (an older server listed all 24 slots; the server trims it too).
            const planned = Number(s.planned_run_count);
            const listed = (s.runs || []).filter(run => !(Number.isInteger(planned) && planned > 0
                && Number(run.run_number) > planned));
            for (const run of listed) {
                const li = make('li', undefined, { 'data-run-id': run.run_id, 'data-state': run.state });
                li.appendChild(make('strong', `Run ${run.run_number}: `));
                li.appendChild(root.document.createTextNode(runStateText(run)));
                const cardText = cardFileText(run);
                if (cardText) li.appendChild(make('div', cardText, { class: 'pre-run-checklist-detail', 'data-card-file': 'expected' }));
                // G10: the saved outcome of the last press (kept across a reload), with its next step.
                const refused = savedRefusalText(run);
                if (refused) li.appendChild(make('div', refused, { class: 'pre-run-checklist-detail', 'data-outcome': 'refused' }));
                const saved = savedOutcomeText(run);
                if (saved) li.appendChild(make('div', saved, { class: 'pre-run-checklist-detail', 'data-outcome': 'saved' }));
                for (const attempt of run.pair_attempts || []) {
                    li.appendChild(make('div', `Recorded again after attempt ${attempt.generation}: ${attempt.reason_text}`,
                        { class: 'pre-run-checklist-detail' }));
                }
                runs.appendChild(li);
            }
            NR.commit(runs);
        }
        renderSdFail(s);
        // pm443/pm444: the Finish the campaign panel (finish_campaign.js) follows the card status it
        // already shows here; it asks nothing of its own for it.
        if (root.document && typeof root.CustomEvent === 'function') {
            root.document.dispatchEvent(new root.CustomEvent('morning-after-status', { detail: lastStatus }));
        }
    }

    // E2: the card-fault form is for a Run the server offers (sd_rerecord_offered) once an import has
    // answered for it: the saved answer (kept across a reload), whatever it said, or, when no answer
    // was saved (outcome_record_error, or a press refused before any outcome), the answer this page
    // got. A card not yet copied is no fault: before the first import the form stays hidden.
    const sdLiveAnswers = new Map(); // run_id -> { text } from this page's own import press
    function sdSetAsideOffered(run) {
        return Boolean(run && run.sd_rerecord_offered === true
            && (run.last_acceptance_outcome || sdLiveAnswers.has(run.run_id)));
    }
    let sdOffered = [];
    // R3: the Runs whose pair waits to be set aside here; Start's re-record waits only when it would
    // record one of these pairs (pre_run_campaign.js startButtonView), otherwise it notes them.
    function sdSetAsideRuns() {
        return currentPurpose() === 'main' ? sdOffered.map(r => Number(r.run_number)).filter(Number.isInteger) : [];
    }

    // Every failed pair is offered at once, one line per pair (a pair is recorded again as a whole), each with
    // the reason the import gave. The operator gives their name and confirms once.
    function sdFailedPairs() {
        const seen = new Set();
        const pairs = [];
        sdOffered.forEach(run => {
            const pair = Math.ceil(Number(run.run_number) / 2);
            if (seen.has(pair)) return;
            seen.add(pair);
            const first = pair * 2 - 1;
            const outcome = run.last_acceptance_outcome || {};
            const live = sdLiveAnswers.get(run.run_id) || {};
            const reason = outcome.rerecord_reason_text || live.text || outcome.reason || 'The card file could not be used';
            pairs.push({ pair, run_id: run.run_id, text: `Runs ${first} and ${first + 1}: ${reason}` });
        });
        return pairs;
    }

    function renderSdFail(s) {
        const section = el('preRunMorningAfterSdFail');
        const list = el('preRunMorningAfterSdFailList');
        const button = el('preRunMorningAfterSdFailButton');
        if (!section) return;
        const offered = (s.runs || []).filter(sdSetAsideOffered);
        const changed = offered.map(r => r.run_id).join(',') !== sdOffered.map(r => r.run_id).join(',');
        sdOffered = offered;
        section.hidden = !offered.length;
        const pairs = sdFailedPairs();
        if (list) list.replaceChildren(...pairs.map(p => make('li', p.text)));
        if (button) {
            button.disabled = inFlight || !offered.length;
            button.textContent = pairs.length > 1 ? `Set these ${pairs.length} pairs aside` : 'Set this pair aside';
        }
        refreshSdAsideResult();
        if (changed) {
            const campaign = root.PreRunCampaign;
            if (campaign && typeof campaign.applyStartLock === 'function' && typeof campaign.__last === 'function' && campaign.__last()) {
                campaign.applyStartLock(campaign.__last());
            }
        }
    }

    // Item 5 (pre-freeze polish): the line under "Set this pair aside" says the TRUE current step, read
    // from the Campaign status already on the page, and never repeats an instruction that is done.
    //  - the pair is set aside and not yet recorded: name the button the page offers now (Start's
    //    "Record the pair again" after the last planned Run, Resume while the campaign is paused);
    //  - the pair is no longer waiting: say it was (or is being) recorded again.
    let sdAside = [];
    function campaignView() {
        const c = root.PreRunCampaign;
        const status = c && typeof c.__last === 'function' ? c.__last() : null;
        return { c, status };
    }
    function sdAsideNextStep(c, status) {
        const checks = 'run the pre-run checks and repeat the contact check';
        if (c && status && typeof c.mainRerecordOffered === 'function' && c.mainRerecordOffered(status) === true
            && typeof c.startButtonView === 'function') {
            return `Next: ${checks}, then press "${c.startButtonView(status).label}" at Start.`;
        }
        if (c && status && typeof c.isPausedState === 'function' && c.isPausedState(status)) {
            return `Next: ${checks}, then press Resume (the campaign is paused; Resume records the set-aside pair first).`;
        }
        return 'Next: the pair is recorded again when the campaign next records (Resume if it is paused, or Start after the last planned Run). Use the button the Campaign page offers.';
    }
    function sdAsideResultText() {
        if (!sdAside.length) return '';
        const { c, status } = campaignView();
        const known = !!status && (Array.isArray(status.set_aside_slots) || Array.isArray(status.rerecord_slots))
            && typeof c.statusSetAsideSlots === 'function';
        const aside = known ? c.statusSetAsideSlots(status) : null;
        const running = !!status && typeof c.isRunningState === 'function' && c.isRunningState(status);
        const ended = !!status && /ended/.test(String(status.state || ''));
        // A pair counts as recorded again only after this page has seen it waiting in the campaign status
        // (the status read just after the press can still be the one from before it).
        const waiting = entry => {
            const now = aside === null || aside.includes(entry.pair * 2 - 1) || aside.includes(entry.pair * 2);
            if (now) entry.seen = true;
            return now || !entry.seen;
        };
        const lines = sdAside.map(e => {
            if (!e.ok) return `${e.text}: ${e.refusal}`;
            if (!waiting(e) && !ended) {
                return `${e.text}: ${running ? 'recording again now.' : 'recorded again (see the Run list below).'}`;
            }
            return `${e.text}: set aside, not yet recorded again.`;
        });
        const open = !ended && sdAside.some(e => e.ok && waiting(e));
        return open ? `${lines.join(' ')} ${sdAsideNextStep(c, status)}` : lines.join(' ');
    }
    function refreshSdAsideResult() {
        const out = el('preRunMorningAfterSdFailResult');
        if (!out || !sdAside.length || !sdAside.some(e => e.ok)) return;
        const text = sdAsideResultText();
        if (out.textContent !== text) out.textContent = text;
    }

    async function reportSdFileUnusable() {
        if (inFlight) return null;
        const pairs = sdFailedPairs();
        const name = (el('preRunMorningAfterSdFailName')?.value || '').trim();
        const out = el('preRunMorningAfterSdFailResult');
        if (!pairs.length) return null;
        if (!name) {
            if (out) out.textContent = 'Enter your name first.';
            return null;
        }
        const head = pairs.length > 1
            ? `Set aside these ${pairs.length} pairs?`
            : `Set aside the pair containing ${runLabel(pairs[0].run_id)}?`;
        if (root.confirm && !root.confirm(
            `${head} ${pairs.map(p => p.text).join('; ')}. Both Runs of each pair will be recorded again (by Resume while the campaign is paused, or by the Start button "Record the pair again" after the last planned Run). ` +
            'You will need to run the pre-run checks again, repeat the contact check (about 6 minutes) and confirm the headset placement ' +
            'again before they can be recorded. If a sitting is open and paused, a pair is recorded next after you run the pre-run checks and press Resume; ' +
            'otherwise it is recorded first at the next sitting. This cannot be undone.')) return null;
        inFlight = true;
        const results = [];
        const entries = []; // { pair, text, ok, refusal } per pair of this press
        try {
            // The server writes each reason from the import's own answer; only the name is sent.
            for (const p of pairs) {
                let data = {};
                let ok = false;
                try {
                    const response = await root.fetch(SD_UNUSABLE_ROUTE, {
                        method: 'POST',
                        headers: { 'Content-Type': 'application/json' },
                        body: JSON.stringify({ operator_identity: name, run_id: p.run_id }),
                    });
                    ok = response.ok;
                    try { data = await response.json(); } catch (err) { data = {}; }
                } catch (err) { data = { error: 'The request could not be sent.' }; }
                results.push(data);
                entries.push({ pair: p.pair, text: p.text, ok, refusal: ERROR_TEXT[data.reason_code] || data.error || 'The request was refused.' });
            }
            sdAside = entries;
            if (out) out.textContent = sdAsideResultText();
            return results.length === 1 ? results[0] : results;
        } finally {
            inFlight = false;
            await refreshStatus();
        }
    }

    // F2: the server's real shapes: a limit is {value, unit, comparison} (eeg/operational_qc/thresholds.py).
    // Numbers are written by the clock panel's formatter (pre_run_clock_information.js figure).
    const COMPARISON_WORDS = { ge: 'at least', gt: 'more than', le: 'at most', lt: 'less than', eq: 'exactly' };
    function figureText(value, unit) {
        const shared = root.PreRunClockInformation && root.PreRunClockInformation.figure;
        if (typeof shared === 'function') return shared(value, unit);
        if (typeof value !== 'number' || !Number.isFinite(value)) return '\u2014';
        const text = Number(value.toPrecision(6)).toLocaleString('en-US', { useGrouping: false, maximumSignificantDigits: 6 });
        return unit ? `${text} ${unit}` : text;
    }
    function limitText(threshold) {
        if (threshold && typeof threshold === 'object') {
            const words = COMPARISON_WORDS[threshold.comparison];
            const value = typeof threshold.value === 'number' ? figureText(threshold.value, threshold.unit) : String(threshold.value ?? '');
            return words ? `${words} ${value}` : value;
        }
        return threshold == null ? 'not set' : String(threshold);
    }
    function measuredText(observed, threshold) {
        if (typeof observed === 'number') return figureText(observed, threshold && typeof threshold === 'object' ? threshold.unit : '');
        return observed == null ? 'not measured' : String(observed);
    }
    function checkLine(check) {
        const word = CHECK_STATUS_TEXT[check.status] || 'Not reported';
        let text = `${word}: ${check.name || 'unnamed check'}`;
        if (check.observed !== undefined && check.threshold !== undefined) {
            text += ` (measured ${measuredText(check.observed, check.threshold)}, limit ${limitText(check.threshold)})`;
        }
        if (check.reason) text += ` - ${check.reason}`;
        return text;
    }

    // The page shows one short plain line per Run; the long text (folder, file listing, reason codes)
    // goes to the browser console (resultLog) and the server log. Nothing is removed from the records.
    function outcomeLine(result) {
        // The server's plain import note (e.g. bytes set aside at the card file's end) is never dropped.
        const note = (result.import || {}).note;
        const line = shortBaseLine(result);
        return note ? `${line} ${note}` : line;
    }

    function outcomeLongLine(result) {
        const note = (result.import || {}).note;
        const line = outcomeBaseLine(result);
        return note ? `${line} ${note}` : line;
    }

    function qcCountText(result) {
        const list = result && result.qc && Array.isArray(result.qc.checks) ? result.qc.checks : [];
        return list.length ? ` ${list.filter(c => c && c.status === 'passed').length}/${list.length}` : '';
    }

    function firstSentence(text) {
        const t = String(text || '').replace(/\s+/g, ' ').trim();
        const m = /^(.*?[.!?])(\s|$)/.exec(t);
        return m ? m[1] : t;
    }

    function shortImportReason(imp) {
        const full = IMPORT_REASON_TEXT[imp.reason_code] || imp.reason || '';
        // Main (D-134): a lost onset marker names the rule in a second sentence ("In Main any lost onset
        // marker fails quality control, so Runs 1 and 2 are recorded again."); both are kept on the page.
        const first = imp.reason_code === 'markers_lost_within_tolerance'
            ? firstSentence(full) + ' ' + firstSentence(full.slice(firstSentence(full).length).trim())
            : firstSentence(full);
        return first && !/^Nothing was imported\.?$/.test(first) ? first.replace(/\.$/, '') : 'no usable card file was found';
    }

    function shortBaseLine(result) {
        const who = runLabel(result.run_id);
        const acc = result.acceptance || {};
        const imp = result.import || {};
        const n = qcCountText(result);
        switch (result.status) {
            case 'accepted':
                return `${who}: imported, QC passed${n}, accepted.`;
            case 'accepted_pending_partner':
                return `${who}: imported, QC passed${n} - waiting for its pair partner.`;
            case 'qc_passed_waiting':
                return `${who}: imported, QC passed${n} - waiting for the earlier pair.`;
            case 'not_imported':
                return `${who}: not imported: ${shortImportReason(imp)}.`;
            case 'import_failed':
                return `${who}: not imported: the card file could not be attached.`;
            case 'qc_failed':
                return `${who}: imported, QC did not pass${n}. Not accepted.`;
            case 'qc_not_evaluable':
                return `${who}: imported, but QC could not be completed. Not accepted.`;
            case 'qc_software_fault':
                return `${who}: imported, but QC stopped on a software fault, not because of the recording. Not accepted; it is tried again automatically.`;
            case 'acceptance_refused':
                if (acc.pair_set_aside && acc.pair_set_aside.text) return `${who}: card imported and checked, but this Run does not count. ${acc.pair_set_aside.text}`;
                return `${who}: imported and checked, but not accepted: ${ACCEPTANCE_REFUSED_TEXT[acc.reason_code] || ACCEPTANCE_REFUSED_FALLBACK}`;
            default:
                return outcomeBaseLine(result);
        }
    }

    // Shared with every client: the saved outcome of the last press, read from the status every page polls.
    function savedOutcomeText(run) {
        const o = run && run.last_acceptance_outcome;
        if (!o || !o.status || run.state === 'accepted' || o.status === 'acceptance_refused') return '';
        const line = shortBaseLine({
            run_id: run.run_id, status: o.status, qc: run.qc,
            import: { reason_code: o.reason_code, reason: o.reason },
            acceptance: { reason_code: o.reason_code, reason: o.reason },
        });
        return line.replace(/^Run \d+: /, '').replace(/^./, c => c.toUpperCase());
    }

    function outcomeBaseLine(result) {
        const who = runLabel(result.run_id);
        const acc = result.acceptance || {};
        const imp = result.import || {};
        switch (result.status) {
            case 'accepted':
                return `${who}: card imported, quality checks passed, accepted automatically.`;
            case 'accepted_pending_partner':
                return `${who}: card imported and quality checks passed. It is saved and waiting for its partner Run of the reversal pair; the pair is accepted automatically once both pass.`;
            case 'already_accepted':
                return `${who}: already accepted. Nothing more to do.`;
            case 'not_imported': {
                let text = `${who}: nothing was imported.`;
                text += ` ${IMPORT_REASON_TEXT[imp.reason_code] || imp.reason || ''}`;
                // Item B3: the full folder the server looked in (Main test mode has its own).
                if (imp.dropzone_dir) text += ` The server looked in the drop-zone folder ${imp.dropzone_dir}.`;
                if (imp.expected_filename) text += ` The board reported the file name ${imp.expected_filename}.`;
                const found = imp.dropzone_files || [];
                text += found.length ? ` Files in the drop zone: ${found.join(', ')}.` : ' The drop zone is empty.';
                return text.replace(/\s+/g, ' ').trim();
            }
            case 'import_failed':
                return `${who}: the card file could not be attached. ${imp.reason || 'Nothing was imported. Check the card file, then press the button again.'}`.trim();
            case 'qc_failed':
                return `${who}: card imported, but the quality checks did not pass. The Run is not accepted.`;
            case 'qc_not_evaluable':
                return `${who}: card imported, but the quality checks could not be completed. The Run is not accepted.`;
            case 'qc_software_fault':
                return `${who}: card imported, but the quality check stopped on a software fault, not because of the recording. Nothing was decided and the Run is not accepted; the check is tried again automatically on a Main status read (the Campaign page) at least 10 minutes after the fault. (reason code: main_qc_software_fault)`;
            case 'qc_passed_waiting':
                return `${who}: card imported, QC passed, waiting for the earlier pair. ${acc.reason || ''}`.trim();
            case 'acceptance_refused':
                // Item B4: a Run of a set-aside pair: the server's reason (which Run failed, what is kept).
                if (acc.pair_set_aside && acc.pair_set_aside.text) {
                    return `${who}: card imported and checked, but this Run does not count. ${acc.pair_set_aside.text}`;
                }
                return `${who}: card imported and checks done, but this Run is not accepted: ${ACCEPTANCE_REFUSED_TEXT[acc.reason_code] || ACCEPTANCE_REFUSED_FALLBACK}`;
            default:
                return `${who}: ${result.status || 'unknown result'}.`;
        }
    }

    function nextText(result) {
        const acc = result.acceptance || {};
        if (acc.offered) return '';
        if (acc.pair_set_aside && acc.pair_set_aside.next) return acc.pair_set_aside.next;
        let text = NEXT_ACTION_TEXT[acc.next_action] || (result.status === 'acceptance_refused' ? NO_SAFE_STEP_TEXT : '');
        if (acc.next_action === 'repeat_both_runs_of_reversal_pair' && acc.reversal_pair_id) {
            text += ` (Pair: ${acc.reversal_pair_id}.)`;
        }
        return text;
    }

    function policyText(qc) {
        const p = qc && qc.policy;
        if (!p) return '';
        const parts = [];
        if (p.policy_id) parts.push(`policy ${p.policy_id}`);
        if (p.evaluator) parts.push(`checker ${p.evaluator}`);
        // F2: these are records (main_run.py), not words: show their identity only.
        const ta = p.threshold_authority;
        if (ta === 'absent') parts.push('limits not evaluated because a check above failed');
        else if (ta && typeof ta === 'object') {
            const digest = ta.authority_digest ? ` (${String(ta.authority_digest).slice(0, 15)})` : '';
            parts.push(`limits ${ta.source || 'recorded'}${digest}`);
        } else if (ta) parts.push(`limits ${ta}`);
        const cp = p.phantom_contact_policy;
        if (cp && typeof cp === 'object') parts.push(`contact policy ${cp.policy_id || cp.status || 'recorded'}`);
        else if (cp) parts.push(`contact policy ${cp}`);
        return parts.length ? `Judged under: ${parts.join('; ')}.` : '';
    }

    // pm442 B1: one line over a Run's check list (about 50 rows), shown while the list is folded.
    // Only a check that did not pass is listed on the page; the full list is in the console.
    function problemChecks(list) {
        return (Array.isArray(list) ? list : []).filter(c => c && c.status !== 'passed');
    }
    function checksSummaryText(list) {
        const all = Array.isArray(list) ? list : [];
        const passed = all.filter(c => c && c.status === 'passed').length;
        const failed = all.filter(c => c && c.status === 'failed').length;
        const other = all.length - passed - failed;
        const count = `${passed} of ${all.length} checks passed`;
        if (failed) return `${failed} failed (${count}${other ? `, ${other} not reported` : ''})`;
        return other ? `${count}, ${other} not reported` : count;
    }
    function checksSummaryState(list) {
        const all = Array.isArray(list) ? list : [];
        if (all.some(c => c && c.status === 'failed')) return 'failed';
        return all.length && all.every(c => c && c.status === 'passed') ? 'passed' : 'incomplete';
    }
    // The fold around the shown Run's list follows the list: hidden with it, and closed when another
    // Run's list is shown (a fold the operator opened stays open while the same press redraws).
    let checksFoldRunId = null;
    function syncChecksFold(list, runId) {
        const fold = el('preRunMorningAfterChecksFold');
        const checks = el('preRunMorningAfterChecks');
        const line = el('preRunMorningAfterChecksSummary');
        const shown = Boolean(checks && !checks.hidden);
        const key = shown ? String(runId || '') : null;
        if (fold) {
            fold.hidden = !shown;
            if (key !== checksFoldRunId) fold.open = false;
        }
        checksFoldRunId = key;
        if (line) {
            line.textContent = shown ? checksSummaryText(list) : '';
            if (shown) line.setAttribute('data-qc-summary', checksSummaryState(list));
            else line.removeAttribute('data-qc-summary');
        }
    }

    // FR-02 (final freeze review), fix 2: a Run that merely waits for
    // its partner ('accepted_pending_partner') is a PASS. It must never be the
    // Run whose checks and next action are shown while a later Run in the same
    // press failed. The detail shown is for the first Run that needs attention;
    // only if none does, the last result.
    const NO_ATTENTION_STATUS = new Set(['accepted', 'already_accepted', 'accepted_pending_partner', 'qc_passed_waiting']);

    function focusResult(results) {
        return results.find(r => !NO_ATTENTION_STATUS.has(r.status)) || results[results.length - 1];
    }

    // FR-02, fix 1: a refusal that comes AFTER earlier Runs were already
    // reported is part of the same report. refusal = { runId, data }.
    function renderResults(results, refusal) {
        const box = el('preRunMorningAfterResult');
        if (!box) return;
        box.hidden = !results.length && !refusal;
        const out = el('preRunMorningAfterOutcome');
        out.replaceChildren();
        for (const r of results) {
            const text = outcomeLine(r);
            if (text) out.appendChild(make('li', text, { 'data-status': r.status })); // never an empty bullet
        }
        if (refusal) {
            const reason = refusalText(refusal.data);
            out.appendChild(make('li', results.length ? `${runLabel(refusal.runId)}: ${reason}` : reason, { 'data-status': 'refused' }));
        }
        const focus = results.length ? focusResult(results) : null;
        const qc = focus && focus.qc;
        const checks = el('preRunMorningAfterChecks');
        const title = el('preRunMorningAfterChecksTitle');
        const policy = el('preRunMorningAfterPolicy');
        const problems = problemChecks(qc && qc.checks);
        const hasChecks = problems.length > 0;
        checks.replaceChildren();
        if (hasChecks) {
            for (const c of problems) checks.appendChild(make('li', checkLine(c), { 'data-check-status': c.status }));
        }
        checks.hidden = !hasChecks;
        title.hidden = !hasChecks;
        title.textContent = `Quality checks for ${runLabel(focus && focus.run_id)}`;
        syncChecksFold(hasChecks ? qc.checks : [], focus && focus.run_id);
        const qcLine = el('preRunMorningAfterQcLine');
        if (qcLine) {
            const all = qc && Array.isArray(qc.checks) ? qc.checks : [];
            qcLine.textContent = !hasChecks && all.length ? `Quality checks for ${runLabel(focus.run_id)}: ${checksSummaryText(all)}.` : '';
            qcLine.hidden = !qcLine.textContent;
        }
        // G10: every other Run of the press keeps its checks too, each in its own fold; the Run
        // shown above is not repeated. pm442 B1: every fold is closed by default, its summary
        // line says how many checks passed or failed.
        const others = el('preRunMorningAfterOtherChecks');
        if (others) {
            others.replaceChildren();
            for (const r of results) {
                const list = r && r.qc && Array.isArray(r.qc.checks) ? r.qc.checks : [];
                if (r === focus || !problemChecks(list).length) continue;
                const fold = make('details', undefined, { 'data-run-checks': r.run_id, class: 'pre-run-qc-fold' });
                const summary = make('summary', `Quality checks for ${runLabel(r.run_id)} `);
                summary.appendChild(make('span', checksSummaryText(list), { 'data-qc-summary': checksSummaryState(list) }));
                fold.appendChild(summary);
                const ul = make('ul');
                for (const c of problemChecks(list)) ul.appendChild(make('li', checkLine(c), { 'data-check-status': c.status }));
                fold.appendChild(ul);
                others.appendChild(fold);
            }
            others.hidden = !others.children.length;
        }
        policy.textContent = ''; // "Judged under ..." goes to the console (resultLog)
        policy.hidden = true;
        const next = el('preRunMorningAfterNext');
        const ntext = focus ? nextText(focus) : '';
        next.textContent = ntext;
        next.hidden = !ntext;
        // G2: a result that needs the pair recorded again links to the ONE re-record control (Start).
        // eeg-review F7: a refused Run of a set-aside pair counts where the pair is really recorded again.
        rerecordNeeded = results.some(needsRerecord)
            || Boolean(refusal && refusal.data && refusal.data.pair_set_aside && refusal.data.pair_set_aside.rerecord_expected === true);
        syncGoToStart();
    }

    // m1: the link is offered only when the Start button really offers "Record the pair again"
    // (pre_run_campaign.js mainRerecordOffered on the campaign status it shows); otherwise the
    // link would lead to a Start that does something else, or nothing.
    let rerecordNeeded = false;
    function startOffersRerecord() {
        const campaign = root.PreRunCampaign;
        if (!campaign || typeof campaign.mainRerecordOffered !== 'function' || typeof campaign.__last !== 'function') return false;
        return campaign.mainRerecordOffered(campaign.__last()) === true;
    }
    function syncGoToStart() {
        const goto = el('preRunMorningAfterGoToStart');
        if (goto) goto.hidden = !(rerecordNeeded && startOffersRerecord());
    }

    const RERECORD_NEXT_ACTIONS = new Set(['review_failed_checks_then_repeat_run', 'repeat_both_runs_of_reversal_pair']);
    function needsRerecord(result) {
        const acc = (result && result.acceptance) || {};
        const imp = (result && result.import) || {};
        return imp.rerecord_offered === true || RERECORD_NEXT_ACTIONS.has(acc.next_action) || (result && result.status === 'qc_failed');
    }

    function goToStart() {
        if (typeof root.switchView === 'function') root.switchView('view-experiments');
        const start = el('preRunGoToStart');
        if (start && typeof start.scrollIntoView === 'function') start.scrollIntoView({ behavior: 'smooth', block: 'center' });
        if (start && typeof start.focus === 'function') start.focus();
    }

    function renderError(data) {
        const box = el('preRunMorningAfterResult');
        if (!box) return;
        box.hidden = false;
        const out = el('preRunMorningAfterOutcome');
        out.replaceChildren(make('li', refusalText(data)));
        for (const id of ['preRunMorningAfterChecksTitle', 'preRunMorningAfterChecks', 'preRunMorningAfterPolicy', 'preRunMorningAfterNext', 'preRunMorningAfterQcLine']) {
            const node = el(id);
            if (node) node.hidden = true;
        }
        syncChecksFold([]);
    }

    // Item B1: an earlier press's result is not left on screen while a new press runs.
    function clearResults() {
        const box = el('preRunMorningAfterResult');
        if (box) box.hidden = true;
        el('preRunMorningAfterOutcome')?.replaceChildren();
        for (const id of ['preRunMorningAfterChecksTitle', 'preRunMorningAfterChecks', 'preRunMorningAfterOtherChecks',
            'preRunMorningAfterPolicy', 'preRunMorningAfterNext', 'preRunMorningAfterQcLine']) {
            const node = el(id);
            if (!node) continue;
            node.hidden = true;
            if (id !== 'preRunMorningAfterChecksTitle') node.replaceChildren();
        }
        syncChecksFold([]);
        rerecordNeeded = false;
        syncGoToStart();
    }

    function setStale(stale) {
        const node = el('preRunMorningAfterStale');
        if (node) node.hidden = !stale;
    }

    let statusReadSeq = 0;
    let statusAppliedSeq = 0;
    async function refreshStatus() {
        if (currentPurpose() !== 'main' && !mainCollectionEnded()) return null; // pm623 lane D: also after End
        const mySeq = ++statusReadSeq;
        try {
            const response = await root.fetch(STATUS_ROUTE);
            if (!response.ok) { setStale(true); return null; }
            const data = await response.json();
            // A read that started before one already drawn never draws over it (a slow older read).
            if (mySeq < statusAppliedSeq) return data;
            statusAppliedSeq = mySeq;
            renderStatus(data);
            setStale(false);
            return data;
        } catch (err) {
            setStale(true);
            return null;
        }
    }

    async function postImport(runId) {
        const response = await root.fetch(IMPORT_ROUTE, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ operator_identity: operatorIdentity(), run_id: runId }),
        });
        let data = {};
        try { data = await response.json(); } catch (err) { data = {}; }
        return { ok: response.ok, status: response.status, data };
    }

    async function importAndCheck() {
        if (inFlight || !lastStatus) return null;
        const pending = runsToProcess(lastStatus);
        if (!pending.length) return null;
        inFlight = true;
        const button = el('preRunMorningAfterImport');
        if (button) button.disabled = true;
        clearResults();
        const folder = lastStatus.drop_zone && lastStatus.drop_zone.path;
        importLog(`Import and check pressed for ${pending.map(runLabel).join(', ')}; drop-zone folder ${folder || 'not known'}`);
        const results = [];
        let refusal = null;
        try {
            for (const [i, runId] of pending.entries()) {
                pressPosition = { runId, index: i + 1, total: pending.length, startedAt: new Date().toISOString() };
                lastProgress = null;
                renderProgress();
                importLog(`${runLabel(runId)}: importing (${i + 1} of ${pending.length})`);
                const res = await postImport(runId);
                // E2: the answer this page got, used only when the server saved none for the Run.
                sdLiveAnswers.set(runId, { text: (res.data && res.data.import && res.data.import.rerecord_reason_text) || null });
                if (!res.ok) {
                    refusal = { runId, data: res.data || {} };
                    const d = refusal.data;
                    importLog(`${runLabel(runId)}: refused (${d.reason_code || `HTTP ${res.status}`}): ${refusalText(d)}`
                        + (d.detail ? ` [server detail: ${d.detail}]` : ''), 'error');
                    break;
                }
                results.push(res.data);
                resultLog(res.data, folder);
                // E1: each Run's result is drawn as it arrives. Every render draws all the results
                // so far, so nothing reported is erased by a later render (FR-02 fix 1).
                renderResults(results, null);
            }
            if (results.length || refusal) renderResults(results, refusal);
        } catch (err) {
            importLog(`the press stopped on an error: ${err && err.message ? err.message : err}`, 'error');
            if (results.length) renderResults(results, { runId: null, data: {} });
            else renderError({});
        } finally {
            inFlight = false;
            pressPosition = null;
            lastProgress = null;
            renderProgress();
            await refreshStatus();
        }
        return results;
    }

    function syncVisibility() {
        const section = el('preRunMorningAfter');
        if (section) section.hidden = currentPurpose() !== 'main';
        syncStartCardWait();
    }

    // B1c: the card poll is gated on the page (tab visible, Campaign or Pre-run view), on the
    // purpose (Main) and on the campaign state: while a campaign records, the server refuses
    // every import (collection_in_progress) and each status read may decode waiting cards, so
    // nothing is asked. It is NEVER gated on the card panel being shown (guardian R1): the poll
    // is what brings the panel up when a card starts waiting. "Recording" is read the same way
    // as the Main readiness card (diagnostics_testing.js recordingNow): the campaign status the
    // Campaign page last showed.
    let statusPoll = null; // VisiblePoll handle
    function campaignRecording() {
        const campaign = root.PreRunCampaign;
        if (!campaign || typeof campaign.__last !== 'function' || typeof campaign.isRunningState !== 'function') return false;
        const status = campaign.__last();
        return Boolean(status && campaign.isRunningState(status));
    }
    // pm623 lane D (4): an ended Main collection keeps the card status read (display only), so the Finish
    // panel (finish_campaign.js) can still show the report after End, also after a reload; the card
    // panel itself stays hidden (syncVisibility).
    function mainCollectionEnded() {
        const finish = root.FinishCampaign;
        return Boolean(finish && typeof finish.mainCollectionEnded === 'function' && finish.mainCollectionEnded());
    }
    function pollAllowed() {
        return (currentPurpose() === 'main' || mainCollectionEnded()) && !campaignRecording();
    }
    function pollActive() {
        if (statusPoll) return statusPoll.isActive();
        return !(root.document && root.document.hidden) && pollAllowed();
    }

    // A morning_after broadcast reaches every open tab: only a tab that could poll reads; the
    // others read once when they become active again (VisiblePoll's resume read).
    function handleBroadcast() {
        if (!pollActive()) return Promise.resolve(null);
        return refreshStatus();
    }

    const api = {
        STATE_TEXT, NEXT_ACTION_TEXT, runStateText, outcomeLine, outcomeLongLine, nextText, policyText, checkLine,
        renderStatus, renderResults, focusResult, refreshStatus, importAndCheck, reportSdFileUnusable, handleBroadcast, syncVisibility,
        sdSetAsideRuns, checksSummaryText, lastStatus: () => lastStatus,
        handleProgress, progressText, pollAllowed, pollActive, campaignRecording,
    };
    root.PreRunMorningAfter = api;
    if (typeof module !== 'undefined' && module.exports) module.exports = api;

    if (root.document) {
        root.document.addEventListener('pre-run-purpose-changed', () => {
            syncVisibility();
            // B1c: entering Main starts the poll (one immediate read), leaving it stops it.
            if (statusPoll) statusPoll.recheck();
            else if (pollActive()) refreshStatus();
        });
        // B1c: the Campaign page announces each status it shows; a campaign that stops
        // recording resumes the poll with one immediate read.
        root.document.addEventListener('pre-run-campaign-status', () => { if (statusPoll) statusPoll.recheck(); });
        // pm623 lane D: the Main collection ending (or a reload finding it ended) starts the read.
        root.document.addEventListener('main-collection-state', () => {
            if (statusPoll) statusPoll.recheck();
            else if (pollActive() && !lastStatus) refreshStatus();
        });
        // m1: the Start's offer follows the campaign status (pre_run_campaign.js notifyStatus).
        root.document.addEventListener('campaign-status-updated', syncGoToStart);
        root.document.addEventListener('campaign-status-updated', syncStartCardWait);
        // pm382: a scroll that waited for the Campaign page happens when that page is opened.
        if (typeof root.addEventListener === 'function') root.addEventListener('flightdeck-render-lifecycle-change', scrollToCardPanel);
        // #812 review F3: the first campaign status read, or a campaign that stops recording, lets
        // a waiting Run open the fold (from the last card status) and a held scroll happen.
        root.document.addEventListener('campaign-status-updated', () => {
            if (lastStatus) syncFold(lastStatus);
            scrollToCardPanel();
        });
        root.document.addEventListener('DOMContentLoaded', () => {
            el('preRunMorningAfterImport')?.addEventListener('click', importAndCheck);
            el('preRunMorningAfterGoToStart')?.addEventListener('click', goToStart);
            el('preRunStartCardWaitLink')?.addEventListener('click', goToCardPanel);
            el('preRunMorningAfterSdFailButton')?.addEventListener('click', reportSdFileUnusable);
            syncVisibility();
        });
        // Idle-polling gate: only while visible and on the Campaign / Pre-run page, and (B1c)
        // only under Main while no campaign records. Never on the card panel being shown.
        const pollMorningAfter = () => { if (!inFlight) return refreshStatus(); return null; };
        if (root.VisiblePoll) {
            statusPoll = root.VisiblePoll.start(pollMorningAfter, 10000, { views: ['view-experiments','view-pre-run-validation'], panel: pollAllowed });
        } else if (typeof root.setInterval === 'function') {
            root.setInterval(() => (pollActive() ? pollMorningAfter() : null), 10000);
        }
    }
})(typeof window !== 'undefined' ? window : globalThis);
