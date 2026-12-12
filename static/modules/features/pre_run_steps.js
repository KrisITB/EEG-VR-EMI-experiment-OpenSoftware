(function preRunStepsModule(root) {
    'use strict';

    // Item 6 "Pre-run page honesty": ONE step numbering for the operator.
    //
    // The numbered checklist on the Pre-run page (static/index.html,
    // #preRunChecklistList) is the only sequence the operator sees:
    //   1 Purpose, 2 The two devices, 3 Set recording-quality limits,
    //   3b Cyton-Daisy timing check (for Main; D5, pm146), 4 Headset response
    //   check, 5 Sign protocol. 3b is a sub-step so the numbers 4 and 5 that
    //   server messages name ("Preparation, step 5") stay true.
    // (Item 3: the limits press changes the study-config fingerprint the
    // headset check is bound to, so the limits come first.)
    // The server's gate keys (1, 2, 3, 5, 6; key 4 is retired) are an
    // internal list and are NEVER shown as step numbers. Where a server gate
    // is fixed by one of the page steps above, the gate list and the Seals
    // overview strip name that page step; a gate that is not fixed on this
    // page (the EEG preflight and the protocol-readiness check are run by
    // Arm, on the Campaign page) says so instead of showing a number.
    //
    // Display mapping only: no server key changes, nothing is decided here.

    const PAGE_STEPS = {
        purpose: { number: 1, name: 'Purpose' },
        devices: { number: 2, name: 'The two devices' },
        limits: { number: 3, name: 'Set recording-quality limits' },
        timing: { number: '3b', name: 'Cyton-Daisy timing check (for Main)' },
        headset: { number: 4, name: 'Headset response check' },
        sign: { number: 5, name: 'Sign protocol' },
    };

    // server gate key -> page step key (null: not a checklist step).
    // Gate 3 checks the approvals recorded in config/study_config.yaml; it is
    // NOT the operator's protocol signature (step 5), so it is never labelled
    // with the sign step.
    const GATE_TO_PAGE_STEP = { 1: 'devices', 2: 'devices', 3: null, 5: null, 6: null };
    const GATE_OWN_LABEL = {
        3: { label: 'Config approvals', title: 'Study configuration approvals \u2014 separate from your protocol signature (step 5)' },
        5: { label: 'Checked by the pre-run checks', title: 'Checked by the pre-run checks (Campaign page)' },
        6: { label: 'Checked by the pre-run checks', title: 'Checked by the pre-run checks (Campaign page)' },
    };
    const AT_ARM_LABEL = 'Checked by the pre-run checks';

    function pageStepForGate(serverStep) {
        const key = GATE_TO_PAGE_STEP[Number(serverStep)];
        return key ? PAGE_STEPS[key] : null;
    }

    function gateStepLabel(serverStep) {
        const page = pageStepForGate(serverStep);
        if (page) return `Step ${page.number}`;
        const own = GATE_OWN_LABEL[Number(serverStep)];
        return own ? own.label : AT_ARM_LABEL;
    }

    // Longer form for a tooltip / the gate list. `gate` (optional) lets the
    // title say when a gate cannot run yet.
    function gateStepTitle(serverStep, gate) {
        const page = pageStepForGate(serverStep);
        if (page) return `Step ${page.number} \u2014 ${page.name}`;
        const n = Number(serverStep);
        if (n === 5 && gate && gate.status === 'not_yet_run') return 'Not available yet in this version (the EEG preflight is run by the pre-run checks)';
        if (n === 6) return 'Checked by the pre-run checks (Campaign page); needs steps 3 and 5 done first';
        const own = GATE_OWN_LABEL[n];
        return own ? own.title : `${AT_ARM_LABEL} (Campaign page)`;
    }

    // Visible one-line note for gates that are not checklist steps.
    function gateNote(serverStep, gate) {
        const n = Number(serverStep);
        if (n === 5 && gate && gate.status === 'not_yet_run') return 'Not available yet in this version; the pre-run checks run the EEG preflight.';
        if (n === 6) return 'Needs steps 3 and 5 done first; checked by the pre-run checks.';
        if (n === 3) return 'Separate from your protocol signature (step 5).';
        return '';
    }

    root.PreRunSteps = { gateNote, PAGE_STEPS, GATE_TO_PAGE_STEP, pageStepForGate, gateStepLabel, gateStepTitle };
})(typeof window !== 'undefined' ? window : globalThis);
