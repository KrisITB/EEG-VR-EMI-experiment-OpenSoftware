(function armControlModule() {
    'use strict';

    // The Campaign page's pre-run checks area (run-check redesign B, phase 7 step (b),
    // -11-18). There is no operator Arm step any more: the pre-run
    // checks run when the operator presses Start (eeg/routes_campaign.py makes the
    // session itself, phase 5) and at every Run's own start (eeg/run_start_checks.py).
    // Old -> successor: the Arm, Resume-readiness, "Un-arm and reset" and "Go to
    // Start" buttons and the '#armStatusBanner' "Armed" line are removed; the
    // paused campaign's "Re-arm and resume" is the ONE "Resume" button
    // (#armRearmResumeButton, identifier kept). Code identifiers (arm_*, this
    // file's name, the /api/arm routes) stay; nothing an operator sees says Arm.
    //
    // Backend routes used here (eeg/routes_arm.py)
    //   POST /api/arm -- while a campaign is paused: Resume (the full pre-run
    //                     checks, then the campaign continues;)
    //   GET /api/arm -- firmware notice and the frozen session's time
    //
    // Two-sentence rule (static/modules/features/pre_run_validation.js) every
    // status line says what happened, then what to do, in plain sentences.

    // Ordered per eeg/arm_sequence.py's _ORDERED_STEP_NAMES.
    const ARM_STEPS = [
        { name: 'connections', label: 'Connections', verb: 'Checking EEG board and Quest headset connections…' },
        { name: 'device_liveness', label: 'Device liveness', verb: 'Checking device liveness (board configuration, headset focus)…' },
        { name: 'impedance', label: 'Contact / impedance', verb: 'Checking contact quality / impedance…' },
        { name: 'policy_approvals', label: 'Policy approvals', verb: 'Checking required policy approvals are on record…' },
        { name: 'digest_reverify', label: 'Digest reverify', verb: 'Reverifying digest…' },
        { name: 'refresh_settling', label: 'Refresh settling', verb: 'Checking the signed refresh-settling window from the headset response check…' },
        { name: 'eeg_preflight', label: 'EEG preflight', verb: 'Checking EEG preflight (battery, electrode contact)…' },
        { name: 'protocol_readiness', label: 'Protocol readiness', verb: 'Checking protocol readiness…' },
    ];

    // What to press once a failed check is fixed: Resume for a paused campaign,
    // else Start (the pre-run checks run when Start is pressed).
    // F5: there is ONE Resume button (above the list); a failed row points to it.
    function againText() {
        return campaignPaused ? 'press Resume above' : 'press Start again';
    }

    // Per-row recovery mapping (ARM-02): derived from the step name and its
    // message text. A step this table cannot classify gets the honest fallback
    // rather than a fabricated action.
    function stepRecovery(stepName, message) {
        const msg = String(message || '');
        const again = againText();
        if(/tracking message/i.test(msg)) {
            return { sentence: 'The headset is showing its tracking message. Disconnect and reconnect the headset (this re-applies the preparation)', view: 'view-vr-flightdeck', target: 'questHeadsetConnectCard', label: 'Go to VR Flightdeck' };
        }
        if(/headset not prepared/i.test(msg)) {
            return { sentence: `Press Connect both devices (Preparation step 2), then ${again}.`, view: 'view-pre-run-validation', target: 'preRunSwitchDevicesToReal', label: 'Go to Preparation step 2' };
        }
        if(stepName === 'connections') {
            if(/quest|headset|vr/i.test(msg)) {
                return { sentence: `Reconnect the Quest headset, then ${again}.`, view: 'view-vr-flightdeck', target: 'section-sandbox-power', label: 'Go to VR Flightdeck' };
            }
            return { sentence: `Reconnect the EEG board, then ${again}.`, view: 'view-eeg-flightdeck', target: 'section-hardware-eeg', label: 'Go to EEG Flightdeck' };
        }
        if(stepName === 'device_liveness') {
            if(/focus/i.test(msg)) {
                return { sentence: `Re-check the headset, then ${again}.`, view: 'view-vr-flightdeck', target: 'section-sandbox-power', label: 'Go to VR Flightdeck' };
            }
            return { sentence: `Recover the board configuration, then ${again}.`, view: 'view-eeg-flightdeck', target: 'section-hardware-eeg', label: 'Go to EEG Flightdeck' };
        }
        if(stepName === 'policy_approvals') {
            // stage 3: approvals are on the settings screen (a separate page).
            return { sentence: `Record the missing approval, then ${again}.`, href: '/settings.html', label: 'View protocol' };
        }
        if(stepName === 'protocol_readiness') {
            return { sentence: `Review protocol readiness, then ${again}.`, view: 'view-pre-run-validation', target: 'mainExperimentReadiness', label: 'Review protocol readiness' };
        }
        if(stepName === 'refresh_settling') {
            if(/signed/i.test(msg)) {
                return { sentence: `Run the headset response check and sign the Protocol in Preparation, then ${again}.`, view: 'view-pre-run-validation', target: 'preRunChecklistHeadsetResponseStatus', label: 'Open Preparation' };
            }
            return { sentence: 'No action is available for this step yet.' };
        }
        if(stepName === 'eeg_preflight') {
            if(/link status is unavailable/i.test(msg)) {
                return { sentence: `Wait a moment, then ${again} to re-check the link status.` };
            }
            return { sentence: 'No action is available for this step yet.' };
        }
        return { sentence: 'No action is available for this step yet.' };
    }

    let lastAttemptSteps = null; // ArmStepResult[]-shaped, from the latest Start / Resume answer
    let sessionFrozen = false;   // the server holds a pre-run checks session (GET /api/arm "armed")
    let checksInFlight = false;

    function escapeHtmlLocal(value) {
        return String(value ?? '').replace(/[&<>"']/g, ch => ({
            '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;',
        }[ch]));
    }

    function stepStateFor(stepDef) {
        if(!lastAttemptSteps) return { state: 'not-reached' };
        const found = lastAttemptSteps.find(s => s.name === stepDef.name);
        // Not reached in this attempt: the checks stop at their first failure.
        if(!found) return { state: 'not-reached' };
        if(found.detail && found.detail.available === false) {
            return { state: 'info', message: found.message, detail: found.detail };
        }
        if(found.passed) return { state: 'done', message: found.message, detail: found.detail };
        return { state: 'failed', message: found.message, detail: found.detail };
    }

    // eeg_preflight folds its parts into detail.sub_checks (each with its own
    // passed/message): a small nested list under the step's own line.
    function subCheckListHtml(stepName, info) {
        if(stepName !== 'eeg_preflight') return '';
        const subChecks = info.detail && Array.isArray(info.detail.sub_checks)
            ? info.detail.sub_checks : null;
        if(!subChecks) return '';
        const rows = subChecks.map(sub => {
            const notEvaluated = sub.detail && sub.detail.available === false;
            const icon = notEvaluated ? 'i' : (sub.passed ? '✓' : '✗');
            const tone = notEvaluated ? 'arm-subcheck--info' : (sub.passed ? 'arm-subcheck--done' : 'arm-subcheck--failed');
            return `<li class="arm-subcheck ${tone}"><span class="arm-subcheck-icon" aria-hidden="true">${icon}</span> <span class="arm-subcheck-message">${escapeHtmlLocal(sub.message || '')}</span></li>`;
        }).join('');
        return `<ul class="arm-subcheck-list">${rows}</ul>`;
    }

    const NOT_CHECKED_TEXT = 'Not checked yet: the pre-run checks run when you press Start.';
    const NOT_REACHED_TEXT = 'Not reached: the pre-run checks stop at the first check that fails.';
    let frozenAtText = ''; // "HH:MM" of the session the server holds, when it gave the time
    function hhmmLocal(iso) {
        const d = iso ? new Date(iso) : null;
        if(!d || Number.isNaN(d.getTime())) return '';
        const pad = n => String(n).padStart(2, '0');
        return `${pad(d.getHours())}:${pad(d.getMinutes())}`;
    }
    function restingRowText(stepDef) {
        if(checksInFlight) return stepDef.verb;
        if(lastAttemptSteps) return NOT_REACHED_TEXT;
        if(sessionFrozen) return frozenAtText ? `Passed when the pre-run checks last ran, at ${frozenAtText}` : 'Passed when the pre-run checks last ran';
        return NOT_CHECKED_TEXT;
    }

    function stepRowHtml(stepDef) {
        let info = stepStateFor(stepDef);
        if(checksInFlight) info = { state: 'running' };
        const toneClass = {
            'not-reached': 'arm-step--not-reached',
            running: 'arm-step--running',
            done: 'arm-step--done',
            failed: 'arm-step--failed',
            info: 'arm-step--info',
        }[info.state] || 'arm-step--not-reached';

        let bodyHtml = '';
        if(info.state === 'not-reached' || info.state === 'running') {
            bodyHtml = `<span class="arm-step-verb">${escapeHtmlLocal(restingRowText(stepDef))}</span>`;
        } else {
            bodyHtml = `<span class="arm-step-message">${escapeHtmlLocal(info.message || '')}</span>`;
        }
        bodyHtml += subCheckListHtml(stepDef.name, info);

        let recoveryHtml = '';
        if(info.state === 'failed') {
            const recovery = stepRecovery(stepDef.name, info.message);
            recoveryHtml = `<p class="arm-step-recovery">${escapeHtmlLocal(recovery.sentence)}</p>`;
            if(recovery.href) {
                recoveryHtml += `<a class="btn btn--level-secondary arm-step-goto" href="${escapeHtmlLocal(recovery.href)}">${escapeHtmlLocal(recovery.label)}</a>`;
            } else if(recovery.view) {
                recoveryHtml += `<button class="btn btn--level-secondary arm-step-goto" type="button" data-arm-goto-view="${escapeHtmlLocal(recovery.view)}" data-arm-goto-target="${escapeHtmlLocal(recovery.target)}">${escapeHtmlLocal(recovery.label)}</button>`;
            }
            // F5: no second Resume in the row; the recovery sentence points to the one above.
        }

        return `
            <li class="arm-step ${toneClass}" id="arm-step-${stepDef.name}" data-arm-step="${stepDef.name}">
                <div class="arm-step-row">
                    <span class="arm-step-icon" aria-hidden="true">${iconFor(info.state)}</span>
                    <span class="arm-step-name">${escapeHtmlLocal(stepDef.label)}</span>
                    ${bodyHtml}
                </div>
                ${recoveryHtml}
            </li>
        `;
    }

    function iconFor(state) {
        if(state === 'done') return '✓';
        if(state === 'failed') return '✗';
        if(state === 'running') return '…';
        if(state === 'info') return 'i';
        return '';
    }

    function bindClickOnce(el, tag, handler) {
        if(window.NoRedraw) window.NoRedraw.bindOnce(el, 'click', tag, handler);
        else el.addEventListener('click', handler);
    }

    function renderSteps() {
        const list = document.getElementById('armStepList');
        if(!list) return;
        list.innerHTML = ARM_STEPS.map(stepDef => stepRowHtml(stepDef)).join('');
        list.setAttribute('aria-busy', checksInFlight ? 'true' : 'false');
        list.classList.toggle('arm-step-list--running', checksInFlight);
        list.querySelectorAll('[data-arm-goto-view]').forEach(btn => bindClickOnce(btn, 'arm-goto', event => {
            const el = event.currentTarget;
            const view = el.dataset.armGotoView;
            const targetId = el.dataset.armGotoTarget;
            if(view && typeof switchView === 'function') switchView(view);
            const scrollTo = () => document.getElementById(targetId)?.scrollIntoView({behavior: 'smooth', block: 'start'});
            if(view) setTimeout(scrollTo, 0); else scrollTo();
        }));
    }

    // Firmware-identity notice (information only, never a gate). Mirrors
    // eeg/routes_arm.py's FIRMWARE_UNKNOWN_WARNING_MESSAGE.
    const FIRMWARE_UNKNOWN_TEXT = "WARNING: the board's firmware version could not be read and is recorded as UNKNOWN. The pre-run checks allow it. This will be written into the session evidence.";
    function firmwareNotice(firmware) {
        const fw = firmware || {};
        if(fw.status === 'defaulted_unknown') {
            return { level: 'warning', text: FIRMWARE_UNKNOWN_TEXT };
        }
        if(fw.status === 'established' && fw.identity) {
            return { level: 'quiet', text: `Board firmware: ${fw.identity} (established).` };
        }
        return { level: 'none', text: '' };
    }
    function applyFirmwareNotice(firmware) {
        const notice = firmwareNotice(firmware);
        const el = document.getElementById('armFirmwareNotice');
        if(el) {
            el.textContent = notice.text;
            el.classList.toggle('arm-firmware-notice--warning', notice.level === 'warning');
            el.classList.toggle('arm-firmware-notice--quiet', notice.level === 'quiet');
        }
        const tab = document.getElementById('armTabFirmwareWarning');
        if(tab) tab.hidden = notice.level !== 'warning';
    }
    window.__armFirmwareNotice = firmwareNotice;

    // Item 8: headset firmware identity from the record's headset_preparation
    // block. Display only -- never a gate.
    function headsetFirmwareLine(prep) {
        if(!prep || (prep.build_fingerprint === undefined && !prep.package_versions)) return '';
        const v = prep.package_versions || {};
        const part = (label, value) => value ? `${label} ${value}` : `${label} not read`;
        const fp = prep.build_fingerprint ? `build ${prep.build_fingerprint}` : 'build fingerprint not read';
        return `Headset firmware: ${fp}; ${part('SystemUX', v.systemux)}, ${part('VrShell', v.vrshell)}, ${part('Guardian', v.guardian)}.`;
    }
    function applyHeadsetFirmware(prep) {
        const text = headsetFirmwareLine(prep);
        if(!text) return;
        const el = document.getElementById('armHeadsetFirmware');
        if(el) el.textContent = text;
    }
    window.__headsetFirmwareLine = headsetFirmwareLine;

    // The one result line of the pre-run checks (a Resume's or a Start's answer).
    // Empty and hidden when there is nothing to say.
    function setResult(text) {
        const node = document.getElementById('preRunChecksResult');
        if(!node) return;
        node.textContent = text || '';
        node.hidden = !text;
    }

    // a paused campaign continues only through Resume (which runs every
    // pre-run check again). The campaign module (pre_run_campaign.js) tells us
    // the state.
    let campaignPaused = false;
    let campaignRunning = false;
    let campaignRearmBlocked = '';

    // Dead-ends item 11: while a campaign Run is running, this area
    // shows ONE plain line (Run, epoch or step, what happens next). The Run and step
    // words are the campaign bar's own (pre_run_campaign.js runPositionText / runStepText).
    function runningLineText(status, conductor) {
        const st = status || {};
        const shared = window.PreRunCampaign || {};
        const total = Number(st.run_count);
        const current = Number(st.current_run) || (Number(st.completed_runs) || 0) + 1;
        const run = (typeof shared.runPositionText === 'function' ? shared.runPositionText(st) : '') || 'a Run';
        const step = typeof shared.runStepText === 'function' ? shared.runStepText(conductor) : '';
        const state = String(st.state || '');
        let next;
        if (state === 'stopping' || state === 'stop_requested') next = 'Next: the campaign pauses once this Run has stopped.';
        else if (st.pause_after_pair_requested === true) {
            // "Pause after this pair" pauses when the pair's second Run ends.
            const pairEnd = Number(st.pause_after_pair_after_run) || (current % 2 === 0 ? current : current + 1);
            next = Number.isFinite(total) && total > 0 && pairEnd >= total
                ? 'Next: the campaign finishes when this pair ends.'
                : `Next: the campaign pauses when this pair ends (after Run ${pairEnd}).`;
        }
        else if (Number.isFinite(total) && total > 0 && current >= total) next = 'Next: the campaign finishes when this Run ends.';
        else next = `Next: Run ${current + 1} starts by itself when this Run ends (its pre-run checks run first). To pause when this pair ends, press "Pause after this pair" in the bar at the top of the page.`;
        return `The campaign is running: ${run}${step ? `, ${step}` : ''}. Nothing to press here. ${next}`;
    }

    // SH1: the ONE pause explanation, here at the single Resume: why it paused, what the board
    // does (D-163) and the next step. The campaign bar and the Start row only point here.
    function pausedNoteText(st, tvBlocked) {
        const done = Number(st.completed_runs);
        const total = Number(st.run_count);
        const progress = Number.isFinite(done) && Number.isFinite(total) && total > 0
            ? ` ${done} of ${total} Runs are complete and kept.` : '';
        const shared = window.PreRunCampaign || {};
        const explained = typeof shared.pauseExplanation === 'function' ? shared.pauseExplanation(st) : { reason: '', board: '' };
        const next = tvBlocked ? `${tvBlocked} End campaign ends it.` : campaignRearmBlocked
            ? `It cannot continue yet: ${campaignRearmBlocked}`
            : 'Press "Resume" to run every pre-run check again and continue, or end this campaign.';
        return [`The campaign is paused.${progress}`, explained.reason, explained.board, next].filter(Boolean).join(' ');
    }

    function renderCampaignControls(detail) {
        campaignPaused = !!(detail && detail.paused);
        campaignRunning = !campaignPaused && !!(detail && detail.running);
        campaignRearmBlocked = campaignPaused ? String((detail && detail.rearmBlocked) || '') : '';
        // pm224: TV mode off and a TV campaign paused: no Resume and no "start a new one";
        // End campaign (Campaign page) stays.
        const tvBlocked = campaignPaused ? String((detail && detail.tvBlocked) || '') : '';
        const resume = document.getElementById('armRearmResumeButton');
        const endNew = document.getElementById('armEndNewButton');
        const note = document.getElementById('armCampaignPausedNote');
        if(resume) {
            resume.hidden = !campaignPaused || !!tvBlocked;
            resume.disabled = !!campaignRearmBlocked || checksInFlight;
        }
        const endBlocked = campaignPaused && !!(detail && detail.endBlocked);
        // P9: also greyed out while an End press is being checked or sent (pre_run_campaign.js).
        // Option 1 F6: when End is blocked for Main the button is hidden, not greyed; the note below says why.
        if(endNew) { endNew.hidden = !campaignPaused || !!tvBlocked || endBlocked; endNew.disabled = endBlocked || !!(detail && detail.endInFlight); }
        const endNote = document.getElementById('armEndNotAvailableNote');
        if(endNote) endNote.hidden = !endBlocked;
        // While running, the line below is the only status line.
        if(campaignRunning) setResult('');
        if(note) {
            const st = (detail && detail.status) || {};
            note.hidden = !campaignPaused && !campaignRunning;
            const text = campaignRunning ? runningLineText(st, detail && detail.conductor)
                : campaignPaused ? pausedNoteText(st, tvBlocked) : '';
            if(note.textContent !== text) note.textContent = text;
        }
        renderSteps();
    }
    function pressRearmResume() {
        if(window.PreRunCampaign && typeof window.PreRunCampaign.rearmAndResume === 'function') {
            return window.PreRunCampaign.rearmAndResume();
        }
        return null;
    }
    function pressEndNew() {
        if(window.PreRunCampaign && typeof window.PreRunCampaign.endCampaign === 'function') {
            return window.PreRunCampaign.endCampaign({ startNew: true });
        }
        return null;
    }
    document.addEventListener('campaign-status-updated', event => renderCampaignControls(event.detail));

    // Shows the step results of a pre-run checks answer (an /api/arm body:
    // {state, attempts: [{attempt, steps}]}). Also used for a refused Start
    // (pre_run_campaign.js passes the 409 body's `pre_run_checks`).
    function renderChecksBody(body) {
        const attempts = body && Array.isArray(body.attempts) ? body.attempts : [];
        const attempt = attempts.length ? attempts[attempts.length - 1] : null;
        lastAttemptSteps = attempt && Array.isArray(attempt.steps) ? attempt.steps : null;
        renderSteps();
    }
    window.renderPreRunChecksResult = function renderPreRunChecksResult(body) {
        if(!body || typeof body !== 'object') return;
        renderChecksBody(body);
        reportChecks(body, 'Start');
    };

    // Hardware session 7: every outcome is also written to the page console
    // (pre_run_console.js): one line per check after a failure.
    // pm383: Resume is pressed on the Campaign page, so its lines go to that page's console.
    function consoleReport(entry) {
        if(window.PreRunConsole) window.PreRunConsole.report({ page: 'Campaign', consoleId: 'experimentLogConsole', ...entry });
    }

    function reportChecks(result, step, httpStatus) {
        if(result.state === 'armed') {
            consoleReport({ step, httpStatus, level: 'success', reason: 'Every pre-run check passed.' });
            return;
        }
        consoleReport({ step, httpStatus, reason: `The pre-run checks did not pass (state: ${result.state || 'unknown'}). Check results follow.` });
        ARM_STEPS.forEach((stepDef, index) => {
            const info = stepStateFor(stepDef);
            const label = `Pre-run check ${index + 1} of ${ARM_STEPS.length} · ${stepDef.label}`;
            if(info.state === 'done') {
                consoleReport({ step: label, level: 'info', reason: `passed — ${info.message || 'ok'}` });
            } else if(info.state === 'failed') {
                consoleReport({ step: label, level: 'error', reason: `FAILED — ${info.message || 'no reason given by the server'}` });
            } else if(info.state === 'info') {
                consoleReport({ step: label, level: 'warning', reason: `not evaluated — ${info.message || ''}` });
            } else {
                consoleReport({ step: label, level: 'info', reason: 'not reached (the checks stop at the first failure)' });
            }
        });
    }

    // Hardware session 8 (b1/b2): the checks are ONE long POST and the server
    // does not stream per-check progress. The page shows an honest running
    // state with elapsed time, keeps Resume disabled until the answer, and
    // afterwards says when it was pressed and how it ended.
    let runTimer = null;
    let runStartedMs = 0;
    function clockText(date) {
        const pad = n => String(n).padStart(2, '0');
        return `${pad(date.getHours())}:${pad(date.getMinutes())}:${pad(date.getSeconds())}`;
    }
    function setRunProgress(text) {
        const node = document.getElementById('armRunProgress');
        if(!node) return;
        node.textContent = text;
        node.hidden = !text;
    }
    function setLastAttempt(text) {
        const node = document.getElementById('armLastAttempt');
        if(!node) return;
        node.textContent = text;
        node.hidden = !text;
    }
    function startRunning(pressedAt) {
        runStartedMs = Date.now();
        const tick = () => {
            const secs = Math.round((Date.now() - runStartedMs) / 1000);
            setRunProgress(`Pre-run checks running… (about 10-20 s). ${secs} s so far. The eight checks run one after another on the computer; this page cannot see which one is running and shows every result when they finish. Do not close or reload the page.`);
        };
        tick();
        runTimer = setInterval(tick, 1000);
        const resume = document.getElementById('armRearmResumeButton');
        if(resume) { resume.disabled = true; resume.classList.add('loading'); }
        setResult('The pre-run checks are running. Please wait — Resume is disabled until they finish.');
        renderSteps();
        consoleReport({ step: 'Resume', level: 'info', reason: `Resume pressed at ${clockText(pressedAt)}; asking the server to run all eight pre-run checks (about 10-20 s).` });
    }
    function stopRunning(pressedAt, outcomeText) {
        if(runTimer) { clearInterval(runTimer); runTimer = null; }
        const secs = Math.round((Date.now() - runStartedMs) / 1000);
        setRunProgress('');
        setLastAttempt(`Last Resume: ${clockText(pressedAt)}, took ${secs} s — ${outcomeText}`);
        const resume = document.getElementById('armRearmResumeButton');
        if(resume) {
            resume.classList.remove('loading');
            resume.disabled = !!campaignRearmBlocked;
        }
        renderSteps();
        consoleReport({ step: 'Resume', level: 'info', reason: `Resume from ${clockText(pressedAt)} finished after ${secs} s — ${outcomeText}` });
    }

    // A2: what a Resume answered with 200 means, from the server's one `refusal` field (lane S,
    // eeg/routes_arm.py resume_refusal), falling back to campaign_resume / the failed step. A Resume
    // the campaign refused never reads "passed".
    function stepLabel(name) {
        const def = ARM_STEPS.find(s => s.name === name);
        return def ? def.label : '';
    }
    function resumeResultText(body) {
        const resume = body && body.campaign_resume;
        const refusal = body && body.refusal && body.refusal.refused === true ? body.refusal : null;
        if(refusal && refusal.reason_code === 'resume_refused_by_campaign' || (!refusal && resume && resume.resumed === false)) {
            const reason = String((refusal && refusal.reason) || (resume && resume.reason) || 'no reason was given').trim().replace(/\.$/, '');
            return { refused: true, campaignRefused: true, outcome: 'the checks ran, but the campaign did not resume.',
                result: `The campaign did not resume: ${reason}. It stays paused. Fix that, then press Resume.` };
        }
        if(refusal || body.state !== 'armed') {
            const label = stepLabel(refusal && refusal.failed_step);
            const reason = String((refusal && refusal.reason) || '').trim().replace(/\.$/, '');
            const head = `A pre-run check failed${label ? ` (${label})` : ''}`;
            return { refused: true, outcome: 'a pre-run check failed (see the list).',
                result: reason
                    ? `${head}: ${reason}. The campaign stays paused. Fix it (see the check below), then press Resume.`
                    : `${head}: see the failed check below. Fix it, then press Resume again.` };
        }
        return { refused: false, outcome: 'every pre-run check passed.',
            result: resume && resume.resumed === true ? 'Every pre-run check passed. The campaign continues.' : 'Every pre-run check passed.' };
    }

    async function postArm(endpoint, payload) {
        const opts = { method: 'POST' };
        if(payload !== undefined) {
            opts.headers = { 'Content-Type': 'application/json' };
            opts.body = JSON.stringify(payload);
        }
        const resp = await fetch(endpoint, opts);
        let body = {};
        try { body = await resp.json(); } catch(_err) { body = {}; }
        return { ok: resp.ok, status: resp.status, body };
    }

    // The Resume press (pre_run_campaign.js rearmAndResume asks first, then calls
    // this) POST /api/arm while the campaign is paused runs every pre-run check
    // and, when they pass, continues the campaign (eeg/routes_arm.py
    // _rearm_and_resume). The purpose is the one the SERVER holds.
    // E1 (pre_run_campaign.js): the bar hides "Release the board now" while a Resume press runs.
    function announceArmPress() {
        if(typeof window.CustomEvent === 'function') document.dispatchEvent(new window.CustomEvent('arm-press-changed', { detail: { inFlight: checksInFlight } }));
    }
    window.isArmPressInFlight = () => checksInFlight;
    async function pressArm() {
        if(checksInFlight) return;
        checksInFlight = true;
        announceArmPress();
        const pressedAt = new Date();
        let outcome = 'no result.';
        startRunning(pressedAt);
        try {
            const shared = window.PreRunSharedState;
            if(!shared) {
                setResult("The page couldn't read the purpose from the server. Reload the page and try again.");
                outcome = 'not sent: the page could not read the purpose from the server.';
                return;
            }
            const check = await shared.confirmPurposeUnchanged();
            if(!check.ok) {
                setResult(check.message);
                consoleReport({ step: 'Resume', reason: `Not sent — ${check.message}` });
                outcome = 'not sent (the purpose could not be confirmed).';
                return;
            }
            if(shared.gateComplete() !== true) {
                setResult(`${shared.gateReasonText()}. Resume stays disabled until the server reports Preparation complete.`);
                consoleReport({ step: 'Resume', reason: `Not sent — ${shared.gateReasonText()}` });
                outcome = 'not sent (Preparation is not complete).';
                return;
            }
            const { ok, status, body } = await postArm('/api/arm', { purpose: check.purpose });
            if(body && body.headset_preparation) applyHeadsetFirmware(body.headset_preparation);
            if(ok) {
                renderChecksBody(body);
                reportChecks(body, 'Resume', status);
                const text = resumeResultText(body);
                outcome = text.outcome;
                setResult(text.result);
                // A failed check is already logged check by check (reportChecks); a campaign refusal is not.
                if(text.campaignRefused) consoleReport({ step: 'Resume', httpStatus: status, reason: `Refused — ${text.result}` });
                const warned = Array.isArray(body.warnings)
                    && body.warnings.some(w => w && w.code === 'firmware_identity_unknown');
                if(warned) applyFirmwareNotice({ status: 'defaulted_unknown' });
                else window.refreshArmControl();
                return;
            }
            // Any refusal: the server's own text, verbatim (it already says what
            // happened and what to do).
            const errorText = String(body.error || 'The pre-run checks could not run.');
            consoleReport({ step: 'Resume', httpStatus: status, reason: `Refused — ${errorText}`, extra: [body.reason_code ? `reason code: ${body.reason_code}` : ''] });
            outcome = `refused by the server (HTTP ${status}).`;
            setResult(errorText);
        } catch(err) {
            consoleReport({ step: 'Resume', reason: `Could not reach the server (${err && err.message}).` });
            setResult("The page couldn't reach the server. Check your connection and try again.");
            outcome = 'the page could not reach the server.';
        } finally {
            checksInFlight = false;
            stopRunning(pressedAt, outcome);
            announceArmPress();
        }
    }

    // Used by pre_run_campaign.js (rearmAndResume). Identifier kept.
    window.pressArm = pressArm;

    // The warning recorded with the frozen session wins, even if the live
    // firmware later reads as established.
    function effectiveFirmware(status) {
        const stored = Array.isArray(status.warnings)
            && status.warnings.some(w => w && w.code === 'firmware_identity_unknown');
        if(status.armed && stored) return { status: 'defaulted_unknown', identity: 'UNKNOWN' };
        return status.firmware_identity;
    }

    // Poll path: firmware notice ONLY.
    window.refreshArmFirmwareNotice = async function refreshArmFirmwareNotice() {
        try {
            const resp = await fetch('/api/arm');
            const status = await resp.json();
            if(resp.ok) applyFirmwareNotice(effectiveFirmware(status));
        } catch(_err) { /* leave the current notice as is */ }
    };

    window.refreshArmControl = async function refreshArmControl() {
        try {
            const resp = await fetch('/api/arm');
            const status = await resp.json();
            if(!resp.ok) return;
            applyFirmwareNotice(effectiveFirmware(status));
            if(status.headset_preparation) applyHeadsetFirmware(status.headset_preparation);
            sessionFrozen = !!status.armed;
            frozenAtText = sessionFrozen ? hhmmLocal(status.manifest && status.manifest.frozen_at_utc) : '';
            renderSteps();
        } catch(_err) { /* the notice and rows stay as they are */ }
    };

    document.addEventListener('DOMContentLoaded', () => {
        renderSteps();
        // Keep the firmware notice live on every page (Campaign page and the top-nav Campaign tab).
        window.refreshArmControl();
        // Idle-polling gate: the notice is on every page, so only a hidden tab pauses it.
        if (window.VisiblePoll) window.VisiblePoll.start(() => window.refreshArmFirmwareNotice(), 15000);
        else setInterval(() => { window.refreshArmFirmwareNotice(); }, 15000);
        document.getElementById('armRearmResumeButton')?.addEventListener('click', pressRearmResume);
        document.getElementById('armEndNewButton')?.addEventListener('click', pressEndNew);
    });
})();
