// "Freeze for Main" (Campaign page, #freezeForMainSection).
//
// The one-way PREREGISTRATION_FROZEN step gets a page button: the
// preregistration says no readiness step may be reachable only through a raw
// API route. The software computes every value the freeze records, including
// the freeze time (the server's own UTC clock) and the release version (the
// committed VERSION file at the repository root, pm148; shown as v1.0.0).
// D4 (pm143): nothing is typed; the
// card is a preview, then ONE confirm.
//
//   GET  /api/experiments/experiment1.v1/study-state/freeze-preview  (read-only)
//   POST /api/experiments/experiment1.v1/study-state/transitions     (the freeze)
//
// At load only the study phase is read (GET study-state, read-only; the heavier
// preview is not read then): when the page opens on a frozen study the card and
// the Preparation pointer are hidden (Option 1 design guardian F1); a freeze made
// on this page keeps its result on show until the page is next opened. The
// preview is read when the operator presses "Check what the freeze would record",
// and again just before the confirm so the confirm shows current values. Nothing
// is posted before the confirm, Cancel posts nothing, and the freeze posts empty
// record_refs.
// E3 (D-162): the record's sections are folded by default; refusals, Main checks
// and the buttons stay outside the folds. Once frozen the card is one folded
// summary of the record as made, with the server's freeze time.
// pm360: after the POST, only a readable frozen reply or a refusal the server
// proves it made before writing is an outcome. Anything else reads "Freeze
// status unknown: press Check" and Freeze stays off until a Check re-reads.
(function freezeForMainModule() {
    'use strict';

    const STUDY_STATE_URL = '/api/experiments/experiment1.v1/study-state';
    const PREVIEW_URL = '/api/experiments/experiment1.v1/study-state/freeze-preview';
    const TRANSITION_URL = '/api/experiments/experiment1.v1/study-state/transitions';
    const FREEZE_REASON = 'Final preregistration freeze for Main, made with the Freeze for Main button on the Campaign page';
    // pm224: the freeze is made from the development or the technical-validation phase.
    const FREEZABLE_PHASES = ['development', 'technical_validation'];
    const FROZEN_PHASES = ['preregistration_frozen', 'collection_active', 'collection_complete', 'analysis_unlocked'];
    // pm224: the press refuses unless the server was started with --allow-freeze (freeze_allowed: false).
    const ALLOW_FREEZE_TEXT = 'Start the server with --allow-freeze to freeze.';
    const NOT_ENABLED_CODE = 'freeze_not_enabled_this_session';
    // pm229: one intro in both modes; with TV mode on (the server says tv_mode: true) one sentence is added.
    const INTRO = 'Once only: before the public release, the OSF filing and the first Main Run. The freeze records this release and the signed rig set. It cannot be undone.';
    const INTRO_TV_ON_ADD = 'End any development TV campaign first.';
    const UNKNOWN_TEXT = 'Freeze status unknown: press Check';
    // pm360: how long the freeze POST is waited for before its outcome counts as unknown.
    const FREEZE_REPLY_TIMEOUT_MS = 120000;
    // pm360: 409 codes the freeze press raises before anything is written.
    const PROVEN_REFUSAL_CODES = ['preregistration_freeze_refused', 'freeze_software_commit_not_head',
        'freeze_not_enabled_this_session', 'freeze_typed_override_rejected'];
    const ONE_WAY_TEXT = 'This freezes the software, configuration, hardware identities and methodology for Main. It cannot be undone. Continue?';

    const PHASE_LABELS = {
        development: 'Development',
        technical_validation: 'Technical validation',
        preregistration_frozen: 'Preregistration frozen (ready for Main)',
        collection_active: 'Main collection running',
        collection_complete: 'Main collection complete',
        analysis_unlocked: 'Analysis unlocked',
    };

    // Each row: [field path, plain-English label]. A path "a.b" reads record_refs.a.b.
    const ROWS = [
        ['Preregistration', [
            // pm154: recorded for information only; the freeze never refuses on it.
            ['preregistration_digest', 'Preregistration document digest (information only)'],
        ]],
        ['Software', [
            ['software_head', 'Software version (commit)'],
            ['release_version', 'Release version'],
            ['runtime_fingerprint', 'Runtime fingerprint'],
            ['source_archive_digests.acquisition', 'Source archive: acquisition'],
            ['source_archive_digests.extraction', 'Source archive: extraction'],
            ['source_archive_digests.analysis', 'Source archive: analysis'],
            ['source_archive_digests.reporting', 'Source archive: reporting'],
            ['dependency_lock_digest', 'Dependency lock (Python packages)'],
            ['policy_and_schema_identities', 'Policy and record-format identities'],
        ]],
        ['Approvals and limits', [
            ['technical_validation_approval_record', 'Technical-validation approval record'],
            ['frozen_technical_thresholds', 'Recording-quality limits record'],
            ['impedance_contact.method_id', 'Impedance method'],
            ['impedance_contact.method_digest', 'Impedance method digest'],
            ['impedance_contact.phantom_id', 'Phantom'],
            ['impedance_contact.phantom_digest', 'Phantom digest'],
            ['frozen_allocation_identity', 'Run-order allocation'],
        ]],
        ['Hardware', [
            ['hardware_identities.board_id', 'EEG board'],
            ['hardware_identities.firmware', 'EEG board firmware'],
            ['hardware_identities.dongle_usb_serial', 'USB dongle serial'],
            ['hardware_identities.quest_serial', 'Quest serial'],
            ['hardware_identities.quest_build', 'Quest software build'],
        ]],
        ['Record', [
            ['frozen_at', 'Freeze time (UTC)'],
            ['freeze_record_digest', 'Record digest (computed values)'],
        ]],
    ];

    // Server reason codes -> what the operator reads. An unknown code is shown
    // verbatim with the server's own sentence.
    const REASON_SENTENCES = {
        freeze_signature_not_current: 'The protocol signature is not current. Sign the protocol again (Preparation, step 5).',
        freeze_technical_validation_set_not_current: 'The signature\'s validation items are not current. They are recorded when the protocol is signed (Preparation, step 5).',
        freeze_not_enabled_this_session: ALLOW_FREEZE_TEXT,
        freeze_runtime_fingerprint_unknown: 'The software\'s runtime fingerprint could not be worked out, so the software cannot be identified.',
        freeze_runtime_dirty: 'A software file has changed since it was committed. The freeze needs the exact committed software.',
        freeze_runtime_not_running: 'The software files on disk differ from the ones the running server started with. Restart the server, then check again.',
        freeze_software_head_not_running: 'The running server was started from a different software version than the one now checked out. Restart the server, then check again.',
        freeze_hardware_identity_mismatch: 'A connected device is not the device the protocol was signed with. Connect the signed EEG board and Quest headset.',
        freeze_authority_problem: 'An approval record no longer matches what was signed.',
        freeze_computed_values_missing: 'Some values the freeze must record are missing (marked MISSING below).',
        freeze_version_missing: 'This software version has no release version. Create a VERSION file at the repository root containing the release version, for example 1.0.0, and commit it, then press "Check what the freeze would record" again.',
        freeze_version_invalid: 'The VERSION file does not hold a release version (MAJOR.MINOR.PATCH). Create a VERSION file at the repository root containing the release version, for example 1.0.0, and commit it, then press "Check what the freeze would record" again.',
        freeze_version_not_committed: 'VERSION has uncommitted changes: the VERSION file differs from the one in the software version being frozen. Commit it, then press "Check what the freeze would record" again.',
        freeze_typed_override_rejected: 'The freeze takes no typed values; everything is computed by the software.',
        freeze_software_commit_not_head: 'The software version changed after the check. Press "Check what the freeze would record" again, then freeze.',
        preregistration_freeze_refused: 'The freeze was refused.',
        invalid_study_phase_transition: 'The study is not in the development or technical-validation phase, so it cannot be frozen now.',
    };

    let lastPreview = null;
    let busy = false;
    let frozen = false;
    // pm360: a freeze was sent and its outcome is not known.
    let unknown = false;
    // F1: the study phase from the load-time read (null until read, or when it failed).
    let loadPhase = null;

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

    function phaseLabel(phase) {
        return PHASE_LABELS[phase] || String(phase || 'unknown');
    }

    function reasonSentence(code, serverReason) {
        const known = REASON_SENTENCES[code];
        if(known) return { text: known, detail: serverReason || '' };
        return { text: `${code || 'unknown reason'}: ${serverReason || 'no reason given'}`, detail: '' };
    }

    function reasonItemHtml(code, serverReason) {
        const { text, detail } = reasonSentence(code, serverReason);
        // pm381: a server reason that only repeats the page's sentence is not echoed.
        const extra = detail && detail.trim() !== text.trim() ? detail : '';
        return `<li data-reason-code="${esc(code)}"><strong>${esc(text)}</strong>${extra ? ` <span class="muted">Server: ${esc(extra)}</span>` : ''}</li>`;
    }

    // pm148: the record holds 1.0.0; the page (like the report) shows v1.0.0.
    function releaseVersionText(value) {
        return value ? `v${value}` : '--';
    }

    function valueHtml(field, value, missing, alreadyFrozen) {
        if(missing) return '<strong class="freeze-missing">MISSING</strong>';
        if(field === 'release_version') return `<code>${esc(releaseVersionText(value))}</code>`;
        // pm154: an absent preregistration file is recorded, never a refusal.
        if(field === 'preregistration_digest' && !value) return '<span class="muted">file not present</span>';
        // Set by the server at the freeze, never typed.
        if(field === 'frozen_at' && !value) return `<span class="muted">${alreadyFrozen ? 'Not read: the study is already frozen' : 'Set by the server when you freeze'}</span>`;
        if(Array.isArray(value)) return value.map(item => `<code>${esc(item)}</code>`).join(', ');
        return `<code>${esc(value ?? '--')}</code>`;
    }

    // The record's sections, each folded (E3). `made`: the record as frozen, whose
    // time is on the summary line above it. `open`: sections to keep open.
    function recordHtml(refs, { missing = new Set(), made = false, alreadyFrozen = false, open = new Set() } = {}) {
        return ROWS.map(([title, rows]) => {
            const shown = made ? rows.filter(([field]) => field !== 'frozen_at') : rows;
            const gaps = shown.filter(([field]) => missing.has(field)).map(([, label]) => label);
            const items = shown.map(([field, label]) => {
                const isMissing = missing.has(field);
                const name = made && field === 'freeze_record_digest' ? 'Record digest (final)' : label;
                return `<div class="freeze-row${isMissing ? ' freeze-row--missing' : ''}" data-freeze-field="${esc(field)}"><dt>${esc(name)}</dt><dd>${valueHtml(field, readPath(refs, field), isMissing, alreadyFrozen)}</dd></div>`;
            }).join('');
            const note = title === 'Record' && !made && !alreadyFrozen
                ? '<p class="muted">The final record digest, which also carries the freeze time, is shown after the freeze.</p>'
                : '';
            return `
            <details class="arm-explain" data-freeze-group="${esc(title)}"${open.has(title) ? ' open' : ''}>
                <summary>${esc(title)}${gaps.length ? ` <span class="diagnostics-blockers">MISSING: ${esc(gaps.join(', '))}</span>` : ''}</summary>
                <dl class="diagnostics-facts freeze-facts">${items}</dl>${note}
            </details>`;
        }).join('');
    }

    // D6 (pm146): what Main would still refuse after the freeze, from the
    // preview's main_readiness rows (eeg/main_readiness_preview.py). Information
    // only: these rows never change the Freeze button.
    // pm224: the "technical-validation set" is a signature item; say so (server text kept otherwise).
    function signatureWords(text) {
        return String(text ?? '').replace(/(the )?signed technical-validation set is/gi, (m, the) => `${the ? 'The' : 'the'} signature's validation items are`)
            .replace(/technical-validation set/gi, "signature's validation items");
    }

    function mainReadinessHtml(rows, { made = false } = {}) {
        if(!Array.isArray(rows)) return '';
        const item = row => `<li data-main-readiness-key="${esc(row.key)}">${esc(signatureWords(row.text))}</li>`;
        const refuses = rows.filter(row => row && row.state === 'refuses');
        const unknown = rows.filter(row => row && row.state === 'unknown');
        const ok = rows.filter(row => row && row.state === 'ok');
        const notChecked = unknown.length
            ? `<ul data-main-readiness-unknown>${unknown.map(row => `<li data-main-readiness-key="${esc(row.key)}">Could not be checked: ${esc(signatureWords(row.text))}</li>`).join('')}</ul>`
            : '';
        // In the frozen summary: only what was still open when last checked.
        if(made) {
            if(!refuses.length && !unknown.length) return '';
            const still = refuses.length ? `<ul data-main-readiness-refuses>${refuses.map(item).join('')}</ul>` : '';
            return `<div data-freeze-main-readiness><strong>Main would still refuse (as last checked):</strong>${still}${notChecked}</div>`;
        }
        const lead = refuses.length
            ? `<strong>After the freeze, Main would still refuse:</strong><ul data-main-readiness-refuses>${refuses.map(item).join('')}</ul>`
            : '<p><strong>After the freeze, none of these Main checks would refuse.</strong></p>';
        const inPlace = ok.length
            ? `<details><summary>Already in place for Main (${ok.length})</summary><ul data-main-readiness-ok>${ok.map(item).join('')}</ul></details>`
            : '';
        return `<div class="freeze-main-readiness" data-freeze-main-readiness>${lead}${notChecked}<p class="muted">Information only: this does not stop the freeze.</p>${inPlace}</div>`;
    }

    function freezeNotEnabled(preview) {
        return !!preview && preview.freeze_allowed === false;
    }

    function isFreezablePhase(phase) {
        return FREEZABLE_PHASES.includes(phase);
    }

    // TV mode as the preview says it, else as the shared state says it; not said = off.
    function tvModeOn(preview) {
        if(preview && typeof preview.tv_mode === 'boolean') return preview.tv_mode === true;
        const shared = window.PreRunSharedState;
        return !!(shared && typeof shared.tvMode === 'function' && shared.tvMode() === true);
    }

    function renderIntro(preview) {
        const node = el('freezeForMainIntro');
        if(!node) return;
        const text = tvModeOn(preview) ? `${INTRO} ${INTRO_TV_ON_ADD}` : INTRO;
        if(node.textContent !== text) node.textContent = text;
    }

    function previewHtml(preview, open) {
        const refs = preview.record_refs || {};
        const missing = new Set(Array.isArray(preview.missing) ? preview.missing : []);
        // pm381: "not enabled on this server" is said once, beside the disabled Freeze button
        // (updateButton); it is not repeated as a banner or in the refusal list.
        const refusals = (Array.isArray(preview.refusals) ? preview.refusals : [])
            .filter(item => !(freezeNotEnabled(preview) && item && item.reason_code === NOT_ENABLED_CODE));
        const notes = Array.isArray(preview.notes) ? preview.notes : [];
        const hardwareMissing = [...missing].some(key => key.startsWith('hardware_identities.'));
        return `
            ${refusals.length ? `<div class="diagnostics-blockers" data-freeze-refusals><strong>The freeze would be refused because:</strong><ul>${refusals.map(item => reasonItemHtml(item.reason_code, item.reason || item.message)).join('')}</ul></div>` : ''}
            ${notes.length ? `<div class="freeze-notes" data-freeze-notes><ul>${notes.map(note => `<li>${esc(note)}</li>`).join('')}</ul></div>` : ''}
            ${mainReadinessHtml(preview.main_readiness)}
            ${hardwareMissing ? '<p class="diagnostics-blockers" data-freeze-hardware-note><strong>Both devices must be connected</strong> (the real EEG board and the real Quest headset) so their identities can be recorded. Connect both devices (Preparation, step 2), then check again.</p>' : ''}
            ${recordHtml(refs, { missing, open, alreadyFrozen: FROZEN_PHASES.includes(preview.study_phase) })}`;
    }

    function setState(text) {
        const node = el('freezeForMainState');
        if(node) node.textContent = text;
    }

    function setResult(html) {
        const node = el('freezeForMainResult');
        if(!node) return;
        node.innerHTML = html;
        node.hidden = !html;
    }

    function updateButton() {
        const button = el('freezeForMainButton');
        const why = el('freezeForMainButtonWhy');
        if(!button) return;
        let reason = '';
        if(frozen) reason = 'Frozen. There is nothing more to do here.';
        else if(unknown) reason = UNKNOWN_TEXT;
        else if(!lastPreview) reason = 'Press "Check what the freeze would record" first.';
        else if(!isFreezablePhase(lastPreview.study_phase)) {
            reason = FROZEN_PHASES.includes(lastPreview.study_phase)
                ? 'The study is already frozen for Main.'
                : `The freeze is made from the development or technical-validation phase; the study is in "${phaseLabel(lastPreview.study_phase)}".`;
        } else if(freezeNotEnabled(lastPreview)) reason = ALLOW_FREEZE_TEXT;
        else if(lastPreview.would_refuse !== false) reason = 'The freeze would be refused (see the reasons above).';
        button.disabled = busy || !!reason;
        if(why) why.textContent = reason;
    }

    async function readJson(url, options) {
        const response = await fetch(url, options);
        let body = null;
        try { body = await response.json(); } catch(_err) { body = null; }
        const readable = !!body && typeof body === 'object';
        return { ok: response.ok, status: response.status, readable, body: readable ? body : {} };
    }

    // F1: the purpose this page shows (pre_run_shared_state.js), else the last one announced.
    function currentPurpose() {
        const shared = window.PreRunSharedState;
        const p = shared && typeof shared.purpose === 'function' ? shared.purpose() : null;
        return p || window.__preRunSelectedPurpose || null;
    }

    // F1: opened on a frozen study -> the card and the pointer are hidden (nothing is
    // left to do). The pointer is also hidden for a technical-validation purpose (TV
    // mode on and the purpose hardware_system_test): it points to a Main step.
    function renderVisibility() {
        const isFrozen = FROZEN_PHASES.includes(loadPhase);
        const section = el('freezeForMainSection');
        if(section) section.hidden = isFrozen;
        const pointer = el('freezeForMainPointer');
        if(pointer) {
            const tvPurpose = currentPurpose() === 'hardware_system_test' && tvModeOn(lastPreview);
            pointer.hidden = isFrozen || tvPurpose;
        }
    }

    async function readPhaseAtLoad() {
        try {
            const status = await loadStudyState();
            if(typeof status.study_phase === 'string') loadPhase = status.study_phase;
        } catch(_err) {
            // Read failed: the card stays as it is; "Check what the freeze would record" reports errors.
        }
        renderVisibility();
    }

    function renderPreview(preview) {
        lastPreview = preview;
        const node = el('freezeForMainPreview');
        if(node) {
            const open = new Set([...node.querySelectorAll('details[data-freeze-group][open]')].map(fold => fold.dataset.freezeGroup));
            node.innerHTML = previewHtml(preview, open);
            node.hidden = false;
        }
        renderIntro(preview);
        const phase = phaseLabel(preview.study_phase);
        if(!isFreezablePhase(preview.study_phase)) {
            setState(`Study phase: ${phase}. ${FROZEN_PHASES.includes(preview.study_phase) ? 'The study is already frozen for Main.' : 'The freeze is made from the development or technical-validation phase.'}`);
        } else if(freezeNotEnabled(preview)) {
            setState(`Study phase: ${phase}. Checked: freezing is not enabled on this server (see under the Freeze button). Nothing has been recorded.`);
        } else if(preview.would_refuse === false) {
            setState(`Study phase: ${phase}. Checked: the freeze would be accepted. Nothing has been recorded.`);
        } else {
            setState(`Study phase: ${phase}. Checked: the freeze would be refused now (reasons below). Nothing has been recorded.`);
        }
        updateButton();
    }

    async function readOrThrow(url) {
        const { ok, status, readable, body } = await readJson(url);
        if(!ok) throw new Error(body.message || body.error || `HTTP status ${status}`);
        if(!readable) throw new Error(`the server's reply (HTTP status ${status}) could not be read`);
        return body;
    }

    function loadPreview() { return readOrThrow(PREVIEW_URL); }

    function loadStudyState() { return readOrThrow(STUDY_STATE_URL); }

    // Frozen: the card becomes the heading and one folded summary. Everything else
    // (instructions, state line, buttons, the pre-freeze preview) is put away.
    function showFrozen(status) {
        frozen = true;
        unknown = false;
        setResult(frozenSummaryHtml(status, lastPreview?.main_readiness));
        const preview = el('freezeForMainPreview');
        if(preview) preview.innerHTML = '';
        for(const child of el('freezeForMainSection')?.children || []) {
            if(child.tagName !== 'H2' && child.id !== 'freezeForMainResult') child.hidden = true;
        }
    }

    // A preview of an already frozen study (frozen in another tab, or the reply to
    // the freeze was lost): show the record on file. False when it cannot be read.
    async function showRecordedFreeze(preview) {
        if(!FROZEN_PHASES.includes(preview.study_phase)) return false;
        try {
            const status = await loadStudyState();
            if(!FROZEN_PHASES.includes(status.study_phase) || !status.record_refs?.frozen_at) return false;
            lastPreview = preview;
            showFrozen(status);
            return true;
        } catch(_err) {
            return false;
        }
    }

    // pm360: the outcome of a sent freeze is not known. The pre-freeze preview
    // and its "nothing recorded" line are put away until a Check re-reads.
    function showUnknown(detail) {
        unknown = true;
        const preview = el('freezeForMainPreview');
        if(preview) preview.hidden = true;
        setState(UNKNOWN_TEXT);
        setResult(`<div class="diagnostics-blockers" data-freeze-unknown><strong>${esc(UNKNOWN_TEXT)}</strong><p>${esc(detail)}</p><p>The freeze may have happened. "Check" is the button "Check what the freeze would record"; it only reads.</p></div>`);
    }

    async function check() {
        if(busy) return;
        busy = true;
        updateButton();
        setState('Checking… (read only; nothing is recorded)');
        try {
            const preview = await loadPreview();
            if(await showRecordedFreeze(preview)) return;
            if(unknown) {
                // Only a preview that positively reads a not-yet-frozen phase ends the doubt.
                if(!isFreezablePhase(preview.study_phase)) {
                    showUnknown(FROZEN_PHASES.includes(preview.study_phase)
                        ? 'The study reads as frozen for Main, but the recorded freeze could not be read.'
                        : 'The check did not say which phase the study is in.');
                    return;
                }
                unknown = false;
                setResult('');
            }
            renderPreview(preview);
        } catch(err) {
            lastPreview = null;
            if(unknown) showUnknown(`The check failed: ${err.message}`);
            else setState(`Could not read what the freeze would record: ${err.message}`);
        } finally {
            busy = false;
            updateButton();
        }
    }

    function frozenSummaryHtml(status, mainReadiness) {
        const refs = status.record_refs || {};
        const record = { ...refs, software_head: refs.software_head || status.software_commit };
        return `
            <details class="arm-explain freeze-result--frozen" data-freeze-frozen>
                <summary><strong class="diagnostics-ok">Frozen for Main.</strong> Freeze time (UTC): <code>${esc(refs.frozen_at || '--')}</code></summary>
                <p>Study phase: ${esc(phaseLabel(status.study_phase))}</p>
                ${recordHtml(record, { made: true })}
                ${mainReadinessHtml(mainReadiness, { made: true })}
            </details>`;
    }

    function refusedHtml(status, body) {
        const refusals = Array.isArray(body?.details?.refusals) ? body.details.refusals : [];
        const items = refusals.length
            ? refusals.map(item => reasonItemHtml(item.reason_code, item.reason || item.message)).join('')
            : reasonItemHtml(body.reason_code || `HTTP ${status}`, body.message || body.error);
        return `<div class="diagnostics-blockers"><strong>Not frozen. Nothing was recorded.</strong><ul>${items}</ul></div>`;
    }

    // pm360: true only for a reply that proves the server refused before writing.
    // A refusal that names the study phase is not one: the study may be frozen already.
    function isProvenRefusal(reply) {
        if(reply.status !== 409 || !PROVEN_REFUSAL_CODES.includes(reply.body.reason_code)) return false;
        const refusals = reply.body.details?.refusals;
        return !(Array.isArray(refusals) && refusals.some(item => item?.reason_code === 'invalid_study_phase_transition'));
    }

    function unknownDetail(reply) {
        if(reply.status >= 500) return `The server answered HTTP status ${reply.status} (server error).`;
        if(!reply.readable) return `The server's reply (HTTP status ${reply.status}) could not be read.`;
        if(reply.ok) return `The server's reply (HTTP status ${reply.status}) does not say the study is frozen.`;
        const said = reply.body.message || reply.body.error || reply.body.reason_code;
        return `The server answered HTTP status ${reply.status}${said ? `: ${said}` : ' with no reason'}.`;
    }

    // The one POST. Throws when no reply arrives (lost, dropped or timed out).
    async function postFreeze(softwareHead) {
        const controller = new window.AbortController();
        const timer = window.setTimeout(() => controller.abort(), FREEZE_REPLY_TIMEOUT_MS);
        try {
            return await readJson(TRANSITION_URL, {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({
                    new_phase: 'preregistration_frozen',
                    reason: FREEZE_REASON,
                    software_commit: softwareHead,
                    // D4: the freeze takes no typed values.
                    record_refs: {},
                }),
                signal: controller.signal,
            });
        } catch(err) {
            if(controller.signal.aborted) throw new Error(`No reply from the server within ${FREEZE_REPLY_TIMEOUT_MS / 1000} seconds.`);
            throw new Error(`No reply: the server could not be reached or the connection dropped (${err.message}).`);
        } finally {
            window.clearTimeout(timer);
        }
    }

    async function freeze() {
        if(busy || frozen || unknown) return;
        busy = true;
        updateButton();
        setResult('');
        try {
            // Re-read the preview (GET) so the confirm shows what would be frozen now.
            let preview;
            try {
                preview = await loadPreview();
            } catch(err) {
                setResult(`<div class="diagnostics-blockers"><strong>Nothing was sent by this press.</strong> Could not read what the freeze would record: ${esc(err.message)}</div>`);
                return;
            }
            if(await showRecordedFreeze(preview)) return;
            renderPreview(preview);
            if(!isFreezablePhase(preview.study_phase) || freezeNotEnabled(preview) || preview.would_refuse !== false) {
                return;
            }
            const refs = preview.record_refs || {};
            const text = [
                ONE_WAY_TEXT,
                '',
                `Record digest of the computed values: ${shortDigest(refs.freeze_record_digest)}`,
                `Software version: ${String(refs.software_head || '').slice(0, 12)} (release ${releaseVersionText(refs.release_version)})`,
                '',
                'The freeze time is the server\'s own clock (UTC). The final record digest, which also carries the freeze time, is shown after the freeze.',
            ].join('\n');
            if(!window.confirm(text)) {
                setResult('<p class="muted">Not frozen. You cancelled; nothing was sent.</p>');
                return;
            }
            let reply;
            try {
                reply = await postFreeze(refs.software_head);
            } catch(err) {
                showUnknown(err.message);
                return;
            }
            if(reply.ok && reply.body.study_phase === 'preregistration_frozen') {
                showFrozen(reply.body);
            } else if(isProvenRefusal(reply)) {
                setResult(refusedHtml(reply.status, reply.body));
            } else {
                showUnknown(unknownDetail(reply));
            }
        } finally {
            busy = false;
            updateButton();
        }
    }

    function init() {
        el('freezeForMainCheck')?.addEventListener('click', () => { check(); });
        el('freezeForMainButton')?.addEventListener('click', () => { freeze(); });
        // pm224: the intro follows the server's technical-validation mode.
        document.addEventListener('tv-mode-changed', () => { renderIntro(lastPreview); renderVisibility(); });
        document.addEventListener('pre-run-purpose-changed', renderVisibility);
        renderIntro(null);
        updateButton();
        readPhaseAtLoad();
    }

    window.freezeForMain = { check, freeze, updateButton, reasonSentence, reasonItemHtml, REASON_SENTENCES, renderIntro, ALLOW_FREEZE_TEXT, INTRO, INTRO_TV_ON_ADD };
    if(document.readyState === 'loading') document.addEventListener('DOMContentLoaded', init);
    else init();
})();
