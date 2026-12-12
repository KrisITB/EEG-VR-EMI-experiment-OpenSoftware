(function diagnosticsTestingModule() {
    'use strict';

    const projectLog = window.log;
    const WARNING = 'Synthetic data — software validation only\n\nThis output tests mathematical and software recovery.\nIt is not empirical experiment evidence.';
    let activeWorkspaceId = null;
    let pollTimer = null;
    let auxProbePollTimer = null;
    let cytonSdContractPollTimer = null;
    let currentCytonSdContractState = null;
    let cytonSdMonitorMinimized = false;
    const technicalPollTimers = new Map();
    let workflowLock = null;
    let diagnosticChecklistCache = null;
    let failureChecklistCache = null;
    let workflowAvailabilityCache = {};
    let currentCytonDaisyTiming = null;
    const staticDiagnosticProfileInfo = new Map([
        ['cyton_configuration_authority.v1', {
            title: 'Cyton connection safety and validation',
            summary: 'This panel is an automatic per-connection safety state. It confirms whether the application can trust the 16 normal channel settings for the current real-board session; it is not itself a completed hardware-validation test.',
            equipment: ['Real Cyton+Daisy', 'OpenBCI dongle', 'Battery-only isolated setup'],
            input_type: 'Acknowledged stopped-state board commands; no EEG result is interpreted',
            clock_requirement: 'Not applicable to connection setup',
            estimated_scope: '32 exact acknowledgements: channel settings and lead-off disabled for each of 16 channels',
            formal_slot_effect: 'none',
            what_it_checks: [
                'On real-board connection, the application applies the frozen Experiment 1 normal settings to all 16 channels.',
                'Each channel-settings frame and lead-off-disable frame must receive an unambiguous acknowledgement.',
                'After an impedance transaction, normal settings must be restored before live buffers restart.',
            ],
            procedure: [
                'Connect the real board. Configuration establishment runs automatically before streaming begins.',
                'Ready for acquisition means the current connection acknowledged all 16 settings; there is no separate button to validate that connection state.',
                'If Action required appears, do not record. Follow the visible recovery instruction or reconnect the board.',
            ],
            prerequisites: [
                'Use a battery-only isolated Cyton+Daisy setup and ensure no other program owns the serial port.',
                'Firmware identity must come from retained, source-supported OpenBCI GUI or board-console evidence; this application does not query it.',
            ],
            what_it_does_not_check: [
                'It does not read back physical ADS1299 registers.',
                'It does not approve the impedance method, electrode contact, EEG signal quality, or scientific data.',
                'An emulator can exercise the UI but cannot establish physical Cyton authority.',
            ],
        }],
    ]);
    const diagnosticProfileInfo = new Map(staticDiagnosticProfileInfo);
    let testInfoReturnFocus = null;
    let lastRenderedCampaignVersion = null;
    const lastConsoleStatusByWorkspace = new Map();
    let campaignPollErrorReported = false;

    function log(message, level = 'info') {
        const target = document.getElementById('diagnosticsLogConsole');
        if(typeof projectLog === 'function') projectLog(message, level, target);
    }

    function esc(value) {
        return String(value ?? '').replace(/[&<>"']/g, char => ({
            '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;',
        })[char]);
    }

    function duration(seconds) {
        const value = Number(seconds);
        if(!Number.isFinite(value)) return '--';
        if(value < 60) return `${value.toFixed(value < 10 ? 1 : 0)} s`;
        const hours = Math.floor(value / 3600);
        const minutes = Math.floor((value % 3600) / 60);
        const secs = Math.round(value % 60);
        return [hours ? `${hours} h` : '', minutes ? `${minutes} min` : '', (!hours && secs) ? `${secs} s` : ''].filter(Boolean).join(' ');
    }

    function formatBytes(bytes) {
        const value = Number(bytes);
        if(!Number.isFinite(value) || value < 0) return '--';
        if(value < 1024) return `${value} B`;
        if(value < 1024 ** 2) return `${(value / 1024).toFixed(1)} KiB`;
        return `${(value / (1024 ** 2)).toFixed(1)} MiB`;
    }

    function savedTimestamp(value, fallback = 'Saved result') {
        if(!value) return fallback;
        const instant = new Date(value);
        return Number.isNaN(instant.getTime()) ? String(value) : instant.toLocaleString('en-GB');
    }

    const workflowStartIds = [
        'startSyntheticSingleRun', 'startSyntheticCampaign', 'startSyntheticFailures',
        'runCytonAuxMatrix',
    ];

    // the 8 required single-Run software stages, in order.
    // Shared by fallbackSingleRunOperatorResult below (unchanged) and by
    // the Pre-run-hosted rehearsal panel (static/modules/features/
    // pre_run_rehearsal_panels.js), which reuses this exact list via
    // window.DIAGNOSTICS_SINGLE_RUN_STAGES rather than re-declaring it.
    const SINGLE_RUN_STAGE_ORDER = [
        'generate_synthetic_source', 'acquire_evidence', 'finalize_run', 'extract_run',
        'build_run_features', 'build_experiment_extraction', 'run_scientific_analysis', 'generate_report',
    ];
    window.DIAGNOSTICS_SINGLE_RUN_STAGES = SINGLE_RUN_STAGE_ORDER.slice();

    function renderWorkflowLock(active) {
        workflowLock = active || null;
        // S1: a Main readiness read held back during the recording runs now.
        if(!workflowLock) setTimeout(() => readDeferredReadiness(), 0);
        const lockNode = document.getElementById('diagnosticsWorkflowLock');
        const reason = active
            ? `${active.title || 'A Diagnostics test'} is ${String(active.status || 'running').replaceAll('_', ' ')}. Other tests are disabled until it finishes or is stopped.`
            : '';
        if(lockNode) {
            lockNode.hidden = !active;
            lockNode.innerHTML = active ? `<strong>One test at a time</strong><span>${esc(reason)}</span>` : '';
        }
        workflowStartIds.forEach(id => {
            const button = document.getElementById(id);
            if(!button) return;
            if(active) {
                if(button.dataset.workflowLockDisabled === undefined) {
                    button.dataset.workflowLockDisabled = String(button.disabled);
                    button.dataset.workflowLockTitle = button.title || '';
                }
                button.disabled = true;
                button.title = reason;
            } else if(button.dataset.workflowLockDisabled !== undefined) {
                button.disabled = button.dataset.workflowLockDisabled === 'true';
                button.title = button.dataset.workflowLockTitle || '';
                delete button.dataset.workflowLockDisabled;
                delete button.dataset.workflowLockTitle;
            }
        });
        document.querySelectorAll('[data-run-failure-scenario]').forEach(button => {
            button.disabled = Boolean(active);
            button.title = active ? reason : 'Run only this fault-injection regression test';
        });
        document.querySelectorAll('[data-workflow-status]').forEach(node => {
            const selected = active && node.dataset.workflowStatus === active.workflow_profile;
            if(selected) {
                node.textContent = 'Running';
                node.className = 'status-label status-label--attention';
            } else if(active) {
                node.textContent = 'Waiting';
                node.className = 'status-label';
                node.title = reason;
            }
        });
    }

    function beginStartUi(title, workflowProfile) {
        renderWorkflowLock({title, workflow_profile: workflowProfile, status: 'starting'});
        document.getElementById('diagnosticsRunDashboard')?.classList.add('is-active');
        const node = document.getElementById('diagnosticsCampaignStatus');
        if(node) node.innerHTML = `<div class="card-header"><h3 class="card-title">${esc(title)}</h3><span class="status-label status-label--attention">Starting</span></div><p>The request was sent. Waiting for the backend workspace and first progress update…</p>`;
        log(`${title}: start requested.`);
    }

    function estimatedFinish(state) {
        if(state?.estimated_remaining_wall_time_s === null || state?.estimated_remaining_wall_time_s === undefined) {
            if(state?.status === 'stopping') return 'Stopping now…';
            if(state?.workflow_profile === 'synthetic_full_campaign.v1' && Number(state?.run_progress?.completed || 0) === 0) {
                return 'Available after Run 1 completes.';
            }
            return 'Recalculating after the current Run…';
        }
        const remaining = Number(state?.estimated_remaining_wall_time_s);
        if(!Number.isFinite(remaining)) return 'Calculating from live progress…';
        const instant = state.estimated_completion_at ? new Date(state.estimated_completion_at) : new Date(Date.now() + remaining * 1000);
        const time = Number.isNaN(instant.getTime()) ? '' : instant.toLocaleTimeString('en-GB', {hour: '2-digit', minute: '2-digit', second: '2-digit'});
        const liveRemaining = Number.isNaN(instant.getTime())
            ? remaining
            : Math.max(0, (instant.getTime() - Date.now()) / 1000);
        if(liveRemaining === 0 && ['queued', 'running'].includes(state?.status)) {
            return 'Finishing later than the last stable estimate…';
        }
        return `${time ? `About ${time} · ` : ''}${duration(liveRemaining)} remaining`;
    }

    function statusClass(status) {
        return ['Ready', 'Passed', 'Prerequisites complete'].includes(String(status))
            ? 'diagnostics-ok' : 'diagnostics-blockers';
    }

    function renderOverview(overview) {
        const badge = document.getElementById('diagnosticsOverviewStatus');
        const facts = document.getElementById('diagnosticsOverviewFacts');
        const equipment = document.getElementById('diagnosticsEquipmentSummary');
        if(!overview || !badge || !facts || !equipment) return;
        badge.textContent = overview.main_experiment_status || 'Status unavailable';
        facts.innerHTML = `
            <dt>Software status</dt><dd>${esc(overview.software_status || '--')}</dd>
            <dt>Current study phase</dt><dd>${esc(overview.study_phase || '--')}</dd>
            <dt>Operational thresholds</dt><dd>${esc(overview.operational_threshold_status || 'Approval required')}</dd>
            <dt>Main Experiment</dt><dd>${esc(overview.main_experiment_status || 'Blocked')}</dd>`;
        equipment.innerHTML = (overview.equipment || []).map(item =>
            `<span class="equipment-chip"><strong>${esc(item.label)}:</strong>&nbsp;${esc(item.value)}</span>`
        ).join('');
    }

    function inventoryValue(value) {
        if(value === true) return 'Yes';
        if(value === false) return 'No';
        if(value === null || value === undefined || value === '') return 'Not yet fetched';
        return String(value);
    }

    function inventoryTable(title, rows, columns) {
        const values = Array.isArray(rows) ? rows : [];
        return `<details class="diagnostics-version-panel"><summary>${esc(title)} <span class="status-label">${values.length}</span></summary>
            <div class="diagnostics-version-table" role="table" aria-label="${esc(title)}">
                <div class="diagnostics-version-row diagnostics-version-columns-${columns.length} diagnostics-version-row--header" role="row">${columns.map(column => `<span role="columnheader">${esc(column.label)}</span>`).join('')}</div>
                ${values.map(row => `<div class="diagnostics-version-row diagnostics-version-columns-${columns.length}" role="row">${columns.map(column => `<span role="cell" data-label="${esc(column.label)}">${esc(inventoryValue(row[column.key]))}</span>`).join('')}</div>`).join('')}
            </div>
        </details>`;
    }

    function renderSystemInventory(inventory) {
        const node = document.getElementById('diagnosticsSystemInventory');
        if(!node) return;
        const software = inventory?.software || {};
        const runtime = software.runtime || {};
        const host = inventory?.host || {};
        const eeg = inventory?.hardware?.eeg || {};
        const quest = inventory?.hardware?.quest || {};
        const runtimeTool = tool => tool?.available ? inventoryValue(tool.version) : 'Not available';
        node.innerHTML = `<article class="card diagnostics-card diagnostics-inventory-card">
                <div class="card-header"><h3 class="card-title">Runtime and host</h3><span class="status-label">Read only</span></div>
                <dl class="diagnostics-facts">
                    <dt>Application</dt><dd>${esc(`${software.application?.name || 'eeg-vr-emi'} ${software.application?.version || ''}`.trim())}</dd>
                    <dt>Python</dt><dd>${esc(`${runtime.python_implementation || ''} ${runtime.python || 'Not available'}`.trim())}</dd>
                    <dt>Node.js</dt><dd>${esc(runtimeTool(runtime.node))}</dd>
                    <dt>npm</dt><dd>${esc(runtimeTool(runtime.npm))}</dd>
                    <dt>ADB</dt><dd>${esc(runtimeTool(runtime.adb))}</dd>
                    <dt>Operating system</dt><dd>${esc(`${host.operating_system || '--'} ${host.release || ''} / ${host.architecture || '--'}`)}</dd>
                    <dt>Processor</dt><dd>${esc(inventoryValue(host.processor))}</dd>
                    <dt>Logical CPUs</dt><dd>${esc(inventoryValue(host.logical_cpu_count))}</dd>
                    <dt>Memory</dt><dd>${esc(host.memory_gib === null || host.memory_gib === undefined ? 'Not reported' : `${host.memory_gib} GiB`)}</dd>
                </dl>
            </article>
            <article class="card diagnostics-card diagnostics-inventory-card">
                <div class="card-header"><h3 class="card-title">Observed hardware identities</h3><span class="status-label">Cached state</span></div>
                <div class="diagnostics-hardware-identities">
                    <section><h4>Cyton / Daisy</h4><dl class="diagnostics-facts"><dt>Identity</dt><dd>${esc(inventoryValue(eeg.compact_identity))}</dd><dt>Source</dt><dd>${esc(inventoryValue(eeg.active_source))}</dd><dt>Connected</dt><dd>${esc(inventoryValue(eeg.connected))}</dd><dt>Board ID / family</dt><dd>${esc(inventoryValue(eeg.board_id))} / ${esc(inventoryValue(eeg.board_family))}</dd><dt>Serial port</dt><dd>${esc(inventoryValue(eeg.serial_port || eeg.identifier))}</dd><dt>Configured channels</dt><dd>${esc(inventoryValue(eeg.configured_channel_count))}</dd><dt>Firmware</dt><dd>${esc(inventoryValue(eeg.firmware))}</dd><dt>Firmware query</dt><dd>${esc(inventoryValue(eeg.firmware_query_status))}</dd><dt>BrainFlow</dt><dd>${esc(inventoryValue(eeg.brainflow_version))}</dd><dt>Configuration</dt><dd>${esc(inventoryValue(eeg.configuration_state))}</dd><dt>Recovery</dt><dd>${eeg.recovery_required ? `Required: ${esc(inventoryValue(eeg.recovery_reason))}` : 'Not required'}</dd><dt>Daisy</dt><dd>${esc(inventoryValue(eeg.daisy_attached))}</dd><dt>SD</dt><dd>${esc(inventoryValue(eeg.sd_enabled))}</dd><dt>Identity source</dt><dd>${esc(inventoryValue(eeg.identity_source))}</dd></dl></section>
                    <section><h4>Quest</h4><dl class="diagnostics-facts"><dt>Source</dt><dd>${esc(inventoryValue(quest.active_source))}</dd><dt>Connected</dt><dd>${esc(inventoryValue(quest.connected))}</dd><dt>Identifier</dt><dd>${esc(inventoryValue(quest.identifier))}</dd><dt>Model</dt><dd>${esc(inventoryValue(quest.model))}</dd><dt>Firmware / Android</dt><dd>${esc(inventoryValue(quest.firmware))}</dd><dt>ADB status</dt><dd>${esc(inventoryValue(quest.adb_status))}</dd><dt>Identity source</dt><dd>${esc(inventoryValue(quest.identity_source))}</dd></dl></section>
                </div>
            </article>
            <p class="muted">Versions below are the dependencies declared directly by this project. Expand a list only when you need the detailed inventory.</p>
            ${inventoryTable('Python libraries', software.python_packages, [{key: 'name', label: 'Library'}, {key: 'required', label: 'Required'}, {key: 'installed', label: 'Installed'}, {key: 'status', label: 'State'}])}
            ${inventoryTable('Frontend libraries', software.frontend_packages, [{key: 'name', label: 'Library'}, {key: 'scope', label: 'Use'}, {key: 'required', label: 'Required'}, {key: 'installed', label: 'Installed'}, {key: 'status', label: 'State'}])}`;
    }

    function checklistStatus(status) {
        return {
            passed: ['Passed', 'diagnostics-ok', 'OK'],
            running: ['Running', 'status-label--attention', '...'],
            queued: ['Queued', 'status-label--attention', '...'],
            failed: ['Failed', 'diagnostics-blockers', '!'],
            needs_attention: ['Needs attention', 'diagnostics-blockers', '!'],
            incomplete: ['Partially complete', 'status-label--attention', '...'],
            review_required: ['Review required', 'status-label--attention', '...'],
            needs_hardware: ['Needs hardware', '', '-'],
            not_run: ['Not run', '', '-'],
        }[status] || ['Not run', '', '-'];
    }

    function setComponentActionState(id, complete, { information = false } = {}) {
        const action = document.getElementById(id);
        if(!action) return;
        action.classList.toggle('btn--pending', !complete && !information);
        action.classList.toggle('btn--info', !complete && information);
        action.classList.toggle('btn--success', complete);
        action.dataset.componentState = complete ? 'complete' : information ? 'information' : 'pending';
    }

    // hardware envelope: these two profiles named out-of-envelope equipment
    // (passive resistor fixture, independent meter, investigator-designed topology)
    // and their workflow cards were removed from the operator surface in commit
    // 6ec318ef. The backend catalog (owned, out of scope here)
    // still serves both via /api/diagnostics/testing, so they are filtered out here
    // too -- otherwise the checklist would still show their full equipment/procedure
    // text and a dead link to the now-removed cards.
    const HARDWARE_ENVELOPE_EXCLUDED_PROFILES = new Set([
        'cyton_impedance_passive_fixture_validation.v1',
        'cyton_impedance_pinned_gui_comparison.v1',
    ]);

    function renderDiagnosticCompletionChecklist(checklist) {
        const node = document.getElementById('diagnosticsCompletionChecklist');
        if(!node) return;
        diagnosticChecklistCache = checklist;
        const items = (checklist?.items || []).filter(item => !HARDWARE_ENVELOPE_EXCLUDED_PROFILES.has(item.profile_id));
        const summary = checklist?.summary || {};
        const allPassed = items.length > 0 && Number(summary.passed) === Number(summary.total);
        diagnosticProfileInfo.clear();
        staticDiagnosticProfileInfo.forEach((value, key) => diagnosticProfileInfo.set(key, value));
        items.forEach(item => diagnosticProfileInfo.set(item.profile_id, {title: item.title, ...(item.info || {})}));
        const softwareItems = items.filter(item => item.group === 'software');
        const nonSoftwareItems = items.filter(item => item.group !== 'software');

        function renderItem(item, index) {
            const [label, css, icon] = checklistStatus(item.status);
            const completed = Number(item.progress?.completed || 0);
            const total = Number(item.progress?.total || 1);
            return `<li class="diagnostics-progress-item ${css}">
                <a class="diagnostics-progress-link" href="#${esc(item.target)}" data-checklist-target="${esc(item.target)}">
                    <span class="diagnostics-progress-step" aria-hidden="true">${index + 1}</span>
                    <span class="diagnostics-progress-copy"><strong>${esc(item.title)}</strong></span>
                    <span class="diagnostics-progress-count"><strong>${completed}/${total}</strong><small>passed checks</small></span>
                    <span class="status-label ${css}"><span aria-hidden="true">${icon}</span> ${label}</span>
                </a>
                <button class="diagnostics-info-button" type="button" data-test-info="${esc(item.profile_id)}" aria-label="More information about ${esc(item.title)}">i</button>
            </li>`;
        }

        node.innerHTML = `<div class="card-header"><h3 class="card-title">Diagnostic inventory</h3>
            <span class="status-label ${allPassed ? 'diagnostics-ok' : 'status-label--attention'}">${esc(summary.complete || 0)} results available</span></div>
            <details class="workflow-scope-details"><summary>Inventory guidance</summary><p>Engineering workflows remain available without automatically becoming Main requirements. Required pre-Main validation is labelled explicitly.</p></details>
            <ol class="diagnostics-progress-inventory">
                <li class="diagnostics-inventory-group"><strong>SOFTWARE CHECKS</strong></li>
                ${softwareItems.map(renderItem).join('')}
            </ol>
            <details class="diagnostics-inventory-group" style="margin-top: 8px;">
                <summary>Hardware &amp; pre-Main validation (${nonSoftwareItems.length} checks)</summary>
                <ol class="diagnostics-progress-inventory" style="margin-top: 6px;">
                    ${nonSoftwareItems.map((item, i) => renderItem(item, softwareItems.length + i)).join('')}
                </ol>
            </details>`;
        node.querySelectorAll('[data-checklist-target]').forEach(link => link.addEventListener('click', event => {
            event.preventDefault();
            const target = document.getElementById(link.dataset.checklistTarget);
            target?.scrollIntoView({behavior: 'smooth', block: 'start'});
            target?.focus({preventScroll: true});
        }));
        bindTestInfoButtons(node);
    }

    function infoList(title, values) {
        const items = Array.isArray(values) ? values.filter(Boolean) : [];
        return items.length ? `<section><h3>${esc(title)}</h3><ul>${items.map(item => `<li>${esc(item)}</li>`).join('')}</ul></section>` : '';
    }

    function openTestInfo(profileId, trigger) {
        const info = diagnosticProfileInfo.get(profileId);
        const dialog = document.getElementById('diagnosticsTestInfoDialog');
        const title = document.getElementById('diagnosticsTestInfoTitle');
        const content = document.getElementById('diagnosticsTestInfoContent');
        if(!info || !dialog || !title || !content) return;
        testInfoReturnFocus = trigger || null;
        title.textContent = info.title || 'Test details';
        const equipment = (info.equipment || []).join(', ') || 'Not specified';
        content.innerHTML = `<p class="diagnostics-info-summary">${esc(info.summary || '')}</p>
            <dl class="diagnostics-facts">
                <dt>Equipment</dt><dd>${esc(equipment)}</dd>
                <dt>Input</dt><dd>${esc(info.input_type || 'Not specified')}</dd>
                <dt>Clock</dt><dd>${esc(info.clock_requirement || 'Not specified')}</dd>
                <dt>Scope</dt><dd>${esc(info.estimated_scope || 'Not specified')}</dd>
                <dt>Main Experiment slots</dt><dd>${esc(info.formal_slot_effect === 'none' ? 'None' : info.formal_slot_effect || 'None')}</dd>
            </dl>
            ${infoList('What it checks', info.what_it_checks)}
            ${infoList('Procedure', info.procedure)}
            ${infoList('Before starting', info.prerequisites)}
            ${infoList('What it does not prove', info.what_it_does_not_check)}`;
        if(typeof dialog.showModal === 'function') dialog.showModal();
        else dialog.setAttribute('open', '');
    }

    function closeTestInfo() {
        const dialog = document.getElementById('diagnosticsTestInfoDialog');
        if(!dialog) return;
        if(typeof dialog.close === 'function') dialog.close();
        else dialog.removeAttribute('open');
        testInfoReturnFocus?.focus();
        testInfoReturnFocus = null;
    }

    function bindTestInfoButtons(root = document) {
        root.querySelectorAll('[data-test-info]').forEach(button => {
            if(button.dataset.testInfoBound === 'true') return;
            button.dataset.testInfoBound = 'true';
            button.addEventListener('click', () => openTestInfo(button.dataset.testInfo, button));
        });
    }

    function renderFailureScenarioChecklist(checklist) {
        const node = document.getElementById('failureScenarioChecklist');
        if(!node) return;
        failureChecklistCache = checklist;
        const items = checklist?.items || [];
        const summary = checklist?.summary || {};
        const allPassed = items.length > 0 && Number(summary.passed) === Number(summary.total);
        const summaryCount = document.getElementById('failureScenarioSummaryCount');
        if(summaryCount) summaryCount.textContent = `${Number(summary.passed || 0)}/${Number(summary.total || items.length)}`;
        const workflowBadge = document.querySelector('[data-workflow-status="synthetic_failure_scenarios.v1"]');
        if(workflowBadge && !workflowLock) {
            workflowBadge.textContent = allPassed
                ? 'Passed' : `${Number(summary.passed || 0)} of ${Number(summary.total || items.length)} passed`;
            workflowBadge.className = `status-label ${allPassed ? 'diagnostics-ok' : Number(summary.failed) ? 'diagnostics-blockers' : ''}`;
        }
        node.innerHTML = `<div class="failure-scenario-summary"><strong>Individual fault-injection checks</strong><span class="status-label ${allPassed ? 'diagnostics-ok' : 'status-label--attention'}">${esc(summary.passed || 0)} of ${esc(summary.total || items.length)} passed</span></div>
            <ol>${items.map(item => {
                const [label, css, icon] = checklistStatus(item.status);
                const detail = item.status === 'failed'
                    ? item.failure_summary || item.execution_error || 'The regression test did not exercise its detector.'
                    : `${String(item.injection_stage || '').replaceAll('_', ' ')} / ${item.detector_contract || ''}`;
                return `<li><span class="diagnostics-check-icon ${css}" aria-hidden="true">${icon}</span><span class="diagnostics-check-copy"><strong>${esc(item.title)}</strong><small>${esc(label)}</small><span>${esc(detail)}</span></span><button class="btn btn--secondary" type="button" data-run-failure-scenario="${esc(item.scenario_id)}" ${workflowLock ? 'disabled' : ''}>${item.status === 'passed' ? 'Run again' : 'Run this check'}</button></li>`;
            }).join('')}</ol>`;
        node.querySelectorAll('[data-run-failure-scenario]').forEach(button => button.addEventListener('click', () => startFailureScenarios(button.dataset.runFailureScenario)));
    }

    function renderLiveFailureScenarioProgress(state) {
        if(state?.workflow_profile !== 'synthetic_failure_scenarios.v1' || !failureChecklistCache?.items) return;
        const evidence = [
            ...(state.failure_scenario_partial_results || []),
            ...(state.result?.failure_scenario_results || []),
        ];
        const evidenceById = new Map(evidence.map(item => [item.scenario_id, item]));
        const requested = state.configuration?.scenario_ids || ['all'];
        const selected = new Set(requested[0] === 'all' ? failureChecklistCache.items.map(item => item.scenario_id) : requested);
        const currentId = String(state.active_stage || '').startsWith('failure_scenario:')
            ? String(state.active_stage).split(':', 2)[1] : null;
        const active = ['queued', 'running', 'stopping'].includes(state.status);
        const items = failureChecklistCache.items.map(item => {
            const observed = evidenceById.get(item.scenario_id);
            let status = item.status;
            if(observed) status = observed.status === 'pass' && observed.detector_exercised === true ? 'passed' : 'failed';
            if(active && currentId === item.scenario_id) status = 'running';
            else if(active && selected.has(item.scenario_id) && !['passed', 'failed'].includes(status)) status = 'queued';
            return {...item, ...(observed || {}), status};
        });
        const passed = items.filter(item => item.status === 'passed').length;
        const failed = items.filter(item => item.status === 'failed').length;
        const running = items.filter(item => ['running', 'queued'].includes(item.status)).length;
        const status = passed === items.length ? 'passed' : running ? 'running' : failed ? 'needs_attention' : 'not_run';
        const projected = {...failureChecklistCache, items, summary: {passed, failed, running, needed: items.length - passed, total: items.length, status}};
        renderFailureScenarioChecklist(projected);

        if(diagnosticChecklistCache?.items) {
            const overallItems = diagnosticChecklistCache.items.map(item => item.profile_id === 'synthetic_failure_scenarios.v1'
                ? {...item, status: status === 'needs_attention' ? 'failed' : status, detail: `${passed} of ${items.length} fault-injection checks passed.`, progress: {completed: passed, total: items.length}}
                : item);
            const overallPassed = overallItems.filter(item => item.status === 'passed').length;
            const overallComplete = overallItems.filter(item => ['passed', 'review_required'].includes(item.status)).length;
            renderDiagnosticCompletionChecklist({...diagnosticChecklistCache, items: overallItems, summary: {passed: overallPassed, complete: overallComplete, needed: overallItems.length - overallPassed, total: overallItems.length}});
        }
    }

    function renderWorkflowAvailability(availability) {
        workflowAvailabilityCache = availability || {};
        Object.entries(availability || {}).forEach(([profileId, state]) => {
            document.querySelectorAll(`[data-workflow-status="${profileId}"]`).forEach(node => {
                node.textContent = state.status || 'Blocked';
                node.className = `status-label ${state.executable ? 'diagnostics-ok' : 'status-label--attention'}`;
                node.title = (state.blocking_reasons || []).join('; ');
            });
        });
        const aux = availability?.['cyton_aux_clock_marker_probe.v1'];
        const auxButton = document.getElementById('runCytonAuxMatrix');
        if(auxButton) {
            auxButton.disabled = !aux?.executable;
            auxButton.title = (aux?.blocking_reasons || []).join('; ');
        }
        if(workflowLock) renderWorkflowLock(workflowLock);
    }

    const technicalUi = {
        'technical_validation_cyton_daisy_timing.v1': {statusId: 'cytonDaisyTimingStatus'},
    };

    function cytonDaisyTimingResultHtml(state, result) {
        const progress = state.progress || {};
        const documented = result.documented_transport || {};
        const cyton = result.cyton_group_summary || {};
        const daisy = result.daisy_group_summary || {};
        const observed = result.observed_daisy_minus_cyton_ms;
        return `<dl class="diagnostics-facts">
            <dt>Wireless recording</dt><dd>${esc(progress.wireless || 'waiting')}</dd>
            <dt>SD recording</dt><dd>${esc(progress.sd || 'waiting')}</dd>
            <dt>Marker / alignment</dt><dd>${esc(progress.alignment || 'waiting')}</dd>
            <dt>Elapsed</dt><dd>${esc(progress.elapsed_s ?? 0)} / ${esc(progress.duration_s ?? 25)} s</dd>
            <dt>Workflow stage</dt><dd>${esc(progress.stage || state.status || 'waiting')}</dd>
            <dt>Documented model</dt><dd>${esc(documented.model || 'BrainFlow 5.22.2 even Daisy then odd Cyton')}</dd>
            <dt>Observed model</dt><dd>${esc(result.observed_best_model || 'No model supported')}</dd>
            <dt>Cyton reconstruction quality</dt><dd>${cyton.median_normalized_rmse == null ? '--' : `median normalized RMSE ${esc(Number(cyton.median_normalized_rmse).toFixed(4))}`}</dd>
            <dt>Daisy reconstruction quality</dt><dd>${daisy.median_normalized_rmse == null ? '--' : `median normalized RMSE ${esc(Number(daisy.median_normalized_rmse).toFixed(4))}`}</dd>
            <dt>Effective Daisy-Cyton timing</dt><dd>${observed == null ? 'Not supported' : `${esc(Number(observed).toFixed(1))} ms (Daisy minus Cyton)`}</dd>
            <dt>Classification</dt><dd>${esc(String(result.classification || state.status || 'pending').replaceAll('_', ' '))}</dd>
            <dt>Correction applied</dt><dd>No</dd>
        </dl>${(result.limitations || []).map(reason => `<p class="diagnostics-blockers">${esc(reason)}</p>`).join('')}`;
    }

    function renderTechnicalWorkflow(state) {
        if(!state) return;
        const ui = technicalUi[state.workflow_profile];
        const node = ui && document.getElementById(ui.statusId);
        if(!node) return;
        const result = state.result || {};
        const technicalQcStatus = result.qc_status;
        const candidate = result.status === 'candidate_review_required';
        const recommendations = result.candidate_recommendations || {};
        const blockers = state.blocking_reasons || [];
        const reportUrl = state.publication
            ? `/api/diagnostics/testing/technical-workflows/${encodeURIComponent(state.workflow_id)}/report`
            : null;
        if(state.workflow_profile === 'technical_validation_cyton_daisy_timing.v1') {
            currentCytonDaisyTiming = state;
            // D5: Preparation step 3b (pre_run_timing_check.js) shows the same state.
            window.dispatchEvent(new CustomEvent('cyton-daisy-timing-state', {detail: state}));
        }
        node.innerHTML = `
            <div class="card-header"><strong>Current hardware quality check</strong><span class="status-label ${candidate || technicalQcStatus === 'not_evaluable' ? 'status-label--attention' : technicalQcStatus === 'failed' ? 'diagnostics-blockers' : technicalQcStatus === 'passed' || state.status === 'complete' ? 'diagnostics-ok' : ''}">${esc(candidate ? 'Candidate review needed' : technicalQcStatus ? `QC ${String(technicalQcStatus).replaceAll('_', ' ')}` : String(state.status || 'unknown').replaceAll('_', ' '))}</span></div>
            <dl class="diagnostics-facts">
                <dt>Current step</dt><dd>${esc(state.active_step || '--')}</dd>
                <dt>Run progress</dt><dd>${esc((state.completed_run_ids || []).length)} of ${esc((state.run_slots || []).length)}</dd>
                <dt>Clock / input</dt><dd>Real time / ${esc(['phantom', 'watermelon_phantom'].includes(state.input_type) ? 'Watermelon phantom' : 'Stable test input')}</dd>
                ${result.qc_status ? `<dt>Server QC result</dt><dd>${esc(String(result.qc_status).replaceAll('_', ' '))}</dd>` : ''}
                <dt>Scientific or formal effect</dt><dd>None</dd>
                <dt>Approval</dt><dd>${candidate ? 'Candidate only - investigator approval required' : 'No approval created'}</dd>
            </dl>
            ${state.workflow_profile === 'technical_validation_cyton_daisy_timing.v1' ? cytonDaisyTimingResultHtml(state, result) : ''}
            ${recommendations.candidate_post_restoration_waiting_interval_s != null ? `<p><strong>Candidate post-restoration wait:</strong> ${duration(recommendations.candidate_post_restoration_waiting_interval_s)}. One-second crop sufficient: ${esc(recommendations.current_one_second_leading_crop_sufficient)}.</p>` : ''}
            ${blockers.map(reason => `<p class="diagnostics-blockers">${esc(reason)}</p>`).join('')}
            ${state.status === 'awaiting_sd' ? `<div class="diagnostics-warning"><strong>Live acquisition complete</strong><span>Waiting for matched SD recording and clock alignment. Card file: ${esc(state.expected_sd_filename || 'OBCI_xx.TXT')}. Set EEG to Off, switch the board OFF, copy ${esc(state.expected_sd_filename || 'OBCI_xx.TXT')} to data/sd_dropzone/, put the card back, switch the board ON, set EEG to Real, then press "Recheck matched SD" (it scans the drop folder for that file itself).</span>${state.sd_scan && state.sd_scan.message ? `<span>Recheck: ${esc(state.sd_scan.message)}.</span>` : ''}</div><button class="btn btn--primary" type="button" data-technical-sd-recheck="${esc(state.workflow_id)}">Recheck matched SD</button>` : ''}
            ${reportUrl ? `<p><a class="btn btn--secondary" href="${reportUrl}" target="technical-qc-${esc(state.workflow_id)}">View detailed test report</a></p>` : ''}
            <details><summary>Advanced technical details</summary><pre>${esc(JSON.stringify({workflow_id: state.workflow_id, workflow_profile: state.workflow_profile, publication: state.publication}, null, 2))}</pre></details>`;
        node.querySelector('[data-technical-sd-recheck]')?.addEventListener('click', event => recheckTechnicalSd(event.currentTarget.dataset.technicalSdRecheck));
    }

    async function pollTechnicalWorkflow(workflowId) {
        try {
            const state = await apiGet(`/api/diagnostics/testing/technical-workflows/${encodeURIComponent(workflowId)}`);
            renderTechnicalWorkflow(state);
            if(!['queued', 'running'].includes(state.status)) {
                clearInterval(technicalPollTimers.get(workflowId));
                technicalPollTimers.delete(workflowId);
                window.refreshDiagnosticsTesting();
            }
        } catch(error) { log(`Hardware quality-check status failed: ${error.message}`, 'error'); }
    }

    async function startTechnicalWorkflow(profileId, payload) {
        const titles = {
            'technical_validation_cyton_daisy_timing.v1': 'Measure Cyton-Daisy Wireless timing',
        };
        const title = titles[profileId] || 'Hardware quality check';
        renderWorkflowLock({title, workflow_profile: profileId, status: 'starting'});
        log(`${title}: start requested.`);
        try {
            const state = await apiPost(`/api/diagnostics/testing/technical-workflows/${encodeURIComponent(profileId)}`, payload);
            renderTechnicalWorkflow(state);
            if(['queued', 'running'].includes(state.status)) {
                technicalPollTimers.set(state.workflow_id, setInterval(() => pollTechnicalWorkflow(state.workflow_id), 1000));
            }
            return state;
        } catch(error) {
            log(`Hardware quality check did not start: ${error.message}`, 'error');
            renderWorkflowLock(null);
            await window.refreshDiagnosticsTesting();
            // D5: the Preparation step shows why it did not start.
            return {status: 'blocked', error: error.message};
        }
    }

    async function recheckTechnicalSd(workflowId) {
        try {
            const state = await apiPost(`/api/diagnostics/testing/technical-workflows/${encodeURIComponent(workflowId)}/sd/recheck`, {});
            renderTechnicalWorkflow(state);
            if(state.sd_scan && state.sd_scan.message) log(`Recheck matched SD: ${state.sd_scan.message}.`, state.sd_scan.outcome === 'attached' ? 'success' : 'warning');
            log(state.status === 'awaiting_sd' ? 'Matched SD is not ready yet.' : 'Matched SD was checked and server QC continued.', state.status === 'awaiting_sd' ? 'warning' : 'success');
            window.refreshDiagnosticsTesting?.();
            return state;
        } catch(error) {
            log(`Matched SD could not be finalized: ${error.message}`, 'error');
            return {status: 'awaiting_sd', sd_scan: {outcome: 'error', message: `the recheck failed: ${error.message}`}};
        }
    }

    function savedExecutionSpeed(summary) {
        const clock = String(summary?.clock_mode || 'not recorded');
        const clockLabel = clock === 'virtual' ? '100x max virtual' : clock;
        const observed = Number(summary?.speed_up_factor);
        return Number.isFinite(observed) && observed > 1
            ? `${clockLabel} (observed ${observed.toFixed(1)}x)`
            : clockLabel;
    }

    function savedLaunchLabel(summary) {
        return summary?.launch_authority === 'explicit_diagnostics_api_post.v1'
            ? 'Explicit Diagnostic request'
            : 'Saved result; launch source not recorded';
    }

    function renderSavedResults(results) {
        const saved = Array.isArray(results) ? results : [];
        const profileAliases = {
            'Check one simulated Run': 'synthetic_single_run.v1',
            'Check the complete 24-Run experiment': 'synthetic_full_campaign.v1',
            'Check that bad data are rejected safely': 'synthetic_failure_scenarios.v1',
            'Board Clock & Marker Check': 'cyton_aux_clock_marker_probe.v1',
            'Cyton+Daisy SD Production Contract — Real Hardware': 'cyton_sd_production_contract_real_hardware.v1',
            'Measure Cyton-Daisy Wireless timing': 'technical_validation_cyton_daisy_timing.v1',
        };
        const savedIndex = document.getElementById('diagnosticsSavedResultsIndex');
        if(savedIndex) {
            const profiles = [
                ['synthetic_single_run.v1', 'Check one simulated Run', 'workflow-software-one-run'],
                ['synthetic_full_campaign.v1', 'Check the complete 24-Run experiment', 'workflow-software-full-campaign'],
                ['synthetic_failure_scenarios.v1', 'Check that bad data are rejected safely', 'workflow-software-failures'],
                ['cyton_aux_clock_marker_probe.v1', 'Board Clock & Marker Check', 'workflow-board-clock-marker'],
                ['cyton_sd_production_contract_real_hardware.v1', 'Cyton+Daisy SD Production Contract — Real Hardware', 'cytonSdContractCard'],
                ['technical_validation_cyton_daisy_timing.v1', 'Measure Cyton-Daisy Wireless timing', 'cytonDaisyTimingCard'],
            ];
            savedIndex.innerHTML = `<details class="diagnostics-saved-index-details"><summary class="card-header" style="cursor: pointer;"><span class="card-title">Saved results index</span></summary><ol class="diagnostics-saved-index">${profiles.map(([profileId, title, target]) => {
                const matching = saved.filter(item => (item.technical_details?.workflow_profile || profileAliases[item.test_name]) === profileId);
                const latest = matching[0];
                return `<li><a href="#${target}"><strong>${esc(title)}</strong><span>${esc(matching.length ? `${matching.length} saved result${matching.length === 1 ? '' : 's'} · latest ${latest.status}` : 'No saved result yet')}</span></a></li>`;
            }).join('')}</ol></details>`;
        }
        // P5: a saved result of a deleted workflow (dry hardware, phantom
        // reversal pair; P6: the refresh-settling measurement, Workflow 5) has
        // no history panel of its own any more; it is listed
        // under "Unassigned diagnostic records" so it stays reviewable.
        const historyProfiles = new Set([...document.querySelectorAll('[data-diagnostics-history]')]
            .map(panel => panel.dataset.diagnosticsHistory).filter(id => id !== '__unassigned__'));
        document.querySelectorAll('[data-diagnostics-history]').forEach(panel => {
            const profileId = panel.dataset.diagnosticsHistory;
            const matching = saved.filter(item => {
                const resultProfile = item.technical_details?.workflow_profile || profileAliases[item.test_name];
                return profileId === '__unassigned__'
                    ? !resultProfile || !historyProfiles.has(resultProfile)
                    : resultProfile === profileId;
            });
            const card = panel.closest('.workflow-card');
            let reportAction = card?.querySelector('[data-latest-test-report]');
            if(card && !reportAction && profileId !== '__unassigned__') {
                reportAction = document.createElement('a');
                reportAction.className = 'btn btn--secondary diagnostics-latest-report';
                reportAction.dataset.latestTestReport = profileId;
                reportAction.target = '_blank';
                reportAction.rel = 'noopener';
                const resultsContainer = panel.querySelector('[data-diagnostics-history-results]');
                if(resultsContainer) resultsContainer.before(reportAction);
                else panel.appendChild(reportAction);
            }
            const latestWithReport = matching.find(item => item.output?.url);
            if(reportAction) {
                reportAction.textContent = latestWithReport ? 'View latest detailed report' : 'Detailed report available after test';
                reportAction.setAttribute('aria-disabled', String(!latestWithReport));
                if(latestWithReport) reportAction.href = latestWithReport.output.url;
                else reportAction.removeAttribute('href');
            }
            let scientificAction = card?.querySelector('[data-generate-latest-scientific]');
            if(card && profileId === 'synthetic_full_campaign.v1' && !scientificAction) {
                scientificAction = document.createElement('button');
                scientificAction.className = 'btn btn--primary diagnostics-scientific-report-action';
                scientificAction.type = 'button';
                scientificAction.dataset.generateLatestScientific = '';
                reportAction?.after(scientificAction);
                scientificAction.addEventListener('click', event => generateSyntheticScientificReport(
                    event.currentTarget.dataset.workspaceId, event.currentTarget
                ));
            }
            const completedCampaign = matching.find(item => item.status === 'Passed');
            const completedScientific = completedCampaign?.technical_details?.result?.synthetic_scientific_review_report || {};
            if(scientificAction) {
                scientificAction.disabled = !completedCampaign;
                scientificAction.dataset.workspaceId = completedCampaign?.result_id || '';
                scientificAction.textContent = completedCampaign
                    ? (completedScientific.report_id ? 'Regenerate synthetic experiment report' : 'Generate synthetic experiment report')
                    : 'Complete all 24 Runs to generate experiment report';
            }
            let scientificReportLink = card?.querySelector('[data-latest-scientific-report]');
            if(card && profileId === 'synthetic_full_campaign.v1' && !scientificReportLink) {
                scientificReportLink = document.createElement('a');
                scientificReportLink.className = 'btn btn--secondary diagnostics-scientific-report-action';
                scientificReportLink.dataset.latestScientificReport = '';
                scientificReportLink.target = '_blank';
                scientificReportLink.rel = 'noopener';
                scientificAction?.after(scientificReportLink);
            }
            if(scientificReportLink) {
                const hasScientificReport = Boolean(completedCampaign && completedScientific.report_id);
                scientificReportLink.hidden = !hasScientificReport;
                scientificReportLink.textContent = 'Open current synthetic experiment report';
                if(hasScientificReport) {
                    scientificReportLink.href = `/api/diagnostics/testing/workspaces/${encodeURIComponent(completedCampaign.result_id)}/scientific-report/sealed`;
                } else {
                    scientificReportLink.removeAttribute('href');
                }
            }
            const count = panel.querySelector('[data-diagnostics-history-count]');
            const node = panel.querySelector('[data-diagnostics-history-results]');
            if(count) count.textContent = String(matching.length);
            if(!node) return;
            if(!matching.length) {
                node.className = 'diagnostics-history-list';
                node.innerHTML = `<p class="muted">${profileId === '__unassigned__' ? 'No unassigned records.' : 'No previous results for this test.'}</p>`;
                return;
            }
            node.className = 'diagnostics-history-list';
            node.innerHTML = matching.map(item => `<details class="diagnostics-history-entry">
                <summary>${profileId === '__unassigned__' ? `<span>${esc(item.test_name || 'Unnamed record')}</span>` : ''}<span>Finished ${esc(savedTimestamp(item.execution_summary?.completed_at || item.date))}</span><span class="status-label ${statusClass(item.status)}">${esc(item.status)}</span></summary>
                <div class="diagnostics-result-summary">
                    <span><small>Started</small>${esc(savedTimestamp(item.execution_summary?.started_at, 'Not recorded'))}</span>
                    <span><small>Finished</small>${esc(savedTimestamp(item.execution_summary?.completed_at || item.date))}</span>
                    <span><small>Launch</small>${esc(savedLaunchLabel(item.execution_summary))}</span>
                    <span><small>Equipment</small>${esc(item.equipment_type || '--')}</span>
                    <span><small>Input</small>${esc(item.input_type || '--')}</span>
                    <span><small>Speed</small>${esc(savedExecutionSpeed(item.execution_summary))}</span>
                    <span><small>Elapsed</small>${esc(duration(item.execution_summary?.elapsed_wall_time_s))}</span>
                    <span><small>Coverage</small>${esc(item.execution_summary ? `${Number(item.execution_summary.components_completed || 0)}/${Number(item.execution_summary.components_total || 0)} passed` : '--')}</span>
                    <span><small>Output</small>${item.output?.url ? `<a href="${esc(item.output.url)}" target="_blank" rel="noopener">${esc(item.output.label)}</a>` : esc(item.output?.label || '--')}</span>
                </div>
                <p>${esc(item.result_summary || '')}</p>
                <div class="diagnostics-history-meaning">
                    <p><strong>What was checked</strong><span>${esc((item.what_was_checked || []).join('; ') || '--')}</span></p>
                    <p><strong>What passed</strong><span>${esc((item.what_passed || []).join('; ') || 'No passed checks recorded')}</span></p>
                    <p><strong>What failed</strong><span>${esc((item.what_failed || []).join('; ') || 'No failures recorded')}</span></p>
                    <p><strong>What this does not prove</strong><span>${esc((item.does_not_prove || []).join('; ') || '--')}</span></p>
                    <p><strong>Recommended next step</strong><span>${esc(item.next_action || '--')}</span></p>
                </div>
                <details><summary>Technical details</summary><pre>${esc(JSON.stringify(item.technical_details || {}, null, 2))}</pre></details>
            </details>`).join('');
        });
    }

    async function generateSyntheticScientificReport(workspaceId, button) {
        if(!workspaceId || button?.disabled) return;
        const reportWindow = window.open('about:blank', '_blank');
        if(reportWindow) reportWindow.document.body.textContent = 'Generating the synthetic-marked Experiment 1 report…';
        const original = button?.textContent || 'Generate synthetic experiment report';
        if(button) {
            button.disabled = true;
            button.textContent = 'Generating and verifying report…';
        }
        try {
            const generated = await apiPost(`/api/diagnostics/testing/workspaces/${encodeURIComponent(workspaceId)}/scientific-report`, {});
            if(reportWindow) reportWindow.location.replace(generated.report_url);
            else window.open(generated.report_url, '_blank', 'noopener');
            log(`Synthetic experiment-format report ${generated.outcome || 'ready'}.`, 'success');
            if(button) button.textContent = 'Open regenerated synthetic experiment report';
            window.refreshDiagnosticsTesting?.();
        } catch(error) {
            reportWindow?.close();
            log(`Synthetic experiment-format report failed: ${error.message}`, 'error');
            if(button) button.textContent = original;
        } finally {
            if(button) button.disabled = false;
        }
    }

    // pm224: "technical-validation set" is a SIGNATURE item (recorded when the protocol is
    // signed), not a campaign. The server's sentence may use either wording; both match,
    // and the page shows the signature wording.
    const VALIDATION_ITEMS_PATTERN = /technical-validation set|signature's validation items/i;
    function plainBlockerText(reason) {
        return String(reason).replace(/(the )?(signed )?technical-validation set/gi, (m, the) => (the ? "the signature's validation items" : "signature's validation items"))
            .replace(/^signature's/, "Signature's")
            .replace(/validation items is\b/g, 'validation items are');
    }
    function hstWords(text) {
        const shared = window.PreRunSharedState;
        return shared && typeof shared.hstWords === 'function' ? shared.hstWords(text) : text;
    }

    function blockerTarget(reason) {
        // P6: the Main settling line is the signed headset response
        // check, recorded by the Protocol signature (Pre-run, step 5).
        if(/refresh settling/i.test(reason)) return 'pre-run-step-approvals';
        if(/impedance measurement/i.test(reason)) return 'pre-run-step-approvals';
        if(/phantom.*policy/i.test(reason)) return 'pre-run-step-approvals';
        if(/operational QC/i.test(reason)) return 'pre-run-step-approvals';
        if(VALIDATION_ITEMS_PATTERN.test(reason)) return 'pre-run-step-approvals';
        return null;
    }

    // UX_CLARITY_TEST_LIST.md state 22: a blocking reason that matches none
    // of blockerTarget's six regexes rendered as plain red text with no
    // Review button at all -- silent degradation, same failure shape as the
    // Pre-run action buttons. Callers use this for the button label/target
    // instead of skipping the button on a null blockerTarget result.
    function blockerTargetOrFallback(reason) {
        return blockerTarget(reason) || 'section-main-readiness';
    }

    // Hardware session 8 (b7): under the purpose "hardware_system_test" the
    // Main-only blockers are not errors for THIS test -- they are what must be
    // true before Main. Presentation only: the server's blocker list (and the
    // Main gate that uses it) is unchanged; the same reasons still block Main.
    const MAIN_ONLY_BLOCKER_PATTERNS = [
        /timing verdict/i,
        VALIDATION_ITEMS_PATTERN,
        /preregistration freeze/i,
        /Main collection phase has not started/i,
        /refresh settling duration is absent/i,
    ];
    function isMainOnlyBlocker(reason) {
        return MAIN_ONLY_BLOCKER_PATTERNS.some(re => re.test(String(reason)));
    }
    // "Approved refresh settling duration is absent" is read from the
    // MAIN-scoped refresh-settling approval (a signed headset-response-check
    // line stored for purpose "main"), not from the headset response check
    // this test used -- so it can be absent even though the check passed.
    function neutralBlockerText(reason) {
        if(/refresh settling duration is absent/i.test(reason)) {
            return 'No Main-scoped refresh-settling approval is on record (this reads the Main-scoped signature, not the headset response check this test used)';
        }
        return plainBlockerText(reason);
    }

    // pm218: the freeze items. When nothing else is left the card says the study is
    // waiting for the freeze instead of "blocked". Display only.
    const FREEZE_ABSENT = 'Preregistration freeze is absent';
    const FREEZE_ITEMS = [FREEZE_ABSENT, 'Main collection phase has not started'];
    const READINESS_TIMEOUT_MS = 60000;

    let lastReadiness = null;
    let readinessCheckedAt = '';
    let readinessFailedAt = '';      // set while the latest read failed
    let readinessReadSeq = 0;        // order in which reads were started
    let readinessShownSeq = 0;       // an older read never replaces a newer one

    function clockTime() {
        const now = new Date();
        return [now.getHours(), now.getMinutes(), now.getSeconds()].map(n => String(n).padStart(2, '0')).join(':');
    }

    // The outcome of read ``seq``: the server's readiness, or null when it could not be read.
    function takeReadiness(seq, readiness) {
        if(seq < readinessShownSeq) return;
        readinessShownSeq = seq;
        if(readiness) {
            readinessCheckedAt = clockTime();
            readinessFailedAt = '';
            renderReadiness(readiness);
            return;
        }
        readinessFailedAt = clockTime();
        if(lastReadiness) { renderReadiness(lastReadiness); return; }
        const node = document.getElementById('mainExperimentReadiness');
        if(node) node.innerHTML = `
            <div class="card-header"><h3 class="card-title">Main Experiment readiness could not be checked</h3>
                <span class="status-label status-label--attention">Not checked</span></div>
            <p>The check at ${esc(readinessFailedAt)} failed. Open Preparation again to retry.</p>`;
    }

    function renderReadiness(readiness) {
        const node = document.getElementById('mainExperimentReadiness');
        if(!node || !readiness) return;
        lastReadiness = readiness;
        const allBlockers = readiness.blocking_reasons || [];
        const purpose = window.PreRunSharedState && typeof window.PreRunSharedState.purpose === 'function'
            ? window.PreRunSharedState.purpose() : null;
        const systemTest = purpose === 'hardware_system_test';
        const blockers = systemTest ? allBlockers.filter(reason => !isMainOnlyBlocker(reason)) : allBlockers;
        const neededBeforeMain = systemTest ? allBlockers.filter(isMainOnlyBlocker) : [];
        const neutralHtml = neededBeforeMain.length
            ? `<div class="diagnostics-neutral-note" data-main-only-list><p><strong>Needed before Main, not for this test</strong> (${esc(hstWords('this is a hardware system test'))}; these do not stop it):</p><ul>${neededBeforeMain.map(reason => `<li data-main-only-blocker>${esc(neutralBlockerText(reason))}</li>`).join('')}</ul></div>`
            : '';
        const stale = Boolean(readinessFailedAt);
        const waitingForFreeze = blockers.includes(FREEZE_ABSENT) && blockers.every(reason => FREEZE_ITEMS.includes(reason));
        let heading = blockers.length ? 'Main Experiment is blocked'
            : (neededBeforeMain.length ? 'Main Experiment is not yet available (not needed for this test)' : 'Main Experiment prerequisites are complete');
        let labelText = blockers.length ? 'Blocked' : (neededBeforeMain.length ? 'Not for this test' : 'Ready');
        let labelClass = blockers.length ? 'status-label--attention' : (neededBeforeMain.length ? 'diagnostics-neutral-note' : 'diagnostics-ok');
        let intro = blockers.length ? 'Complete the required equipment checks and investigator approvals before collection.' : '';
        if(waitingForFreeze) {
            heading = labelText = 'Not started: waiting for the freeze';
            labelClass = 'diagnostics-neutral-note';
            intro = 'Only the freeze items below remain. See "Freeze for Main" on the Campaign page.';
        }
        let checked = `Main readiness checked at ${readinessCheckedAt}.`;
        if(stale) {
            heading = 'Main Experiment readiness could not be re-checked';
            labelText = 'Out of date';
            labelClass = 'status-label--attention';
            checked = `The re-check at ${readinessFailedAt} failed. What follows was checked at ${readinessCheckedAt} and may be out of date. Open Preparation again to retry.`;
        }
        node.innerHTML = `
            <div class="card-header"><h3 class="card-title">${heading}</h3>
                <span class="status-label ${labelClass}">${labelText}</span></div>
            <p data-readiness-checked>${esc(checked)}</p>
            ${intro ? `<p>${esc(intro)}</p>` : ''}
            ${blockers.length ? `<div class="diagnostics-history-meaning">${blockers.map(reason => { const target = blockerTargetOrFallback(reason); return `<p><strong>${esc(plainBlockerText(reason))}</strong><button class="btn btn--secondary btn--level-secondary" type="button" data-readiness-target="${esc(target)}">Review</button></p>`; }).join('')}</div>` : ''}
            ${neutralHtml}
            <button class="btn btn--level-secondary" type="button" data-open-main-experiment>Open Main Experiment page</button>
            <details><summary class="btn--level-secondary">Show detailed server checks</summary>
                <dl class="diagnostics-facts">
                    <dt>Study phase</dt><dd>${esc(readiness.study_phase)}</dd>
                    <dt>Current slot</dt><dd>${esc(readiness.current_slot ?? '--')}</dd>
                    <dt>Accepted Runs</dt><dd>${esc(readiness.accepted_runs)} / ${esc(Number(readiness.planned_run_count) > 0 ? readiness.planned_run_count : 24)}</dd>
                    <dt>Reversal pair</dt><dd>${esc(readiness.reversal_pair ?? '--')} / 12</dd>
                    <dt>Operational QC threshold authority</dt><dd>${esc(typeof readiness.threshold_authority === 'object' ? 'Approved authority present' : 'Approval required')}</dd>
                    <dt>Impedance measurement method</dt><dd>${esc(readiness.impedance_measurement_method?.method_id || 'Not approved')} (${esc(readiness.impedance_measurement_method?.status || 'absent')})</dd>
                    <dt>Phantom contact policy</dt><dd>${esc(readiness.phantom_contact_policy?.policy_id || 'Not approved')} (${esc(readiness.phantom_contact_policy?.status || 'absent')})</dd>
                    <dt>Collection lock</dt><dd>${readiness.collection_lock ? 'Locked' : 'Open'}</dd>
                    <dt>Analysis lock</dt><dd>${readiness.analysis_lock ? 'Locked' : 'Open'}</dd>
                </dl>
                <div class="${blockers.length ? 'diagnostics-blockers' : 'diagnostics-ok'}">
                    ${blockers.length ? `<strong>Blocking reasons:</strong><ul>${blockers.map(reason => `<li>${esc(plainBlockerText(reason))}</li>`).join('')}</ul>` : (neededBeforeMain.length ? esc(hstWords('No blocker applies to this hardware system test.')) : (stale ? 'No blocker was listed at that check.' : 'All backend readiness checks pass.'))}
                </div>
            </details>`;
        // This card sits on the Pre-run page, which is patched in place
        // (static/modules/core/no_redraw.js): a kept button already has its
        // listener, so each one is bound once, not once per repaint.
        const bindClickOnce = (el, tag, handler) => {
            if(!el) return;
            if(window.NoRedraw) window.NoRedraw.bindOnce(el, 'click', tag, handler);
            else el.addEventListener('click', handler);
        };
        bindClickOnce(node.querySelector('[data-open-main-experiment]'), 'readiness-open-main', () => {
            document.querySelector('.nav-tab[data-target="view-experiments"]')?.click();
        });
        node.querySelectorAll('[data-readiness-target]').forEach(button => bindClickOnce(button, 'readiness-target', event => {
            document.getElementById(event.currentTarget.dataset.readinessTarget)?.scrollIntoView({behavior: 'smooth', block: 'start'});
        }));
    }

    document.addEventListener('pre-run-purpose-changed', () => { if(lastReadiness) renderReadiness(lastReadiness); });

    // pm218: read the card again on an event (Preparation opened, a signature or
    // a device-mode change), never on a timer. One read at a time; a change that
    // arrives while one is under way gives exactly one more.
    // S1 (T-457): the card has its own small route, evaluated off the server's event
    // loop. While a campaign or a Diagnostics recording is running the page does not
    // read it at all (it keeps the card it has); it reads once when the recording ends.
    let readinessReading = false;
    let readinessReadAgain = false;
    let readinessDeferred = false;
    function recordingNow() {
        const campaign = window.PreRunCampaign;
        const status = campaign && typeof campaign.__last === 'function' ? campaign.__last() : null;
        const campaignRunning = Boolean(status && typeof campaign.isRunningState === 'function' && campaign.isRunningState(status));
        return campaignRunning || Boolean(workflowLock);
    }
    window.operatorRecordingNow = recordingNow; // pm363: the sequence preview waits the same way
    function readDeferredReadiness() {
        if(!recordingNow()) window.readDeferredAliasingSequencePreview?.();
        if(readinessDeferred && !recordingNow()) {
            readinessDeferred = false;
            window.refreshMainReadiness();
        }
    }
    window.refreshMainReadiness = async function refreshMainReadiness() {
        if(recordingNow()) { readinessDeferred = true; return; }
        if(readinessReading) { readinessReadAgain = true; return; }
        readinessReading = true;
        try {
            do {
                readinessReadAgain = false;
                const seq = ++readinessReadSeq;
                let readiness = null;
                try {
                    const reply = await apiGet('/api/diagnostics/main-readiness', { timeoutMs: READINESS_TIMEOUT_MS });
                    readiness = reply && reply.main_experiment_readiness;
                } catch(error) {
                    log(`Main readiness could not be checked: ${error.message}`, 'error');
                }
                takeReadiness(seq, readiness);
            } while(readinessReadAgain && !recordingNow());
            if(readinessReadAgain) { readinessReadAgain = false; readinessDeferred = true; }
        } finally {
            readinessReading = false;
        }
    };
    ['pre-run-signature-changed', 'pre-run-devices-changed'].forEach(name => {
        document.addEventListener(name, () => window.refreshMainReadiness());
    });
    // The campaign page announces each status it shows (pre_run_campaign.js renderStatus).
    document.addEventListener('pre-run-campaign-status', readDeferredReadiness);

    function renderCytonAuxProbe(state) {
        const node = document.getElementById('cytonAuxProbeStatus');
        if(!node || !state) return;
        const stops = state.live_stop_byte_counts || {};
        const stopSummary = Object.entries(stops).filter(([, count]) => Number(count) > 0)
            .map(([stop, count]) => `${stop}:${count}`).join(' · ') || '--';
        const failures = state.failure_reasons || [];
        node.innerHTML = `
            <div class="diagnostics-warning"><strong>Hardware quality check only</strong><span>No scientific spectra or statistics are generated.</span></div>
            <dl class="diagnostics-facts">
                <dt>Status</dt><dd>${esc(String(state.status || 'idle').replaceAll('_', ' '))}</dd>
                <dt>Device / firmware</dt><dd>${esc(state.device_identity ?? '--')} / ${esc(state.firmware ?? '--')}</dd>
                <dt>Daisy / SD</dt><dd>${esc(state.daisy_attached ?? '--')} / ${esc(state.sd_enabled)}</dd>
                <dt>Packet gaps</dt><dd>${esc(state.packet_gaps ?? 0)}</dd>
                <dt>Classification</dt><dd>${esc(state.capability_classification)}</dd>
                <dt>Approval effect</dt><dd>None — investigator review is required</dd>
            </dl>
            <details><summary>Technical probe details</summary><dl class="diagnostics-facts">
                <dt>Current case</dt><dd>${esc(state.current_case ?? '--')}</dd>
                <dt>Board mode / timestamp</dt><dd>${esc(state.current_board_mode)} / ${esc(state.timestamp_state)}</dd>
                <dt>Stop bytes</dt><dd>${esc(stopSummary)}</dd>
                <dt>Raw AUX</dt><dd>${esc(state.raw_aux_bytes ?? '--')}</dd>
                <dt>Board time</dt><dd>${esc(state.parsed_board_time_ms ?? '--')}</dd>
                <dt>Marker values</dt><dd>${esc(JSON.stringify(state.marker_values || []))}</dd>
                <dt>Production promotion</dt><dd>Disabled pending sealed hardware evidence and investigator approval</dd>
            </dl></details>
            ${failures.map(value => `<p class="diagnostics-blockers">${esc(value)}</p>`).join('')}`;
        const complete = state.status === 'completed' && state.publication;
        const download = document.getElementById('downloadCytonAuxEvidence');
        const report = document.getElementById('openCytonAuxReport');
        if(download) download.hidden = !complete;
        if(report) report.hidden = !complete;
    }

    async function pollCytonAuxProbe() {
        try {
            const state = await apiGet('/api/diagnostics/testing/cyton-aux-probe');
            renderCytonAuxProbe(state);
            if(!['queued', 'running', 'stopping'].includes(state.status) && auxProbePollTimer) {
                clearInterval(auxProbePollTimer);
                auxProbePollTimer = null;
                window.refreshDiagnosticsTesting?.();
            }
        } catch(error) { log(`Cyton AUX probe status failed: ${error.message}`, 'error'); }
    }

    async function startCytonAuxProbe(caseId) {
        const payload = {
            case_id: caseId,
            daisy_attached: Boolean(document.getElementById('cytonAuxProbeDaisy')?.checked),
            sd_enabled: Boolean(document.getElementById('cytonAuxProbeSd')?.checked),
            sd_source_by_case: {},
        };
        renderWorkflowLock({title: 'Board Clock & Marker Check', workflow_profile: 'cyton_aux_clock_marker_probe.v1', status: 'starting'});
        log('Board Clock & Marker Check: start requested.');
        try {
            renderCytonAuxProbe(await apiPost('/api/diagnostics/testing/cyton-aux-probe', payload));
            if(auxProbePollTimer) clearInterval(auxProbePollTimer);
            auxProbePollTimer = setInterval(pollCytonAuxProbe, 500);
        } catch(error) {
            log(`Cyton AUX probe did not start: ${error.message}`, 'error');
            renderWorkflowLock(null);
            await pollCytonAuxProbe();
            window.refreshDiagnosticsTesting?.();
        }
    }

    const cytonSdSteps = [
        ['Confirm hardware', 'Check Daisy, microSD, Cyton battery power, and the USB dongle.'],
        ['Record the 3.5-minute hardware test', 'The backend owns timing, phases, and marker emission.'],
        ['Close the SD recording', 'Send the close command and complete the required wait.'],
        ['Remove microSD and upload the original file', 'Upload the unchanged OBCI_XX.TXT from this validation.'],
        ['Validate raw SD and compare Wireless evidence', 'Run the independent oracle, production parser, and parity checks.'],
        ['Review PASS / FAIL gates', 'Review every gate; this remains technical validation only.'],
    ];

    const cytonSdUnfinished = new Set(['PREFLIGHT', 'RUNNING', 'SAFE_STOPPING', 'AWAITING_SD_UPLOAD', 'VALIDATING_RAW_SD', 'VALIDATING_PRODUCTION_PATH']);
    const cytonSdRealtime = new Set(['PREFLIGHT', 'RUNNING', 'SAFE_STOPPING']);

    function cytonSdStatusLabel(status) {
        return ({
            NOT_RUN: 'Not run', PREFLIGHT: 'Preparing hardware', RUNNING: 'Hardware recording in progress',
            SAFE_STOPPING: 'Completing SD close sequence', AWAITING_SD_UPLOAD: 'Waiting for SD file',
            VALIDATING_RAW_SD: 'Validating original SD file', VALIDATING_PRODUCTION_PATH: 'Comparing production parser',
            PASS: 'Passed', FAIL: 'Failed', ABORTED: 'Aborted', ERROR: 'Error',
        })[status] || String(status || 'Unknown').replaceAll('_', ' ');
    }

    function cytonSdPhaseLabel(phase) {
        return ({
            establishing_marker_mode: 'Pausing the physical stream and confirming marker mode',
            opening_production_sd: 'Opening board SD recording', leading_quiet: 'Leading quiet interval',
            marker_alphabet_sweep: 'Sending marker alphabet sweep', quiet_between_marker_phases: 'Quiet interval between marker phases',
            experiment1_semantic_frames: 'Sending Experiment 1 semantic frames', sustained_streaming: 'Completing timed acquisition',
            production_safe_close: 'Sending SD close command and waiting', awaiting_original_board_file: 'Hardware recording complete; upload the original board file',
            independent_raw_oracle: 'Validating exact raw bytes with the independent oracle',
            production_parser_and_semantic_normalization: 'Comparing the production parser and marker normalization',
            operator_safe_stop_requested: 'Operator stop requested; preserving partial evidence',
        })[phase] || String(phase || 'Not started').replaceAll('_', ' ');
    }

    function cytonSdStepIndex(status) {
        if(status === 'NOT_RUN') return 0;
        if(['PREFLIGHT', 'RUNNING'].includes(status)) return 1;
        if(status === 'SAFE_STOPPING') return 2;
        if(status === 'AWAITING_SD_UPLOAD') return 3;
        if(['VALIDATING_RAW_SD', 'VALIDATING_PRODUCTION_PATH'].includes(status)) return 4;
        return 5;
    }

    function renderCytonSdSteps(status) {
        const node = document.getElementById('cytonSdContractSteps');
        if(!node) return;
        const active = cytonSdStepIndex(status);
        node.innerHTML = cytonSdSteps.map(([title, detail], index) => `
            <li class="cyton-sd-step ${index < active ? 'is-complete' : index === active ? 'is-active' : ''}">
                <span class="cyton-sd-step__number">${index < active ? '✓' : index + 1}</span>
                <span><strong>Step ${index + 1} — ${esc(title)}</strong><small>${esc(detail)}</small></span>
            </li>`).join('');
    }

    function gateResult(value) {
        if(value === true) return ['PASS', 'diagnostics-ok'];
        if(value === false) return ['FAIL', 'diagnostics-blockers'];
        return ['NOT EVALUABLE', 'status-label--attention'];
    }

    function renderCytonSdGateTable(state) {
        const result = state.result || {};
        if(!Object.keys(result).length) return '';
        const oracle = result.oracle || {};
        const firmwareOk = Boolean(result.firmware_identity?.identity || state.firmware_identity?.identity);
        const daisyOk = result.daisy_confirmation ?? state.daisy_confirmed;
        const aux = result.aux_format_result || oracle.aux_format || {};
        const auxDetail = Number.isFinite(Number(aux.rows_with_aux)) && Number.isFinite(Number(aux.complete_row_count))
            ? `AUX present on ${Number(aux.rows_with_aux).toLocaleString()}/${Number(aux.complete_row_count).toLocaleString()} complete rows; marker mode requires every row.`
            : 'The board must acknowledge marker mode and write AUX1 on every complete SD row.';
        const rows = [
            ['Hardware / firmware', firmwareOk, firmwareOk ? 'Firmware identity was established for the real-board run.' : 'Firmware identity was not established.'],
            ['Daisy 16-channel', daisyOk, daisyOk ? 'The validation recorded a 16-channel Cyton+Daisy configuration.' : 'A 16-channel Daisy configuration was not established.'],
            ['Raw SD format', result.row_format_result?.passed ?? oracle.row_format?.passed, 'Exact stock HEX rows and column structure.'],
            ['Marker mode / AUX', aux.passed ?? aux.marker_mode_established, auxDetail],
            ['250 SPS SD path', result.effective_rate_result?.passed ?? oracle.effective_rate?.passed, 'Physical SD sampling-rate contract.'],
            ['Counter continuity', result.counter_continuity_result?.passed ?? oracle.counter_continuity?.passed, 'Modulo-256 physical counter sequence.'],
            ['SD write overruns', result.write_overrun_result?.passed ?? oracle.sd_write_health?.passed, 'Stock write-performance metadata.'],
            ['Marker alphabet', result.alphabet_sweep_result?.passed ?? oracle.alphabet_sweep?.passed, 'Exact safe marker bytes and quiet boundary.'],
            ['Semantic frames', result.independent_semantic_decode_result?.passed ?? oracle.semantic_decode?.passed, 'Independent semantic-frame recovery.'],
            ['Independent oracle', result.status === 'PASS' ? true : oracle.passed, 'Raw-source validation independent of the production parser.'],
            ['Production parser parity', result.independent_vs_production_parity?.passed, 'Independent and production projections agree.'],
            ['Wireless ↔ SD event parity', result.wireless_vs_sd_event_parity?.passed, 'Recovered semantic identities agree across paths.'],
            ['Affine alignment', result.affine_alignment_result?.fit_available, 'A cross-path affine mapping can be constructed.'],
        ];
        return `<table class="diagnostics-table"><thead><tr><th>Gate</th><th>Result</th><th>Meaning</th></tr></thead><tbody>${rows.map(([label, value, detail]) => {
            const [text, css] = gateResult(value);
            return `<tr><td>${esc(label)}</td><td class="${css}">${text}</td><td>${esc(detail)}</td></tr>`;
        }).join('')}</tbody></table>`;
    }

    function renderCytonSdMonitor(state) {
        const status = String(state.status || 'NOT_RUN');
        const live = cytonSdRealtime.has(status) && state.runtime_attached !== false;
        const overlay = document.getElementById('cytonSdRunOverlay');
        const reopen = document.getElementById('reopenCytonSdMonitor');
        const node = document.getElementById('cytonSdRunMonitor');
        if(!live) {
            cytonSdMonitorMinimized = false;
            if(overlay) overlay.hidden = true;
            if(reopen) reopen.hidden = true;
            return;
        }
        if(cytonSdMonitorMinimized) {
            if(overlay) overlay.hidden = true;
            if(reopen) reopen.hidden = false;
            return;
        }
        if(reopen) reopen.hidden = true;
        if(!node || !overlay) return;
        try {
            const elapsed = Math.max(0, Number(state.elapsed_s) || 0);
            const planned = Math.max(1, Number(state.test_duration_s) || 210);
            const remaining = Math.max(0, planned - elapsed);
            const board = state.board_identity || {};
            const template = document.createElement('template');
            template.innerHTML = `
                <p class="cyton-sd-monitor-lead"><strong>${esc(cytonSdStatusLabel(status))}</strong><span>${esc(cytonSdPhaseLabel(state.phase))}</span></p>
                <label>Timed acquisition progress — ${esc(duration(elapsed))} elapsed · ${esc(duration(remaining))} remaining of ${esc(duration(planned))}<progress max="${esc(planned)}" value="${esc(Math.min(elapsed, planned))}"></progress></label>
                <div class="cyton-sd-monitor-grid">
                    <div><small>Test identity</small><strong>Cyton+Daisy SD Production Contract</strong></div>
                    <div><small>Current status</small><strong>${esc(cytonSdStatusLabel(status))}</strong></div>
                    <div><small>Current phase</small><strong>${esc(cytonSdPhaseLabel(state.phase))}</strong></div>
                    <div><small>Elapsed / planned</small><strong>${esc(duration(elapsed))} / ${esc(duration(planned))}</strong></div>
                    <div><small>Marker bytes sent</small><strong>${esc(state.marker_bytes_sent || 0)}</strong></div>
                    <div><small>Wireless marker observations</small><strong>${esc(state.wireless_markers_observed || 0)}</strong></div>
                    <div><small>Board</small><strong>${esc(board.hardware_description || board.board_family || 'Cyton+Daisy')}</strong></div>
                    <div><small>Firmware / channels</small><strong>${esc(state.firmware_identity?.identity || board.firmware_version || 'Not reported')} · ${esc(board.configured_channel_count || 16)} channels</strong></div>
                    <div><small>SD command</small><strong>${esc(state.sd_command || 'G')} (${esc(state.sd_duration || '1hr')})</strong></div>
                    <div><small>Validation ID</small><strong>${esc(state.validation_id || 'Pending')}</strong></div>
                </div>`;
            node.replaceChildren(template.content.cloneNode(true));
            node.classList.remove('cyton-sd-monitor--error');
            const stop = document.getElementById('cytonSdOverlayStop');
            if(stop) { stop.disabled = status === 'SAFE_STOPPING'; stop.textContent = status === 'SAFE_STOPPING' ? 'STOPPING...' : 'STOP TEST'; }
            overlay.hidden = false;
        } catch(error) {
            node.textContent = '';
            node.classList.add('cyton-sd-monitor--error');
            const heading = document.createElement('strong');
            heading.textContent = 'Live monitor rendering failed';
            const detail = document.createElement('p');
            detail.textContent = `${cytonSdStatusLabel(status)} — ${cytonSdPhaseLabel(state.phase)}. The backend diagnostic continues; use Stop if required.`;
            node.append(heading, detail);
            overlay.hidden = false;
            window.reportClientDiagnostic?.('cyton_sd_monitor_render_error', 'error', error, {status, phase: state.phase || null});
            log('Cyton SD live monitor rendering failed; a safe fallback monitor is shown.', 'error');
        }
    }

    function renderCytonSdControls(state) {
        const status = String(state.status || 'NOT_RUN');
        const sourceIdentity = state.runtime_source_identity || {};
        const sourceReady = sourceIdentity.hardware_validation_source_ready === true;
        const start = document.getElementById('startCytonSdContract');
        const stop = document.getElementById('stopCytonSdContract');
        const preflight = document.getElementById('cytonSdPreflight');
        const upload = document.getElementById('cytonSdContractUpload');
        if(stop) stop.hidden = true;
        if(preflight) preflight.hidden = cytonSdUnfinished.has(status);
        if(upload) upload.hidden = status !== 'AWAITING_SD_UPLOAD';
        if(!start) return;
        start.disabled = false;
        start.hidden = status === 'AWAITING_SD_UPLOAD';
        if(['NOT_RUN', 'PASS', 'FAIL', 'ABORTED', 'ERROR'].includes(status)) start.textContent = status === 'NOT_RUN' ? 'START TEST' : 'RUN NEW TEST';
        else if(['PREFLIGHT', 'RUNNING'].includes(status)) start.textContent = 'STOP TEST';
        else if(status === 'SAFE_STOPPING') { start.textContent = 'STOPPING...'; start.disabled = true; }
        else if(['VALIDATING_RAW_SD', 'VALIDATING_PRODUCTION_PATH'].includes(status)) { start.textContent = 'VALIDATING...'; start.disabled = true; }
        if(['NOT_RUN', 'PASS', 'FAIL', 'ABORTED', 'ERROR'].includes(status) && !sourceReady) {
            start.disabled = true;
            start.title = sourceIdentity.remediation || 'Start a fresh backend from a clean matching repository before real-hardware validation.';
        } else {
            start.removeAttribute('title');
        }
    }

    function renderCytonSdContract(state) {
        const node = document.getElementById('cytonSdContractStatus');
        if(!node || !state) return;
        currentCytonSdContractState = state;
        const conflict = document.getElementById('cytonSdConflict');
        if(conflict) conflict.hidden = true;
        const status = String(state.status || 'NOT_RUN');
        const terminal = ['PASS', 'FAIL', 'ABORTED', 'ERROR'].includes(status);
        const result = state.result || {};
        const sourceIdentity = state.runtime_source_identity || state.software_identity || {};
        const sourceReady = sourceIdentity.hardware_validation_source_ready === true;
        const failures = state.failure_reasons || result.failure_reasons || [];
        const failureText = failures.map(value => typeof value === 'string' ? value : `${value.code || 'FAIL'}: ${value.detail || ''}`);
        const badge = document.getElementById('cytonSdContractBadge');
        if(badge) {
            badge.textContent = cytonSdStatusLabel(status);
            badge.className = `status-label ${status === 'PASS' ? 'diagnostics-ok' : ['FAIL', 'ERROR'].includes(status) ? 'diagnostics-blockers' : 'status-label--attention'}`;
        }
        const expected = Number(state.expected_marker_count) || 0;
        const observed = Number(state.wireless_markers_observed) || 0;
        const awaiting = status === 'AWAITING_SD_UPLOAD';
        const closeComplete = ['confirmed_command_and_close_delay', 'command_sent_and_delay_completed'].includes(state.safe_close_status);
        const boardCloseAcknowledged = state.close_evidence?.board_acknowledged_close === true;
        const filename = state.expected_obci_filename;
        const wirelessWarning = awaiting && observed === 0 ? `<div class="diagnostics-warning cyton-sd-wireless-warning"><strong>Wireless marker capture observed no marker evidence (${observed}/${esc(expected || state.marker_bytes_sent || 0)}).</strong><span>Upload the original SD file anyway: the SD result is required to determine whether the problem is Wireless-only, SD-only, or shared. This validation cannot pass unless the existing parity gates are satisfied.</span></div>` : '';
        const sourceWarning = sourceReady ? '' : `<div class="diagnostics-warning diagnostics-blockers"><strong>START TEST blocked - backend source identity is unsafe</strong><span>${esc(sourceIdentity.remediation || 'Stop this backend and start one fresh backend from a clean matching repository.')}</span></div>`;
        const awaitingSummary = awaiting ? `
            <h4>HARDWARE RECORDING COMPLETE — SD FILE REQUIRED</h4>
            <p><strong>Continue current validation:</strong> upload the original board file; do not start another hardware recording.</p>
            ${wirelessWarning}
            <div class="diagnostics-warning"><strong>${closeComplete ? 'SD close sequence completed' : 'SD close state requires review'}</strong><span>${closeComplete ? (boardCloseAcknowledged ? 'The board returned its SD-close metrics and the application completed the required wait. The original board file is still required for independent validation.' : 'The application sent the close command and completed the required wait. This saved run has no positive board acknowledgement. The uploaded board file is still required to verify that the SD recording was written correctly.') : 'The available state does not prove that the close command and required wait both completed.'}</span></div>
            <p><strong>${filename ? `Board filename reported: ${esc(filename)}` : 'Board filename not available from this firmware/streaming response.'}</strong><br>On the microSD card, select the OBCI_XX.TXT created during this validation. Upload the original file unchanged. The validator will verify its contents against this validation's marker manifest.</p>` : '';
        node.innerHTML = `
            ${sourceWarning}
            <div class="diagnostics-warning"><strong>Technical validation only</strong><span>Scientific authority: false · Main slot effect: none · No automatic hardware or methodology approval.</span></div>
            ${state.recovery_notice ? `<div class="diagnostics-warning"><strong>Recovered unfinished validation</strong><span>${esc(state.recovery_notice)}</span></div>` : ''}
            ${awaitingSummary}
            <dl class="diagnostics-facts">
                <dt>Status</dt><dd>${esc(cytonSdStatusLabel(status))}</dd>
                <dt>Device / firmware</dt><dd>${esc(state.board_identity?.compact_readout || state.board_identity?.hardware_description || '--')} / ${esc(state.firmware_identity?.identity || state.board_identity?.firmware_version || '--')}</dd>
                <dt>Daisy</dt><dd>${state.daisy_confirmed ? 'Confirmed 16-channel' : '--'}</dd>
                <dt>SD command</dt><dd>${esc(state.sd_command || 'G')} (${esc(state.sd_duration || '1hr')})</dd>
                <dt>Current phase</dt><dd>${esc(cytonSdPhaseLabel(state.phase))}</dd>
                <dt>Elapsed</dt><dd>${duration(state.elapsed_s || 0)}</dd>
                <dt>Marker bytes sent</dt><dd>${esc(state.marker_bytes_sent || 0)}</dd>
                <dt>Wireless marker capture</dt><dd>${esc(observed)} / ${esc(expected || state.marker_bytes_sent || 0)}</dd>
                <dt>Validation ID</dt><dd>${esc(state.validation_id || 'Not assigned')}</dd>
                <dt>Backend boot commit</dt><dd>${esc(sourceIdentity.backend_boot_commit || 'Not recorded')}</dd>
                <dt>Current repository commit</dt><dd>${esc(sourceIdentity.repository_current_commit || 'Not recorded')}</dd>
                <dt>Backend / repository source match</dt><dd>${sourceIdentity.source_identity_match === true ? 'YES' : 'NO'}</dd>
                <dt>Tracked worktree clean</dt><dd>Boot: ${sourceIdentity.backend_boot_tracked_worktree_clean === true ? 'YES' : 'NO'} · Current: ${sourceIdentity.repository_current_tracked_worktree_clean === true ? 'YES' : 'NO'}</dd>
                <dt>Backend process</dt><dd>PID ${esc(sourceIdentity.backend_pid || 'Not recorded')} · started ${esc(sourceIdentity.backend_started_at_utc || 'Not recorded')}</dd>
                <dt>Source SHA-256</dt><dd>${esc(state.raw_file_sha256 || 'Not yet available')}</dd>
            </dl>
            ${renderCytonSdGateTable(state)}
            ${result.sync_threshold_status === 'FINAL_SYNC_THRESHOLD_APPROVAL_PENDING' ? '<p class="diagnostics-warning"><strong>Structural marker contract passed</strong><span>Final synchronization threshold approval remains pending; no threshold was invented by this test.</span></p>' : ''}
            ${failureText.map(value => `<p class="diagnostics-blockers">${esc(value)}</p>`).join('')}
            <details><summary>Developer details</summary><dl class="diagnostics-facts"><dt>Raw state token</dt><dd>${esc(status)}</dd><dt>Raw phase token</dt><dd>${esc(state.phase || '--')}</dd><dt>Expected-manifest digest</dt><dd>${esc(state.expected_manifest_sha256 || '--')}</dd></dl><pre>${esc(JSON.stringify({validation_id: state.validation_id, close_evidence: state.close_evidence, result}, null, 2))}</pre></details>`;
        renderCytonSdSteps(status);
        renderCytonSdControls(state);
        renderCytonSdMonitor(state);
        const evidence = document.getElementById('downloadCytonSdContractEvidence');
        if(evidence) evidence.hidden = !terminal || !state.result;
        const history = state.history || [];
        const historyCount = document.getElementById('cytonSdContractHistoryCount');
        if(historyCount) historyCount.textContent = String(history.length);
        const historyNode = document.getElementById('cytonSdContractHistory');
        if(historyNode) historyNode.innerHTML = history.length ? `<ol class="diagnostics-history-list">${history.map(item => `<li><strong>${esc(item.classification || item.status)}</strong><span>${esc(savedTimestamp(item.completed_at, 'Incomplete'))}</span><small>${esc(item.validation_id)}</small></li>`).join('')}</ol>` : '<p>No saved result yet.</p>';
    }

    async function pollCytonSdContract() {
        try {
            const state = await apiGet('/api/diagnostics/testing/cyton-sd-production-contract');
            renderCytonSdContract(state);
            if(!['PREFLIGHT', 'RUNNING', 'SAFE_STOPPING', 'VALIDATING_RAW_SD', 'VALIDATING_PRODUCTION_PATH'].includes(state.status) && cytonSdContractPollTimer) {
                clearInterval(cytonSdContractPollTimer);
                cytonSdContractPollTimer = null;
                window.refreshDiagnosticsTesting?.();
            }
        } catch(error) {
            window.reportClientDiagnostic?.('cyton_sd_monitor_poll_error', 'error', error, {
                status: currentCytonSdContractState?.status || null,
                phase: currentCytonSdContractState?.phase || null,
            });
            log(`Cyton SD contract status failed: ${error.message}`, 'error');
        }
    }

    async function startCytonSdContract() {
        const status = String(currentCytonSdContractState?.status || 'NOT_RUN');
        if(['PREFLIGHT', 'RUNNING'].includes(status)) { await stopCytonSdContract(); return; }
        if(cytonSdUnfinished.has(status)) {
            document.getElementById('cytonSdContractCard')?.focus();
            return;
        }
        const payload = {
            daisy_attached: Boolean(document.getElementById('cytonSdDaisyConfirmed')?.checked),
            microsd_inserted: Boolean(document.getElementById('cytonSdCardConfirmed')?.checked),
            safe_supply: Boolean(document.getElementById('cytonSdSupplyConfirmed')?.checked),
            dongle_connected: Boolean(document.getElementById('cytonSdDongleConfirmed')?.checked),
        };
        renderWorkflowLock({title: 'Cyton+Daisy SD Production Contract — Real Hardware', workflow_profile: 'cyton_sd_production_contract_real_hardware.v1', status: 'PREFLIGHT'});
        try {
            const response = await fetch('/api/diagnostics/testing/cyton-sd-production-contract', {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(payload)});
            const body = await response.json();
            if(response.status === 409 && body.current_validation) {
                renderCytonSdContract(body.current_validation);
                const conflict = document.getElementById('cytonSdConflict');
                if(conflict) conflict.hidden = false;
                const detail = document.getElementById('cytonSdConflictDetail');
                if(detail) detail.textContent = `Continue validation ${body.current_validation.validation_id || ''} (${cytonSdStatusLabel(body.current_validation.status)}).`;
                const stopCurrent = document.getElementById('stopCurrentCytonSdContract');
                if(stopCurrent) {
                    stopCurrent.hidden = !['PREFLIGHT', 'RUNNING', 'SAFE_STOPPING', 'AWAITING_SD_UPLOAD'].includes(body.current_validation.status);
                    stopCurrent.textContent = body.current_validation.status === 'AWAITING_SD_UPLOAD' ? 'ABORT CURRENT VALIDATION' : 'STOP CURRENT VALIDATION';
                }
                document.getElementById('cytonSdContractCard')?.focus();
                log(`Cyton SD contract start blocked by current validation: ${body.error}`, 'warning');
                return;
            }
            if(!response.ok) throw new Error(body.error || `HTTP ${response.status}`);
            cytonSdMonitorMinimized = false;
            renderCytonSdContract(body);
            if(cytonSdContractPollTimer) clearInterval(cytonSdContractPollTimer);
            cytonSdContractPollTimer = setInterval(pollCytonSdContract, 500);
        } catch(error) {
            log(`Cyton SD production-contract test did not start: ${error.message}`, 'error');
            renderWorkflowLock(null);
            await pollCytonSdContract();
        }
    }

    async function uploadCytonSdContractFile() {
        const input = document.getElementById('cytonSdContractFile');
        const file = input?.files?.[0];
        if(!file) { log('Select the exact original OBCI_XX.TXT file first.', 'error'); return; }
        try {
            renderCytonSdContract({...currentCytonSdContractState, status: 'VALIDATING_RAW_SD', phase: 'independent_raw_oracle'});
            const response = await fetch('/api/diagnostics/testing/cyton-sd-production-contract/sd-source', {
                method: 'PUT',
                headers: {'Content-Type': 'application/octet-stream', 'X-OpenBCI-Filename': file.name},
                body: file,
            });
            const payload = await response.json();
            if(!response.ok) throw new Error(payload.error || `HTTP ${response.status}`);
            renderCytonSdContract(payload);
            if(cytonSdContractPollTimer) clearInterval(cytonSdContractPollTimer);
            cytonSdContractPollTimer = setInterval(pollCytonSdContract, 500);
        } catch(error) {
            log(`Original SD upload failed: ${error.message}`, 'error');
            // The validating state above is only immediate visual feedback. If
            // the server rejects before accepting the bytes, restore its
            // authoritative AWAITING_SD_UPLOAD state instead of appearing stuck.
            await pollCytonSdContract();
        }
    }

    async function stopCytonSdContract() {
        try {
            renderCytonSdContract(await apiPost('/api/diagnostics/testing/cyton-sd-production-contract/stop', {}));
        } catch(error) { log(`Cyton SD contract stop failed: ${error.message}`, 'error'); }
    }

    async function abortAwaitingCytonSdContract() {
        if(currentCytonSdContractState?.status !== 'AWAITING_SD_UPLOAD') return;
        if(!window.confirm('Abort this validation? The validation record and expected manifest will be preserved, but this workflow will be marked abandoned. No board commands will be sent.')) return;
        await stopCytonSdContract();
    }

    function fallbackSingleRunOperatorResult(result) {
        const expectedStages = SINGLE_RUN_STAGE_ORDER;
        const sampleVerification = result.sample_contract_verification || {};
        const samples = sampleVerification.samples_per_epoch || {};
        const samplesVerified = sampleVerification.status === 'pass'
            && Number(sampleVerification.epochs_verified) === 96;
        const finalization = result.finalization || {};
        const extraction = result.run_extraction || {};
        const analysis = result.analysis || {};
        const report = result.report || {};
        const stages = result.independent_stage_order || [];
        return {
            overall_status: 'pass',
            checks: [
                {label: 'Complete simulated recording', passed: Number(result.epoch_count) === 96, detail: `${Number(result.epoch_count || 0)} of 96 epochs were retained.`},
                {label: 'Wireless sample contract', passed: samplesVerified && Number(samples.wireless) === 1250, detail: samplesVerified ? `Observed extraction verified ${Number(samples.wireless || 0).toLocaleString()} samples in every retained epoch; expected 1,250.` : 'Observed per-epoch Wireless counts were not verified.'},
                {label: 'SD sample contract', passed: samplesVerified && Number(samples.sd) === 2500, detail: samplesVerified ? `Observed extraction verified ${Number(samples.sd || 0).toLocaleString()} samples in every retained epoch; expected 2,500.` : 'Observed per-epoch SD counts were not verified.'},
                {label: 'SD matching and sealed Run bundle', passed: finalization.verification_status === 'sealed_bundle_verified', detail: String(finalization.verification_status || 'Not reported').replaceAll('_', ' ')},
                {label: 'Verified Run extraction', passed: Boolean(extraction.extraction_id && extraction.extraction_seal_digest), detail: 'A sealed 96-epoch Run extraction was produced.'},
                {label: 'Analysis and marked report', passed: Boolean(analysis.analysis_id && report.report_id), detail: 'Verified synthetic analysis and report publications were produced.'},
                {label: 'Independent pipeline boundaries', passed: JSON.stringify(stages) === JSON.stringify(expectedStages), detail: `${stages.length} of 8 required single-Run software stages completed in order.`},
                {label: 'Synthetic-data safety firewall', passed: result.production_eligible === false && result.formal_slot_effect === 'none', detail: 'Production eligibility remained disabled and no Main Experiment slot was affected.'},
            ],
            what_this_proves: 'The isolated synthetic recording-to-report software path completed and its saved evidence contracts were verified.',
            does_not_prove: 'This does not test real Cyton, SD-card, Quest, ADB/WebXR, phantom, or empirical EEG performance.',
        };
    }

    function completionResultHtml(state, result) {
        if(state.status !== 'complete') return '';
        if(state.workflow_profile === 'synthetic_failure_scenarios.v1') {
            return `<section class="diagnostics-completion-summary"><h4>Safety rejection test passed</h4><p>${esc(result.failure_scenario_passed || 0)} of ${esc(result.failure_scenario_count || 0)} prepared bad-data scenarios were rejected as expected. No scientific output was created.</p></section>`;
        }
        let operatorResult = result.operator_result;
        if(!operatorResult && state.workflow_profile === 'synthetic_single_run.v1') {
            operatorResult = fallbackSingleRunOperatorResult(result);
        }
        if(!operatorResult && state.workflow_profile === 'synthetic_full_campaign.v1') {
            const reuse = Object.values(result.reuse_verification || {});
            operatorResult = {
                overall_status: result.expectation_status === 'pass' && reuse.every(value => value === 'reused_verified') ? 'pass' : 'needs_attention',
                checks: [
                    {label: 'Complete simulated experiment', passed: Number(result.run_count) === 24 && Number(result.epoch_count) === 2304, detail: `${Number(result.run_count || 0)} of 24 Runs and ${Number(result.epoch_count || 0).toLocaleString()} of 2,304 epochs completed.`},
                    {label: 'Frozen synthetic expectations', passed: result.expectation_status === 'pass', detail: `Expectation status: ${String(result.expectation_status || 'not reported')}.`},
                    {label: 'Historical sealed format verification', passed: reuse.length > 0 && reuse.every(value => value === 'reused_verified'), detail: `${reuse.filter(value => value === 'reused_verified').length} of ${reuse.length} historical test publications passed compatibility verification.`},
                    {label: 'Analysis and marked report', passed: Boolean(result.analysis && result.report), detail: 'Complete-campaign synthetic analysis and report publications were produced.'},
                ],
                what_this_proves: 'The complete isolated 24-Run synthetic software campaign satisfied its frozen expectations and publication checks.',
                does_not_prove: 'This does not test real laboratory equipment or establish an empirical EEG effect.',
            };
        }
        if(!operatorResult) return '';
        const checks = operatorResult.checks || [];
        const passed = checks.filter(check => check.passed).length;
        const overallPass = operatorResult.overall_status === 'pass' && passed === checks.length;
        return `<section class="diagnostics-completion-summary" aria-label="Completed test results">
            <div class="card-header"><h4>${overallPass ? 'Software validation passed' : 'Completed — review required'}</h4><span class="status-label ${overallPass ? 'diagnostics-ok' : 'diagnostics-blockers'}">${passed} of ${checks.length} checks passed</span></div>
            <div class="diagnostics-completion-meta"><span><small>Finished</small>${esc(state.completed_at ? new Date(state.completed_at).toLocaleString('en-GB') : 'Saved')}</span><span><small>Elapsed</small>${duration(state.elapsed_wall_time_s)}</span></div>
            <ol class="diagnostics-completion-checks">${checks.map(check => `<li class="${check.passed ? 'diagnostics-ok' : 'diagnostics-blockers'}"><span class="diagnostics-check-icon" aria-hidden="true">${check.passed ? '✓' : '!'}</span><span class="diagnostics-check-copy"><strong>${esc(check.label)}</strong><small>${check.passed ? 'Passed' : 'Needs review'}</small><span>${esc(check.detail || '')}</span></span></li>`).join('')}</ol>
            <div class="diagnostics-completion-meaning"><p><strong>What this proves</strong><span>${esc(operatorResult.what_this_proves || '')}</span></p><p><strong>What this does not prove</strong><span>${esc(operatorResult.does_not_prove || '')}</span></p></div>
        </section>`;
    }

    function failureResultHtml(state) {
        if(state.status !== 'failed') return '';
        const failures = state.failures || [];
        const scenarioFailures = (state.result?.failure_scenario_results || []).filter(item => item.status !== 'pass');
        const scenarioSummary = item => {
            if(item.failure_summary || item.execution_error) return item.failure_summary || item.execution_error;
            const output = `${item.test_stdout || ''}\n${item.test_stderr || ''}`;
            const permission = output.split(/\r?\n/).find(line => line.includes('PermissionError:'));
            return permission ? permission.trim().replace(/^E\s+/, '') : 'The owning regression test did not complete successfully.';
        };
        const messages = failures.map(item => String(item.message || item)).filter(Boolean);
        const runs = state.run_progress || {completed: 0, total: 0};
        const stage = String(state.failed_stage || state.active_stage || 'unknown stage').replaceAll('_', ' ');
        const preserved = state.preserved || failures.some(item => Number(item.completed_runs_preserved) > 0);
        const setupFailures = scenarioFailures.filter(item => item.failure_kind === 'test_setup_error' || scenarioSummary(item).includes('PermissionError'));
        return `<section class="diagnostics-completion-summary" aria-label="Failed test result">
            <div class="card-header"><h4>${scenarioFailures.length ? `${scenarioFailures.length} checks did not pass` : `Test failed during ${esc(stage)}`}</h4><span class="status-label diagnostics-blockers">${setupFailures.length === scenarioFailures.length && scenarioFailures.length ? 'Test setup error' : 'Action required'}</span></div>
            <div class="diagnostics-completion-meta"><span><small>Started</small>${esc(savedTimestamp(state.started_at, 'Not recorded'))}</span><span><small>Finished</small>${esc(savedTimestamp(state.completed_at, 'Not recorded'))}</span><span><small>Checks completed</small>${esc(runs.completed)} of ${esc(runs.total)}</span><span><small>Elapsed</small>${duration(state.elapsed_wall_time_s)}</span></div>
            <div class="diagnostics-completion-meaning">
                ${messages.length ? `<p><strong>Workflow error</strong><span>${esc(messages.join('; '))}</span></p>` : ''}
                ${scenarioFailures.map(item => `<p><strong>${esc(item.title || item.scenario_id)}</strong><span>${esc(scenarioSummary(item))}</span></p>`).join('')}
                <p><strong>Your saved work</strong><span>${preserved ? 'Completed recordings and evidence were preserved.' : 'No preservation confirmation was reported.'}</span></p>
                <p><strong>Next step</strong><span>${state.retry_available ? 'Review the cause before using Resume. A retry reuses preserved Runs where possible.' : 'Review the failure before starting another deployment.'}</span></p>
            </div>
            ${scenarioFailures.length ? `<details><summary>Technical subprocess output (${scenarioFailures.length})</summary>${scenarioFailures.map(item => `<details><summary>${esc(item.title || item.scenario_id)}</summary><pre>${esc(item.test_stdout || item.test_stderr || item.execution_error || 'No subprocess output was saved.')}</pre></details>`).join('')}</details>` : ''}
        </section>`;
    }

    function renderLocalCampaignResult(state) {
        document.querySelectorAll('[data-testing-local-result]').forEach(node => {
            if(node.dataset.testingLocalResult !== state.workflow_profile) return;
            const openDetails = Array.from(node.querySelectorAll('details')).map(details => details.open);
            const result = state.result || {};
            const terminal = ['complete', 'failed', 'cancelled', 'interrupted'].includes(state.status);
            const testReportUrl = terminal
                ? `/api/diagnostics/testing/workspaces/${encodeURIComponent(state.workspace_id)}/test-report`
                : null;
            const scientificReview = result.synthetic_scientific_review_report || {};
            node.hidden = false;
            node.setAttribute('tabindex', '-1');
            node.innerHTML = `<div class="card-header"><h4>Current deployment</h4><span class="status-label ${state.status === 'complete' ? 'diagnostics-ok' : state.status === 'failed' ? 'diagnostics-blockers' : 'status-label--attention'}">${esc(String(state.status || 'unknown').replaceAll('_', ' '))}</span></div>
                <div class="diagnostics-completion-meta"><span><small>Requested</small>${esc(savedTimestamp(state.created_at, 'Not recorded'))}</span><span><small>Started</small>${esc(savedTimestamp(state.started_at, 'Waiting to start'))}</span>${terminal ? `<span><small>Finished</small>${esc(savedTimestamp(state.completed_at, 'Not recorded'))}</span>` : ''}<span><small>Workspace</small>${esc(state.workspace_id)}</span></div>
                ${completionResultHtml(state, result)}
                ${failureResultHtml(state)}
                ${state.status === 'cancelled' ? '<p>This deployment was cancelled. Saved evidence remains in Previous results.</p>' : ''}
                ${result.nominal_samples_per_epoch ? `<p>Verified sample contract: ${esc(result.nominal_samples_per_epoch.wireless)} Wireless and ${esc(result.nominal_samples_per_epoch.sd)} SD samples per retained epoch.</p>` : ''}
                ${result.failure_scenario_count ? `<p><strong>Fault-injection regression checks:</strong> ${esc(result.failure_scenario_passed)} of ${esc(result.failure_scenario_count)} passed. Scientific output created: ${esc(result.scientific_output_created)}.</p>` : ''}
                ${testReportUrl ? `<div class="diagnostics-report-print"><a class="btn btn--secondary" href="${testReportUrl}" target="_blank" rel="noopener">View detailed test report</a><p class="muted">Procedure, execution timing, checks, failures, and protected evidence for this Diagnostic test.</p></div>` : ''}
                ${state.workflow_profile === 'synthetic_full_campaign.v1' && state.status === 'complete' ? `<div class="diagnostics-report-print"><button class="btn btn--primary" type="button" data-generate-scientific-report="${esc(state.workspace_id)}">Generate synthetic experiment report</button>${scientificReview.report_id ? `<a class="btn btn--secondary" href="/api/diagnostics/testing/workspaces/${encodeURIComponent(state.workspace_id)}/scientific-report/sealed" target="_blank" rel="noopener">Open current synthetic experiment report</a>` : ''}<p class="muted">Uses the complete 24-Run synthetic analysis in the real Experiment 1 report format. Every page is marked as synthetic/non-scientific.</p></div>` : ''}
                <details><summary>Deployment technical details</summary><dl class="diagnostics-facts">
                    <dt>Workspace</dt><dd>${esc(state.workspace_id)}</dd><dt>Purpose / profile</dt><dd>${esc(state.purpose)} / ${esc(state.workflow_profile)}</dd>
                    <dt>Launch authority</dt><dd>${esc(state.launch_authority || 'not recorded')}</dd><dt>EEG / VR</dt><dd>${esc(state.eeg_device_mode)} / ${esc(state.vr_device_mode)}</dd>
                    <dt>Clock</dt><dd>${esc(state.clock_mode)}</dd><dt>Production eligibility</dt><dd>Never</dd>
                </dl></details>`;
            Array.from(node.querySelectorAll('details')).forEach((details, index) => {
                details.open = Boolean(openDetails[index]);
            });
            node.querySelector('[data-generate-scientific-report]')?.addEventListener('click', event => {
                generateSyntheticScientificReport(event.currentTarget.dataset.generateScientificReport, event.currentTarget);
            });
        });
    }

    function renderCampaign(state, {announce = true} = {}) {
        const node = document.getElementById('diagnosticsCampaignStatus');
        if(!node || !state) return;
        const renderVersion = `${state.workspace_id}:` + (state.updated_at || [
            state.workspace_id, state.status, state.active_stage,
            state.run_progress?.completed, state.epoch_progress?.completed,
        ].join(':'));
        if(renderVersion === lastRenderedCampaignVersion) return;
        lastRenderedCampaignVersion = renderVersion;
        const openDetails = Array.from(node.querySelectorAll('details')).map(details => details.open);
        const epochs = state.epoch_progress || { completed: 0, total: 96 };
        const runs = state.run_progress || { completed: 0, total: 1 };
        const result = state.result || {};
        const titles = {
            'synthetic_single_run.v1': 'Check one simulated Run',
            'synthetic_full_campaign.v1': 'Check the complete 24-Run experiment',
            'synthetic_failure_scenarios.v1': 'Check that bad data are rejected safely',
        };
        const isActive = ['queued', 'running', 'stopping'].includes(state.status);
        const isTerminal = ['complete', 'failed', 'cancelled'].includes(state.status);
        const hasLiveControls = ['queued', 'running', 'paused', 'interrupted', 'stopping'].includes(state.status);
        document.getElementById('diagnosticsRunDashboard')?.classList.toggle('is-active', hasLiveControls);
        if(isActive) {
            renderWorkflowLock({
                title: titles[state.workflow_profile] || 'A Diagnostics test',
                workflow_profile: state.workflow_profile,
                workspace_id: state.workspace_id,
                status: state.status,
            });
        }
        renderLiveFailureScenarioProgress(state);
        const previousConsoleStatus = lastConsoleStatusByWorkspace.get(state.workspace_id);
        if(announce && previousConsoleStatus !== state.status) {
            lastConsoleStatusByWorkspace.set(state.workspace_id, state.status);
            const events = {
                running: ['started', 'info'], stopping: ['stop requested', 'info'],
                paused: ['paused', 'info'], cancelled: ['cancelled', 'info'],
                complete: ['finished', 'success'], failed: ['failed', 'error'],
                interrupted: ['interrupted', 'error'],
            };
            const event = events[state.status];
            if(event) log(`${titles[state.workflow_profile] || 'Diagnostics test'} ${event[0]}.`, event[1]);
        }
        if(!announce && previousConsoleStatus === undefined) {
            lastConsoleStatusByWorkspace.set(state.workspace_id, state.status);
        }
        renderLocalCampaignResult(state);
        // the Pre-run-hosted rehearsal panels
        // (pre_run_rehearsal_panels.js) render their own in-page step list,
        // log excerpt and report link for these two workflow profiles. They
        // do this by listening for this event rather than forking any of
        // the state-machine or rendering logic above -- this is the same
        // state renderCampaign itself just derived, published once
        // genuine update (the early-return de-dupe above already filters
        // no-op polls).
        window.dispatchEvent(new CustomEvent('diagnostics-workspace-render', {detail: state}));
        const activeRunEpoch = Math.max(0, Number(epochs.completed || 0) - Number(runs.completed || 0) * 96);
        const runLabel = state.current_run ? `${state.current_run} of ${runs.total}` : 'Not started';
        node.innerHTML = `
            <div class="diagnostics-warning"><strong>Synthetic data — software validation only</strong><details style="margin-top: 4px;"><summary>Details</summary><span>Not empirical experiment evidence.</span></details></div>
            <div class="card-header"><h3 class="card-title">${esc(titles[state.workflow_profile] || 'Software test')}</h3><span class="status-label ${state.status === 'complete' ? 'diagnostics-ok' : state.status === 'failed' ? 'diagnostics-blockers' : ''}">${esc(String(state.status || 'unknown').replaceAll('_', ' '))}</span></div>
            <details class="workflow-scope-details"><summary>Campaign metrics &amp; progress</summary>
            <dl class="diagnostics-facts">
                <dt>Current step</dt><dd>${esc(String(state.active_stage || 'waiting').replaceAll('_', ' '))}</dd>
                <dt>Runs completed</dt><dd>${esc(runs.completed)} of ${esc(runs.total)}</dd>
                <dt>Active Run</dt><dd>${esc(runLabel)}</dd>
                <dt>Elapsed</dt><dd>${duration(state.elapsed_wall_time_s)}</dd>
                <dt>Estimated finish</dt><dd>${esc(estimatedFinish(state))}</dd>
                <dt>Analysis / report</dt><dd>${esc(state.analysis_progress || 'not started')} / ${esc(state.report_progress || 'not started')}</dd>
            </dl>
            </details>
            <label>${state.workflow_profile === 'synthetic_failure_scenarios.v1' ? 'Scenario progress' : 'Active Run epoch'}: ${esc(state.workflow_profile === 'synthetic_failure_scenarios.v1' ? epochs.completed : activeRunEpoch)} of ${esc(state.workflow_profile === 'synthetic_failure_scenarios.v1' ? epochs.total : 96)}
                <progress class="diagnostics-progress" max="${esc(state.workflow_profile === 'synthetic_failure_scenarios.v1' ? epochs.total : 96)}" value="${esc(state.workflow_profile === 'synthetic_failure_scenarios.v1' ? epochs.completed : activeRunEpoch)}"></progress>
            </label>
            ${state.workflow_profile === 'synthetic_full_campaign.v1' ? `<p>
                ${['queued', 'running'].includes(state.status) ? `<button class="btn btn--secondary" type="button" data-testing-pause="${esc(state.workspace_id)}">Pause after current Run</button>` : ''}
                ${(['paused', 'interrupted'].includes(state.status) || (state.status === 'failed' && state.retry_available)) ? `<button class="btn btn--primary" type="button" data-testing-resume="${esc(state.workspace_id)}">Resume</button>` : ''}
            </p>` : ''}
            ${['queued', 'running', 'paused', 'interrupted', 'stopping'].includes(state.status) ? `<p><button class="btn btn--danger" type="button" data-testing-cancel-now="${esc(state.workspace_id)}" ${state.status === 'stopping' ? 'disabled' : ''}>${state.status === 'stopping' ? 'Stopping…' : 'Cancel test now'}</button></p>` : ''}
            ${isTerminal ? `<p><strong>Deployment finished:</strong> ${esc(savedTimestamp(state.completed_at, 'Not recorded'))}. Detailed results are kept beside this test's Run controls.</p><button class="btn btn--secondary" type="button" data-testing-result-profile="${esc(state.workflow_profile)}">Open test result</button>` : ''}`;
        Array.from(node.querySelectorAll('details')).forEach((details, index) => {
            details.open = Boolean(openDetails[index]);
        });
        node.querySelector('[data-testing-result-profile]')?.addEventListener('click', event => {
            const target = document.querySelector(`[data-testing-local-result="${event.currentTarget.dataset.testingResultProfile}"]`);
            target?.scrollIntoView({behavior: 'smooth', block: 'start'});
            target?.focus({preventScroll: true});
        });

        if(!isActive && workflowLock?.workspace_id === state.workspace_id) {
            renderWorkflowLock(null);
            window.setTimeout(() => window.refreshDiagnosticsTesting?.(), 0);
        }

        node.querySelector('[data-testing-pause]')?.addEventListener('click', async event => {
            try { renderCampaign(await apiPost(`/api/diagnostics/testing/workspaces/${encodeURIComponent(event.currentTarget.dataset.testingPause)}/pause`, {})); }
            catch(error) { log(`Campaign pause request failed: ${error.message}`, 'error'); }
        });
        node.querySelector('[data-testing-resume]')?.addEventListener('click', async event => {
            try {
                const updated = await apiPost(`/api/diagnostics/testing/workspaces/${encodeURIComponent(event.currentTarget.dataset.testingResume)}/resume`, {});
                activeWorkspaceId = updated.workspace_id; renderCampaign(updated);
                if(!pollTimer) pollTimer = setInterval(pollWorkspace, 1000);
            } catch(error) { log(`Campaign resume failed: ${error.message}`, 'error'); }
        });
        node.querySelector('[data-testing-cancel-now]')?.addEventListener('click', async event => {
            if(!window.confirm('Cancel this synthetic test now? Partial synthetic workspace evidence will be preserved.')) return;
            const button = event.currentTarget;
            button.disabled = true;
            button.textContent = 'Stopping…';
            log('Synthetic test stop requested.');
            try {
                const updated = await apiPost(`/api/diagnostics/testing/workspaces/${encodeURIComponent(button.dataset.testingCancelNow)}/cancel`, {});
                renderCampaign(updated);
            } catch(error) {
                log(`Synthetic test cancellation failed: ${error.message}`, 'error');
                button.disabled = false;
                button.textContent = 'Cancel test now';
            }
        });
    }

    async function pollWorkspace() {
        if(!activeWorkspaceId) return;
        try {
            const state = await apiGet(`/api/diagnostics/testing/workspaces/${encodeURIComponent(activeWorkspaceId)}`);
            campaignPollErrorReported = false;
            renderCampaign(state);
            if(['complete', 'failed', 'cancelled', 'paused', 'interrupted'].includes(state.status)) {
                clearInterval(pollTimer);
                pollTimer = null;
            }
        } catch(error) {
            if(!campaignPollErrorReported) {
                campaignPollErrorReported = true;
                console.warn('Diagnostic workspace status polling failed.', error);
            }
        }
    }

    async function startSingleRun() {
        const clock = document.getElementById('syntheticSingleClock')?.value || '10x';
        beginStartUi('Check one simulated Run', 'synthetic_single_run.v1');
        try {
            const state = await apiPost('/api/diagnostics/testing/synthetic-runs', { clock_mode: clock });
            activeWorkspaceId = state.workspace_id;
            renderCampaign(state);
            if(pollTimer) clearInterval(pollTimer);
            pollTimer = setInterval(pollWorkspace, 1000);
        } catch(error) {
            log(`Synthetic Run failed to start: ${error.message}`, 'error');
            renderWorkflowLock(null);
            window.refreshDiagnosticsTesting?.();
        }
    }

    async function startFullCampaign() {
        const clock = document.getElementById('syntheticCampaignClock')?.value || '10x';
        beginStartUi('Check the complete 24-Run experiment', 'synthetic_full_campaign.v1');
        try {
            const state = await apiPost('/api/diagnostics/testing/synthetic-campaigns', { clock_mode: clock });
            activeWorkspaceId = state.workspace_id;
            renderCampaign(state);
            if(pollTimer) clearInterval(pollTimer);
            pollTimer = setInterval(pollWorkspace, 1000);
        } catch(error) {
            log(`Synthetic campaign failed to start: ${error.message}`, 'error');
            renderWorkflowLock(null);
            window.refreshDiagnosticsTesting?.();
        }
    }

    async function startFailureScenarios(scenario = 'all') {
        beginStartUi('Check that bad data are rejected safely', 'synthetic_failure_scenarios.v1');
        try {
            const state = await apiPost('/api/diagnostics/testing/synthetic-failures', { scenario_ids: [scenario] });
            activeWorkspaceId = state.workspace_id;
            renderCampaign(state);
            if(pollTimer) clearInterval(pollTimer);
            pollTimer = setInterval(pollWorkspace, 1000);
        } catch(error) {
            log(`Synthetic failure scenarios failed to start: ${error.message}`, 'error');
            renderWorkflowLock(null);
            window.refreshDiagnosticsTesting?.();
        }
    }

    window.refreshDiagnosticsTesting = async function refreshDiagnosticsTesting() {
        const readinessSeq = ++readinessReadSeq;
        let answered = false;
        try {
            const catalog = await apiGet('/api/diagnostics/testing');
            answered = true;
            takeReadiness(readinessSeq, catalog.main_experiment_readiness);
            renderOverview(catalog.operator_overview || {});
            renderSystemInventory(catalog.system_inventory || {});
            renderCytonAuxProbe(catalog.cyton_aux_probe);
            renderCytonSdContract(catalog.cyton_sd_production_contract);
            renderWorkflowAvailability(catalog.workflow_availability || {});
            renderWorkflowLock(catalog.active_workflow || null);
            renderDiagnosticCompletionChecklist(catalog.diagnostic_completion_checklist || {});
            renderFailureScenarioChecklist(catalog.failure_scenario_checklist || {});
            renderSavedResults(catalog.saved_results || []);
            const latestByProfile = {};
            (catalog.technical_workflows || []).forEach(item => {
                const previous = latestByProfile[item.workflow_profile];
                if(!previous || String(item.created_at || '') > String(previous.created_at || '')) latestByProfile[item.workflow_profile] = item;
            });
            Object.entries(catalog.investigator_validation?.selected_evidence || {}).forEach(([profile, decision]) => {
                const selected = (catalog.technical_workflows || []).find(item => item.workflow_id === decision.result_id);
                if(selected) latestByProfile[profile] = selected;
            });
            Object.values(latestByProfile).forEach(renderTechnicalWorkflow);
            const workspaces = catalog.workspaces || [];
            const running = workspaces.find(item => ['queued', 'running', 'stopping', 'paused', 'interrupted'].includes(item.status));
            const current = activeWorkspaceId
                ? workspaces.find(item => item.workspace_id === activeWorkspaceId)
                : null;
            // An explicitly returned workspace identity owns the dashboard.
            // Recover a different active workspace only when this browser has
            // not already selected an exact workflow in the current session.
            const selected = current || running;
            if(selected) {
                const recoveredFromCatalog = Boolean(running && !current);
                activeWorkspaceId = selected.workspace_id;
                renderCampaign(selected, {announce: !recoveredFromCatalog});
                if(['queued', 'running', 'stopping'].includes(selected.status) && !pollTimer) pollTimer = setInterval(pollWorkspace, 1000);
            }
        } catch(error) {
            if(!answered) takeReadiness(readinessSeq, null);
            log(`Diagnostic unavailable: ${error.message}`, 'error');
        }
    };

    document.getElementById('startSyntheticSingleRun')?.addEventListener('click', startSingleRun);
    document.getElementById('startSyntheticCampaign')?.addEventListener('click', startFullCampaign);
    // these two workflows are now launched from the
    // Pre-run-hosted rehearsal panels (their Start button carries the same
    // id as before, just relocated -- see static/index.html), not forked.
    // Exposed here so that panel's own module can call the exact same
    // functions rather than duplicating the POST-and-poll logic above.
    window.startDiagnosticsSingleRun = startSingleRun;
    window.startDiagnosticsFullCampaign = startFullCampaign;
    window.getDiagnosticsWorkflowLock = () => workflowLock;
    // D5: Preparation step 3b runs the timing check through this same start
    // (and SD recheck), so the route, the lock and the polling stay in one place.
    window.startDiagnosticsCytonDaisyTiming = payload => startTechnicalWorkflow(
        'technical_validation_cyton_daisy_timing.v1', payload
    );
    window.recheckDiagnosticsTechnicalSd = recheckTechnicalSd;
    document.getElementById('startSyntheticFailures')?.addEventListener('click', () => startFailureScenarios('all'));
    document.getElementById('runCytonAuxMatrix')?.addEventListener('click', () => startCytonAuxProbe('all'));
    document.getElementById('startCytonSdContract')?.addEventListener('click', startCytonSdContract);
    document.getElementById('uploadCytonSdContractFile')?.addEventListener('click', uploadCytonSdContractFile);
    document.getElementById('abortCytonSdContract')?.addEventListener('click', abortAwaitingCytonSdContract);
    document.getElementById('continueCytonSdContract')?.addEventListener('click', () => {
        const conflict = document.getElementById('cytonSdConflict');
        if(conflict) conflict.hidden = true;
        cytonSdMonitorMinimized = false;
        renderCytonSdContract(currentCytonSdContractState);
        document.getElementById('cytonSdContractCard')?.focus();
    });
    document.getElementById('stopCurrentCytonSdContract')?.addEventListener('click', () => {
        if(currentCytonSdContractState?.status === 'AWAITING_SD_UPLOAD') abortAwaitingCytonSdContract();
        else stopCytonSdContract();
    });
    document.getElementById('cytonSdOverlayStop')?.addEventListener('click', stopCytonSdContract);
    document.getElementById('minimizeCytonSdMonitor')?.addEventListener('click', () => {
        cytonSdMonitorMinimized = true;
        renderCytonSdMonitor(currentCytonSdContractState || {});
        document.getElementById('cytonSdContractCard')?.focus();
    });
    document.getElementById('reopenCytonSdMonitor')?.addEventListener('click', () => {
        cytonSdMonitorMinimized = false;
        renderCytonSdMonitor(currentCytonSdContractState || {});
    });
    // stage 3 (remainder, extended to
    // the operational-QC panel) the impedance-method, phantom-policy and
    // operational-QC panels above no longer offer an independent Approve
    // action -- they are a read-only detail view under Arm, with a link to
    // the settings screen (static/settings.html) for the actual approve
    // action. `approveImpedanceMethod`/`approvePhantomPolicy`/
    // `approveOperationalQc` no longer exist in the DOM, so there is
    // nothing to wire a listener to here.
    // pm155: the timing recording's Stop lives on Preparation step 3b
    // (pre_run_timing_check.js), which calls this; the Diagnostics page has none.
    window.stopDiagnosticsCytonDaisyTiming = async workflowId => {
        if(!workflowId) throw new Error('no timing recording is selected');
        const state = await apiPost(`/api/diagnostics/testing/technical-workflows/${encodeURIComponent(workflowId)}/stop`, {});
        renderTechnicalWorkflow(state);
        log('Cyton-Daisy timing check stopped safely; incomplete evidence has no timing result.', 'success');
        window.refreshDiagnosticsTesting?.();
        return state;
    };
    document.getElementById('stopCytonAuxProbe')?.addEventListener('click', async () => {
        try { renderCytonAuxProbe(await apiPost('/api/diagnostics/testing/cyton-aux-probe/stop', {})); }
        catch(error) { log(`Cyton AUX probe stop failed: ${error.message}`, 'error'); }
    });
    document.getElementById('stopCytonSdContract')?.addEventListener('click', stopCytonSdContract);
    bindTestInfoButtons();
    document.querySelector('[data-close-test-info]')?.addEventListener('click', closeTestInfo);
    document.getElementById('diagnosticsTestInfoDialog')?.addEventListener('click', event => {
        if(event.target === event.currentTarget) closeTestInfo();
    });

    const orientation = document.getElementById('diagnosticsOrientation');
    const orientationButton = document.getElementById('showDiagnosticsOrientation');
    function setOrientationVisible(visible) {
        if(orientation) orientation.hidden = !visible;
        orientationButton?.setAttribute('aria-expanded', String(visible));
        try { localStorage.setItem('diagnostics_orientation_dismissed', visible ? 'false' : 'true'); }
        catch(_error) { /* Storage is optional. */ }
    }
    try {
        if(localStorage.getItem('diagnostics_orientation_dismissed') === 'true') setOrientationVisible(false);
    } catch(_error) { /* Storage is optional. */ }
    document.getElementById('dismissDiagnosticsOrientation')?.addEventListener('click', () => setOrientationVisible(false));
    orientationButton?.addEventListener('click', () => {
        setOrientationVisible(true);
        window.requestAnimationFrame(() => {
            orientation?.focus({preventScroll: true});
            orientation?.scrollIntoView({behavior: 'smooth', block: 'start'});
            orientation?.classList.add('is-highlighted');
            window.setTimeout(() => orientation?.classList.remove('is-highlighted'), 1400);
        });
    });

    window.addEventListener('eeg-diagnostics-campaign-state', event => {
        const state = event.detail;
        if(!activeWorkspaceId || state.workspace_id === activeWorkspaceId) {
            activeWorkspaceId = state.workspace_id;
            renderCampaign(state);
        }
    });
})();
