(function sealsOverviewModule() {
    'use strict';

    // Item 44 ("Seals overview", 35b reframed) a plain-English summary
    // strip shown at the top of the Pre-run validation page (the duplicate on the
    // Diagnostic page was deleted, pm150 D02). It re-presents the checks list's
    // own answer (GET /api/pre-run-validation for the selected purpose, read by
    // pre_run_validation.js) as a short "sealed / pending / next step" summary
    // with a link to where each check actually lives. pm218: this module reads
    // nothing itself -- one request, one answer, so the strip cannot say
    // something else than the list -- and it names the purpose it is about.
    //
    // "Sealed" here means the same thing the gate/backend document means by
    // it: the check has passed and stays true. Everything else — locked,
    // not yet run, or blocked — is shown to the operator as plain "Pending"
    // rather than exposing those internal status words, per the zero-code,
    // plain-English requirement.

    // The name of the purpose the strip's answer is about.
    const PURPOSE_NAME = {
        main: 'Main',
        rehearsal: 'rehearsal',
        hardware_system_test: 'hardware system test',
    };

    function preRunGateAnchor(step) {
        return `#pre-run-gate-step-${Number(step)}`;
    }

    // Item 6: one numbering for the operator -- the Pre-run checklist's steps
    // 1-5 (pre_run_steps.js). A gate names the page step it belongs to, or
    // "Checked by the pre-run checks"; the server gate key is never shown as a number.
    function stepLabel(serverStep) {
        return window.PreRunSteps ? window.PreRunSteps.gateStepLabel(serverStep) : '';
    }
    function stepTitle(serverStep, gate) {
        return window.PreRunSteps ? window.PreRunSteps.gateStepTitle(serverStep, gate) : '';
    }

    function sealsOverviewItemHtml(gate, anchorFor) {
        const sealed = gate.status === 'passed';
        const tone = sealed ? 'seals-overview-item--sealed' : 'seals-overview-item--pending';
        const word = sealed ? 'Sealed' : 'Pending';
        const href = anchorFor(gate.step);
        return `
            <li class="seals-overview-item ${tone}">
                <a class="seals-overview-link" href="${href}">
                    <span class="seals-overview-step" title="${escapeHtml(stepTitle(gate.step, gate))}">${escapeHtml(stepLabel(gate.step))}</span>
                    <span class="seals-overview-name">${escapeHtml(gate.name || '')}</span>
                    <span class="seals-overview-status">${word}</span>
                </a>
            </li>
        `;
    }

    function renderSealsOverviewStrip(containerId, status, anchorFor) {
        const container = document.getElementById(containerId);
        if(!container) return;
        const gates = (Array.isArray(status && status.gates) ? status.gates : []).filter(gate => gate.status !== 'retired');
        const nextAction = window.preRunNextActionText
            ? window.preRunNextActionText(status)
            : String((status && status.next_action) || 'Seal status unavailable.');
        const name = PURPOSE_NAME[status && status.purpose];
        container.innerHTML = `
            <p class="seals-overview-next"><strong>Next step${name ? ` (${name})` : ''}:</strong> ${escapeHtml(nextAction.replace(/^Next:\s*/, ''))}</p>
            <ul class="seals-overview-list" aria-label="Seals overview">${gates.map(gate => sealsOverviewItemHtml(gate, anchorFor)).join('')}</ul>
        `;
    }

    // No answer for a purpose: one sentence and no rows, so an earlier purpose's
    // rows never stay on screen as if they were current.
    function renderSealsOverviewNotice(containerId, label, message) {
        const container = document.getElementById(containerId);
        if(!container) return;
        container.innerHTML = `<p class="seals-overview-next"><strong>${label}</strong> ${escapeHtml(message)}</p>`;
    }

    document.addEventListener('pre-run-validation-rendered', event => {
        renderSealsOverviewStrip('preRunOverviewStrip', event.detail, preRunGateAnchor);
    });
    document.addEventListener('pre-run-validation-no-purpose', event => {
        renderSealsOverviewNotice('preRunOverviewStrip', 'Next step:', String((event.detail && event.detail.text) || ''));
    });
    document.addEventListener('pre-run-validation-failed', event => {
        const action = (event.detail && event.detail.action) || 'Check your connection and reload.';
        renderSealsOverviewNotice('preRunOverviewStrip', 'Seal status could not be loaded:', String(action));
    });
})();
