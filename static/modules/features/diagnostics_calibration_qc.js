(function diagnosticsCalibrationQcModule() {
    'use strict';

    // Hardware session 4: "Record QC sample" -- a plain-English
    // button that runs the bounded live operational-QC sample capture on the
    // current REAL board, wired to eeg/routes_diagnostics_calibration_qc.py
    // (retired the former "Measure calibration" button). Results are
    // always recorded unapproved -- this panel never offers a way to
    // enter an acceptance range or approve a value (sprint rule 5: plain-
    // English progress and results, nothing invented beyond that).

    const projectLog = window.log;

    function log(message, level = 'info') {
        const target = document.getElementById('diagnosticsLogConsole');
        if (typeof projectLog === 'function') projectLog(message, level, target);
    }

    function setStatus(elementId, text) {
        const el = document.getElementById(elementId);
        if (el) el.textContent = text;
    }

    function showResult(payload, elementId = 'diagnosticsCalibrationQcResult') {
        const el = document.getElementById(elementId);
        if (!el) return;
        el.hidden = false;
        el.textContent = typeof payload === 'string' ? payload : JSON.stringify(payload, null, 2);
    }

    async function postJson(path, body) {
        const response = await fetch(path, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(body || {}),
        });
        let data = null;
        try {
            data = await response.json();
        } catch (_err) {
            data = null;
        }
        return { ok: response.ok, status: response.status, data };
    }

    const THRESHOLD_LABELS = {
        sync_anchors_min_count: { label: 'Sync anchors floor', unit: 'anchors', desc: 'Min matched sync anchors' },
        anchor_temporal_span_min_s: { label: 'Sync anchor span floor', unit: 's', desc: 'Min temporal span of anchors' },
        effective_sd_rate_min_hz: { label: 'Effective SD rate min', unit: 'Hz', desc: 'Sample rate floor (-1.0 Hz)' },
        effective_sd_rate_max_hz: { label: 'Effective SD rate max', unit: 'Hz', desc: 'Sample rate ceiling (+1.0 Hz)' },
        absolute_drift_max_ppm: { label: 'Live-stream loss ceiling', unit: 'ppm', desc: 'Most live-stream rows lost compared with the card, per million (not the board clock vs the computer)' },
        residual_rms_max_s: { label: 'Residual RMS ceiling', unit: 's', desc: 'RMS timing residual ceiling' },
        median_absolute_residual_max_s: { label: 'Median residual ceiling', unit: 's', desc: 'Median absolute residual ceiling' },
        p95_absolute_residual_max_s: { label: '95th percentile residual', unit: 's', desc: 'P95 absolute residual ceiling' },
        absolute_residual_max_s: { label: 'Worst-case residual max', unit: 's', desc: 'Absolute residual maximum' },
        changed_rate_boundary_timeout_max_s: { label: 'Changed-rate boundary timeout', unit: 's', desc: 'Longest permitted changed-refresh boundary: the longer of 15 s and the sitting\'s approved settling time plus 20 s. Formal Runs (Main and technical validation) enforce it, and the per-Run record carries the value used.' },
        same_rate_boundary_timeout_max_s: { label: 'Same-rate boundary timeout', unit: 's', desc: 'Longest permitted same-rate boundary: the longer of 8 s and the sitting\'s approved settling time plus 20 s. Formal Runs (Main and technical validation) enforce it, and the per-Run record carries the value used.' },
        adb_verification_timeout_max_s: { label: 'ADB verification timeout', unit: 's', desc: 'Timeout for headset verification, from the refresh command to the first matching read' },
        screenshot_timeout_max_s: { label: 'Screenshot capture timeout', unit: 's', desc: 'Timeout for visual verification (checked after the Run, on its record)' },
        marker_timestamp_readiness_timeout_max_s: { label: 'Marker timestamp timeout', unit: 's', desc: 'Timeout for marker readiness (checked after the Run, on its record)' },
        post_restoration_settling_interval_min_s: { label: 'Post-restoration settling min', unit: 's', desc: 'Minimum settling wait at each condition boundary, after the white screen is restored' },
    };

    const BOUNDARY_FLOOR_KEYS = new Set(['changed_rate_boundary_timeout_max_s', 'same_rate_boundary_timeout_max_s']);

    function esc(value) {
        return String(value ?? '').replace(/[&<>"']/g, char => ({
            '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;',
        })[char]);
    }

    function showThresholdResult(payload, elementId = 'preRunQcThresholdsResult', opts = {}) {
        const el = document.getElementById(elementId);
        if (!el) return;
        el.hidden = false;

        if (!payload || typeof payload !== 'object') {
            el.innerHTML = `
                <div style="margin-top: 8px;">
                    <div class="pre-run-sync-verdict" style="margin-bottom: 8px; padding: 6px 10px; background: rgba(239, 68, 68, 0.08); border-left: 3px solid var(--accent-rose, #ef4444); border-radius: 2px;">
                        <span class="badge badge--danger" style="color: var(--accent-rose, #ef4444); font-weight: 600;">Response incomplete — payload</span>
                    </div>
                </div>
            `;
            return;
        }

        if (payload.error) {
            let errorHtml = opts.summaryHtml || `<p class="pre-run-checklist-error-text"><strong>Refusal reason:</strong> ${esc(payload.error)}</p>`;
            if (payload.sync_verdict && typeof payload.sync_verdict === 'string') {
                errorHtml += `<div class="pre-run-sync-verdict" style="margin-bottom: 8px; padding: 6px 10px; background: rgba(239, 68, 68, 0.08); border-left: 3px solid var(--accent-rose, #ef4444); border-radius: 2px;">
                    <strong>Sync verdict:</strong> <span>${esc(payload.sync_verdict)}</span>
                </div>`;
            }
            if (payload.sample_path) {
                errorHtml += `<p style="font-size: 0.85rem; margin: 4px 0;"><strong>Evidence preserved:</strong> <code>${esc(payload.sample_path)}</code></p>`;
            }
            if (payload.derived_not_applied) {
                const derived = payload.derived_not_applied;
                let dRows = '';
                for (const [k, v] of Object.entries(derived)) {
                    dRows += `<tr><td style="padding: 4px 8px;">${esc(k)}</td><td style="padding: 4px 8px;">${esc(typeof v === 'object' ? JSON.stringify(v) : v)}</td><td style="padding: 4px 8px;">Derived from sample</td><td style="padding: 4px 8px;"><span class="badge badge--danger" style="color: var(--accent-rose, #ef4444);">Unapproved</span></td></tr>`;
                }
                errorHtml += `
                    <details open style="margin-top: 6px;">
                        <summary>Derived values not applied (inspection only)</summary>
                        <table class="pre-run-details-table" style="margin-top: 6px; width: 100%; font-size: 0.85rem; border-collapse: collapse;">
                            <thead><tr style="text-align: left; border-bottom: 1px solid var(--border-subtle);"><th style="padding: 4px 8px;">Metric</th><th style="padding: 4px 8px;">Recorded / Unapplied Value</th><th style="padding: 4px 8px;">Derived Limit</th><th style="padding: 4px 8px;">Approved Status</th></tr></thead>
                            <tbody>${dRows}</tbody>
                        </table>
                    </details>
                `;
            }
            errorHtml += `
                <details style="margin-top: 4px;" id="preRunQcRefusalDetails">
                    <summary>Details</summary>
                    <pre style="margin: 4px 0; font-size: 0.8rem; overflow-x: auto;">${esc(JSON.stringify(payload, null, 2))}</pre>
                </details>
            `;
            el.innerHTML = errorHtml;
            return;
        }

        const requiredChecks = [
            ['thresholds', Boolean(payload.thresholds && typeof payload.thresholds === 'object')],
            ['sync_verdict', Boolean(payload.sync_verdict && typeof payload.sync_verdict === 'object')],
            ['hardware_verified', Boolean(payload.sync_verdict && typeof payload.sync_verdict.hardware_verified === 'boolean')],
            ['drift_ppm', Boolean(payload.sync_verdict && payload.sync_verdict.drift_ppm && typeof payload.sync_verdict.drift_ppm === 'object')],
            ['anchor_count', Boolean(payload.sync_verdict && payload.sync_verdict.anchor_count && typeof payload.sync_verdict.anchor_count === 'object')],
            ['reason', Boolean(payload.sync_verdict && payload.sync_verdict.reason && typeof payload.sync_verdict.reason === 'object')],
            ['approval_state', typeof payload.approval_state === 'string' && payload.approval_state.trim() !== ''],
        ];

        for (const [fieldName, valid] of requiredChecks) {
            if (!valid) {
                el.innerHTML = `
                    <div style="margin-top: 8px;">
                        <div class="pre-run-sync-verdict" style="margin-bottom: 8px; padding: 6px 10px; background: rgba(239, 68, 68, 0.08); border-left: 3px solid var(--accent-rose, #ef4444); border-radius: 2px;">
                            <span class="badge badge--danger" style="color: var(--accent-rose, #ef4444); font-weight: 600;">Response incomplete — ${esc(fieldName)}</span>
                        </div>
                    </div>
                `;
                return;
            }
        }

        const thresholds = payload.thresholds;
        const keys = Object.keys(thresholds);
        const sv = payload.sync_verdict;
        const isHwVerified = sv.hardware_verified === true;
        const scaleLabel = (key) => (key === 'clock_check' ? 'clock check' : key);
        const reasons = Object.entries(sv.reason || {}).filter(([_, r]) => r != null && r !== '');

        let verdictLabel = '';
        let verdictBg = 'rgba(239, 68, 68, 0.08)';
        let verdictBorder = 'var(--accent-rose, #ef4444)';

        if (isHwVerified && reasons.length === 0) {
            verdictLabel = 'Hardware-verified';
            verdictBg = 'rgba(74, 222, 128, 0.08)';
            verdictBorder = 'var(--accent-mint, #4ade80)';
        } else if (isHwVerified && reasons.length > 0) {
            const reasonText = reasons.map(([scale, r]) => `${scaleLabel(scale)}: ${r}`).join('; ');
            verdictLabel = `Hardware-verified with exceptions: ${reasonText}`;
            verdictBg = 'rgba(251, 191, 36, 0.08)';
            verdictBorder = 'var(--accent-amber, #fbbf24)';
        } else {
            const reasonText = reasons.length ? `: ${reasons.map(([scale, r]) => `${scaleLabel(scale)}: ${r}`).join('; ')}` : '';
            verdictLabel = `Not verified${reasonText}`;
            verdictBg = 'rgba(239, 68, 68, 0.08)';
            verdictBorder = 'var(--accent-rose, #ef4444)';
        }

        const parts = [];
        if (sv.drift_ppm) {
            const driftParts = Object.entries(sv.drift_ppm).map(([scale, ppm]) => `${scaleLabel(scale)} drift ${ppm} ppm`);
            if (driftParts.length) parts.push(driftParts.join(', '));
        }
        if (sv.anchor_count) {
            const anchorParts = Object.entries(sv.anchor_count).map(([scale, count]) => `${scaleLabel(scale)} anchors ${count}`);
            if (anchorParts.length) parts.push(anchorParts.join(', '));
        }
        const syncVerdictDisplay = `${verdictLabel}${parts.length ? ` (${parts.join('; ')})` : ''}`;

        const evidencePath = payload.path || payload.sample_path || '';
        const evidenceDigest = payload.digest || payload.sample_digest || '';

        let rowsHtml = '';
        for (const key of keys) {
            const info = THRESHOLD_LABELS[key] || { label: key, unit: '—', desc: 'Operational QC limit' };
            const val = thresholds[key];
            let recordedVal = val != null ? `${esc(val)} ${esc(info.unit !== '—' ? info.unit : '')}`.trim() : '—';
            // Audit B m3 (2026-11-24): the two boundary limits are floors; a formal
            // Run enforces the longer of this and its approved settling time + 20 s
            // (eeg/acquisition/compact_boundary.py), so the number is not the limit itself.
            if(val != null && BOUNDARY_FLOOR_KEYS.has(key)) recordedVal += ' minimum; the Run uses the approved settling time + 20 s when that is longer';
            const derivedRule = esc(info.desc || 'Derived operational limit');
            const approvalStatus = `<span class="badge badge--neutral">${esc(payload.approval_state)}</span>`;
            rowsHtml += `<tr><td><strong>${esc(info.label)}</strong></td><td>${recordedVal}</td><td>${derivedRule}</td><td>${approvalStatus}</td></tr>`;
        }

        el.innerHTML = `
            <div style="margin-top: 8px;">
                <div class="pre-run-sync-verdict" style="margin-bottom: 8px; padding: 6px 10px; background: ${verdictBg}; border-left: 3px solid ${verdictBorder}; border-radius: 2px;">
                    <strong>Sync verdict:</strong> <span id="preRunQcSyncVerdict">${esc(syncVerdictDisplay)}</span>
                </div>
                <div class="pre-run-approval-verdict" style="margin-bottom: 8px; padding: 6px 10px; background: rgba(99, 102, 241, 0.08); border-left: 3px solid var(--accent-indigo, #818cf8); border-radius: 2px;">
                    <strong>Approval state:</strong> <span id="preRunQcApprovalState">${esc(payload.approval_state)}</span>. Review and sign on the <a href="/settings.html" style="color: var(--accent-indigo, #818cf8); text-decoration: underline;">Protocol page</a>.
                </div>
                ${evidencePath ? `<p style="font-size: 0.82rem; margin: 4px 0;" class="muted"><strong>Evidence record:</strong> <code>${esc(evidencePath)}</code> ${evidenceDigest ? `(sha256: ${esc(evidenceDigest.slice(0, 16))}…)` : ''}</p>` : ''}
                <details open style="margin-top: 6px;">
                    <summary>Operational-QC limits details (${keys.length} parameters: recorded / derived / approved)</summary>
                    <table class="pre-run-details-table" aria-label="Operational-QC Limits Table" style="margin-top: 6px; width: 100%; font-size: 0.85rem; border-collapse: collapse;">
                        <thead>
                            <tr style="text-align: left; border-bottom: 1px solid var(--border-subtle);">
                                <th style="padding: 4px 8px;">Parameter</th>
                                <th style="padding: 4px 8px;">Recorded Value</th>
                                <th style="padding: 4px 8px;">Derived Limit</th>
                                <th style="padding: 4px 8px;">Approval Status</th>
                            </tr>
                        </thead>
                        <tbody>${rowsHtml}</tbody>
                    </table>
                </details>
                <details style="margin-top: 4px;">
                    <summary>Technical details</summary>
                    <pre style="margin: 4px 0; font-size: 0.8rem; overflow-x: auto;">${esc(JSON.stringify(payload, null, 2))}</pre>
                </details>
            </div>
        `;
    }

    // this action moved to the Pre-run readiness
    // checklist (static/index.html, #preRunThresholdsCaptureCard) -- it
    // gates Arm step 8 for purpose=hardware_system_test, so it is a
    // readiness step, not a Diagnostics-only tool (unlike "Record QC
    // sample" above, which stays in Diagnostics and gates nothing). Its
    // duration input/status/result ids are therefore its own
    // (`preRunQcThresholdsDuration`/`Status`/`Result`), separate from the
    // Diagnostics-only "Record QC sample" row above -- the two no longer
    // share one duration field now that they live on different pages.
    // Hardware session 7: this action lives on Pre-run, so its outcome also
    // goes to the Pre-run page console (pre_run_console.js), not only to the
    // Diagnostics console the line above writes to.
    function preRunReport(entry) {
        if (window.PreRunConsole) window.PreRunConsole.report({ step: 'Quality-limits capture', ...entry });
    }


    // Operator feedback from the first real press: a refused
    // press must read as one or two plain sentences (what failed, what to do);
    // the whole server response stays available, collapsed under "Details".
    function firstSentences(text, maxLen) {
        const t = String(text || '').replace(/\s+/g, ' ').trim();
        if (t.length <= maxLen) return t;
        const cut = t.slice(0, maxLen);
        const stop = Math.max(cut.lastIndexOf('. '), cut.lastIndexOf('; '));
        return (stop > 40 ? cut.slice(0, stop + 1) : cut.replace(/\s+\S*$/, '') + '…');
    }

    function plainRefusalSummary(status, data, networkMessage) {
        if (networkMessage) {
            return `Could not reach the server (${firstSentences(networkMessage, 120)}). Nothing was recorded. Check the connection, then press the button again.`;
        }
        const d = (data && typeof data === 'object') ? data : {};
        const reason = typeof d.error === 'string' && d.error.trim() ? firstSentences(d.error, 260) : '';
        const contactPassed = d.contact_passed === true;
        const nChannels = d.channels_kohm && typeof d.channels_kohm === 'object' ? Object.keys(d.channels_kohm).length : 16;
        const lead = contactPassed ? `Contact check passed on all ${nChannels || 16} channels. ` : '';
        if (status >= 500) {
            return `${lead}The server hit an internal error${reason ? `: ${reason}` : '.'} Nothing was written. Press the button again. If it repeats, stop here and note the time; everything recorded so far is kept.`;
        }
        if (status === 422) {
            return `${lead}The request was not accepted${reason ? `: ${reason}` : '.'} Nothing was written. Reload the page and press the button again.`;
        }
        // A reason that already says to stop gets no "press the button again" after it.
        if (status !== 422 && status < 500 && /stop here and note the time/i.test(reason)) {
            const said = reason.replace(/\.?$/, '.');
            return contactPassed ? `${lead}Recording refused: ${said} No limits were written.` : `Refused: ${said} Nothing was recorded.`;
        }
        if (contactPassed) {
            return `${lead}Recording refused${reason ? `: ${reason}` : '.'} No limits were written. Press the button again.`;
        }
        if (reason) return `Refused: ${reason} Nothing was recorded. Fix what it names, then press the button again.`;
        return `The press was refused (HTTP ${status || 'unknown'}) and the server gave no reason. Nothing was recorded. Press the button again. If it repeats, stop here and note the time; everything recorded so far is kept.`;
    }

    function showQcRefusal(status, data, networkMessage) {
        const el = document.getElementById('preRunQcThresholdsResult');
        if (!el) return;
        const summary = plainRefusalSummary(status, data, networkMessage);
        const summaryHtml = `<p class="pre-run-checklist-error-text" id="preRunQcRefusalSummary"><strong>${esc(summary)}</strong></p>`;
        if (data && typeof data === 'object' && data.error) {
            showThresholdResult(data, 'preRunQcThresholdsResult', { summaryHtml });
            return;
        }
        el.hidden = false;
        const raw = networkMessage ? { network_error: networkMessage } : (data === null || data === undefined ? { http_status: status, body: null } : data);
        el.innerHTML = `${summaryHtml}<details style="margin-top: 4px;" id="preRunQcRefusalDetails"><summary>Details</summary><pre style="margin: 4px 0; font-size: 0.8rem; overflow-x: auto;">${esc(JSON.stringify(raw, null, 2))}</pre></details>`;
    }

    // one press does both parts on the server -- the
    // electrode-contact check (16 channels), then, only if every channel is
    // good, the fixed 30 s recording. The browser never sequences the two:
    // it presses once and then shows the server's shared operation state
    // (`quality_limits_operation`), so a reloaded page or a second browser
    // sees the same progress.
    const PRE_RUN_QC_POST = '/api/pre-run/hardware-system-test/qc-thresholds';
    const PRE_RUN_QC_PROGRESS = '/api/pre-run/hardware-system-test/qc-thresholds/progress';
    let lastOperation = null;
    let lastOperationAt = 0;
    let pollTimer = null;
    let tickTimer = null;
    const PASSED_LINE = 'Passed — limits recorded';

    function fmtClock(seconds) {
        const s = Math.max(0, Math.round(Number(seconds) || 0));
        return `${Math.floor(s / 60)}:${String(s % 60).padStart(2, '0')}`;
    }

    function failedChannelsText(reGel) {
        return (reGel || []).join('; ');
    }

    // Wording for a failed contact check. Electrode-caused failures keep the
    // electrode wording and the re-gel advice; channels the board could not be
    // read on (polluted or missing replies) are named as a board communication
    // fault and never come with re-gel advice. Never produces an empty name.
    function contactFailureText(failedChannels, reGel, boardFault, transport) {
        const fault = (boardFault || []).map(String);
        const faultSet = new Set(fault);
        let gel = (reGel || []).slice();
        if (!gel.length) {
            gel = (failedChannels || []).filter(c => !faultSet.has(String(c)))
                .map(c => `re-gel CH${String(c).replace(/^CH/i, '')}`);
        }
        const counts = transport && (Number(transport.polluted_replies) || Number(transport.retries))
            ? ` (${Number(transport.polluted_replies) || 0} polluted repl${Number(transport.polluted_replies) === 1 ? 'y' : 'ies'}, ${Number(transport.retries) || 0} retr${Number(transport.retries) === 1 ? 'y' : 'ies'})` : '';
        const parts = [];
        const advice = [];
        if (gel.length) {
            parts.push(`Contact failed: ${failedChannelsText(gel)}`);
            advice.push(`Re-gel the channel${gel.length === 1 ? '' : 's'} named`);
        }
        if (fault.length) {
            parts.push(`Board communication fault on ${fault.join(', ')} — the board's replies were polluted or missing${counts}, so ${fault.length === 1 ? 'that channel' : 'those channels'} could not be measured; this is not an electrode problem`);
            advice.push('do not re-gel for the board fault');
        }
        if (!parts.length) {
            parts.push('Contact check did not pass, but no channel was identified');
        }
        const head = parts.join('. ');
        const tail = advice.length ? `${advice.join('; ')}${advice.length > 1 ? '; then' : ', then'} press the button again` : 'press the button again';
        return { head, status: `${head}. Nothing recorded.`, tail: `${tail[0].toUpperCase()}${tail.slice(1)}.` };
    }

    // Also used by the Campaign page contact-value table (contact_value_table.js),
    // which passes `options`: id null (many lists on one page), columns, compare
    // and mark(name) -> { className, note } in place of the failed/fault flags.
    function renderContactValues(channels, failed, boardFault, options = {}) {
        const names = Object.keys(channels || {}).sort(options.compare);
        if (!names.length) return '';
        const bad = new Set(failed || []);
        const fault = new Set(boardFault || []);
        const cells = names.map(name => {
            const raw = channels[name];
            const kohm = raw && typeof raw === 'object' ? raw.kohm : raw;
            const text = (kohm === null || kohm === undefined || Number.isNaN(Number(kohm))) ? 'no value' : `${Number(kohm).toFixed(1)} kΩ`;
            const mark = options.mark ? options.mark(name) : {
                note: fault.has(name) ? 'board fault' : (bad.has(name) ? 're-gel' : ''),
                className: bad.has(name) ? 'pre-run-checklist-error-text' : '',
            };
            const flag = mark.note ? ` — ${mark.note}` : '';
            return `<li${mark.className ? ` class="${mark.className}"` : ''}><strong>${esc(name)}</strong>: ${esc(text)}${esc(flag)}</li>`;
        }).join('');
        const id = options.id === undefined ? 'preRunQcContactValues' : options.id;
        return `<ul class="pre-run-contact-values"${id ? ` id="${id}"` : ''} style="columns: ${options.columns || 4}; list-style: none; padding-left: 0; margin: 4px 0;">${cells}</ul>`;
    }

    function showContactFailure(failedChannels, reGel, channels, boardFault, transport) {
        const el = document.getElementById('preRunQcThresholdsResult');
        if (!el) return;
        el.hidden = false;
        const text = contactFailureText(failedChannels, reGel, boardFault, transport);
        const bad = [...(failedChannels || []), ...(boardFault || [])];
        // The live line beside the button already says what failed and that
        // nothing was recorded; this box adds only what to do and the values.
        el.innerHTML = `<p class="pre-run-checklist-error-text" id="preRunQcContactFailure">${esc(text.tail)}</p>${renderContactValues(channels, bad, boardFault)}`;
    }

    function progressLine(op) {
        const drift = (Date.now() - lastOperationAt) / 1000;
        const elapsed = (Number(op.elapsed_s) || 0) + drift;
        const eta = Math.max(0, (Number(op.eta_s) || 0) - drift);
        const eta_text = op.eta_s === null || op.eta_s === undefined ? '' : ` · about ${fmtClock(eta)} left`;
        if (op.stage === 'recording') {
            const rec = op.recording || {};
            const dur = rec.duration_s || 30;
            return `Step 2 of 2 — recording ${dur} s of data then a 2-minute clock check of the board link (the contact check passed) · elapsed ${fmtClock(elapsed)}${eta_text}`;
        }
        const c = op.contact || {};
        const done = Number(c.channels_done) || 0;
        const total = Number(c.channels_total) || 16;
        const now = Math.min(total, Number(c.channel) || done + 1);
        return `Step 1 of 2 — checking electrode contact, channel ${now} of ${total} · elapsed ${fmtClock(elapsed)}${eta_text}. The 30 s recording and the 2-minute clock check follow only if every channel is good.`;
    }

    // One live line beside the button (#preRunQcThresholdsStatus): progress
    // while a press runs, then that press's outcome. Nothing else repeats it.
    // The checklist module owns the step status (top right of step 3) and
    // learns whether a press is running from this event.
    let pressInFlight = false;
    let pressGeneration = 0; // a poll answer that began before the press ended or restarted is stale
    let outcomeShownFor = null;
    let sawRunning = false; // a press this page watched run needs no "Last press" prefix
    let lastRunningFlag = null;

    function announceRunning(running) {
        if (lastRunningFlag === running) return;
        lastRunningFlag = running;
        document.dispatchEvent(new CustomEvent('pre-run-quality-limits-running', { detail: { running } }));
        if (!running && typeof window.refreshPreRunValidation === 'function') window.refreshPreRunValidation();
    }

    function clearOutcome() {
        const result = document.getElementById('preRunQcThresholdsResult');
        if (result) { result.hidden = true; result.innerHTML = ''; }
        outcomeShownFor = null;
    }

    // The outcome of a press the server finished, read from the shared
    // operation state (`quality_limits_operation`), so a reloaded page or a
    // second browser shows the same words and box as the pressing browser.
    // A reloaded page did not see the press, so its line says whose outcome it is.
    function lastPressPrefix(op) {
        const when = op.finished_at ? new Date(op.finished_at) : null;
        if (!when || Number.isNaN(when.getTime())) return 'Last press: ';
        const hhmm = `${String(when.getHours()).padStart(2, '0')}:${String(when.getMinutes()).padStart(2, '0')}`;
        return `Last press (${hhmm}): `;
    }

    function renderFinishedOutcome(op) {
        if (pressInFlight || !op.state || op.state === 'idle') return;
        const key = op.operation_id || op.state;
        if (outcomeShownFor === key) return;
        outcomeShownFor = key;
        const prefix = sawRunning ? '' : lastPressPrefix(op);
        if (op.state === 'contact_failed' && op.contact) {
            const reGel = op.contact.re_gel || [];
            const fault = op.contact.board_fault_channels || [];
            setStatus('preRunQcThresholdsStatus', prefix + contactFailureText(op.contact.failed_channels, reGel, fault, op.contact.transport).status);
            showContactFailure(op.contact.failed_channels, reGel, op.contact.channels, fault, op.contact.transport);
        } else if (op.state === 'passed' && op.result) {
            setStatus('preRunQcThresholdsStatus', prefix + PASSED_LINE);
            showThresholdResult(op.result, 'preRunQcThresholdsResult');
        } else if (op.state === 'failed') {
            const body = (op.result && typeof op.result === 'object') ? op.result : { error: op.error || 'The quality-limits capture did not finish.' };
            setStatus('preRunQcThresholdsStatus', prefix + plainRefusalSummary(409, body, null));
            showQcRefusal(409, body, null);
        }
    }

    function renderOperation(op) {
        if (!op || typeof op !== 'object') return;
        lastOperation = op;
        lastOperationAt = Date.now();
        const button = document.getElementById('btnCaptureQcThresholds');
        const running = !!op.running;
        if (button) button.disabled = running || pressInFlight;
        announceRunning(running || pressInFlight);
        if (running) {
            sawRunning = true;
            setStatus('preRunQcThresholdsStatus', progressLine(op));
            startTicking();
            return;
        }
        stopTicking();
        renderFinishedOutcome(op);
    }

    function startTicking() {
        if (tickTimer) return;
        tickTimer = window.setInterval(() => {
            if (lastOperation && lastOperation.running) {
                setStatus('preRunQcThresholdsStatus', progressLine(lastOperation));
            }
        }, 1000);
    }

    function stopTicking() {
        if (tickTimer) { window.clearInterval(tickTimer); tickTimer = null; }
    }

    async function pollProgressOnce() {
        try {
            const generation = pressGeneration;
            const response = await fetch(PRE_RUN_QC_PROGRESS);
            if (!response.ok) return null;
            const op = await response.json();
            if (generation !== pressGeneration) return null;
            renderOperation(op);
            return op;
        } catch (_err) {
            return null;
        }
    }

    function startPolling() {
        if (pollTimer) return;
        const step = async () => {
            pollTimer = null;
            const op = await pollProgressOnce();
            if (op && op.running) pollTimer = window.setTimeout(step, 2000);
        };
        pollTimer = window.setTimeout(step, 1000);
    }

    async function handleCaptureQcThresholds() {
        // the recording length is a frozen configuration value (30 s)
        // shown as static text. the server also runs the contact check
        // first. No duration and no sample_path are sent (the route answers
        // 422 to a sample_path).
        const button = document.getElementById('btnCaptureQcThresholds');
        if (button) button.disabled = true;
        // A new press starts clean: the earlier outcome (text and box) goes now.
        pressInFlight = true;
        pressGeneration += 1;
        clearOutcome();
        announceRunning(true);
        setStatus('preRunQcThresholdsStatus', 'Starting: electrode contact check, then a 30 s recording and a 2-minute clock check...');
        log('Preparation: electrode contact check + quality-limits recording started (one operation, set by the server).');
        startPolling();
        let finishedOperationId = null;
        try {
            const { ok, status, data } = await postJson(PRE_RUN_QC_POST, {});
            if (!ok) {
                const reason = (data && data.error) || `HTTP ${status}`;
                const faultChannels = data && Array.isArray(data.board_fault_channels) ? data.board_fault_channels : [];
                if (status === 409 && data && ((Array.isArray(data.failed_channels) && data.failed_channels.length) || faultChannels.length)) {
                    const failedList = Array.isArray(data.failed_channels) ? data.failed_channels : [];
                    const reGel = Array.isArray(data.re_gel) ? data.re_gel : [];
                    const text = contactFailureText(failedList, reGel, faultChannels, data.transport);
                    setStatus('preRunQcThresholdsStatus', text.status);
                    log(`Preparation: contact check failed before recording -- ${text.head}`, 'error');
                    preRunReport({ httpStatus: status, reason: `${text.head}. Nothing was recorded.`, extra: [`values (kΩ): ${Object.entries(data.channels_kohm || {}).map(([k, v]) => `${k}=${v}`).join(', ')}`] });
                    showContactFailure(failedList, reGel, data.channels_kohm, faultChannels, data.transport);
                    return;
                }
                setStatus('preRunQcThresholdsStatus', plainRefusalSummary(status, data, null));
                log(`Preparation: operational-QC threshold capture refused -- ${reason}`, 'error');
                preRunReport({ httpStatus: status, reason: `Refused — ${reason}` });
                showQcRefusal(status, data, null);
                return;
            }
            setStatus('preRunQcThresholdsStatus', PASSED_LINE);
            if (data && data.operation_id) finishedOperationId = data.operation_id;
            log(`Preparation: operational-QC thresholds written to ${data.path}.`);
            preRunReport({ httpStatus: status, level: 'success', reason: `Contact check passed, limits recorded (${data.path}). Review and sign them on the Protocol page.` });
            showThresholdResult(data, 'preRunQcThresholdsResult');
            document.dispatchEvent(new CustomEvent('pre-run-thresholds-captured', {detail: data}));
        } catch (err) {
            setStatus('preRunQcThresholdsStatus', plainRefusalSummary(0, null, err.message));
            log(`Preparation: operational-QC threshold capture failed -- ${err.message}`, 'error');
            preRunReport({ reason: `Could not reach the server (${err.message}).` });
            showQcRefusal(0, null, err.message);
        } finally {
            stopTicking();
            pressInFlight = false;
            pressGeneration += 1;
            if (lastOperation) {
                lastOperation = { ...lastOperation, running: false };
                outcomeShownFor = finishedOperationId || lastOperation.operation_id || null;
            }
            if (button) button.disabled = false;
            announceRunning(false);
        }
    }

    // A reloaded page or a second browser: the shared validation status
    // carries the server's operation; show it and keep following it.
    document.addEventListener('pre-run-validation-rendered', event => {
        const op = event.detail && event.detail.quality_limits_operation;
        if (!op || typeof op !== 'object') return;
        renderOperation(op);
        if (op.running) startPolling();
    });

    function wire() {
        const captureButton = document.getElementById('btnCaptureQcThresholds');
        if (captureButton) captureButton.addEventListener('click', handleCaptureQcThresholds);
    }

    if (document.readyState === 'loading') {
        document.addEventListener('DOMContentLoaded', wire);
    } else {
        wire();
    }

    // Exposed for tests only -- this module otherwise self-mounts via the
    // DOM listeners above, the same convention every other feature module
    // in this directory uses.
    window.renderContactValues = renderContactValues;

    window.__diagnosticsCalibrationQc = {
        showThresholdResult,
        handleCaptureQcThresholds,
        renderOperation,
    };
})();
