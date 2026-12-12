(function preRunChecklistModule() {
    'use strict';

    // "Every readiness step (contact check, thresholds capture
    // settling approval, approvals, Arm, Start) is executed through the
    // Pre-run page... never by a direct API call in a hardware session.
    // Any step reachable only by API is a finding. Pre-run shows the steps
    // in order with done/not-done state."
    //
    // This module renders the done/not-done state of the readiness
    // checklist (static/index.html, #preRunChecklistList) and wires the
    // steps that had no button anywhere before this change or only a
    // Diagnostics-only button (thresholds capture, moved here -- see
    // diagnostics_calibration_qc.js). It reuses, never reimplements:
    //   - device connection / approvals status come from the existing
    //     six-gate GET /api/pre-run-validation response
    //     (pre_run_validation.js already fetches this on the same poll
    //     cycle; this module reads the same response via the
    //     `pre-run-validation-rendered` event that module dispatches).
    //   - electrode contact has no row of its own (PM pm106, 2026-11-23: the
    //     standalone "Contact check now" row was removed). It is checked inside
    //     "Record and calculate limits" (one press: contact first, then the
    //     recording) and at every Run start.
    //   - there is no operator Arm step (run-check redesign B, phase 7 step
    //     (b)) the pre-run checks run on the server when Start is pressed
    //     the Start row below shows Start whenever the gate allows it.

    function esc(value) {
        return String(value ?? '').replace(/[&<>"']/g, char => ({
            '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;',
        })[char]);
    }

    // Hardware session 7: every step problem also goes to the Pre-run page
    // console (pre_run_console.js -> the app's standard log), so the reason
    // survives a row that re-polls back to its resting state.
    function consoleReport(entry) {
        if (window.PreRunConsole) window.PreRunConsole.report(entry);
    }
    function consoleReportOnChange(slot, key, entry) {
        if (window.PreRunConsole) window.PreRunConsole.reportOnChange(slot, key, entry);
    }
    function consoleClearSlot(slot) {
        if (window.PreRunConsole) window.PreRunConsole.clearSlot(slot);
    }
    function clockTime() {
        return new Date().toLocaleTimeString('en-GB', { hour12: false });
    }

    function setText(id, text) {
        const el = document.getElementById(id);
        if (el) el.textContent = text;
    }

    function setStepTone(itemId, tone) {
        const el = document.getElementById(itemId);
        if (!el) return;
        el.classList.remove(
            'pre-run-checklist-item--done',
            'pre-run-checklist-item--blocked',
            'pre-run-checklist-item--not-yet-run',
            'pre-run-checklist-item--na',
            'pre-run-checklist-item--running',
            'pre-run-checklist-item--no-longer-current'
        );
        if (tone) el.classList.add(`pre-run-checklist-item--${tone}`);
        if (SIGN_NEEDS.some(need => need.itemId === itemId)) renderSignNeeds();
    }

    // Item 6: Sign protocol comes after the steps it needs, and says which
    // they are and where each one stands. The sign action itself stays
    // enabled (the server refuses a signature whose evidence is missing, and
    // says what is missing); this line only makes the dependency visible.
    const SIGN_NEEDS = [
        { itemId: 'pre-run-step-connection', key: 'devices' },
        { itemId: 'pre-run-step-thresholds', key: 'limits' },
        // D5: a Main-scoped signature needs the timing check (step 3b).
        { itemId: 'pre-run-step-timing', key: 'timing' },
        { itemId: 'pre-run-step-headset-response', key: 'headset' },
    ];
    function renderSignNeeds() {
        const el = document.getElementById('preRunChecklistApprovalsNeeds');
        const steps = window.PreRunSteps;
        if (!el || !steps) return;
        const parts = SIGN_NEEDS.map(need => {
            const item = document.getElementById(need.itemId);
            const page = steps.PAGE_STEPS[need.key];
            const state = !item ? 'not done yet'
                : item.classList.contains('pre-run-checklist-item--done') ? 'done'
                : item.classList.contains('pre-run-checklist-item--na') ? 'not required for this purpose'
                : 'not done yet';
            return `step ${page.number}, ${page.name} (${state})`;
        });
        el.textContent = `Needs first: ${parts.join('; ')}.`;
    }
    // D5: step 3b's module (pre_run_timing_check.js) sets its own row tone.
    window.renderPreRunSignNeeds = renderSignNeeds;

    // plain-words scope of the recorded signature (same wording as the
    // Protocol overlay), read from the signing snapshot's device_provenance.
    // pm224: "hardware system test" reads "Preparation (rig check)" with TV mode off.
    function hstWords(text) {
        const shared = window.PreRunSharedState;
        return shared && typeof shared.hstWords === 'function' ? shared.hstWords(text) : text;
    }
    function signatureScopeText(provenance, signed, scopeIfSigned) {
        return hstWords(signatureScopeTextRaw(provenance, signed, scopeIfSigned));
    }
    function signatureScopeTextRaw(provenance, signed, scopeIfSigned) {
        if (!provenance || typeof provenance !== 'object') return '';
        const lead = signed ? 'Signed' : 'Will be signed';
        if (provenance.emulator_sourced === true || provenance.signature_scope === 'hardware_system_test_or_rehearsal_only') {
            return `${lead} on emulators \u2014 valid for rehearsal/system test only, not Main.`;
        }
        if (provenance.signature_scope === 'main_and_hardware_system_test' && provenance.main_eligible === true) {
            // pm177 item 2(b): Sign can still refuse or limit the signature
            // (scope_if_signed, eeg/protocol_signing.py); before signing, never
            // promise Main unless the server says a signature now covers it.
            if (!signed && !(scopeIfSigned && scopeIfSigned.covers_main === true)) {
                return `${lead} on real hardware \u2014 can cover Main only after the timing check (step 3b) reads Done.`;
            }
            return `${lead} on real hardware \u2014 eligible for Main (Main still needs its own authorisation) and hardware system test.`;
        }
        if (provenance.signature_scope === 'hardware_system_test_only') {
            return `${lead} on real hardware \u2014 valid for hardware system test only, not Main.`;
        }
        return '';
    }

    // Why the Sign protocol link can be switched off: only when the page could not read the
    // Pre-run validation from the server (a blocked or locked gate never switches it off).
    const APPROVALS_LINK_OFF_REASON = "Signing is paused: this page could not read the Preparation state from the server. Reload the page; if it stays like this, open the address below directly.";
    function setApprovalsLinkNote(text) {
        const note = document.getElementById('preRunApprovalsLinkNote');
        if (!note) return;
        note.textContent = text || '';
        note.hidden = !text;
    }
    function showApprovalsDirectHint() {
        const hint = document.getElementById('preRunApprovalsDirectHint');
        if (!hint) return;
        const origin = (window.location && window.location.origin && window.location.origin !== 'null') ? window.location.origin : '';
        hint.textContent = origin
            ? `If the Settings tab does not open, type this address into the browser: ${origin}/settings.html`
            : '';
    }

    const SIGN_PROTOCOL_DETAIL = 'Signing opens Settings in a new tab. There press "Review and sign", type your name, tick the box and press "Sign"; then come back here and this step turns green. It signs the whole protocol: method, contact limits, quality limits and the waiting time after a refresh-rate change.';

    // Item 6: this row shows the REAL signature state, read from the server's
    // non-mutating GET /api/pre-run/readiness-signature (the same answer that
    // gates Arm and Start) -- never gate 3 ("Policy loaded & approved"), which
    // is a different fact and is shown on its own line below the row.
    let signatureSeq = 0;
    function signatureWhoWhen(r) {
        const who = r.signed_by ? ` by ${r.signed_by}` : '';
        const when = r.signed_at ? ` at ${r.signed_at}` : '';
        const record = r.digest ? ` (signature record ${r.digest})` : '';
        return `${who}${when}${record}`;
    }
    // a signature that no longer applies (for example after a runtime change) must not read like a
    // current one. Its row leads with "Not current" and what to do; the old date comes last, as a plain past date
    // ("10 Nov 2026 at 14:05 UTC"). A date the page cannot read is shown exactly as the server sent it.
    const MONTHS = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'];
    function plainSignedDate(value) {
        const text = String(value || '');
        const d = /^\d{4}-\d{2}-\d{2}T/.test(text) ? new Date(text) : null;
        if (!d || Number.isNaN(d.getTime())) return text;
        const pad = (n) => String(n).padStart(2, '0');
        return `${d.getUTCDate()} ${MONTHS[d.getUTCMonth()]} ${d.getUTCFullYear()} at ${pad(d.getUTCHours())}:${pad(d.getUTCMinutes())} UTC`;
    }
    function notCurrentSignatureDetail(r) {
        const raw = String(r.reason || 'The setup changed since signing.').trim();
        const reason = /[.!?]$/.test(raw) ? raw : `${raw}.`;
        const parts = [];
        if (r.signed_by) parts.push(`by ${r.signed_by}`);
        if (r.signed_at) parts.push(`on ${plainSignedDate(r.signed_at)}`);
        const who = parts.join(' ');
        const record = r.digest ? `(signature record ${r.digest})` : '';
        const facts = [who, record].filter(Boolean).join(' ');
        const last = facts ? ` The last signature, ${facts}, no longer applies.` : '';
        return `Not current: ${reason} Sign again.${last}`;
    }
    function renderSignature(r, scope) {
        const code = r && r.reason_code;
        let status; let tone; let detail;
        if (r && r.complete === true) {
            status = 'Signed';
            tone = 'done';
            detail = `Signed${signatureWhoWhen(r)}.${scope ? ` ${scope}` : ''}`;
            consoleClearSlot('approvals');
        } else if (code === 'pre_run_not_signed') {
            status = 'Not signed';
            tone = 'not-yet-run';
            detail = SIGN_PROTOCOL_DETAIL;
            consoleClearSlot('approvals');
        } else if (code === 'pre_run_signature_not_current') {
            status = 'Signed earlier \u2014 no longer current';
            tone = 'no-longer-current';
            detail = notCurrentSignatureDetail(r);
            consoleClearSlot('approvals');
        } else if (code === 'pre_run_signature_wrong_scope') {
            status = 'Signed, but not valid for this purpose';
            tone = 'blocked';
            detail = `Signed${signatureWhoWhen(r)}, but ${r.reason || 'it is not valid for this purpose'}`;
            consoleReportOnChange('approvals', code, { step: 'Sign protocol', level: 'warning', reason: r.reason || status });
        } else {
            status = 'Could not read the signature state. Verify connection and retry.';
            tone = 'blocked';
            detail = (r && r.reason) || status;
            consoleReportOnChange('approvals', `${code}|${detail}`, { step: 'Sign protocol', level: 'warning', reason: detail });
        }
        setText('preRunChecklistApprovalsStatus', status);
        setStepTone('pre-run-step-approvals', tone);
        setText('preRunChecklistApprovalsDetail', detail);
    }
    async function refreshSignatureState(purpose, { early = false } = {}) {
        const seq = ++signatureSeq;
        let readiness = null;
        let scope = '';
        try {
            readiness = await apiGet(`/api/pre-run/readiness-signature?purpose=${encodeURIComponent(purpose || '')}`);
            if (readiness && readiness.complete === true) {
                // Plain-words scope of the recorded signature (same wording as the Protocol overlay).
                try {
                    const snapshot = await apiGet('/api/protocol/signing-snapshot');
                    const signed = !!(snapshot && snapshot.signature_state && snapshot.signature_state.status === 'signed');
                    scope = signatureScopeText(snapshot && snapshot.content && snapshot.content.device_provenance, signed, snapshot && snapshot.scope_if_signed);
                } catch (_err) {
                    // Scope is additive detail; the row stays as rendered.
                }
            }
        } catch (_err) {
            readiness = null;
        }
        if (seq !== signatureSeq) return; // a newer read (or a failed validation) owns the row now
        // pm379: an early read (before the validation answer) renders only an understood answer.
        if (early && !(readiness && (readiness.complete === true || readiness.reason_code))) return;
        renderSignature(readiness, scope);
        lastReadiness = readiness;
        renderRecordOnFileLine();
    }

    // Gate 3 ("Policy loaded & approved") is its own labelled line under the
    // sign row: it is the server's check that the study configuration's
    // approvals are in place, not the operator's protocol signature.
    function renderPolicyGateLine(gate3) {
        const el = document.getElementById('preRunChecklistApprovalsGate');
        if (!el) return;
        if (!gate3) { el.textContent = ''; return; }
        if (gate3.status === 'passed') {
            el.textContent = 'Policy and approvals check: Passed.';
            consoleClearSlot('policy');
        } else if (gate3.status === 'locked') {
            // "Locked" = not evaluated this poll, never "fixed": the console slot
            // is kept, so blocked/locked flips do not re-log it (PM pm106). Only a pass clears it.
            el.textContent = `Policy and approvals check: ${gate3.message || 'Locked.'}`;
        } else {
            const message = approvalsMessageWithFix(gate3.message);
            el.textContent = `Policy and approvals check: Blocked \u2014 ${message || 'no reason given by the server'}`;
            consoleReportOnChange('policy', gate3.message || '', {
                step: 'Policy and approvals check', level: 'warning',
                reason: message || 'no reason given by the server',
            });
        }
    }

    // The server's ASSUMED-placeholder refusal (eeg/routes_pre_run.py,
    // policy_check) names no step; say which step measures the limits.
    // Wording only: what passes is still the server's own gate.
    const QC_ASSUMED_FIX =
        ' The measured limits come from step 3, "Set recording-quality limits", run with the purpose set to Hardware system test.';
    function approvalsMessageWithFix(message) {
        const text = String(message || '');
        return /ASSUMED placeholder/.test(text) ? `${text}${hstWords(QC_ASSUMED_FIX)}` : text;
    }

    let lastValidationGates = [];
    let lastValidationStatus = null;

    // ------------------------------------------------------------------
    // Purpose (step 1) + device connection / approvals (steps 2, 7) --
    // read from the same GET /api/pre-run-validation response
    // pre_run_validation.js already fetches on its own 5 s poll. This
    // module never issues its own duplicate fetch for these three rows;
    // it listens for the event that module dispatches alongside its own
    // render (see pre_run_validation.js's refreshPreRunValidation).
    // ------------------------------------------------------------------
    function renderFromValidationStatus(status) {
        lastValidationStatus = status;
        const purpose = (status && status.purpose) || window.__preRunSelectedPurpose || null; // the server's purpose
        const purposeLabel = hstWords({ rehearsal: 'Rehearsal', main: 'Main experiment', hardware_system_test: 'Hardware system test' }[purpose] || purpose);
        setText('preRunChecklistPurposeStatus', purposeLabel);
        setStepTone('pre-run-step-purpose', 'done');

        // gate 4 is retired (never blocks); nothing on this page waits on it.
        const gates = (Array.isArray(status && status.gates) ? status.gates : []).filter(g => g.status !== 'retired');
        lastValidationGates = gates;
        const gate1 = gates.find(g => Number(g.step) === 1);
        const gate2 = gates.find(g => Number(g.step) === 2);
        const gatesPassed = gate1 && gate1.status === 'passed' && gate2 && gate2.status === 'passed';
        // The not-prepared note is a latch from this page's own press; the headset
        // may since have been prepared elsewhere (the VR flightdeck). While the
        // gates pass, ask the server's headset state and drop the note if it is
        // now connected and prepared.
        if (gatesPassed && headsetNotPrepared && typeof window.refreshQuestHeadsetState === 'function') {
            const latched = headsetNotPrepared;
            Promise.resolve(window.refreshQuestHeadsetState()).then(state => {
                if (state && state.connected && state.prepared && headsetNotPrepared === latched) {
                    headsetNotPrepared = null;
                    if (lastValidationStatus === status) renderFromValidationStatus(status);
                }
            }).catch(() => {});
        }
        // A headset connect that did not return prepared keeps the step not done.
        const connectionDone = gatesPassed && !headsetNotPrepared;
        // A real-board contact check stops the stream between channels, so gate 2
        // reads blocked although nothing is wrong. Show a steady state then, but
        // only when the board itself reports an active impedance operation with a
        // known configuration and no recovery pending.
        const boardState = (gate2 && gate2.detail && gate2.detail.board) || {};
        const contactCheckInProgress = !!(gate2 && gate2.status === 'blocked'
            && !(gate1 && gate1.status === 'blocked')
            && boardState.impedance_operation_active === true
            && !boardState.recovery_required
            && !boardState.recovery_reason
            && boardState.configuration && boardState.configuration.known === true);
        const connectionBlocked = !contactCheckInProgress && ((gate1 && gate1.status === 'blocked') || (gate2 && gate2.status === 'blocked') || (gatesPassed && !!headsetNotPrepared));
        setText('preRunChecklistConnectionStatus', connectionDone ? connectedStatusText(gate1) : (contactCheckInProgress ? 'Contact check in progress' : (connectionBlocked ? 'Blocked' : 'Not yet run')));
        setStepTone('pre-run-step-connection', connectionDone ? 'done' : (contactCheckInProgress ? 'running' : (connectionBlocked ? 'blocked' : 'not-yet-run')));
        const detailText = contactCheckInProgress
            ? 'Contact check in progress \u2014 the board pauses its stream between channels; this is expected.'
            : gatesPassed && headsetNotPrepared
            ? headsetNotPrepared
            : (!connectionDone && (gate1?.message || gate2?.message)
                ? (gate1?.status === 'blocked' ? gate1.message : gate2.message)
                : 'Both the EEG board and the Quest headset, real or emulator.');
        setText('preRunChecklistConnectionDetail', detailText);
        if (connectionBlocked) {
            consoleReportOnChange('connection', detailText, { step: 'The two devices', level: 'warning', reason: detailText });
        } else {
            consoleClearSlot('connection');
        }

        const connBtn = document.getElementById('preRunSwitchDevicesToReal');
        if (connBtn) connBtn.disabled = connectionSwitchInFlight;
        const disconnBtn = document.getElementById('preRunDisconnectHeadset');
        if (disconnBtn) disconnBtn.disabled = connectionSwitchInFlight;
        const approvalsLink = document.getElementById('preRunGoToApprovals');
        if (approvalsLink) {
            approvalsLink.classList.remove('disabled');
            approvalsLink.removeAttribute('aria-disabled');
            approvalsLink.removeAttribute('title');
        }
        setApprovalsLinkNote('');

        const gate3 = gates.find(g => Number(g.step) === 3);
        renderPolicyGateLine(gate3);
        refreshSignatureState(purpose);
        renderSignNeeds();

        // Contact check has no row here: "Record and calculate limits" checks
        // contact first, and every Run checks it again at its start.
        // headset response check is its own step (not purpose-scoped)
        // re-read on the same poll cycle as the rest of the checklist.
        refreshHeadsetResponseStatus();
        const requiresHardwareSystemTestSteps = purpose === 'hardware_system_test';
        if (!requiresHardwareSystemTestSteps) {
            [
                ['pre-run-step-thresholds', 'preRunChecklistThresholdsStatus'],
            ].forEach(([itemId, statusId]) => {
                setText(statusId, 'Not required for this purpose');
                setStepTone(itemId, 'na');
            });
            setRecordOnFileLine(null);
        } else {
            // Item 6: the captured limits show where they came from (the
            // record on disk) and whether they still apply (the server's
            // applicability verdict) -- two separate facts, and separate from
            // today's contact check. No local latch: re-read every poll.
            const applicability = status && status.evidence_applicability && status.evidence_applicability.quality_limits;
            lastQualityApplicability = applicability;
            refreshQualityLimitsRecord(applicability);
        }
    }

    let qualityLimitsSeq = 0;
    // The newest read whose answer was applied. A slower, older read may still
    // apply if nothing newer has (so polls that start faster than the server
    // answers can never starve the row), but never overwrites a newer one.
    let qualityLimitsApplied = 0;
    let qualityLimitsFloor = 0; // reads started before a validation failure are void
    let lastQualityApplicability;
    // A press is running (this browser's, or another's, as the server reports
    // it): the step says so, whatever the stored record says.
    let qualityPressRunning = false;
    document.addEventListener('pre-run-quality-limits-running', event => {
        const wasRunning = qualityPressRunning;
        qualityPressRunning = !!(event.detail && event.detail.running);
        if (!qualityPressRunning && wasRunning && lastValidationStatus && lastValidationStatus.purpose === 'hardware_system_test') {
            // The press ended: re-read the record now rather than leaving
            // "Running…" up until the next page poll comes round.
            refreshQualityLimitsRecord(lastQualityApplicability);
        }
        if (qualityPressRunning) {
            // A new press clears every earlier failure on this step.
            setText('preRunChecklistThresholdsStatus', 'Running…');
            setStepTone('pre-run-step-thresholds', 'running');
        }
    });
    function setQualityLimitsRow(statusText, tone, origin, validity) {
        setText('preRunChecklistThresholdsStatus', statusText);
        setStepTone('pre-run-step-thresholds', tone);
        setText('preRunQcOriginLine', origin);
        setText('preRunQcValidityLine', validity);
    }
    // PM pm106/pm107, information only: a record refused for a software mismatch is
    // named from served data (the refusal's record_on_file, the readiness signature);
    // a missing fact is left out. Text only: no button changes, step 3 stays refused.
    const SOFTWARE_MISMATCH = /software runtime does not match the live software runtime/i;
    let refusedRecordOnFile = null;
    let lastReadiness = null;
    function setRecordOnFileLine(failure) {
        const onFile = failure && failure.body && failure.body.record_on_file;
        refusedRecordOnFile = onFile && SOFTWARE_MISMATCH.test(String(failure.message)) ? onFile : null;
        renderRecordOnFileLine();
    }
    function renderRecordOnFileLine() {
        const el = document.getElementById('preRunQcRecordOnFileLine');
        if (!el) return;
        const r = refusedRecordOnFile;
        const s = lastReadiness;
        let text = '';
        if (r) {
            const fp = String(r.runtime_fingerprint || '');
            const facts = [r.captured_at ? `captured ${plainSignedDate(r.captured_at)}` : '',
                /^[0-9a-f]{8}/i.test(fp) ? `on software ${fp.slice(0, 8)}` : ''].filter(Boolean).join(' ');
            const signer = s && s.signed_by ? `; protocol last signed by ${s.signed_by}${s.signed_at ? ` on ${plainSignedDate(s.signed_at)}` : ''}` : '';
            text = `Limits on record${facts ? `: ${facts}` : ''}${signer}. They do not match this software version: press Record and calculate limits.`;
        }
        if (el.textContent !== text) el.textContent = text; // role="status": rewrite only on a change
        el.hidden = !text;
    }
    function shortDigest(digest) {
        return digest ? String(digest).slice(0, 12) : '';
    }
    function qualityLimitsOriginText(record) {
        const bits = [];
        bits.push(`source: ${record.source || 'not recorded'}`);
        bits.push(record.derived_at ? `calculated ${record.derived_at}` : 'calculation time not recorded');
        bits.push(`record ${record.path || 'not recorded'}${record.digest ? ` (digest ${shortDigest(record.digest)})` : ''}`);
        const contact = record.contact_record;
        if (contact && (contact.id || contact.digest)) {
            const named = contact.id || shortDigest(contact.digest);
            bits.push(`made right after contact check ${named}${contact.measured_at ? ` (measured ${contact.measured_at})` : ''}`);
        } else {
            bits.push('no contact check is named by this record');
        }
        return `Origin: ${bits.join('; ')}.`;
    }

    async function refreshQualityLimitsRecord(applicability) {
        const seq = ++qualityLimitsSeq;
        let record = null;
        let failure = null;
        try {
            record = await apiGet('/api/pre-run/hardware-system-test/qc-thresholds');
        } catch (err) {
            failure = err;
        }
        if (seq < qualityLimitsApplied || seq < qualityLimitsFloor) return;
        qualityLimitsApplied = seq;
        if (qualityPressRunning) {
            setText('preRunChecklistThresholdsStatus', 'Running…');
            setStepTone('pre-run-step-thresholds', 'running');
            setRecordOnFileLine(null); // the press replaces the record; no old-record line meanwhile
            return;
        }
        if (failure) {
            const split = window.PreRunConsole ? window.PreRunConsole.splitStatusPrefix(failure.message) : { httpStatus: null, reason: String(failure.message) };
            if (split.httpStatus) {
                setQualityLimitsRow('Captured record refused', 'blocked', 'Origin: a record exists but the server refused to read it.',
                    `Validity: not usable \u2014 ${String(split.reason).replace(/[.\s]+$/, '')}. Press "Record and calculate limits" to make a new one.`);
            } else {
                setQualityLimitsRow('Could not read the captured limits. Verify connection and retry.', 'blocked', '', '');
            }
            setRecordOnFileLine(failure); // information only
            return;
        }
        setRecordOnFileLine(null); // a readable (matching) record, or none: no warning
        if (!record || record.available !== true) {
            setQualityLimitsRow('Not yet captured', 'not-yet-run', 'Origin: No quality-limits record has been captured yet.', '');
            return;
        }
        const origin = qualityLimitsOriginText(record);
        if (applicability && applicability.applicable === true) {
            const labels = { board_identity: 'EEG board serial port', quest_serial: 'headset', commit_sha: 'software' };
            const recorded = record.device_identity || {};
            const notStored = Object.keys(labels).filter(k => recorded[k] == null).map(k => labels[k]);
            setQualityLimitsRow('Captured \u2014 current', 'done', origin,
                'Validity: nothing that WAS compared has changed (EEG board serial port, headset, software). ' +
                'A fact that is missing now or in the record \u2014 for example a headset that is unplugged \u2014 is skipped, not matched' +
                (notStored.length ? `; this record stores no ${notStored.join(', ')}, so that was not compared` : '') +
                '. The study-configuration fingerprint is not stored in this record, so a configuration change cannot be checked against it.');
        } else if (applicability && applicability.applicable === false) {
            setQualityLimitsRow('Captured \u2014 no longer current, press again', 'no-longer-current', origin,
                `Validity: NOT current \u2014 ${String(applicability.reason || 'the setup changed since these limits were measured').replace(/^no longer current\s*[\u2014-]\s*/i, '')}. Press "Record and calculate limits" again.`);
        } else {
            setQualityLimitsRow('Captured \u2014 validity not checked', 'not-yet-run', origin,
                `Validity: not checked${applicability && applicability.reason ? ` \u2014 ${applicability.reason}` : ''}.`);
        }
    }

    // ------------------------------------------------------------------
    // Step 2 "The two devices" (, operator: "Pre-run
    // should be self-contained. Flight decks are for diagnostics") one press
    // switches the EEG source and the VR source to Real directly, through the
    // SAME helpers the sidebar mode switches call
    // (window.setEegEmulatorSelection / window.setQuestEmulatorSelection in
    // static/modules/core/api_and_help.js -> POST /api/devices/<eeg|vr>/mode
    // with selected_mode "real"). Nothing else: no contact scan, no impedance
    // check, no other board action. A device already active on Real is left
    // alone. Each device's result is shown separately on the row and in the
    // Pre-run console; a failure is never retried automatically, and a
    // device that switched is left as it is. Whether the step passes is still
    // exactly the server's gates 1-2.
    //
    // Connect both devices (connect-both-devices
    // Session 13d) the side-panel VR Real IS the headset Connect -- the server
    // switches to Real and runs the preparation through the same function
    // as the flightdeck's Connect headset (eeg.headset_session.
    // change_headset_connection), and answers with ``headset_connection``.
    // So this step only presses the side-panel switch; it has no connect call
    // of its own. A headset already on Real but not prepared is "Real pressed
    // again" (the same retry the side panel offers); one already prepared is
    // left alone. The step reads Connected for the headset only when that
    // answer was prepared; otherwise "Headset found but not prepared: <what>".
    // "Disconnect headset" calls the flightdeck's window.questDisconnectHeadset
    // (POST /api/quest/disconnect, the same function again).
    // ------------------------------------------------------------------
    const DEVICE_LABELS = { eeg: 'EEG board', vr: 'Quest headset' };

    // P24 (U-01): step 2 says when "Connected" means the emulators. The
    // sources are the server's: gate 1's own detail (the same answer that says
    // "connected"), else the shared state (pre_run_shared_state.js). When the
    // server did not say, the plain word stays.
    function connectedStatusText(gate1) {
        const detail = (gate1 && gate1.detail) || {};
        const shared = window.PreRunSharedState;
        const s = shared && typeof shared.deviceSources === 'function' ? shared.deviceSources() : {};
        const eegSource = (detail.eeg && detail.eeg.active_source) || s.eeg;
        const questSource = (detail.vr && detail.vr.active_source) || s.quest;
        const eegEmu = eegSource === 'emulator';
        const questEmu = questSource === 'emulator';
        if (eegEmu && questEmu) return 'Connected (emulators)';
        if (eegEmu) return 'Connected (EEG board on emulator)';
        if (questEmu) return 'Connected (headset on emulator)';
        return 'Connected';
    }

    // P24 (U-01): the page's one OK/Cancel question (pre_run_campaign.js
    // askConfirm, the same one Stop / End / Re-arm use). Without it nothing is sent.
    function canAsk() {
        const campaign = window.PreRunCampaign;
        return !!(campaign && typeof campaign.askConfirm === 'function' && typeof window.confirm === 'function');
    }
    function askConfirm(text) {
        return canAsk() && !!window.PreRunCampaign.askConfirm(text);
    }
    // The device state the press acts on: both devices, or null when it cannot be read.
    async function readDeviceState(options) {
        try {
            const current = await apiGet('/api/devices/state', options);
            return current && current.eeg && current.vr ? current : null;
        } catch (_err) {
            return null;
        }
    }
    // The browser lost the request itself (no HTTP answer from the server).
    const DROPPED_REQUEST = /NetworkError|Failed to fetch|Load failed|network (?:error|down)/i;
    const SETTLE_WAIT_MS = 120000;
    // After a dropped connect request: poll the server's device state until the transition this press
    // started is over and return it as the outcome. "Over" means the device's transition_revision went up
    // past ``baseRevision`` (the server really handled a transition), it is not starting / stopping, and for
    // the EEG board the stream is not lost; an unchanged stale state is never reported as a result. Null when
    // that did not happen in time (the caller keeps the original error).
    async function settledDeviceOutcome(kind, baseRevision) {
        const pollMs = Number(window.PRE_RUN_SETTLE_POLL_MS) > 0 ? Number(window.PRE_RUN_SETTLE_POLL_MS) : 2000;
        const waitMs = Number(window.PRE_RUN_SETTLE_WAIT_MS) > 0 ? Number(window.PRE_RUN_SETTLE_WAIT_MS) : SETTLE_WAIT_MS;
        const deadline = Date.now() + waitMs;
        while (Date.now() < deadline) {
            const state = await readDeviceState({ timeoutMs: Math.max(1000, pollMs * 5) });
            const device = state && state[kind];
            const advanced = device && Number(device.transition_revision) > Number(baseRevision || 0);
            const lost = kind === 'eeg' && !!(state && state.eeg_stream && state.eeg_stream.lost);
            if (advanced && device.lifecycle_status !== 'starting' && device.lifecycle_status !== 'stopping' && !lost) {
                return { result: device };
            }
            await new Promise(resolve => setTimeout(resolve, pollMs));
        }
        return null;
    }
    const DEVICE_STATE_UNREAD = 'The page could not read the device state, so nothing was sent. Check the connection to the server, then press the button again.';
    const COULD_NOT_ASK = 'The page could not ask the question, so nothing was sent. Reload the page and try again.';
    const LEAVE_EMULATORS_QUESTION = 'This leaves the emulators and connects the REAL EEG board and the REAL Quest. The session purpose will change. Continue?';
    const LEAVE_EMULATORS_CANCELLED = 'Nothing was changed. The devices stay as they are.';
    let connectionSwitchInFlight = false;
    // The last headset connect that did NOT return prepared (a sentence), else null.
    let headsetNotPrepared = null;

    function headsetFailureWhat(body) {
        if (!body) return 'the connect request got no answer from the server';
        const parts = [body.failed_setting, body.message || body.error, body.detail]
            .filter(Boolean).map(String);
        return [...new Set(parts)].join(' — ') || 'the server gave no reason';
    }

    // Is the headset already prepared? Marker read only (no ADB, nothing sent).
    async function headsetAlreadyPrepared() {
        if (typeof window.refreshQuestHeadsetState !== 'function') return false;
        const state = await window.refreshQuestHeadsetState();
        return Boolean(state && state.connected && state.prepared);
    }

    function describeSwitchOutcome(kind, outcome) {
        const label = DEVICE_LABELS[kind];
        const split = text => (window.PreRunConsole ? window.PreRunConsole.splitStatusPrefix(text) : { httpStatus: null, reason: String(text) });
        if (!outcome) {
            return { ok: false, line: `${label}: could not switch to Real — the switch gave no answer.`, httpStatus: null };
        }
        if (outcome.error) {
            const parts = split(outcome.error);
            const reason = parts.httpStatus ? `HTTP ${parts.httpStatus}: ${parts.reason}` : parts.reason;
            return { ok: false, line: `${label}: could not switch to Real — ${reason}`, httpStatus: parts.httpStatus, reason: parts.reason };
        }
        const result = outcome.result || {};
        if (result.error) {
            return { ok: false, line: `${label}: could not switch to Real — ${result.error}`, httpStatus: null, reason: result.error };
        }
        if (result.active_source === 'hardware' && result.lifecycle_status === 'active') {
            const id = result.hardware_identifier ? ` (${result.hardware_identifier})` : '';
            return { ok: true, line: `${label}: switched to Real${id}.` };
        }
        if (result.lifecycle_status === 'starting' || result.lifecycle_status === 'selected') {
            return { ok: true, info: true, line: `${label}: Real selected, still starting — the row reads Connected once it is ready.` };
        }
        const reason = result.last_error || `the device is ${result.lifecycle_status || 'not active'} on Real`;
        return { ok: false, line: `${label}: could not switch to Real — ${reason}`, httpStatus: null, reason };
    }

    // Report the headset half of a side-panel Real answer (``headset_connection``).
    function reportHeadsetConnection(lines, outcome) {
        const connection = outcome && outcome.result ? outcome.result.headset_connection : null;
        if (connection && connection.prepared === true) {
            headsetNotPrepared = null;
            const line = 'Quest headset: connected and prepared for the experiment.';
            lines.push({ ok: true, line });
            consoleReport({ step: 'The two devices', level: 'success', reason: line });
            return;
        }
        const what = connection ? headsetFailureWhat(connection) : 'the switch to Real did not report a headset connection';
        headsetNotPrepared = `Headset found but not prepared: ${what}`;
        lines.push({ ok: false, line: `Quest headset: ${headsetNotPrepared}` });
        consoleReport({ step: 'The two devices', level: 'error', reason: headsetNotPrepared });
    }

    async function disconnectHeadset() {
        if (connectionSwitchInFlight) return;
        connectionSwitchInFlight = true;
        const button = document.getElementById('preRunDisconnectHeadset');
        const resultEl = document.getElementById('preRunConnectionSwitchResult');
        if (button) button.disabled = true;
        if (resultEl) { resultEl.hidden = false; resultEl.textContent = 'Disconnecting the headset and restoring its settings…'; }
        let line; let ok = true;
        try {
            if (typeof window.questDisconnectHeadset !== 'function') {
                ok = false; line = 'Quest headset: the disconnect function is not loaded on this page; nothing was sent.';
            } else {
                const body = await window.questDisconnectHeadset();
                if (!body) { ok = false; line = 'Quest headset: the disconnect request got no answer from the server.'; }
                else if (body.restored === false) { ok = false; line = `Quest headset: disconnected, but some settings could NOT be restored — ${body.message || 'see the VR flightdeck'}`; }
                else if (body.refused) { ok = false; line = `Quest headset: not disconnected — ${body.message || 'the headset is busy'}`; }
                else line = 'Quest headset: disconnected and its settings restored.';
            }
            if (ok) headsetNotPrepared = null;
            consoleReport({ step: 'The two devices', level: ok ? 'success' : 'error', reason: line });
        } finally {
            if (resultEl) resultEl.innerHTML = ok ? `<span>${esc(line)}</span>` : `<span class="pre-run-checklist-error-text">${esc(line)}</span>`;
            connectionSwitchInFlight = false;
            if (button) button.disabled = false;
            if (typeof window.refreshPreRunValidation === 'function') window.refreshPreRunValidation();
        }
    }

    async function switchDevicesToReal() {
        if (connectionSwitchInFlight) return;
        connectionSwitchInFlight = true;
        const button = document.getElementById('preRunSwitchDevicesToReal');
        const resultEl = document.getElementById('preRunConnectionSwitchResult');
        if (button) button.disabled = true;
        if (resultEl) { resultEl.hidden = false; resultEl.textContent = 'Connecting both devices (switching to Real, then preparing the headset)…'; }
        const lines = [];
        try {
            const refuse = text => {
                lines.push({ ok: false, line: text });
                consoleReport({ step: 'The two devices', level: 'error', reason: text });
            };
            // Fail closed: without the device state the page cannot know whether
            // a device is on an emulator, so it never sends the switches unasked.
            let current = await readDeviceState();
            if (!current) { refuse(DEVICE_STATE_UNREAD); return; }
            // P24 (U-01): leaving an emulator for the real device changes the
            // session purpose, so the operator is asked first.
            const onEmulator = ['eeg', 'vr'].some(kind => current[kind].active_source === 'emulator');
            if (onEmulator) {
                if (!canAsk()) { refuse(COULD_NOT_ASK); return; }
                if (!askConfirm(LEAVE_EMULATORS_QUESTION)) {
                    lines.push({ ok: true, line: LEAVE_EMULATORS_CANCELLED });
                    consoleReport({ step: 'The two devices', level: 'info', reason: `Not sent. ${LEAVE_EMULATORS_CANCELLED}` });
                    return;
                }
                // The question may have been open a while: act on a fresh read.
                current = await readDeviceState();
                if (!current) { refuse(DEVICE_STATE_UNREAD); return; }
            }
            for (const kind of ['eeg', 'vr']) {
                const label = DEVICE_LABELS[kind];
                const now = current && current[kind];
                // "active on Real" is not proof the stream is alive. When the server's own
                // stream-loss latch is set the board is NOT skipped: the same Real press reaches the server,
                // which closes the dead session and opens a fresh one.
                const streamLost = kind === 'eeg' && !!(current.eeg_stream && current.eeg_stream.lost);
                const alreadyReal = now && now.active_source === 'hardware' && now.lifecycle_status === 'active' && !streamLost;
                if (streamLost && now && now.active_source === 'hardware') {
                    consoleReport({ step: 'The two devices', level: 'info', reason: `${label}: the EEG stream was lost; reconnecting the board.` });
                }
                if (alreadyReal && (kind === 'eeg' || await headsetAlreadyPrepared())) {
                    const line = kind === 'eeg'
                        ? `${label}: already on Real — nothing sent.`
                        : `${label}: already on Real, connected and prepared — nothing redone.`;
                    if (kind === 'vr') headsetNotPrepared = null;
                    lines.push({ ok: true, line });
                    consoleReport({ step: 'The two devices', level: 'info', reason: line });
                    continue;
                }
                const helper = kind === 'eeg' ? window.setEegEmulatorSelection : window.setQuestEmulatorSelection;
                let outcome;
                if (typeof helper !== 'function') {
                    outcome = { error: 'the sidebar mode switch is not loaded on this page; nothing was sent' };
                } else {
                    try {
                        outcome = await helper('real');
                    } catch (err) {
                        outcome = { error: err.message };
                    }
                    // a board connect is one long request (about 45 s). When the BROWSER loses it
                    // ("NetworkError..."), the server may still be connecting; report the state it settles.
                    if (kind === 'eeg' && outcome && outcome.error && DROPPED_REQUEST.test(String(outcome.error))) {
                        outcome = (await settledDeviceOutcome(kind, now && now.transition_revision)) || outcome;
                    }
                }
                const described = describeSwitchOutcome(kind, outcome);
                lines.push(described);
                consoleReport({
                    step: 'The two devices',
                    httpStatus: described.httpStatus,
                    level: described.ok ? (described.info ? 'info' : 'success') : 'error',
                    reason: described.ok ? described.line : `${label}: could not switch to Real — ${described.reason || 'no reason given by the server'}`,
                });
                if (kind === 'vr' && described.ok && !described.info) reportHeadsetConnection(lines, outcome);
            }
        } finally {
            if (resultEl) {
                resultEl.innerHTML = lines.map(item => item.ok
                    ? `<span>${esc(item.line)}</span>`
                    : `<span class="pre-run-checklist-error-text">${esc(item.line)}</span>`).join('<br>');
            }
            connectionSwitchInFlight = false;
            if (button) button.disabled = false;
            if (typeof window.refreshPreRunValidation === 'function') window.refreshPreRunValidation();
        }
    }

    // ------------------------------------------------------------------
    // Headset response check
    // ONE button runs the
    // whole headset check, in this order: verified immersive entry ->
    // white-screen check -> the twelve refresh-rate changes -> page-level
    // exit. This module only adds a button and a status readout against the
    // existing GET/POST /api/pre-run/headset-response-check routes
    // (eeg/routes_pre_run.py) -- the measurement, the derived-window
    // arithmetic, the block threshold, the white-screen judgement and the
    // progress are all server-side (vr/refresh_response_check.py).
    //
    // Progress is server-held (GET returns `running`: stage, n of 12 changes,
    // elapsed, estimate from the last successful check), so a reloaded or
    // second browser shows it too. A failure names its stage, on the row and
    // in the Pre-run console; after a reload the server's `last_failure`
    // supplies it.
    //
    // Not purpose-scoped: this step is shown and runnable for every purpose.
    // ------------------------------------------------------------------
    // A press that fails without a usable record -- e.g. 409 "no verified
    // immersive session" -- used to be wiped 0.5 s later, because the status
    // route reports done:false/record:null and the row fell back to "Not yet
    // run". The failure from the last press is kept on the row until the
    // next press or a passing/blocked record from the server. Display only:
    // what counts as passed is still exactly the server's `done`.
    let headsetResponseLastFailure = null;

    const HEADSET_RESPONSE_CONFIRM_TEXT =
        'THIS SENDS REAL COMMANDS OVER THE USB CABLE TO THE QUEST 2: IT PUTS THE HEADSET INTO THE EXPERIMENT\'S IMMERSIVE VIEW, CHECKS THE SCREEN IS WHITE, MAKES TWELVE REFRESH-RATE CHANGES, THEN LEAVES THE IMMERSIVE VIEW; IT DOES NOT TOUCH THE EEG BOARD.\n\n' +
        'CONFIRM FIRST: THE QUEST IS ON, ON THE USB CABLE, AND NOBODY IS WEARING IT.\n\nRun the headset response check now?';
    const HEADSET_RESPONSE_DEFAULT_DETAIL = "The computer does everything itself: it enters the experiment's immersive view, checks the screen is white, drives twelve refresh-rate changes, derives the waiting time after a refresh-rate change from the headset's own reported settle, then leaves the immersive view.";

    // Audit row 5 "B" (TV and Main) Arm no longer needs this check
    // signing still does. The server sends the line as `arm_role`; this is the fallback.
    const HEADSET_RESPONSE_ARM_ROLE_FALLBACK = 'Not needed by the pre-run checks: each Run checks the headset at its start. Signing (step 5) still needs a passing check: it gives the waiting time you sign.';

    let d50PollTimer = null;
    let d50Clock = null;       // interval that ticks the elapsed clock once a second
    let d50Base = null;        // { elapsed, at, estimate, stage, done, total }

    function formatSecondsText(total) {
        const secs = Math.max(0, Math.round(Number(total) || 0));
        const m = Math.floor(secs / 60);
        return m > 0 ? `${m} min ${String(secs % 60).padStart(2, '0')} s` : `${secs} s`;
    }

    function d50ProgressText() {
        if (!d50Base) return '';
        const elapsed = d50Base.elapsed + (Date.now() - d50Base.at) / 1000;
        const parts = [
            `Refresh-rate changes done: ${d50Base.done} of ${d50Base.total}.`,
            `Elapsed: ${formatSecondsText(elapsed)}.`,
        ];
        if (d50Base.estimate != null) {
            const left = Math.max(0, d50Base.estimate - elapsed);
            const finish = new Date(Date.now() + left * 1000).toLocaleTimeString('en-GB', { hour12: false });
            parts.push(`Estimated finish in about ${formatSecondsText(left)} (about ${finish}), from the last successful check (${formatSecondsText(d50Base.estimate)}).`);
        } else {
            parts.push('Estimated finish: no estimate yet (this is the first successful check to time).');
        }
        return parts.join(' ');
    }

    function d50ProgressTick() {
        const progressEl = document.getElementById('preRunHeadsetResponseProgress');
        if (progressEl && d50Base) progressEl.textContent = d50ProgressText();
    }

    function renderHeadsetResponseRunning(running) {
        const progressEl = document.getElementById('preRunHeadsetResponseProgress');
        if (!running) {
            if (d50Clock) { clearInterval(d50Clock); d50Clock = null; }
            d50Base = null;
            if (progressEl) { progressEl.hidden = true; progressEl.textContent = ''; }
            return;
        }
        d50Base = {
            stage: running.stage || 'starting',
            done: running.changes_done ?? 0,
            total: running.changes_total ?? 12,
            elapsed: Number(running.elapsed_s) || 0,
            estimate: running.estimated_total_s != null ? Number(running.estimated_total_s) : null,
            at: Date.now(),
        };
        setText('preRunChecklistHeadsetResponseStatus', `Running… ${d50Base.stage}`);
        setStepTone('pre-run-step-headset-response', 'running');
        if (progressEl) { progressEl.hidden = false; progressEl.textContent = d50ProgressText(); }
        if (!d50Clock) d50Clock = setInterval(d50ProgressTick, 1000);
        const derivedEl = document.getElementById('preRunHeadsetResponseDerived');
        if (derivedEl) derivedEl.hidden = true;
    }

    function scheduleHeadsetResponsePoll(ms) {
        if (d50PollTimer) clearTimeout(d50PollTimer);
        d50PollTimer = setTimeout(() => { d50PollTimer = null; refreshHeadsetResponseStatus(); }, ms);
    }

    function showDerivedWait(record) {
        const derivedEl = document.getElementById('preRunHeadsetResponseDerived');
        if (!derivedEl) return;
        if (record && record.complete !== false && !record.blocked && record.derived_window_s != null) {
            derivedEl.hidden = false;
            derivedEl.textContent = `Waiting time after a refresh-rate change: derived wait ${record.derived_window_s} s — this is the value you sign.`;
        } else {
            derivedEl.hidden = true;
            derivedEl.textContent = '';
        }
    }

    function showHeadsetResponseFailure() {
        const failure = headsetResponseLastFailure;
        if (!failure) return;
        const stage = failure.stage ? `Stopped at: ${failure.stage}.` : '';
        setText('preRunChecklistHeadsetResponseStatus', failure.stage ? `Blocked — stopped at: ${failure.stage}` : 'Blocked — headset response check failed');
        setStepTone('pre-run-step-headset-response', 'blocked');
        showDerivedWait(null);
        const detailEl = document.getElementById('preRunChecklistHeadsetResponseDetail');
        if (detailEl) {
            const reason = String(failure.reason || '').replace(/\.\s*$/, '');
            const when = failure.at ? ` (pressed at ${esc(failure.at)})` : '';
            detailEl.innerHTML = `<span class="pre-run-checklist-error-text">Headset response check could not finish${when}. ${esc(stage)} ${esc(reason)}. Verify headset connection and retry.</span>`;
        }
    }

    async function refreshHeadsetResponseStatus({ early = false } = {}) {
        window.refreshHeadsetResponseStatus = refreshHeadsetResponseStatus;
        const detailEl = document.getElementById('preRunChecklistHeadsetResponseDetail');
        try {
            const result = await apiGet('/api/pre-run/headset-response-check');
            const record = result.record || null;
            if (result.running) {
                // Server-held: the same for the pressing browser, a reloaded one
                // and a second machine.
                renderHeadsetResponseRunning(result.running);
                scheduleHeadsetResponsePoll(1500);
                return;
            }
            renderHeadsetResponseRunning(null);
            if (headsetResponseLastFailure && !(result.done && record)) {
                showHeadsetResponseFailure();
                return;
            }
            if (result.done && record) {
                headsetResponseLastFailure = null;
                const session = record.immersive_session || {};
                const entered = session.entry_verified === true && session.white && session.white.seen === true;
                setText('preRunChecklistHeadsetResponseStatus', 'Passed');
                setStepTone('pre-run-step-headset-response', 'done');
                if (detailEl) {
                    detailEl.textContent = `${entered ? 'Immersive view entered and the screen seen as white. ' : ''}` +
                        `Slowest measured settle ${record.slowest_settle_s} s, x${record.margin} margin.`;
                }
                showDerivedWait(record);
            } else if (record && record.blocked) {
                setText('preRunChecklistHeadsetResponseStatus', 'Blocked — settle too slow');
                setStepTone('pre-run-step-headset-response', 'blocked');
                showDerivedWait(null);
                if (detailEl) {
                    detailEl.innerHTML = `<span class="pre-run-checklist-error-text">${esc(record.block_message || 'Slowest measured settle is longer than the longest allowed settle. Check the headset, then run the headset response check again.')}</span>`;
                }
            } else if (result.not_current) {
                // Item 3: the study configuration changed after the check
                // (the quality-limits press does this), so it is not current.
                setText('preRunChecklistHeadsetResponseStatus', 'Not current \u2014 run again');
                setStepTone('pre-run-step-headset-response', 'no-longer-current');
                showDerivedWait(null);
                if (detailEl) {
                    const when = result.not_current.measured_at ? ` (last measured ${result.not_current.measured_at})` : '';
                    detailEl.textContent = String(result.not_current.reason || 'The setup changed since this check. Run the headset response check again.') + when;
                }
            } else if (result.last_failure) {
                // A reloaded / second browser: the newest attempt stopped part-way.
                const failure = result.last_failure;
                setText('preRunChecklistHeadsetResponseStatus', `Blocked — stopped at: ${failure.failed_stage || 'an unknown stage'}`);
                setStepTone('pre-run-step-headset-response', 'blocked');
                showDerivedWait(null);
                if (detailEl) {
                    const reason = String(failure.error || '').replace(/\.\s*$/, '');
                    detailEl.innerHTML = `<span class="pre-run-checklist-error-text">The last headset response check stopped at: ${esc(failure.failed_stage || 'an unknown stage')}. ${esc(reason)}. Press the button to try again.</span>`;
                }
            } else {
                setText('preRunChecklistHeadsetResponseStatus', 'Not yet run');
                setStepTone('pre-run-step-headset-response', 'not-yet-run');
                showDerivedWait(null);
                if (detailEl) {
                    detailEl.textContent = `${HEADSET_RESPONSE_DEFAULT_DETAIL} ${result.arm_role || HEADSET_RESPONSE_ARM_ROLE_FALLBACK}`;
                }
            }
        } catch (_err) {
            if (headsetResponseLastFailure) { showHeadsetResponseFailure(); return; }
            if (early) return; // pm379: the validation path reads it again and reports a failure
            setText('preRunChecklistHeadsetResponseStatus', 'Could not read the approval state. Verify connection and retry.');
            setStepTone('pre-run-step-headset-response', 'blocked');
            if (detailEl) {
                detailEl.innerHTML = '<span class="pre-run-checklist-error-text">Could not read the approval state. Verify connection and retry.</span>';
            }
        }
    }

    window.refreshHeadsetResponseStatus = refreshHeadsetResponseStatus;

    async function runHeadsetResponseCheck() {
        if (typeof window.confirm === 'function' && !window.confirm(HEADSET_RESPONSE_CONFIRM_TEXT)) return;
        const button = document.getElementById('preRunRunHeadsetResponseCheck');
        if (button) button.disabled = true;
        headsetResponseLastFailure = null;
        setText('preRunChecklistHeadsetResponseStatus', 'Running…');
        setStepTone('pre-run-step-headset-response', 'running');
        // Show the server-held progress straight away (the POST holds this
        // browser until the run ends; the poll below follows the same state a
        // second browser sees).
        scheduleHeadsetResponsePoll(700);
        const step = 'Headset response check';
        try {
            const response = await fetch('/api/pre-run/headset-response-check', { method: 'POST' });
            const data = await response.json().catch(() => ({}));
            if (!response.ok) {
                if (response.status === 409 && data.reason === 'already_running') {
                    // Another press or browser is running it: follow that run.
                    consoleReport({ step, httpStatus: 409, level: 'info', reason: `${data.error || 'A headset response check is already running.'} Following that run instead.` });
                    scheduleHeadsetResponsePoll(500);
                    return;
                }
                const reason = data.error || `HTTP ${response.status}`;
                const record = data.record || null;
                const extra = [
                    data.failed_stage ? `failed stage: ${data.failed_stage}` : '',
                    record && record.complete === false ? `partial record saved (${Array.isArray(record.measurements) ? record.measurements.length : 0} of ${Array.isArray(record.sequence_hz) && record.sequence_hz.length > 1 ? record.sequence_hz.length - 1 : 12} changes measured)` : '',
                    data.partial_record_error ? `partial record NOT saved: ${data.partial_record_error}` : '',
                    record && record.blocked ? 'blocked record saved' : '',
                ];
                consoleReport({ step, httpStatus: response.status, reason: data.failed_stage ? `Stopped at: ${data.failed_stage} — ${reason}` : reason, extra });
                if (record && record.blocked) {
                    // A blocked record is the server's own durable state;
                    // the status route shows it ("Blocked — settle too slow").
                    return;
                }
                headsetResponseLastFailure = { reason: `HTTP ${response.status}: ${reason}`, stage: data.failed_stage || null, at: clockTime() };
                return;
            }
            const record = data.record || {};
            const exitState = record.immersive_session && record.immersive_session.exit;
            consoleReport({
                step, httpStatus: response.status, level: 'success',
                reason: `Passed — immersive view entered, screen seen as white, derived wait ${record.derived_window_s} s (slowest measured settle ${record.slowest_settle_s} s).`,
                // Only a REAL exit failure: the server now confirms the exit
                // from the page's own `ended` report even when a later
                // button-position report replaced it (item 1c).
                extra: [exitState === 'unconfirmed' ? 'note: leaving the immersive view could not be confirmed (exit sent twice, browser not force-stopped); the next Run relaunches a fresh page' : ''],
            });
        } catch (err) {
            consoleReport({ step, reason: `Could not reach the server (${err.message}).` });
            headsetResponseLastFailure = { reason: `Could not reach the server (${err.message})`, stage: null, at: clockTime() };
        } finally {
            if (button) button.disabled = false;
            scheduleHeadsetResponsePoll(300);
        }
    }

    // ------------------------------------------------------------------
    // Start row (Campaign page). Run-check redesign B, phase 7 step (b) there
    // is no operator Arm step, so Start is no longer hidden behind one (old ->
    // successor: it was hidden until arm_control.js showed #armGoToStart). Start
    // shows whenever the page is loaded; the Preparation gate
    // (data-requires-prerun="gate-only", pre_run_shared_state.js) and the
    // campaign lock (pre_run_campaign.js) disable it; the pre-run checks run on
    // the server when Start is pressed.
    // ------------------------------------------------------------------
    const START_AVAILABLE_TEXT = 'Available: the pre-run checks run when you press Start.';
    function renderStartRow() {
        const startButton = document.getElementById('preRunGoToStart');
        const startStatus = document.getElementById('preRunChecklistStartStatus');
        // pm224: TV mode off hides the Start of a TV campaign (pre_run_campaign.js sets data-tv-hidden).
        const tvHidden = Boolean(startButton && startButton.dataset.tvHidden === 'true');
        if (startButton) startButton.hidden = tvHidden;
        // P9: the campaign module locks Start while a campaign is running,
        // stopping or paused (data-campaign-locked); never say "Available" then.
        const campaignLocked = Boolean(startButton && startButton.dataset.campaignLocked === 'true');
        // P24 (U-04): never "Available" while the server says Pre-run is not
        // complete; only the server's own "complete" is "Available"; not known (null) says so.
        const shared = window.PreRunSharedState;
        const gate = !shared || typeof shared.gateComplete !== 'function' ? true : shared.gateComplete();
        const gateOpen = gate === true;
        if (startStatus && tvHidden) {
            startStatus.textContent = 'No campaign to start for this purpose.';
        } else if (startStatus) {
            startStatus.textContent = campaignLocked ? 'Not available while a campaign is running or paused.'
                : (gateOpen ? START_AVAILABLE_TEXT : (gate === false ? 'Not available: Preparation is not complete.'
                    : 'Not available yet: the page cannot tell whether Preparation is complete.'));
        }
        setText('preRunChecklistStartDetail', "the first Run's contact scan happens at collection start");
        setStepTone('pre-run-step-start', gateOpen && !campaignLocked ? 'done' : null);
    }

    // the one Start press. Reads the purpose from the server at click
    // time (never a page-load snapshot) rehearsal goes to its panel on
    // Pre-run; Main and hardware system test start the whole campaign.
    function pressStart(event) {
        if (event) event.preventDefault();
        const purpose = window.__preRunSelectedPurpose || null;
        if (purpose === 'rehearsal') {
            if (typeof switchView === 'function') switchView('view-pre-run-validation');
            setTimeout(() => document.getElementById('startSyntheticSingleRun')?.scrollIntoView({behavior: 'smooth', block: 'start'}), 0);
        } else if (window.PreRunCampaign && window.PreRunCampaign.isCampaignPurpose(purpose)) {
            window.PreRunCampaign.startCampaign();
        }
    }

    function handleValidationFailed(_detail) {
        lastValidationStatus = null;
        lastValidationGates = [];

        signatureSeq++;
        qualityLimitsFloor = ++qualityLimitsSeq;
        // Clear every green approval/settling state and disable their buttons
        setText('preRunChecklistApprovalsStatus', 'Could not read the approval state. Check your connection and reload.');
        setStepTone('pre-run-step-approvals', 'blocked');
        setText('preRunChecklistApprovalsDetail', 'Could not read the approval state. Check your connection and reload.');
        const approvalsLink = document.getElementById('preRunGoToApprovals');
        if (approvalsLink) {
            approvalsLink.classList.add('disabled');
            approvalsLink.setAttribute('aria-disabled', 'true');
            approvalsLink.title = APPROVALS_LINK_OFF_REASON;
        }
        // The link is never dead without a visible reason.
        setApprovalsLinkNote(APPROVALS_LINK_OFF_REASON);

        setText('preRunChecklistThresholdsStatus', 'Could not read the approval state. Check your connection and reload.');
        setStepTone('pre-run-step-thresholds', 'blocked');
        setText('preRunChecklistThresholdsDetail', 'Could not read the approval state. Check your connection and reload.');

        setText('preRunChecklistConnectionStatus', 'Blocked');
        setStepTone('pre-run-step-connection', 'blocked');
        setText('preRunChecklistConnectionDetail', "The page couldn't reach the server. Check your connection and reload.");
        const connBtn = document.getElementById('preRunSwitchDevicesToReal');
        if (connBtn) {
            connBtn.disabled = true;
        }
    }

    // ------------------------------------------------------------------
    // Wiring + polling.
    // ------------------------------------------------------------------
    let currentPurpose = null;
    document.addEventListener('pre-run-validation-rendered', event => {
        const status = event.detail;
        currentPurpose = (status && status.purpose) || window.__preRunSelectedPurpose || null;
        renderFromValidationStatus(status);
    });

    // pm379: on a fresh page (reload or a second screen) the validation answer can take
    // several seconds; the headset check and Sign do not depend on it, so each reads its own
    // server state once, as soon as the purpose is known. Later polls are unchanged.
    // Triggered by the validation read starting (pre_run_validation.js), not by the shared-state
    // purpose broadcast every page receives. An early read that fails or is not understood
    // leaves the row as it is (the validation path then reports as before).
    let earlyStepReadsDone = false;
    document.addEventListener('pre-run-purpose-changed', event => {
        if (earlyStepReadsDone) return;
        const detail = event.detail || {};
        if (!detail.purpose || detail.source === 'server') return;
        earlyStepReadsDone = true;
        refreshHeadsetResponseStatus({ early: true });
        refreshSignatureState(detail.purpose, { early: true });
    });

    // #812 review F6: with no purpose (the server named none, or it could not be read) or a failed
    // validation read, nothing else rewrites a row that still shows the page's placeholder; such a
    // row says plainly that it was not read, and why. A later read replaces it as usual.
    const READING_TEXT = 'Reading from the server…';
    const SERVER_UNREACHED = "The page couldn't reach the server. Check your connection and reload.";
    const PLACEHOLDER_ROWS = [
        ['pre-run-step-purpose', 'preRunChecklistPurposeStatus'],
        ['pre-run-step-connection', 'preRunChecklistConnectionStatus'],
        ['pre-run-step-thresholds', 'preRunChecklistThresholdsStatus'],
        ['pre-run-step-timing', 'preRunChecklistTimingStatus'],
        ['pre-run-step-headset-response', 'preRunChecklistHeadsetResponseStatus'],
        ['pre-run-step-approvals', 'preRunChecklistApprovalsStatus'],
    ];
    function markRowsNotRead(reason) {
        const why = String(reason || SERVER_UNREACHED);
        PLACEHOLDER_ROWS.forEach(([itemId, statusId]) => {
            const node = document.getElementById(statusId);
            if (!node || node.textContent !== READING_TEXT) return;
            setText(statusId, `Not read: ${why}`);
            setStepTone(itemId, 'not-yet-run');
        });
    }

    document.addEventListener('pre-run-validation-failed', event => {
        handleValidationFailed(event.detail);
        markRowsNotRead(SERVER_UNREACHED);
    });
    document.addEventListener('pre-run-validation-no-purpose', event => {
        markRowsNotRead(event.detail && event.detail.text);
    });

    // P9: the Start row's status line follows the campaign lock too.
    document.addEventListener('campaign-status-updated', () => renderStartRow());
    // P24 (U-04): and the server's "Pre-run complete?" answer.
    document.addEventListener('pre-run-gate-changed', () => renderStartRow());

    document.addEventListener('pre-run-thresholds-captured', () => {
        // No local latch: ask the server authority for fresh validation status immediately.
        if (typeof window.refreshPreRunValidation === 'function') {
            window.refreshPreRunValidation();
        }
    });

    document.addEventListener('DOMContentLoaded', () => {
        document.getElementById('preRunRunHeadsetResponseCheck')?.addEventListener('click', runHeadsetResponseCheck);
        document.getElementById('preRunGoToStart')?.addEventListener('click', pressStart);
        document.getElementById('preRunSwitchDevicesToReal')?.addEventListener('click', switchDevicesToReal);
        document.getElementById('preRunDisconnectHeadset')?.addEventListener('click', disconnectHeadset);
        showApprovalsDirectHint();
        const approvalsLink = document.getElementById('preRunGoToApprovals');
        if (approvalsLink) {
            approvalsLink.addEventListener('click', event => {
                if (approvalsLink.classList.contains('disabled') || approvalsLink.getAttribute('aria-disabled') === 'true') {
                    event.preventDefault();
                    event.stopPropagation();
                    return false;
                }
            });
        }
        document.querySelectorAll('[data-target-view]').forEach(link => link.addEventListener('click', event => {
            event.preventDefault();
            const view = event.currentTarget.dataset.targetView;
            if (view && typeof switchView === 'function') switchView(view);
        }));
        renderStartRow();
    });
})();
