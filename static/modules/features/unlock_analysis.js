// "Unlock analysis" (Main Analysis page, #unlockAnalysisSection).
//
// After the 24th accepted Run, collection completes and the Main analysis stays
// locked until the one-way ANALYSIS_UNLOCKED step. PM pm144: the software
// computes every value the unlock records (the 24 Runs' extraction completion,
// the frozen software and dependency identity, the analysis policy, the unlock
// time on the server's own UTC clock). Nothing is typed and nothing is signed:
// the card is a read-only preview, then ONE confirm, mirroring Freeze for Main.
//
//   GET  /api/experiments/experiment1.v1/study-state/unlock-preview  (read-only)
//   POST /api/experiments/experiment1.v1/study-state/transitions     (the unlock)
//
// The card is shown only when the study state the Analysis page already reads
// (data_library.js refreshAnalysisRuns -> renderAnalysisAuthorityControls) is
// collection_complete. It requests nothing on load. The preview is read when
// the operator presses "Check what the unlock would record", and read again just
// before the confirm. Nothing is posted before the confirm, Cancel posts nothing,
// and the unlock posts empty record_refs. After the unlock the page re-reads its
// study state, so its existing gates (analysisReadyRuns) open unchanged.
(function unlockAnalysisModule() {
    'use strict';

    const PREVIEW_URL = '/api/experiments/experiment1.v1/study-state/unlock-preview';
    const TRANSITION_URL = '/api/experiments/experiment1.v1/study-state/transitions';
    const UNLOCK_REASON = 'Main analysis unlocked after collection completed, with the Unlock analysis button on the Analysis page';
    const ONE_WAY_TEXT = 'This unlocks the Main-experiment scientific analysis. It cannot be undone. Continue?';

    // Each row: [field path, plain-English label]. A path "a.b" reads record_refs.a.b.
    const ROWS = [
        ['completed_experiment_extraction', 'Extraction of the accepted Runs (digest)'],
        ['completed_experiment_extraction_record.extraction_config_id', 'Extraction configuration'],
        ['collection_completion_record', 'Collection completion record'],
        ['freeze_record_digest', 'Preregistration freeze record'],
        ['frozen_software_identity', 'Frozen software (commit and runtime fingerprint)'],
        ['frozen_dependency_identity', 'Frozen dependency lock (Python packages)'],
        ['frozen_analysis_policy', 'Analysis policy'],
        ['unlock_software_head', 'Software version now (commit)'],
        ['unlocked_at', 'Unlock time (UTC)'],
        ['analysis_unlock_record', 'Record digest of the computed values; the final digest, which also carries the unlock time, is shown after the unlock'],
    ];

    // Server reason codes -> what the operator reads. An unknown code is shown
    // verbatim with the server's own sentence.
    const REASON_SENTENCES = {
        unlock_not_collection_complete: 'Main collection is not complete, so the analysis cannot be unlocked now.',
        unlock_freeze_record_invalid: 'The preregistration freeze record on file does not verify.',
        unlock_extraction_incomplete: 'Not every accepted Run has been extracted. Extract the Runs named here (Data Management), then check again.',
        unlock_runtime_fingerprint_unknown: 'The software\'s runtime fingerprint could not be worked out, so the software cannot be identified.',
        unlock_runtime_dirty: 'A software file has changed since it was committed. The unlock needs the frozen software.',
        unlock_runtime_not_running: 'The software files on disk differ from the ones the running server started with. Restart the server, then check again.',
        unlock_runtime_not_frozen: 'The running software is not the software frozen for Main. The analysis is unlocked only on the frozen software.',
        unlock_dependency_lock_not_frozen: 'The Python package lock differs from the one frozen for Main.',
        unlock_computed_values_missing: 'Some values the unlock must record are missing.',
        unlock_typed_override_rejected: 'The unlock takes no typed values; everything is computed by the software.',
        unlock_software_commit_not_head: 'The software version changed after the check. Press "Check what the unlock would record" again, then unlock.',
        analysis_unlock_refused: 'The unlock was refused.',
        invalid_study_phase_transition: 'The study is not at "Main collection complete", so the analysis cannot be unlocked now.',
    };

    let studyPhase = null;
    let lastPreview = null;
    let busy = false;
    let unlocked = false;
    let unlockedHere = false;   // the unlock was made from this card or the finish panel (its summary is worth showing)

    function el(id) { return document.getElementById(id); }

    function esc(value) {
        return String(value ?? '').replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
            .replace(/"/g, '&quot;').replace(/'/g, '&#39;');
    }

    function readPath(obj, pathKey) {
        return pathKey.split('.').reduce((value, key) => (value && typeof value === 'object' ? value[key] : undefined), obj);
    }

    function shortDigest(value) {
        const text = String(value || '');
        const match = /^sha256:([0-9a-f]{12})[0-9a-f]+$/.exec(text);
        return match ? `sha256:${match[1]}…` : text;
    }

    function reasonSentence(code, serverReason) {
        const known = REASON_SENTENCES[code];
        if(known) return { text: known, detail: serverReason || '' };
        return { text: `${code || 'unknown reason'}: ${serverReason || 'no reason given'}`, detail: '' };
    }

    function reasonItemHtml(code, serverReason) {
        const { text, detail } = reasonSentence(code, serverReason);
        return `<li data-reason-code="${esc(code)}"><strong>${esc(text)}</strong>${detail ? ` <span class="muted">Server: ${esc(detail)}</span>` : ''}</li>`;
    }

    function valueHtml(field, value) {
        if(field === 'unlocked_at' && !value) return '<span class="muted">Set by the server when you unlock</span>';
        if(value === null || value === undefined || value === '') return '<strong class="unlock-missing">not available</strong>';
        return `<code>${esc(value)}</code>`;
    }

    function previewHtml(preview) {
        const refs = preview.record_refs || {};
        const refusals = Array.isArray(preview.refusals) ? preview.refusals : [];
        const notes = Array.isArray(preview.notes) ? preview.notes : [];
        const extraction = preview.extraction || {};
        const missingRuns = Array.isArray(extraction.missing_runs) ? extraction.missing_runs : [];
        const planned = Number(preview.planned_run_count);
        const collected = Number(preview.accepted_run_count);
        const incomplete = Number.isInteger(planned) && planned > 0 && Number.isFinite(collected) && collected < planned
            ? `planned ${planned}, collected ${collected}; analysis needs all planned runs` : '';
        const requiredRuns = extraction.required_runs ?? (Number.isInteger(planned) && planned > 0 ? planned : 24);
        return `
            ${incomplete ? `<p class="pre-run-checklist-detail" data-unlock-incomplete><strong>${esc(incomplete)}</strong></p>` : ''}
            ${refusals.length ? `<div class="diagnostics-blockers" data-unlock-refusals><strong>The unlock would be refused because:</strong><ul>${refusals.map(item => reasonItemHtml(item.reason_code, item.reason || item.message)).join('')}</ul></div>` : ''}
            ${missingRuns.length ? `<div class="diagnostics-blockers" data-unlock-missing-runs><strong>Runs without a verified extraction:</strong><ul>${missingRuns.map(row => `<li><code>${esc(row.run_id)}</code> ${esc(row.reason)}</li>`).join('')}</ul></div>` : ''}
            ${notes.length ? `<div class="unlock-notes" data-unlock-notes><ul>${notes.map(note => `<li>${esc(note)}</li>`).join('')}</ul></div>` : ''}
            <p class="pre-run-checklist-detail" data-unlock-extraction-count>Extracted Runs: ${esc(extraction.extracted_runs ?? 0)} of ${esc(requiredRuns)}</p>
            <dl class="diagnostics-facts unlock-facts">
                ${ROWS.map(([field, label]) => `<div class="unlock-row" data-unlock-field="${esc(field)}"><dt>${esc(label)}</dt><dd>${valueHtml(field, readPath(refs, field))}</dd></div>`).join('')}
            </dl>`;
    }

    function setState(text) {
        const node = el('unlockAnalysisState');
        if(node) node.textContent = text;
    }

    function setResult(html) {
        const node = el('unlockAnalysisResult');
        if(!node) return;
        node.innerHTML = html;
        node.hidden = !html;
    }

    function updateButton() {
        const button = el('unlockAnalysisButton');
        const why = el('unlockAnalysisButtonWhy');
        if(!button) return;
        let reason = '';
        if(unlocked) reason = 'Unlocked. There is nothing more to do here.';
        else if(!lastPreview) reason = 'Press "Check what the unlock would record" first.';
        else if(lastPreview.study_phase !== 'collection_complete') reason = 'The unlock is made once, after Main collection is complete.';
        else if(lastPreview.would_refuse !== false) reason = 'The unlock would be refused (see the reasons above).';
        button.disabled = busy || !!reason;
        if(why) why.textContent = reason;
    }

    function updateVisibility() {
        const section = el('unlockAnalysisSection');
        if(section) section.hidden = !(studyPhase === 'collection_complete' || unlockedHere);
        // Once unlocked (one-way) the check and the unlock are over: neither button is offered again.
        for(const id of ['unlockAnalysisCheck', 'unlockAnalysisButton']) {
            const row = el(id) && el(id).closest ? el(id).closest('.form-actions') : null;
            if(row) row.hidden = unlocked;
        }
        const why = el('unlockAnalysisButtonWhy');
        if(why && unlocked) why.hidden = true;
        const preview = el('unlockAnalysisPreview');
        if(preview && unlocked) preview.hidden = true;
        if(unlocked && !(el('unlockAnalysisResult') && !el('unlockAnalysisResult').hidden)) setState('The Main-experiment analysis is unlocked.');
    }

    async function readJson(url, options) {
        const response = await fetch(url, options);
        let body = {};
        try { body = await response.json(); } catch(_err) { body = {}; }
        return { ok: response.ok, status: response.status, body: body || {} };
    }

    function renderPreview(preview) {
        lastPreview = preview;
        const node = el('unlockAnalysisPreview');
        if(node) {
            node.innerHTML = previewHtml(preview);
            node.hidden = false;
        }
        if(preview.study_phase !== 'collection_complete') {
            setState('Main collection is not complete, so there is nothing to unlock now. Nothing has been recorded.');
        } else if(preview.would_refuse === false) {
            setState('Checked: the unlock would be accepted. Nothing has been recorded.');
        } else {
            setState('Checked: the unlock would be refused now (reasons below). Nothing has been recorded.');
        }
        updateButton();
    }

    async function loadPreview() {
        const { ok, status, body } = await readJson(PREVIEW_URL);
        if(!ok) throw new Error(body.message || body.error || `HTTP status ${status}`);
        return body;
    }

    async function check() {
        if(busy) return;
        busy = true;
        updateButton();
        setState('Checking… (read only; nothing is recorded)');
        try {
            renderPreview(await loadPreview());
            return { preview: lastPreview };
        } catch(err) {
            lastPreview = null;
            setState(`Could not read what the unlock would record: ${err.message}`);
            return { error: err.message };
        } finally {
            busy = false;
            updateButton();
        }
    }

    function unlockedSummaryHtml(status) {
        const refs = status.record_refs || {};
        return `
            <div class="diagnostics-ok unlock-result--unlocked">
                <strong>Analysis unlocked.</strong>
                <dl class="diagnostics-facts">
                    <dt>Record digest</dt><dd><code>${esc(refs.analysis_unlock_record || '--')}</code></dd>
                    <dt>Unlocked at (UTC)</dt><dd><code>${esc(refs.unlocked_at || '--')}</code></dd>
                    <dt>Extraction of the accepted Runs</dt><dd><code>${esc(refs.completed_experiment_extraction || '--')}</code></dd>
                </dl>
            </div>`;
    }

    function refusedHtml(status, body) {
        const refusals = Array.isArray(body?.details?.refusals) ? body.details.refusals : [];
        const items = refusals.length
            ? refusals.map(item => reasonItemHtml(item.reason_code, item.reason || item.message)).join('')
            : reasonItemHtml(body.reason_code || `HTTP ${status}`, body.message || body.error);
        return `<div class="diagnostics-blockers"><strong>Not unlocked. Nothing was recorded.</strong><ul>${items}</ul></div>`;
    }

    async function unlock() {
        if(busy) return { busy: true };
        if(unlocked) return { unlocked: true };
        busy = true;
        updateButton();
        setResult('');
        try {
            // Re-read the preview (GET) so the confirm shows what would be recorded now.
            let preview;
            try {
                preview = await loadPreview();
            } catch(err) {
                setResult(`<div class="diagnostics-blockers"><strong>Not unlocked.</strong> Could not read what the unlock would record: ${esc(err.message)}</div>`);
                return { error: err.message };
            }
            renderPreview(preview);
            if(preview.study_phase !== 'collection_complete' || preview.would_refuse !== false) return { refused: true, preview };
            const refs = preview.record_refs || {};
            const text = [
                ONE_WAY_TEXT,
                '',
                `Record digest of the computed values: ${shortDigest(refs.analysis_unlock_record)}`,
                `Extraction of the accepted Runs: ${shortDigest(refs.completed_experiment_extraction)}`,
                '',
                'The unlock time is the server\'s own clock (UTC). The final record digest, which also carries the unlock time, is shown after the unlock.',
            ].join('\n');
            if(!window.confirm(text)) {
                setResult('<p class="muted">Not unlocked. You cancelled; nothing was sent.</p>');
                return { cancelled: true };
            }
            let reply;
            try {
                reply = await readJson(TRANSITION_URL, {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({
                        new_phase: 'analysis_unlocked',
                        reason: UNLOCK_REASON,
                        software_commit: refs.unlock_software_head,
                        // pm144: the unlock takes no typed values.
                        record_refs: {},
                    }),
                });
            } catch(err) {
                setResult(`<div class="diagnostics-blockers"><strong>Not unlocked as far as this page knows.</strong> The server could not be reached: ${esc(err.message)}. Press "Check what the unlock would record" to see the study phase.</div>`);
                return { error: err.message };
            }
            if(reply.ok && reply.body.study_phase === 'analysis_unlocked') {
                unlocked = true;
                unlockedHere = true;
                setResult(unlockedSummaryHtml(reply.body));
                setState('The Main-experiment analysis is unlocked.');
                // The page's own gates read the study state: refresh it.
                if(typeof window.refreshAnalysisRuns === 'function') window.refreshAnalysisRuns();
                return { unlocked: true, status: reply.body };
            }
            setResult(refusedHtml(reply.status, reply.body));
            return { refused: true, httpStatus: reply.status, body: reply.body };
        } finally {
            busy = false;
            updateButton();
            updateVisibility();
        }
    }

    // Called by data_library.js with the study state it already read (no request here).
    function setStudyState(study) {
        // One-way: a read that says the study is unlocked is believed; an older (slower) read that still
        // says "collection complete" never takes the unlocked state back.
        const phase = (study && study.study_phase) || null;
        if(phase === 'analysis_unlocked') unlocked = true;
        studyPhase = unlocked ? 'analysis_unlocked' : phase;
        updateButton();
        updateVisibility();
    }

    function init() {
        el('unlockAnalysisCheck')?.addEventListener('click', () => { check(); });
        el('unlockAnalysisButton')?.addEventListener('click', () => { unlock(); });
        updateButton();
        updateVisibility();
    }

    // pm443/pm444: check and unlock also return what happened, for the Finish the campaign panel
    // (finish_campaign.js), which drives these same two functions (same preview, same one confirm).
    window.unlockAnalysis = { check, unlock, setStudyState, isUnlocked: () => unlocked, updateButton, reasonSentence, REASON_SENTENCES };
    if(document.readyState === 'loading') document.addEventListener('DOMContentLoaded', init);
    else init();
})();
