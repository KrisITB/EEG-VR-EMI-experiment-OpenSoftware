// "Finish the campaign" (Campaign page, #finishCampaign), PM pm443/pm444.
//
// Shown for Main once every planned Run is imported and accepted (the card panel's own status,
// pre_run_morning_after.js, event "morning-after-status"). Four steps, in order, each with its button
// and its live status:
//   1 extract each accepted Run           -> MainFinishActions.extractRun   (Data Management's Extract)
//   2 check the unlock, then unlock once  -> unlockAnalysis.check / unlock  (the Analysis page's card:
//                                            the same preview and the same one confirm)
//   3 analyse                             -> MainFinishActions.analyse      (the Analysis page's Analyse)
//   4 generate the report and open it     -> MainFinishActions.generateReport (Generate Report)
// No new data path and no new route: every request is the one today's button sends (data_library.js
// shares its request functions as window.MainFinishActions), and every check stays the server's. A step
// opens only when the one before it is done; a refusal is shown in place with the server's reason.
// Status reads (all existing routes): GET /api/data/runs, the study state, the saved analyses and the
// reports of the Main analysis.
(function finishCampaignModule(root) {
    'use strict';

    const STUDY_URL = '/api/experiments/experiment1.v1/study-state';
    const REFRESH_MIN_MS = 30000;   // live status while the card panel polls, at most this often

    let cardStatus = null;
    let shown = false;
    let server = { dataRuns: null, study: null, analyses: null, reports: null };
    let stale = false;
    let lastRefreshAt = 0;
    let pending = Promise.resolve();
    let busy = null;                 // the step whose request is in flight
    let busyRun = null;              // the one Run whose extraction request is in flight (only it shows "Extracting...")
    const extractNotes = new Map();  // run_id -> refusal text from this page's press
    // Display only, never saved, no decision uses it: Runs whose extraction the server has just answered
    // successfully, run_id -> the request number that was current at that answer. Until a refresh that
    // STARTED after the answer has returned real state, the Run shows "Extracted. Updating the list..."
    // instead of going back to an active Extract button (the list re-read can take minutes).
    const justExtracted = new Map();
    // Same display-only mark for the one-way steps (unlock, analyse, report): step -> the request number that
    // was current at the server's OK answer. Until a re-read that STARTED after it returns real state, the
    // step shows DONE with "Updating the list..." and never falls back to its earlier instruction.
    const justStep = new Map();
    let introLogged = false;
    let requestSeq = 0;              // numbers each list re-read; an older re-read never clears a newer local result
    let unlockNote = null;           // { text, tone } from the last check / unlock
    let unlockPreview = null;        // the last preview read through unlockAnalysis.check()
    let analyseNote = null;
    let reportNote = null;

    const NEXT = {
        extract: 'Next: fix the cause named here, then press Extract again. The Run\'s row on the Data Management page shows the same state.',
        analyse: 'Next: fix the cause named here, then press Analyse again.',
        report: 'Next: fix the cause named here, then press "Generate the report" again.',
    };

    function el(id) { return root.document ? root.document.getElementById(id) : null; }
    function esc(value) {
        return String(value ?? '').replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
            .replace(/"/g, '&quot;').replace(/'/g, '&#39;');
    }
    function runLabel(runId) {
        const m = /(\d+)$/.exec(String(runId || ''));
        return m ? `Run ${Number(m[1])}` : String(runId || 'Run');
    }
    function actions() { return root.MainFinishActions || null; }
    function unlockApi() { return root.unlockAnalysis || null; }

    // ---- what the server says ------------------------------------------------------------------

    function plannedOf(s) {
        const n = Number(s && s.planned_run_count);
        return Number.isInteger(n) && n > 0 ? n : null;
    }
    // The accepted Runs of the planned set, as the card panel reports them.
    function acceptedRuns(s = cardStatus) {
        const planned = plannedOf(s);
        return ((s && s.runs) || []).filter(run => !(planned && Number(run.run_number) > planned) && run.state === 'accepted');
    }
    function allCardsDone(s) {
        const planned = plannedOf(s);
        const listed = ((s && s.runs) || []).filter(run => !(planned && Number(run.run_number) > planned));
        if(!listed.length || (planned && listed.length < planned)) return false;
        return listed.every(run => run.state === 'accepted');
    }
    // The Data Management record of the card panel's own attempt of a Run. Without an attempt id there is
    // no match (a Run can also list a set-aside attempt), so the row says its record is not listed.
    function dataRunOf(run) {
        if(!run || !run.attempt_id) return null;
        return ((server.dataRuns && server.dataRuns.runs) || [])
            .find(item => item.run_id === run.run_id && item.attempt_id === run.attempt_id) || null;
    }
    function phase() { return (server.study && server.study.study_phase) || null; }
    function unlocked() { return phase() === 'analysis_unlocked'; }
    // True when a saved analysis was built from exactly this campaign's accepted Runs: its manifest's
    // accepted_inputs (copied from the Main dataset, eeg/extraction/dataset.py) name the same Run and
    // attempt for every accepted Run the card panel shows, and nothing else.
    function builtFromAcceptedRuns(item) {
        const runs = acceptedRuns();
        const inputs = Array.isArray(item && item.accepted_inputs) ? item.accepted_inputs : [];
        if(!runs.length || runs.some(run => !run.attempt_id) || inputs.length !== runs.length) return false;
        const want = new Set(runs.map(run => `${run.run_id}|${run.attempt_id}`));
        const have = new Set(inputs.map(input => `${input && input.run_id}|${input && input.attempt_id}`));
        return have.size === want.size && [...want].every(key => have.has(key));
    }
    // The Main analysis of this campaign: a saved, valid analysis whose purpose is MAIN_EXPERIMENT (the
    // Analysis page's own purpose reader) and that was built from this campaign's accepted Runs.
    function mainAnalysis() {
        const isMain = actions() && actions().isMainExperiment;
        if(!isMain) return null;
        return ((server.analyses && server.analyses.analyses) || []).find(item => item && item.valid !== false && item.verified !== false
            && /^analysis_[0-9]{8}_[0-9]{3}$/.test(String(item.analysis_id || ''))
            && isMain(item) && builtFromAcceptedRuns(item)) || null;
    }
    function mainReport() {
        const analysis = mainAnalysis();
        if(!analysis) return null;
        return ((server.reports && server.reports.reports) || []).find(item => item && item.analysis_id === analysis.analysis_id
            && item.valid !== false && item.verified !== false) || null;
    }

    function stepStates() {
        const runs = acceptedRuns();
        const unlockShown = unlocked() || justStep.has('unlock');
        const extracted = unlockShown || (runs.length > 0 && runs.every(run => dataRunOf(run)?.extraction_status?.state === 'extracted'));
        const analysis = unlocked() ? mainAnalysis() : null;
        const analyseShown = Boolean(analysis) || justStep.has('analyse') || justStep.has('report');
        const reportShown = Boolean(analysis && mainReport()) || justStep.has('report');
        return {
            extract: extracted ? 'done' : 'open',
            unlock: unlockShown ? 'done' : extracted ? 'open' : 'waiting',
            analyse: analyseShown ? 'done' : unlockShown ? 'open' : 'waiting',
            report: reportShown ? 'done' : analyseShown ? 'open' : 'waiting',
        };
    }

    function refusalText(answer) {
        const code = answer && answer.reason_code;
        const message = (answer && (answer.message || answer.error)) || '';
        if(message && code) return `refused: ${message} (${code})`;
        return `refused: ${message || code || 'no reason given'}`;
    }

    // ---- reads ---------------------------------------------------------------------------------

    async function read(url) {
        if(typeof root.apiGet !== 'function') throw new Error('the page cannot read the server');
        return root.apiGet(url);
    }

    async function refreshNow() {
        lastRefreshAt = Date.now();
        const mySeq = ++requestSeq;
        try {
            const [dataRuns, study, analyses] = await Promise.all([
                read('/api/data/runs'), read(STUDY_URL), read('/api/research-provenance/analyses'),
            ]);
            server = { dataRuns, study, analyses, reports: null };
            const analysis = mainAnalysis();
            if(analysis) server.reports = await read(`/api/reports?analysis_id=${encodeURIComponent(analysis.analysis_id)}`);
            stale = false;
            // Real state is in: forget only the local marks made BEFORE this read started.
            for(const [runId, answeredAt] of [...justExtracted]) if(mySeq > answeredAt) justExtracted.delete(runId);
            for(const [name, answeredAt] of [...justStep]) if(mySeq > answeredAt) justStep.delete(name);
        } catch(err) {
            stale = true;
        }
        render();
    }

    function refresh({ force = false } = {}) {
        if(!shown) { render(); return pending; }
        if(!force && Date.now() - lastRefreshAt < REFRESH_MIN_MS) return pending;
        pending = pending.then(refreshNow, refreshNow);
        return pending;
    }

    // pm623 lane D (4): after End the Main collection is "collection_ended" and no longer holds the server's
    // purpose at Main (eeg/routes_campaign.py campaign_blocking_purpose); the study phase is past the
    // phases that authorise Main (eeg/pre_run_readiness.py MAIN_AUTHORISED_PHASES), so the purpose falls
    // back to the device setup's (a rig check, or a rehearsal). The panel, with its report link and
    // exports, stays shown for the ended collection: the controller state the Campaign page reads
    // (aliasing.js window.mainCollectionState) says it ended.
    const MAIN_ENDED_STATE = 'collection_ended';
    function mainCollectionEnded() {
        const s = root.mainCollectionState;
        return Boolean(s && s.state === MAIN_ENDED_STATE);
    }
    function mainShown() { return root.__preRunSelectedPurpose === 'main' || mainCollectionEnded(); }

    async function setCardStatus(status) {
        cardStatus = status || null;
        const want = mainShown() && allCardsDone(cardStatus);
        const opened = want && !shown;
        shown = want;
        if(opened && !introLogged && root.console && typeof root.console.log === 'function') {
            introLogged = true;
            // The long original intro, kept for the record in the console only (the page shows the short one).
            root.console.log('Every planned Run is imported and accepted. Four steps remain, in this order. Each button makes the same request, with the same checks, as the button for that step on the Data Management or Analysis page; nothing is skipped. A step opens when the one before it is done.');
        }
        const section = el('finishCampaign');
        if(section) section.hidden = !shown;
        if(!shown) { render(); return pending; }
        return refresh({ force: opened });
    }

    // ---- the four actions ----------------------------------------------------------------------

    async function extract(runId, attemptId) {
        const api = actions();
        if(busy || !api || stepStates().extract === 'done') return null;
        // Only the card panel's own attempt of the Run; never an empty attempt id.
        if(!runId || !attemptId) return null;
        const run = acceptedRuns().find(item => item.run_id === runId && item.attempt_id === attemptId);
        if(!run) return null;
        busy = 'extract';
        busyRun = runId;
        extractNotes.delete(runId);
        render();
        let answer = null;
        try {
            answer = await api.extractRun(run.run_id, run.attempt_id);
            if(answer && (answer.reason_code || answer.error)) extractNotes.set(runId, refusalText(answer));
            else justExtracted.set(runId, requestSeq);
        } catch(err) {
            extractNotes.set(runId, `Extraction failed: ${err.message}`);
        } finally {
            busy = null;
            busyRun = null;
        }
        render();
        await refresh({ force: true });
        return answer;
    }

    // Item 10: Runs still to extract, in order: accepted, with an attempt, listed by Data Management, not yet
    // extracted and not blocked (the same state the per-Run buttons read).
    function runsToExtract() {
        return acceptedRuns().filter(run => {
            const data = dataRunOf(run);
            const extraction = (data && data.extraction_status) || {};
            return Boolean(run.attempt_id && data && !justExtracted.has(run.run_id) && extraction.state !== 'extracted' && extraction.can_extract !== false);
        }).map(run => ({ run_id: run.run_id, attempt_id: run.attempt_id, number: Number(run.run_number) || Number((/(\d+)$/.exec(run.run_id) || [])[1]) || 0 }));
    }

    // One after another through the shared serial runner (working_banner.js); stops at the first failure and
    // names that Run. Safe to press again: extracted Runs are skipped.
    async function extractAll() {
        const api = actions();
        const banner = root.WorkingBanner;
        if(busy || !api || !banner || stepStates().extract === 'done') return null;
        const items = runsToExtract();
        if(!items.length) return null;
        busy = 'extract';
        extractNotes.clear();
        render();
        let result;
        try {
            result = await banner.extractAll(items, {
                extractRun: api.extractRun, total: acceptedRuns().length,
                onRun: item => { busyRun = item ? item.run_id : null; render(); },
            });
            for(const item of result.done) justExtracted.set(item.run_id, requestSeq);
            if(result.failed) extractNotes.set(result.failed.item.run_id, `refused: ${result.failed.text}`);
        } finally {
            busy = null;
            busyRun = null;
        }
        render();
        await refresh({ force: true });
        return result;
    }

    async function checkUnlock() {
        const api = unlockApi();
        if(busy || !api || stepStates().unlock !== 'open') return null;
        busy = 'unlock';
        unlockNote = { text: 'Checking (read only; nothing is recorded)...', tone: 'info' };
        render();
        let outcome = null;
        try {
            outcome = await api.check();
            if(outcome && outcome.preview) {
                unlockPreview = outcome.preview;
                unlockNote = previewNote(outcome.preview);
            } else {
                unlockPreview = null;
                unlockNote = { text: `Could not read what the unlock would record: ${(outcome && outcome.error) || 'no answer'}.`, tone: 'bad' };
            }
        } finally {
            busy = null;
        }
        render();
        return outcome;
    }

    function reasonsText(refusals) {
        const api = unlockApi();
        return refusals.map(item => {
            const sentence = api && api.reasonSentence ? api.reasonSentence(item.reason_code, item.reason || item.message) : { text: item.reason_code };
            return sentence.detail ? `${sentence.text} (Server: ${sentence.detail})` : sentence.text;
        }).join(' ');
    }

    function previewNote(preview) {
        if(preview.study_phase !== 'collection_complete') {
            return { text: 'Main collection is not complete, so there is nothing to unlock now. Nothing has been recorded.', tone: 'bad' };
        }
        if(preview.would_refuse === false) {
            return { text: 'Checked: the unlock would be accepted. Nothing has been recorded yet. Press Unlock to make the one-way unlock (you confirm once).', tone: 'ok' };
        }
        const refusals = Array.isArray(preview.refusals) ? preview.refusals : [];
        return { text: `Checked: the unlock would be refused now. ${reasonsText(refusals) || 'No reason was given.'} Nothing has been recorded.`, tone: 'bad' };
    }

    function unlockOffered() {
        return Boolean(unlockPreview && unlockPreview.study_phase === 'collection_complete' && unlockPreview.would_refuse === false);
    }

    async function unlock() {
        const api = unlockApi();
        if(busy || !api || stepStates().unlock !== 'open' || !unlockOffered()) return null;
        busy = 'unlock';
        render();
        let outcome = null;
        try {
            // The card's own unlock: it reads the preview again, asks the one confirm, then posts.
            outcome = await api.unlock();
            if(outcome && outcome.cancelled) unlockNote = { text: 'Not unlocked. You cancelled; nothing was sent.', tone: 'info' };
            else if(outcome && outcome.unlocked) { unlockNote = null; justStep.set('unlock', requestSeq); }
            else if(outcome && outcome.preview) { unlockPreview = outcome.preview; unlockNote = previewNote(outcome.preview); }
            else if(outcome && outcome.body) {
                const refusals = Array.isArray(outcome.body.details && outcome.body.details.refusals) ? outcome.body.details.refusals
                    : [{ reason_code: outcome.body.reason_code || `HTTP ${outcome.httpStatus}`, reason: outcome.body.message || outcome.body.error }];
                unlockNote = { text: `Not unlocked. Nothing was recorded. ${reasonsText(refusals)}`, tone: 'bad' };
            } else if(outcome && outcome.error) unlockNote = { text: `Not unlocked as far as this page knows: ${outcome.error}. Press "Check the unlock" to see the study phase.`, tone: 'bad' };
        } finally {
            busy = null;
        }
        render();
        await refresh({ force: true });
        return outcome;
    }

    async function analyse() {
        const api = actions();
        if(busy || !api || stepStates().analyse !== 'open') return null;
        busy = 'analyse';
        analyseNote = null;
        render();
        let answer = null;
        try {
            answer = await api.analyse();
            if(answer && answer.reason_code) {
                analyseNote = answer.failed_step === 'dataset'
                    ? refusalText(answer).replace(/^refused:/, 'refused (building the dataset):')
                    : refusalText(answer);
            } else if(!(answer && answer.error)) justStep.set('analyse', requestSeq);
            else analyseNote = refusalText(answer);
        } catch(err) {
            analyseNote = `refused: ${err.message}`;
        } finally {
            busy = null;
        }
        render();
        await refresh({ force: true });
        return answer;
    }

    async function generateReport() {
        const api = actions();
        const analysis = mainAnalysis();
        if(busy || !api || !analysis || stepStates().report !== 'open') return null;
        busy = 'report';
        reportNote = null;
        render();
        let answer = null;
        try {
            answer = await api.generateReport(analysis.analysis_id);
            // No window is opened here: one opened after the request is popup-blocked. Once saved, the
            // step shows the report and its "Open the report" link.
            if(answer && (answer.reason_code || answer.error)) reportNote = refusalText(answer);
            else justStep.set('report', requestSeq);
        } catch(err) {
            reportNote = `refused: ${err.message}`;
        } finally {
            busy = null;
        }
        render();
        await refresh({ force: true });
        return answer;
    }

    // ---- drawing -------------------------------------------------------------------------------

    const STEP_TITLES = {
        extract: '1. Extract each accepted Run',
        unlock: '2. Check the unlock, then unlock (once)',
        analyse: '3. Analyse',
        report: '4. Generate the report and open it',
    };
    const STATE_WORD = { done: 'DONE', open: 'TO DO', waiting: 'WAITING' };
    const ORDER = ['extract', 'unlock', 'analyse', 'report'];

    function button(label, action, { disabled = false, args = [], primary = true } = {}) {
        const data = args.map((value, i) => ` data-arg${i}="${esc(value)}"`).join('');
        return `<button type="button" class="btn ${primary ? 'btn--primary btn--level-primary' : 'btn--secondary btn--level-secondary'}" data-finish-action="${esc(action)}"${data}${disabled ? ' disabled' : ''}>${esc(label)}</button>`;
    }
    function note(text, tone) {
        return text ? `<p class="pre-run-checklist-detail finish-campaign-note finish-campaign-note--${esc(tone)}">${esc(text)}</p>` : '';
    }

    // Done-pending line for a one-way step: the server answered OK, the list has not been re-read yet.
    function pendingNote(text) {
        return `<p class="pre-run-checklist-detail finish-campaign-note finish-campaign-note--ok" data-step-updating="true">${esc(text)} ${stale ? 'The list could not be updated yet; it will try again.' : 'Updating the list\u2026'}</p>`;
    }

    function extractBody(state, waitingText) {
        const rows = acceptedRuns().map(run => {
            const data = dataRunOf(run);
            const extraction = (data && data.extraction_status) || {};
            const refusal = extractNotes.get(run.run_id);
            let line;
            if(justExtracted.has(run.run_id) && extraction.state !== 'extracted') {
                line = `<span data-run-extraction="updating">${esc(runLabel(run.run_id))}: Extracted. ${stale ? 'The list could not be updated yet; it will try again.' : 'Updating the list\u2026'}</span>`;
            } else if(extraction.state === 'extracted' || (unlocked() && !data)) {
                line = `<span data-run-extraction="extracted">${esc(runLabel(run.run_id))}: EXTRACTED${extraction.extraction_id ? ` (${esc(extraction.extraction_id)})` : ''}</span>`;
            } else if(!data) {
                const why = run.attempt_id ? '' : ' The card panel names no attempt for this Run.';
                line = `<span data-run-extraction="unknown">${esc(runLabel(run.run_id))}: its record is not listed yet (Data Management).${esc(why)}</span>`;
            } else if(extraction.can_extract === false) {
                line = `<span data-run-extraction="blocked">${esc(runLabel(run.run_id))}: not ready to extract: ${esc(extraction.message || extraction.state || 'no reason given')}.</span>`;
            } else {
                line = `${button(busy === 'extract' && busyRun === run.run_id ? 'Extracting...' : `Extract ${runLabel(run.run_id)}`, 'extract', { disabled: Boolean(busy) || justExtracted.size > 0, args: [run.run_id, run.attempt_id] })}`;
            }
            const why = refusal ? `<div class="finish-campaign-note finish-campaign-note--bad">${esc(runLabel(run.run_id))}: ${esc(refusal)} ${esc(NEXT.extract)}</div>` : '';
            return `<li data-run-id="${esc(run.run_id)}">${line}${why}</li>`;
        }).join('');
        const todo = runsToExtract().length;
        const all = todo > 0 && state !== 'done' ? `<p>${button('Extract all accepted Runs', 'extract-all', { disabled: Boolean(busy) || justExtracted.size > 0, primary: false })}</p>` : '';
        return `${all}<ul class="finish-campaign-runs">${rows}</ul>${state === 'waiting' ? note(waitingText, 'info') : ''}`;
    }

    function unlockBody(state, waitingText) {
        if(state === 'done' && !unlocked()) return pendingNote('Unlock recorded.');
        if(state === 'done') {
            const at = server.study && server.study.record_refs && server.study.record_refs.unlocked_at;
            return note(`Unlocked at ${at || '(time not shown by the server)'}. The Main analysis is open.`, 'ok');
        }
        const waiting = state === 'waiting';
        return `<div class="pre-run-checklist-control-row">
                ${button(busy === 'unlock' ? 'Checking...' : 'Check the unlock', 'check-unlock', { disabled: waiting || Boolean(busy), primary: !unlockOffered() })}
                ${button('Unlock', 'unlock', { disabled: waiting || Boolean(busy) || !unlockOffered() })}
            </div>
            ${waiting ? note(waitingText, 'info') : (unlockNote ? note(unlockNote.text, unlockNote.tone) : note('Press "Check the unlock" first: it reads what the unlock would record and records nothing.', 'info'))}`;
    }

    function analyseBody(state, waitingText) {
        if(state === 'done' && !(unlocked() && mainAnalysis())) return pendingNote('Analysis finished.');
        if(state === 'done') return note(`Analysis ${mainAnalysis().analysis_id} is saved.`, 'ok');
        const waiting = state === 'waiting';
        return `${button(busy === 'analyse' ? 'Analysing...' : 'Analyse', 'analyse', { disabled: waiting || Boolean(busy) })}
            ${waiting ? note(waitingText, 'info') : analyseNote ? note(`${analyseNote} ${NEXT.analyse}`, 'bad') : ''}`;
    }

    function reportBody(state, waitingText) {
        const report = mainReport();
        if(state === 'done' && !report) return pendingNote('Report built.');
        if(state === 'done' && report) {
            const url = actions() ? actions().reportUrl(report.report_id) : '#';
            // The same export groups as the Analysis page's report (LaTeX, figures, PDF ...): its own function.
            const exportsHtml = actions() && typeof actions().reportArtifactsHtml === 'function' ? actions().reportArtifactsHtml(report) : '';
            return `${note(`Report ${report.report_id} is saved. Press "Open the report" to read it.`, 'ok')}<a class="btn btn--primary btn--level-primary" href="${esc(url)}" target="_blank" rel="noopener">Open the report</a>
                ${exportsHtml ? `<div class="analysis-report-artifact-groups finish-campaign-exports" aria-label="Report exports">${exportsHtml}</div>` : ''}`;
        }
        const waiting = state === 'waiting';
        return `${button(busy === 'report' ? 'Generating...' : 'Generate the report', 'report', { disabled: waiting || Boolean(busy) })}
            ${waiting ? note(waitingText, 'info') : reportNote ? note(`${reportNote} ${NEXT.report}`, 'bad') : ''}`;
    }

    function render() {
        const list = el('finishCampaignSteps');
        const staleLine = el('finishCampaignStale');
        if(staleLine) staleLine.hidden = !(shown && stale);
        if(!list) return;
        if(!shown) { list.innerHTML = ''; return; }
        const states = stepStates();
        const body = { extract: extractBody, unlock: unlockBody, analyse: analyseBody, report: reportBody };
        list.innerHTML = ORDER.map((name, i) => {
            const state = states[name];
            const waitingText = i > 0 ? `Waits for step ${i}.` : '';
            return `<li class="finish-campaign-step finish-campaign-step--${state}" data-step="${name}" data-state="${state}">
                <div class="finish-campaign-step__head"><strong>${esc(STEP_TITLES[name])}</strong> <span class="finish-campaign-state" data-step-state="${state}">${STATE_WORD[state]}</span></div>
                ${body[name](state, waitingText)}
            </li>`;
        }).join('');
    }

    function onClick(event) {
        const target = event.target && typeof event.target.closest === 'function' ? event.target.closest('[data-finish-action]') : null;
        if(!target || target.disabled) return;
        const action = target.dataset.finishAction;
        if(action === 'extract') extract(target.dataset.arg0, target.dataset.arg1);
        else if(action === 'extract-all') {
            // Asked only from the operator's own click, once, and only while the browser has not decided.
            if(root.WorkingBanner && typeof root.WorkingBanner.requestNotifications === 'function') root.WorkingBanner.requestNotifications();
            extractAll();
        }
        else if(action === 'check-unlock') checkUnlock();
        else if(action === 'unlock') unlock();
        else if(action === 'analyse') analyse();
        else if(action === 'report') generateReport();
    }

    root.FinishCampaign = {
        setCardStatus, refresh, extract, extractAll, runsToExtract, checkUnlock, unlock, analyse, generateReport, stepStates, mainCollectionEnded,
        settled: () => pending,
    };

    if(root.document) {
        root.document.addEventListener('morning-after-status', event => { setCardStatus(event.detail); });
        root.document.addEventListener('pre-run-purpose-changed', () => { setCardStatus(cardStatus); });
        root.document.addEventListener('main-collection-state', () => { if(mainShown() !== shown || !shown) setCardStatus(cardStatus); });
        const list = el('finishCampaignSteps');
        if(list) list.addEventListener('click', onClick);
        else root.document.addEventListener('DOMContentLoaded', () => el('finishCampaignSteps')?.addEventListener('click', onClick));
    }
})(typeof window !== 'undefined' ? window : globalThis);
