// Protocol run status helpers shared by the dashboard and Node tests.

(function attachProtocolStatus(root, factory) {
    if (typeof module !== 'undefined' && module.exports) {
        module.exports = factory();
        return;
    }
    root.ProtocolStatus = factory();
})(typeof globalThis !== 'undefined' ? globalThis : this, function createProtocolStatusApi() {
    function htmlEscape(value) {
        return String(value ?? '').replace(/[&<>"']/g, char => ({
            '&': '&amp;',
            '<': '&lt;',
            '>': '&gt;',
            '"': '&quot;',
            "'": '&#39;',
        }[char]));
    }

    function numberOrNull(value) {
        const numeric = Number(value);
        return Number.isFinite(numeric) ? numeric : null;
    }

    function formatMs(value) {
        const numeric = numberOrNull(value);
        if (numeric === null) return '--';
        const sign = numeric > 0 ? '+' : '';
        return `${sign}${numeric.toFixed(Math.abs(numeric) >= 10 ? 1 : 2)} ms`;
    }

    function timingTone(level) {
        const normalized = String(level || 'PASS').toUpperCase();
        if (normalized === 'CRITICAL') return 'critical';
        if (normalized === 'WARN' || normalized === 'WARNING') return 'warning';
        return 'complete';
    }

    // Display only: how many intervals of this run so far were flagged. The
    // recorded level (overall_qc_level) is the worst of the whole run, so on its
    // own it reads as if the current step were at fault. Null when a summary has
    // no counts.
    function timingCountsSoFar(timing = {}) {
        const critical = numberOrNull(timing.critical_count);
        const warning = numberOrNull(timing.warning_count);
        if (critical === null || warning === null) return null;
        const sequence = String(timing.sequence_qc_level || '').toUpperCase() === 'WARN' ? 1 : 0;
        const text = `${critical} critical, ${warning} warning${warning === 1 ? '' : 's'}`
            + (sequence ? ', whole-sequence total over its limit' : '');
        return { critical, warning, sequence, text };
    }

    function timingIntervalLabel(interval = {}) {
        if (!interval || typeof interval !== 'object') return 'No interval';
        if (interval.interval_type === 'stimulus_epoch') {
            const index = numberOrNull(interval.sequence_index);
            const rate = numberOrNull(interval.rate_hz);
            return `Stim ${index === null ? '--' : index + 1}${rate === null ? '' : ` @ ${rate} Hz`}`;
        }
        if (interval.interval_type === 'refresh_stabilization') {
            const boundary = numberOrNull(interval.boundary_index);
            return `Refresh boundary ${boundary === null ? '--' : boundary}`;
        }
        return String(interval.interval_type || 'Interval').replace(/_/g, ' ');
    }

    function timingSummaryInput(conductor = {}, run = {}) {
        return conductor.timing_qc || run?.timing_qc || {};
    }

    // the timing QC levels a Run's own summary recorded (schema
    // h1_timing_qc_v2 or later). Nothing is filled in from the current code.
    // Operator text carries no decision number and no schema id.
    function timingSchemaVersion(schema) {
        const match = /^h1_timing_qc_v(\d+)$/.exec(String(schema || ''));
        return match ? Number(match[1]) : null;
    }

    function timingLevelsDetails(timing = {}) {
        const levels = timing.levels;
        const version = timingSchemaVersion(timing.schema);
        if (!levels || typeof levels !== 'object') {
            if (version !== null && version >= 2) {
                // A current record whose levels are not built yet (the Run is starting,
                // or it stopped before its levels were set).
                return ['Timing levels: not set yet for this Run'];
            }
            return ["Timing levels: this Run's timing record is older and does not list levels per interval type"];
        }
        // Rounded DOWN to 0.1 ms: the shown threshold never overstates the recorded one.
        const ms = value => {
            const number = numberOrNull(value);
            return number === null ? '--' : `${(Math.floor(number * 10 + 1e-9) / 10).toFixed(1)} ms`;
        };
        const lines = [];
        const settling = levels.refresh_stabilization || {};
        // numberOrNull(null) is 0, so an absent duration is tested for explicitly.
        const rawApproved = settling.approved_refresh_stabilization_s;
        const approved = rawApproved === null || rawApproved === undefined ? null : numberOrNull(rawApproved);
        if (approved !== null && approved > 0) {
            const pct = value => {
                const number = numberOrNull(value);
                return number === null ? '--' : `${Math.round(number * 100)}%`;
            };
            lines.push(
                `Settling levels: WARN above ${ms(settling.warning_threshold_ms)}, `
                + `CRITICAL above ${ms(settling.critical_threshold_ms)} `
                + `(${pct(settling.warning_fraction)} / ${pct(settling.critical_fraction)} of the approved ${approved.toFixed(3)} s settling time)`
            );
        } else {
            lines.push(
                `Settling levels: WARN above ${ms(settling.warning_threshold_ms)}, `
                + `CRITICAL above ${ms(settling.critical_threshold_ms)} (this Run has no approved settling time)`
            );
        }
        const epoch = levels.stimulus_epoch || {};
        lines.push(
            `Epoch and guard levels: WARN above ${ms(epoch.warning_threshold_ms)}, `
            + `CRITICAL above ${ms(epoch.critical_threshold_ms)}`
        );
        return lines;
    }

    function formatDuration(value) {
        const totalSeconds = numberOrNull(value);
        if (totalSeconds === null || totalSeconds < 0) return '--';
        const seconds = Math.floor(totalSeconds % 60);
        const minutes = Math.floor((totalSeconds / 60) % 60);
        const hours = Math.floor(totalSeconds / 3600);
        if (hours > 0) return `${hours}h ${String(minutes).padStart(2, '0')}m`;
        return `${minutes}m ${String(seconds).padStart(2, '0')}s`;
    }

    // SH6: the one elapsed-time wording ("45 s", "3 min 5 s"), shared by the Data page's SD scan
    // line and the Campaign page's card import progress.
    function elapsedWords(totalSeconds) {
        const seconds = Math.max(0, Math.round(Number(totalSeconds) || 0));
        return seconds >= 60 ? `${Math.floor(seconds / 60)} min ${seconds % 60} s` : `${seconds} s`;
    }

    function dateMs(value) {
        if (!value) return null;
        const ms = Date.parse(value);
        return Number.isFinite(ms) ? ms : null;
    }

    function formatClock(ms) {
        if (!Number.isFinite(ms)) return '--';
        try {
            return new Date(ms).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' });
        } catch (_err) {
            return '--';
        }
    }

    // The Run's planned time split into the part before the stimulus, the
    // stimulus itself and the close after it (seconds), from the server's
    // breakdown when it sends one. Display estimate only.
    const PRE_STIMULUS_SHARE = {
        baseline_s: 0.5,
        hardware_settle_s: 2 / 3,
        immersive_settle_allowance_s: 1,
        impedance_s: 0.5,
    };
    const STIMULUS_KEYS = [
        'timed_sequence_s',
        'initial_condition_preparation_minimum_s',
        'final_post_epoch_audit_allowance_s',
        'condition_onset_markers_s',
    ];
    const POST_STIMULUS_SHARE = {
        baseline_s: 0.5,
        hardware_settle_s: 1 / 3,
        impedance_s: 0.5,
        semantic_run_end_tail_s: 1,
    };

    function plannedDurationParts(conductor = {}, run = {}, timing = {}) {
        const operational = numberOrNull(conductor.estimated_total_duration_s);
        const breakdown = conductor.estimated_duration_breakdown;
        if (operational !== null && breakdown && typeof breakdown === 'object') {
            const parts = { preS: 0, stimulusS: 0, postS: 0 };
            Object.entries(breakdown).forEach(([key, raw]) => {
                const seconds = numberOrNull(raw);
                if (seconds === null) return;
                if (STIMULUS_KEYS.includes(key)) {
                    parts.stimulusS += seconds;
                    return;
                }
                const pre = PRE_STIMULUS_SHARE[key];
                const post = POST_STIMULUS_SHARE[key];
                if (pre === undefined && post === undefined) {
                    parts.preS += seconds;
                    return;
                }
                parts.preS += seconds * (pre || 0);
                parts.postS += seconds * (post || 0);
            });
            return { ...parts, totalS: parts.preS + parts.stimulusS + parts.postS };
        }
        if (operational !== null) {
            return { preS: 0, stimulusS: operational, postS: 0, totalS: operational };
        }
        const configured = numberOrNull(run?.config?.estimated_protocol_duration_s)
            || numberOrNull(run?.config?.estimated_duration_s)
            || numberOrNull(timing.planned_timed_sequence_duration_s);
        if (configured === null) return null;
        const baselineS = 120;
        const headsetSettleS = 12;
        const impedanceS = numberOrNull(conductor.estimated_impedance_duration_s)
            || numberOrNull(run?.config?.estimated_impedance_duration_s)
            || 0;
        const preS = baselineS / 2 + headsetSettleS + impedanceS / 2;
        const postS = baselineS / 2 + impedanceS / 2;
        return { preS, stimulusS: configured, postS, totalS: preS + configured + postS };
    }

    function estimatedTotalDurationS(conductor = {}, run = {}, timing = {}) {
        const parts = plannedDurationParts(conductor, run, timing);
        return parts ? parts.totalS : null;
    }

    const STIMULUS_PHASES = [
        'preparing_block', 'waiting_vr_ack', 'condition_running', 'inter_epoch_stabilization',
        'filter_isolation_guard', 'filter_isolation_guard_complete', 'block_complete',
    ];
    const POST_PHASES = [
        'stimulus_sequence_complete', 'closing_sd', 'finalizing_sd', 'cleanup_restore_timeout', 'complete',
    ];

    // Which part of the Run a conductor phase belongs to: 'pre', 'stimulus' or 'post'.
    function runPhaseGroup(phase, currentIndex = null) {
        const normalized = String(phase || '');
        if (POST_PHASES.includes(normalized) || normalized === 'post' || /(^|_)post(_|$)/.test(normalized)) return 'post';
        if (STIMULUS_PHASES.includes(normalized)) return 'stimulus';
        if (numberOrNull(currentIndex) !== null && normalized !== 'pre' && !/(^|_)pre(_|$)/.test(normalized)
            && !normalized.startsWith('enter_immersive') && normalized !== 'starting') return 'stimulus';
        return 'pre';
    }

    // What this page has seen of the Run's progress: when each condition was
    // first seen, and when the close after the stimulus began. Kept per page;
    // a new Run (or a reload) starts it again.
    function createRunProgressMemory() {
        return { runId: null, blocks: new Map(), postSeenMs: null };
    }

    function noteRunProgress(memory, { runId, phase, index, nowMs } = {}) {
        if (!memory) return memory;
        const id = runId || null;
        if (id !== memory.runId) {
            memory.runId = id;
            memory.blocks = new Map();
            memory.postSeenMs = null;
        }
        const group = runPhaseGroup(phase, index);
        const blockIndex = numberOrNull(index);
        if (group === 'stimulus' && blockIndex !== null && !memory.blocks.has(blockIndex)) {
            memory.blocks.set(blockIndex, nowMs);
        }
        if (group === 'post' && memory.postSeenMs === null) memory.postSeenMs = nowMs;
        return memory;
    }

    function resetRunProgress(memory) {
        if (!memory) return memory;
        memory.runId = null;
        memory.blocks = new Map();
        memory.postSeenMs = null;
        return memory;
    }

    // realign D1/G3: the attempt a status belongs to. Main's run_id (run_NNN) is the same for
    // every attempt, so the run_id alone cannot tell a repeat from the Run it repeats. The attempt
    // key comes from the Run's own plan (config.phase7a1_attempt); a Run without one is told
    // apart by its start time. Null when no Run is active.
    function attemptPart(activeRun) {
        const attempt = activeRun?.config?.phase7a1_attempt;
        const key = attempt && typeof attempt === 'object' ? (attempt.attempt_key || attempt.attempt_id) : null;
        return String(key || activeRun?.started_at || '');
    }

    function runAttemptKey(rawStatus) {
        const activeRun = activeStatusInput(rawStatus || {}).active_run || null;
        if (!activeRun || !activeRun.run_id) return null;
        return `${activeRun.run_id}|${attemptPart(activeRun)}`;
    }

    // observe(status) is true once for each new attempt. The Run ending is not a new attempt, and a
    // payload for the same run_id that lacks the attempt fields never counts as one (no reset
    // mid-Run because one message was shorter than another).
    function createRunAttemptTracker() {
        let runId = null;
        let part = null;
        return {
            observe(rawStatus) {
                const activeRun = activeStatusInput(rawStatus || {}).active_run || null;
                if (!activeRun || !activeRun.run_id) return false;
                const nextId = String(activeRun.run_id);
                const nextPart = attemptPart(activeRun);
                if (nextId === runId && (nextPart === part || !nextPart || !part)) {
                    if (nextPart) part = nextPart;
                    return false;
                }
                runId = nextId;
                part = nextPart || null;
                return true;
            },
            current() { return runId === null ? null : `${runId}|${part || ''}`; },
        };
    }

    // The epoch grid's marks. Only the active Run's own order is shown with marks; with no active
    // Run the grid shows the allocation preview (another Run's order) and nothing is marked
    // complete. A last_completed_run left in the status never marks an active attempt complete.
    function runProgressMarks(rawStatus, plannedCount = 0) {
        const status = activeStatusInput(rawStatus || {});
        const conductor = status.conductor || {};
        const activeRun = status.active_run || null;
        if (!activeRun) return { activeIndex: null, completedThrough: -1 };
        const planned = numberOrNull(conductor.planned_blocks)
            || numberOrNull(activeRun.config?.aliasing_sequence?.epoch_count)
            || numberOrNull(plannedCount) || 0;
        const currentIndex = numberOrNull(conductor.current_block?.index);
        const phase = String(conductor.phase || status.phase || '');
        const finished = activeRun.status === 'post_impedance_required'
            || ['awaiting_post_impedance', 'post_impedance_running', 'post_impedance_failed', 'complete'].includes(phase);
        if (finished && planned) return { activeIndex: null, completedThrough: planned - 1 };
        if (currentIndex === null) return { activeIndex: null, completedThrough: -1 };
        if (['condition_running', 'preparing_block', 'waiting_vr_ack'].includes(phase)) {
            return { activeIndex: currentIndex, completedThrough: currentIndex - 1 };
        }
        return { activeIndex: null, completedThrough: currentIndex };
    }

    // The automatic contact scan sends one impedance_progress per channel and no "scan started"
    // message. Channels do not arrive in number order (eeg/impedance.py measure_all sends skipped
    // railed channels first and not-measured ones last), so a new scan is: a channel already seen
    // in this scan, a change of phase (pre to post, or a manual scan to an automatic one), or a
    // count that is already full. A new scan expects 16; a manual single-channel scan expects 1.
    function impedanceScanCount(state, channel, phase) {
        const ch = numberOrNull(channel);
        const scanPhase = phase ? String(phase) : null;
        const prev = state || { completed: 0, expected: 16 };
        const expected = numberOrNull(prev.expected) || 16;
        const done = numberOrNull(prev.completed) || 0;
        const seen = Array.isArray(prev.seen) ? prev.seen : [];
        if (ch === null) return { ...prev, restarted: false };
        const restarted = !state || seen.includes(ch) || done >= expected || scanPhase !== (prev.phase || null);
        return {
            completed: restarted ? 1 : done + 1,
            expected: restarted ? 16 : expected,
            seen: restarted ? [ch] : [...seen, ch],
            phase: scanPhase,
            restarted,
        };
    }

    function measuredSecondsPerCondition(memory) {
        if (!memory || !memory.blocks || memory.blocks.size < 2) return null;
        const indices = [...memory.blocks.keys()].sort((a, b) => a - b);
        const first = indices[0];
        const last = indices[indices.length - 1];
        if (last <= first) return null;
        const seconds = (memory.blocks.get(last) - memory.blocks.get(first)) / 1000;
        return seconds > 0 ? seconds / (last - first) : null;
    }

    // Elapsed, remaining, projected total and ETA for the active Run. The
    // remaining time is built from what is still to come (stimulus at the
    // pace measured so far when there is one, then the close), so the total
    // is never below the elapsed time and the ETA is never in the past.
    // The post-flight contact scan (about 4 min 17 s) plus its close (about 10 s) is not in the
    // conductor's duration breakdown; the estimate adds it so the ETA is the end of the whole Run.
    const POST_SCAN_S = 277;

    function projectRunTiming({ conductor = {}, run = {}, timing = {}, nowMs = Date.now(), progress = null } = {}) {
        const startMs = dateMs(run?.started_at || conductor.started_at || conductor.run_started_at);
        const rawParts = plannedDurationParts(conductor, run, timing);
        if (startMs === null || rawParts === null) return null;
        const parts = { ...rawParts, postS: rawParts.postS + POST_SCAN_S };
        const elapsedS = Math.max(0, (nowMs - startMs) / 1000);
        const phase = conductor.phase || 'idle';
        const currentIndex = numberOrNull(conductor.current_block?.index);
        const group = runPhaseGroup(phase, currentIndex);
        const planned = numberOrNull(conductor.planned_blocks) || numberOrNull(run?.planned_blocks) || 0;
        const memory = progress && progress.runId === (run?.run_id || null) ? progress : null;
        let remainingS;
        let basis = 'plan';
        if (group === 'post') {
            const sinceCloseS = memory && memory.postSeenMs !== null ? (nowMs - memory.postSeenMs) / 1000 : 0;
            remainingS = Math.max(0, parts.postS - sinceCloseS);
        } else if (group === 'stimulus' && planned > 0 && currentIndex !== null) {
            const measured = measuredSecondsPerCondition(memory);
            const pace = measured !== null ? measured : parts.stimulusS / planned;
            if (measured !== null) basis = 'measured';
            const currentSeenMs = memory ? memory.blocks.get(currentIndex) : undefined;
            const inCurrentS = Number.isFinite(currentSeenMs) ? (nowMs - currentSeenMs) / 1000 : 0;
            const conditionsLeft = Math.max(0, planned - currentIndex);
            remainingS = Math.max(0, conditionsLeft * pace - inCurrentS) + parts.postS;
        } else {
            remainingS = Math.max(0, parts.preS - elapsedS) + parts.stimulusS + parts.postS;
        }
        return {
            elapsedS,
            remainingS,
            totalS: elapsedS + remainingS,
            etaMs: nowMs + remainingS * 1000,
            basis,
        };
    }

    function elapsedEtaText(projection) {
        if (!projection) return null;
        return `${formatDuration(projection.elapsedS)} / ${formatDuration(projection.totalS)} ETA ${formatClock(projection.etaMs)}`;
    }

    const pageRunProgress = createRunProgressMemory();

    const RECOVERY_ABORT_TEXT = 'The Run was aborted at its end. Board configuration recovery was required, so the end-of-Run steps could not finish. '
        + 'Switch EEG Off, switch the board off and on, set EEG back to Real, then continue from the campaign page.';

    // The plain cause and next step for an abort; the internal text is kept as `raw` for a details fold.
    function plainAbortMessage(reason) {
        const raw = String(reason == null || reason === '' ? 'unknown reason' : reason);
        if (/requires current-generation marker-mode authority|board configuration recovery was required/i.test(raw)) {
            return { plain: RECOVERY_ABORT_TEXT, raw, known: true };
        }
        return {
            plain: 'The Run was aborted. It did not finish, so nothing from it is accepted. Check the campaign panel on the Campaign page. If the cause is not clear there: Stop here and note the time; everything recorded so far is kept.',
            raw,
            known: false,
        };
    }

    function abortLogHtml(reason) {
        const esc = value => String(value).replace(/[&<>"']/g, ch => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' })[ch]);
        const out = plainAbortMessage(reason);
        return `${esc(out.plain)} <details><summary>details</summary>${esc(out.raw)}</details>`;
    }

    function phaseLabel(phase) {
        const normalized = String(phase || 'idle');
        const labels = {
            disable_screen_timeout_for_experiment: 'Keeping headset awake',
            vr_sleep_pre: 'Putting headset to sleep',
            vr_sleep_pre_settle: 'Sleep settle',
            baseline_pre_running: 'Pre baseline recording',
            baseline_pre_complete: 'Pre baseline complete',
            vr_wake_pre_impedance: 'Waking headset',
            vr_wake_pre_impedance_settle: 'Wake settle',
            pre_impedance_running: 'Pre-flight impedance',
            pre_impedance_complete: 'Pre-flight impedance complete',
            enter_immersive: 'Entering immersive VR',
            enter_immersive_attempt_1: 'Immersive entry — attempt 1',
            enter_immersive_attempt_2: 'Immersive entry — attempt 2',
            enter_immersive_attempt_3: 'Immersive entry — attempt 3',
            enter_immersive_probe_settle_1: 'Immersive probe settle 1',
            enter_immersive_probe_settle_2: 'Immersive probe settle 2',
            enter_immersive_probe_settle_3: 'Immersive probe settle 3',
            enter_immersive_settle: 'Immersive render settle',
            enter_immersive_settle_unconfirmed: 'Immersive settle (unconfirmed)',
            enter_immersive_confirmed: 'Immersive VR confirmed',
            enter_immersive_unconfirmed: 'Immersive VR UNCONFIRMED',
            preparing_block: 'Preparing stimulus',
            waiting_vr_ack: 'Waiting for VR acknowledgement',
            condition_running: 'Stimulus running',
            inter_epoch_stabilization: 'Refresh stabilization',
            stimulus_sequence_complete: 'Stimulus sweep complete',
            awaiting_post_impedance: 'Awaiting post-flight impedance',
            post_impedance_running: 'Post-flight impedance',
            post_impedance_complete: 'Post-flight impedance complete',
            vr_sleep_post: 'Putting headset to sleep',
            vr_sleep_post_settle: 'Sleep settle',
            baseline_post_running: 'Post baseline recording',
            baseline_post_complete: 'Post baseline complete',
            cleanup_restore_timeout: 'Restoring headset timeout',
            complete: 'Run complete',
            idle: 'Idle',
        };
        return labels[normalized] || normalized.replace(/_/g, ' ');
    }

    function phaseTone(phase, activeRun) {
        const normalized = String(phase || 'idle');
        if (['complete', 'baseline_post_complete'].includes(normalized)) return 'complete';
        if (normalized.includes('failed') || normalized.includes('abort')) return 'critical';
        if (normalized.includes('unconfirmed')) return 'warning';
        if (normalized.includes('awaiting') || normalized.includes('required')) return 'warning';
        return activeRun ? 'active' : 'idle';
    }

    function preflightStatus(run, activeRun, lastCompletedRun, operatorGate = {}) {
        if (!run) return { value: 'idle', tone: 'idle' };

        const gatePhase = String(operatorGate.phase || '').toLowerCase();
        const preflight = run.preflight_impedance || {};
        const complete = preflight.complete === true || preflight.status === 'complete';

        if (activeRun && run.impedance_check_running && gatePhase.startsWith('preflight')) {
            return { value: 'running', tone: 'active' };
        }
        if (activeRun && operatorGate.active && gatePhase === 'preflight_impedance_failed') {
            return { value: 'needs review', tone: 'warning' };
        }
        if (complete || lastCompletedRun) {
            return { value: 'complete', tone: 'complete' };
        }
        if (activeRun && operatorGate.active && gatePhase.startsWith('preflight')) {
            return { value: 'required', tone: 'warning' };
        }
        if (activeRun) {
            return { value: 'pending', tone: 'pending' };
        }
        return { value: 'idle', tone: 'idle' };
    }

    function effectiveSdStatus(run = {}) {
        return run.sd_card?.transfer_status?.status
            || run.sd_card?.transfer
            || run.sd_ingest?.status
            || run.sd_card?.status
            || null;
    }

    function sdHandoffStatus(run, activeRun, lastCompletedRun) {
        if (!run) return { value: 'idle', tone: 'idle' };
        const status = String(effectiveSdStatus(run) || '').toLowerCase();
        const provenance = String(run.sd_card?.transfer_status?.provenance || run.sd_card?.provenance || '').toLowerCase();
        const emulated = Boolean(run.sd_card?.transfer_status?.emulated || run.sd_card?.emulated || provenance.includes('emulator'));
        if (['complete', 'attached', 'converted', 'marked'].includes(status)) {
            return { value: emulated ? 'emulator SD staged' : 'SD attached', tone: 'complete' };
        }
        if (status === 'manual_upload_required' || status === 'missing') {
            return { value: 'copy SD to dropzone', tone: 'warning' };
        }
        if (['queued', 'running', 'started'].includes(status)) {
            return { value: activeRun ? 'recording' : 'finalizing handoff', tone: activeRun ? 'active' : 'pending' };
        }
        if (activeRun) return { value: 'recording', tone: 'active' };
        if (lastCompletedRun) return { value: 'copy SD to dropzone', tone: 'warning' };
        return { value: status || 'pending', tone: 'pending' };
    }

    function analysisReadinessStatus(run, lastCompletedRun, sdHandoff) {
        if (!run) return { value: 'idle', tone: 'idle' };
        if (run.analysis_ready === true || (lastCompletedRun && sdHandoff.tone === 'complete')) {
            return { value: 'ready to extract', tone: 'complete' };
        }
        if (sdHandoff.tone === 'warning') {
            return { value: 'waiting for SD', tone: 'warning' };
        }
        if (sdHandoff.value === 'finalizing handoff') {
            return { value: 'handoff finalizing', tone: 'pending' };
        }
        return { value: 'recording', tone: 'active' };
    }

    function activeStatusInput(status = {}) {
        if (status.protocol && typeof status.protocol === 'object') {
            return {
                ...status.protocol,
                conductor: status.conductor,
                operator_gate: status.operator_gate,
                last_completed_run: status.last_completed_run || status.conductor?.last_completed_run,
            };
        }
        return status;
    }

    function currentStepRateHz(status, conductor) {
        const direct = numberOrNull(conductor?.current_block?.rate_hz);
        if (direct !== null && direct > 0) return direct;
        const index = numberOrNull(conductor?.current_block?.index);
        if (index === null) return null;
        const hz = selectProgressSequence(status, [])[index];
        return Number.isFinite(hz) && hz > 0 ? hz : null;
    }

    function hzList(list) {
        return Array.isArray(list)
            ? list.map(v => Number(v)).filter(v => Number.isFinite(v))
            : [];
    }

    // The Hz order of the Run that is running, from its own plan in the status
    // (active_run.config). While a Run is active this is the only order shown:
    // never the Main experiment's current allocation (another Run's order). With
    // no active Run, the fallback (the Main allocation preview) is kept.
    function selectProgressSequence(rawStatus, fallback = []) {
        const activeRun = activeStatusInput(rawStatus || {}).active_run || null;
        if (!activeRun) return hzList(fallback);
        const config = activeRun.config || {};
        const own = hzList(config.aliasing_sequence?.sequence);
        if (own.length) return own;
        return hzList(config.presentation_order_rates);
    }

    function buildProtocolStatusModel(rawStatus = {}, options = {}) {
        const nowMs = Number.isFinite(options.nowMs) ? options.nowMs : Date.now();
        const progress = options.progress || pageRunProgress;
        const status = activeStatusInput(rawStatus);
        const conductor = status.conductor || {};
        const operatorGate = status.operator_gate || {};
        const activeRun = status.active_run || null;
        // realign G3: a last_completed_run left in the status never describes an active attempt.
        const lastCompletedRun = activeRun ? null : (status.last_completed_run || conductor.last_completed_run || null);
        const run = activeRun || lastCompletedRun || null;
        const phase = conductor.phase || status.phase || 'idle';
        const timing = timingSummaryInput(conductor, run);
        const timingLevel = String(timing.overall_qc_level || timing.status || 'PASS').toUpperCase();
        const currentTiming = timing.current_interval || null;
        const hasTiming = Boolean(
            timing.interval_count
            || currentTiming
            || timing.worst_interval
            || timing.planned_timed_sequence_duration_s
        );
        const planned = numberOrNull(conductor.planned_blocks)
            || numberOrNull(run?.planned_blocks)
            || numberOrNull(run?.config?.aliasing_sequence?.epoch_count)
            || numberOrNull(run?.config?.planned_block_count)
            || 0;
        const timingCounts = hasTiming ? timingCountsSoFar(timing) : null;
        const timingFlagged = Boolean(timingCounts && (timingCounts.critical || timingCounts.warning || timingCounts.sequence));
        const timingText = timingFlagged
            ? `Run so far: ${timingCounts.text}`
            : (timingLevel === 'WARNING' ? 'WARN' : timingLevel);
        const currentIndex = numberOrNull(conductor.current_block?.index);
        const postRequired = activeRun?.status === 'post_impedance_required';
        const stimulusFinished = Boolean(
            conductor.stimulus_complete === true
            || lastCompletedRun
            || postRequired
            || ['awaiting_post_impedance', 'post_impedance_running', 'post_impedance_failed', 'complete'].includes(phase)
        );
        const conditionsDone = numberOrNull(conductor.conditions_completed);
        const completedBlocks = stimulusFinished && planned
            ? planned
            : (phase === 'aborted' && conditionsDone !== null
                ? conditionsDone
                : Math.max(0, currentIndex === null ? 0 : currentIndex + 1));
        const sdHandoff = sdHandoffStatus(run, activeRun, lastCompletedRun);
        const analysisReadiness = analysisReadinessStatus(run, lastCompletedRun, sdHandoff);
        // Freeze the live elapsed clock once the run reaches a terminal phase.
        // Otherwise an aborted/complete run kept ticking "Elapsed / --:--" because
        // the label recomputes from Date.now on every 1s re-render.
        const terminalPhase = ['aborted', 'complete'].includes(String(phase || ''));
        if (activeRun && !terminalPhase) {
            noteRunProgress(progress, { runId: run?.run_id, phase, index: currentIndex, nowMs });
        }
        const projection = (activeRun && !terminalPhase)
            ? projectRunTiming({ conductor: { ...conductor, phase }, run, timing, nowMs, progress })
            : null;
        const elapsedEta = elapsedEtaText(projection);
        const title = activeRun
            ? (postRequired ? 'Stimulus complete, post-flight impedance required' : 'Protocol run active')
            : lastCompletedRun
                ? 'Last run completed'
                : (phase && phase !== 'idle' ? `Conductor: ${phase}` : 'No active protocol run');
        const subtitle = run?.run_id || 'No protocol run selected';
        const badge = activeRun
            ? (postRequired ? 'Action required' : 'Active')
            : lastCompletedRun
                ? 'Run closed'
                : 'Idle';
        const badgeTone = activeRun
            ? (postRequired ? 'warning' : 'active')
            : lastCompletedRun
                ? 'complete'
                : 'idle';
        const preflight = preflightStatus(run, activeRun, lastCompletedRun, operatorGate);

        const rows = [
            { label: 'Current step', value: phaseLabel(phase), tone: phaseTone(phase, activeRun) },
            ...(elapsedEta ? [{ label: 'Elapsed / ETA', value: elapsedEta, tone: 'active' }] : []),
            { label: 'Pre-flight', value: preflight.value, tone: preflight.tone },
            {
                label: 'Stimulus',
                value: planned ? `${completedBlocks}/${planned} ${stimulusFinished ? 'complete' : 'in progress'}` : 'idle',
                tone: stimulusFinished ? 'complete' : (activeRun ? 'active' : 'idle'),
            },
            {
                label: 'Timing QC',
                value: hasTiming
                    ? `${timingText}${currentTiming ? ` | ${timingIntervalLabel(currentTiming)}` : ''}`
                    : 'idle',
                tone: hasTiming ? timingTone(timingLevel) : 'idle',
            },
            {
                label: 'Post-flight impedance',
                value: postRequired
                    ? 'required'
                    : phase === 'post_impedance_running'
                        ? 'running'
                        : (lastCompletedRun || phase === 'complete')
                            ? 'recorded'
                            : (activeRun ? 'pending' : 'idle'),
                tone: postRequired ? 'warning' : ((lastCompletedRun || phase === 'complete') ? 'complete' : (activeRun ? 'pending' : 'idle')),
            },
            {
                label: 'SD handoff',
                value: sdHandoff.value,
                tone: sdHandoff.tone,
            },
            {
                label: 'Analysis readiness',
                value: analysisReadiness.value,
                tone: analysisReadiness.tone,
            },
        ];

        const details = [];
        if (run?.hypothesis_name) details.push(`Protocol: ${run.hypothesis_name}`);
        if (run?.status) details.push(`Run status: ${run.status}`);
        if (run?.run_dir) details.push(`Run dir: ${run.run_dir}`);
        if (activeRun) details.push(`Step: ${phaseLabel(phase)}`);
        if (elapsedEta) {
            const source = projection.basis === 'measured' ? 'from the pace so far' : 'from the plan';
            details.push(`Elapsed/total: ${elapsedEta} (estimate ${source}; includes the post-flight scan, about 4.5 min)`);
        }
        if (activeRun && postRequired) details.push('Action: run post-flight impedance to close the run');
        if (activeRun && !stimulusFinished && conductor.vr_ack_status) details.push(`VR ACK: ${conductor.vr_ack_status}`);
        if (activeRun && !stimulusFinished && conductor.abort_reason) details.push(`Abort: ${plainAbortMessage(conductor.abort_reason).plain}`);
        if (!activeRun && lastCompletedRun) details.push(`SD handoff: ${sdHandoff.value}`);
        if (hasTiming) {
            if (currentTiming) {
                const state = currentTiming.state || 'active';
                const startLate = currentTiming.start_lateness_ms !== undefined
                    ? ` start ${formatMs(currentTiming.start_lateness_ms)}`
                    : '';
                details.push(`Timing current: ${timingIntervalLabel(currentTiming)} (${state}${startLate})`);
            }
            // The worst interval is the one with the largest error, which need
            // not be the one with the most severe level, so its own level is shown.
            const worstLevel = String(timing.worst_interval?.qc_level || '').toUpperCase().replace('WARNING', 'WARN');
            details.push(`Worst interval error: ${formatMs(timing.worst_interval_abs_duration_error_ms || 0)}`
                + (worstLevel ? ` (largest error; level of that interval: ${worstLevel})` : ''));
            details.push(`Cumulative sequence error: ${formatMs(timing.cumulative_timed_sequence_error_ms || 0)}`);
            details.push(...timingLevelsDetails(timing));
        }

        return {
            title,
            subtitle,
            badge,
            badgeTone,
            activeRun,
            lastCompletedRun,
            phase,
            rows,
            details,
            timing,
            timingCounts,
            liveClock: Boolean(elapsedEta),
            currentRateHz: currentStepRateHz(status, conductor),
        };
    }

    // True while the status shows the "Elapsed / ETA" clock, which counts
    // from Date.now and so changes between polls; the Campaign page's 1 s
    // timer repaints only then.
    function hasLiveClock(rawStatus = {}) {
        return Boolean(buildProtocolStatusModel(rawStatus).liveClock);
    }

    function renderProtocolStatusHtml(rawStatus = {}) {
        const model = rawStatus.rows ? rawStatus : buildProtocolStatusModel(rawStatus);
        const rows = model.rows.map(row => `
            <div class="protocol-status-row protocol-status-row--${htmlEscape(row.tone || 'idle')}">
                <span>${htmlEscape(row.label)}</span>
                <strong>${htmlEscape(row.value)}</strong>
            </div>
        `).join('');
        const details = model.details.length
            ? `<div class="protocol-status-details">${model.details.map(item => `<span>${htmlEscape(item)}</span>`).join('')}</div>`
            : '';
        return `
            <section class="protocol-status-panel protocol-status-panel--${htmlEscape(model.badgeTone || 'idle')}">
                <header class="protocol-status-header">
                    <div>
                        <div class="protocol-status-title">${htmlEscape(model.title)}</div>
                        <div class="protocol-status-subtitle">${htmlEscape(model.subtitle)}</div>
                    </div>
                    <span class="protocol-status-badge protocol-status-badge--${htmlEscape(model.badgeTone || 'idle')}">${htmlEscape(model.badge)}</span>
                </header>
                <div class="protocol-status-grid">${rows}</div>
                ${details}
            </section>
        `;
    }

    return {
        buildProtocolStatusModel,
        selectProgressSequence,
        plainAbortMessage,
        abortLogHtml,
        renderProtocolStatusHtml,
        hasLiveClock,
        projectRunTiming,
        createRunProgressMemory,
        noteRunProgress,
        resetRunProgress,
        resetPageRunProgress: () => resetRunProgress(pageRunProgress),
        runAttemptKey,
        createRunAttemptTracker,
        runProgressMarks,
        impedanceScanCount,
        elapsedWords,
        formatClock,
        runPhaseGroup,
        effectiveSdStatus,
    };
});
