(function preRunRehearsalPanelsModule() {
    'use strict';

    // the "Run one simulated run" and "Run the
    // complete 24-run experiment" actions are hosted here, in Pre-run, under
    // purpose=rehearsal only, instead of on the Diagnostic page's shared run
    // overlay (#diagnosticsRunDashboard, which stays exactly as it is for every OTHER Diagnostics workflow).
    //
    // This module does not fork the backend calls or the run/poll state
    // machine those two actions use:
    //  - The Start buttons below keep the exact ids
    //    (#startSyntheticSingleRun / #startSyntheticCampaign) and Speed
    //    selects (#syntheticSingleClock / #syntheticCampaignClock) that
    //    diagnostics_testing.js already binds its click handlers and
    //    workflow-lock disabling to -- they are relocated here in the HTML,
    //    not re-implemented.
    //  - Progress and completion come from the exact same POST-and-poll
    //    cycle in diagnostics_testing.js (POST /api/diagnostics/testing/
    //    synthetic-runs|synthetic-campaigns, then GET.../workspaces/<id>
    //    on the existing 1 s timer) renderCampaign there now also
    //    dispatches a `diagnostics-workspace-render` window event with the
    //    exact state it just rendered, and this module only listens for
    //    that -- it never re-derives run/poll state of its own.
    //
    // Persistence across a page refresh: while a rehearsal test is still
    // queued/running/paused, its identity is already server-persisted (the
    // `/api/diagnostics/testing` catalog's own `workspaces` list) and
    // diagnostics_testing.js's own recovery path (refreshDiagnosticsTesting)
    // already finds and resumes polling it on any page load -- this module
    // reuses that same catalog fetch (see loadLatestSavedResult below)
    // rather than adding a sessionStorage copy of the same information.
    // Once a test is finished, its step list and report link do not survive
    // a refresh via that live-run recovery (a `complete`/`failed` workspace
    // is no longer "running"), so this module also reads the catalog's own
    // `saved_results` (server-persisted, already used by the Diagnostic
    // page's own "Previous results" panels) to redraw the finished state
    // and its report link. Both paths reuse server-persisted data; neither
    // uses sessionStorage, because nothing here is client-only state.

    const PANELS = [
        {
            profile: 'synthetic_single_run.v1',
            button: 'startSyntheticSingleRun',
            badge: 'preRunRehearsalSingleRunBadge',
            blocked: 'preRunRehearsalSingleRunBlocked',
            steps: 'preRunRehearsalSingleRunSteps',
            log: 'preRunRehearsalSingleRunLog',
            report: 'preRunRehearsalSingleRunReport',
            deriveSteps: deriveSingleRunSteps,
        },
        {
            profile: 'synthetic_full_campaign.v1',
            button: 'startSyntheticCampaign',
            badge: 'preRunRehearsalCampaignBadge',
            blocked: 'preRunRehearsalCampaignBlocked',
            steps: 'preRunRehearsalCampaignSteps',
            log: 'preRunRehearsalCampaignLog',
            report: 'preRunRehearsalCampaignReport',
            deriveSteps: deriveCampaignSteps,
        },
    ];

    const ACTIVE_STATUSES = ['queued', 'running', 'stopping'];
    const TERMINAL_STATUSES = ['complete', 'failed', 'cancelled', 'interrupted'];

    const logHistory = new Map();
    const lastAnnouncedStatus = new Map();

    function esc(value) {
        return String(value ?? '').replace(/[&<>"']/g, char => ({
            '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;',
        })[char]);
    }

    function stageLabel(stage) {
        return String(stage || '').replaceAll('_', ' ');
    }

    function deriveSingleRunSteps(state) {
        const stages = window.DIAGNOSTICS_SINGLE_RUN_STAGES || [];
        if(!state) return stages.map(stage => ({label: stageLabel(stage), status: 'pending'}));
        if(state.status === 'complete') return stages.map(stage => ({label: stageLabel(stage), status: 'completed'}));
        const failedStage = state.failed_stage || (state.status === 'failed' ? state.active_stage : null);
        const failedIndex = failedStage ? stages.indexOf(failedStage) : -1;
        const currentIndex = stages.indexOf(state.active_stage);
        return stages.map((stage, index) => {
            if(failedIndex !== -1) {
                if(index === failedIndex) return {label: stageLabel(stage), status: 'failed'};
                return {label: stageLabel(stage), status: index < failedIndex ? 'completed' : 'pending'};
            }
            if(currentIndex === -1) return {label: stageLabel(stage), status: 'pending'};
            if(index < currentIndex) return {label: stageLabel(stage), status: 'completed'};
            if(index === currentIndex) return {label: stageLabel(stage), status: ACTIVE_STATUSES.includes(state.status) ? 'active' : 'completed'};
            return {label: stageLabel(stage), status: 'pending'};
        });
    }

    function deriveCampaignSteps(state) {
        const total = Math.max(1, Number(state?.run_progress?.total || 24));
        const completed = Number(state?.run_progress?.completed || 0);
        const status = state?.status;
        const runSteps = Array.from({length: total}, (_, index) => {
            const runNumber = index + 1;
            const label = `Run ${runNumber}`;
            if(status === 'complete') return {label, status: 'completed'};
            if(runNumber <= completed) return {label, status: 'completed'};
            if(status === 'failed' && runNumber === completed + 1) return {label, status: 'failed'};
            if(runNumber === completed + 1 && ACTIVE_STATUSES.includes(status)) return {label, status: 'active'};
            return {label, status: 'pending'};
        });
        const allRunsDone = completed >= total || status === 'complete';
        const analysisStatus = state?.analysis_progress === 'complete' ? 'completed'
            : (status === 'failed' && allRunsDone) ? 'failed'
            : (allRunsDone && ACTIVE_STATUSES.includes(status)) ? 'active' : 'pending';
        const reportStatus = state?.report_progress === 'complete' ? 'completed'
            : (analysisStatus === 'completed' && ACTIVE_STATUSES.includes(status)) ? 'active' : 'pending';
        return [...runSteps, {label: 'Analysis', status: analysisStatus}, {label: 'Report', status: reportStatus}];
    }

    function renderSteps(containerId, steps) {
        const node = document.getElementById(containerId);
        if(!node) return;
        const icon = {completed: '✓', passed: '✓', failed: '!', active: '…'};
        node.innerHTML = steps.map(step => `<li class="pre-run-rehearsal-step pre-run-rehearsal-step--${esc(step.status)}">`
            + `<span aria-hidden="true">${icon[step.status] || ''}</span><span>${esc(step.label)}</span></li>`).join('');
    }

    function badgeFor(state) {
        const map = {
            queued: ['Queued', 'status-label--attention'], running: ['Running', 'status-label--attention'],
            stopping: ['Stopping…', 'status-label--attention'], paused: ['Paused', 'status-label--attention'],
            interrupted: ['Interrupted', 'diagnostics-blockers'], complete: ['Complete', 'diagnostics-ok'],
            failed: ['Failed', 'diagnostics-blockers'], cancelled: ['Cancelled', ''],
        };
        return map[state?.status] || ['Ready', ''];
    }

    function renderBadge(panel, state) {
        const node = document.getElementById(panel.badge);
        if(!node) return;
        const [text, tone] = badgeFor(state);
        node.textContent = text;
        node.className = `status-label ${tone}`.trim();
    }

    function renderReportLink(panel, url, label) {
        const node = document.getElementById(panel.report);
        if(!node) return;
        node.innerHTML = url
            ? `<a class="btn btn--secondary" href="${esc(url)}" target="_blank" rel="noopener">${esc(label || 'View detailed test report')}</a>`
            : '';
    }

    function appendLog(profile, text) {
        const entries = logHistory.get(profile) || [];
        entries.push({time: new Date().toLocaleTimeString('en-GB'), text});
        while(entries.length > 12) entries.shift();
        logHistory.set(profile, entries);
    }

    function renderLog(panel) {
        const node = document.getElementById(panel.log);
        if(!node) return;
        const entries = logHistory.get(panel.profile) || [];
        node.innerHTML = entries.length
            ? `<ul class="pre-run-rehearsal-log-list">${entries.slice().reverse()
                .map(entry => `<li><span class="pre-run-rehearsal-log-time">${esc(entry.time)}</span>${esc(entry.text)}</li>`).join('')}</ul>`
            : '<p class="muted">No activity yet.</p>';
    }

    const STATUS_LOG_TEXT = {
        queued: 'Queued', running: 'Started', paused: 'Paused', stopping: 'Stop requested',
        complete: 'Finished', failed: 'Failed', cancelled: 'Cancelled', interrupted: 'Interrupted',
    };

    function applyState(panel, state) {
        renderSteps(panel.steps, panel.deriveSteps(state));
        renderBadge(panel, state);
        if(state && state.workspace_id && TERMINAL_STATUSES.includes(state.status)) {
            renderReportLink(panel, `/api/diagnostics/testing/workspaces/${encodeURIComponent(state.workspace_id)}/test-report`);
        } else if(!state) {
            renderReportLink(panel, null);
        }
        if(!state) return;
        const previous = lastAnnouncedStatus.get(panel.profile);
        if(previous === state.status) return;
        lastAnnouncedStatus.set(panel.profile, state.status);
        const text = STATUS_LOG_TEXT[state.status];
        if(text) {
            appendLog(panel.profile, `${text}${state.active_stage ? ` — ${stageLabel(state.active_stage)}` : ''}`);
            renderLog(panel);
        }
    }

    // Reads the same catalog diagnostics_testing.js's own
    // refreshDiagnosticsTesting already fetches. Used only once per panel
    // per page load (see syncVisibility below), to recover a
    // still-in-progress test or the most recent finished one after a
    // refresh; every update after that arrives via the
    // `diagnostics-workspace-render` listener below.
    async function loadLatestSavedResult(panel) {
        try {
            const catalog = await apiGet('/api/diagnostics/testing');
            const running = (catalog.workspaces || []).find(item => item.workflow_profile === panel.profile
                && [...ACTIVE_STATUSES, 'paused', 'interrupted'].includes(item.status));
            if(running) { applyState(panel, running); return; }
            const saved = (catalog.saved_results || [])
                .filter(item => item.technical_details?.workflow_profile === panel.profile)
                .sort((a, b) => String(b.execution_summary?.completed_at || b.date || '')
                    .localeCompare(String(a.execution_summary?.completed_at || a.date || '')));
            const latest = saved[0];
            if(!latest) { renderBadge(panel, null); renderSteps(panel.steps, panel.deriveSteps(null)); return; }
            const finishedStatus = latest.status === 'Passed' ? 'complete' : 'failed';
            const total = panel.profile === 'synthetic_full_campaign.v1' ? 24 : 1;
            renderBadge(panel, {status: finishedStatus});
            renderSteps(panel.steps, panel.deriveSteps({
                status: finishedStatus, active_stage: 'complete',
                run_progress: {completed: finishedStatus === 'complete' ? total : 0, total},
            }));
            renderReportLink(panel, latest.output?.url || null, 'View latest detailed report');
        } catch(error) {
            console.warn('Rehearsal panel could not load its saved result.', error);
        }
    }

    // A Start button here is disabled/titled by diagnostics_testing.js's own
    // renderWorkflowLock exactly as it would be on the Diagnostic page --
    // that function finds the button by id wherever it lives in the DOM.
    // This only mirrors that same disabled/title pair into a plain-English
    // sentence in-panel, so "why is this greyed out" never requires reading
    // a tooltip.
    function watchBlocked(panel) {
        const button = document.getElementById(panel.button);
        const blocked = document.getElementById(panel.blocked);
        if(!button || !blocked) return;
        const sync = () => {
            const isBlocked = button.disabled && Boolean(button.title);
            blocked.hidden = !isBlocked;
            blocked.textContent = isBlocked ? button.title : '';
        };
        sync();
        new MutationObserver(sync).observe(button, {attributes: true, attributeFilter: ['disabled', 'title']});
    }

    window.addEventListener('diagnostics-workspace-render', event => {
        const state = event.detail;
        const panel = PANELS.find(item => item.profile === state?.workflow_profile);
        if(panel) applyState(panel, state);
    });

    let lastVisible = false;
    function syncVisibility() {
        const section = document.getElementById('preRunRehearsalPanels');
        if(!section) return;
        const purpose = window.__preRunSelectedPurpose || null; // the server's purpose
        const visible = purpose === 'rehearsal';
        section.hidden = !visible;
        if(visible && !lastVisible) {
            PANELS.forEach(panel => { if(!lastAnnouncedStatus.has(panel.profile)) loadLatestSavedResult(panel); });
        }
        lastVisible = visible;
    }

    // syncVisibility itself only runs once the operator actually opens
    // Pre-run and refreshPreRunValidation fires its purpose-changed event
    // (static/modules/core/ui.js's view-switch handler already calls it) --
    // not eagerly here, so this module makes no network request before the
    // Pre-run tab is actually opened.
    document.addEventListener('pre-run-purpose-changed', syncVisibility);
    document.addEventListener('DOMContentLoaded', () => {
        PANELS.forEach(watchBlocked);
    });
})();
