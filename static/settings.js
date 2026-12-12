// stage 3: the minimal settings screen.
//
// Talks to eeg/routes_settings.py:
//   GET /api/settings/config -> {config, fingerprint, frozen_paths, approval_kinds}
//   POST /api/settings/config -> {edits: {"path.to.field": value...}}
// (There is no approve route: approval lines are set only by the human
// researcher in config/study_config.yaml and confirmed by the Protocol-page
// signature. The approve route was deleted before the freeze.)
//
// Rendering is deliberately NOT a fully generic tree-walker: it renders the
// specific groups docs/coordination/STUDY_CONFIG_DESIGN_2026-09-12.md
// section (e)/(c) names (operational_qc_thresholds
// provenance + thresholds + rehearsal, the two frozen groups, the three
// approval lines, subject) so the frozen-vs-editable distinction stays
// explicit and auditable rather than inferred structurally.
//
// Tested lock (design doc §e), front-end half: `buildFrozenRow` below never
// creates an <input>/<select>/<button class="settings-save"> for a frozen
// field -- only a value span and a "frozen" badge. The API-layer half (the
// enforcing layer) is `eeg.study_config.apply_edits`'s `FROZEN_FIELD_PATHS`
// check, tested in tests/test_study_config.py.

(function settingsModule(root) {
    'use strict';

    // The app's one shared "no redraw unless something changed" helper
    // (static/modules/core/no_redraw.js; settings.html loads it first).
    const NoRedraw = root.NoRedraw
        || (typeof require === 'function' ? require('./modules/core/no_redraw.js') : null);

    function htmlEscape(value) {
        return String(value ?? '').replace(/[&<>"']/g, (char) => ({
            '&': '&amp;',
            '<': '&lt;',
            '>': '&gt;',
            '"': '&quot;',
            "'": '&#39;',
        }[char]));
    }

    function formatValue(value) {
        if (value === null || value === undefined) return '(not set)';
        if (Array.isArray(value)) return value.join(', ');
        return String(value);
    }

    // Plain-English copy for key actions/errors. reviewed this
    // wording (review findings)
    // `reason` is expected to already be one complete, correctly
    // field-naming sentence -- either the backend's own `result.error`
    // (which already names the offending field once, e.g. "'design.x' is
    // frozen...") or a locally-built one for a browser-side check below --
    // so the field name appears exactly once, never re-wrapped in a second
    // generic preamble that repeats it.
    const COPY = {
        savedOk: "Saved. This change is now live for the next pre-run checks. Your signature no longer counts: sign the protocol again.",
        notSaved: "Nothing was saved.",
        unchanged: (value) => `The value is already ${value}. Nothing was saved.`,
        rejected: (reason) => `${reason} Nothing was saved.`,
        frozenAttempt: "This value is frozen and cannot be changed from this screen.",
    };

    // ------------------------------------------------------------------
    // One plain-English line per value ("what does this do"). Every line
    // below is taken from a source in this repository, named beside it --
    // config/study_config.yaml comments (CFG), eeg/operational_qc/
    // thresholds.py + eeg/investigator_validation.py THRESHOLD_MEANINGS
    // (QC), eeg/contracts/run_timing.py + scientific_design.py (DESIGN),
    // eeg/phantom_impedance_policy.py + docs/operator/protocol-and-
    // signing.md (CONTACT). Where no source says what a value does, the
    // line is "Not documented." -- never a guess.
    // ------------------------------------------------------------------
    const NOT_DOCUMENTED = 'Not documented.';

    // QC: THRESHOLD_MEANINGS (eeg/investigator_validation.py) + the fixed
    // direction/unit in THRESHOLD_TABLE (eeg/operational_qc/thresholds.py).
    const LIMIT_INFO = {
        sync_anchors_min_count: ['Smallest acceptable count of valid synchronization anchors.', 'ge', 'count'],
        anchor_temporal_span_min_s: ['Smallest time span covered by synchronization anchors.', 'ge', 'seconds'],
        effective_sd_rate_min_hz: ['Lowest acceptable effective SD sample rate.', 'ge', 'hertz'],
        effective_sd_rate_max_hz: ['Highest acceptable effective SD sample rate.', 'le', 'hertz'],
        absolute_drift_max_ppm: ['Largest permitted live-stream loss rate: how many live-stream rows were lost compared with the card, per million. This is not the board\'s clock against the computer\'s.', 'le', 'ppm'],
        residual_rms_max_s: ['Largest permitted synchronization residual RMS.', 'le', 'seconds'],
        median_absolute_residual_max_s: ['Largest permitted median absolute synchronization residual.', 'le', 'seconds'],
        p95_absolute_residual_max_s: ['Largest permitted 95th-percentile absolute residual.', 'le', 'seconds'],
        absolute_residual_max_s: ['Largest permitted individual absolute residual.', 'le', 'seconds'],
        changed_rate_boundary_timeout_max_s: ['Longest permitted changed-refresh boundary: the longer of 15 s and the sitting\'s approved settling time plus 20 s. Formal Runs (Main and technical validation) enforce it, and the per-Run record carries the value used.', 'le', 'seconds'],
        same_rate_boundary_timeout_max_s: ['Longest permitted same-rate boundary: the longer of 8 s and the sitting\'s approved settling time plus 20 s. Formal Runs (Main and technical validation) enforce it, and the per-Run record carries the value used.', 'le', 'seconds'],
        adb_verification_timeout_max_s: ['Longest permitted ADB refresh verification, from the refresh command to the headset\'s first matching read.', 'le', 'seconds'],
        screenshot_timeout_max_s: ['Longest permitted screenshot capture (checked after the Run, on its record, not during it).', 'le', 'seconds'],
        marker_timestamp_readiness_timeout_max_s: ['Longest permitted wait for marker timestamp readiness (checked after the Run, on its record, not during it).', 'le', 'seconds'],
        post_restoration_settling_interval_min_s: ["Smallest settling wait at each condition boundary, after the headset's white screen is restored.", 'ge', 'seconds'],
    };

    function limitDescription(name) {
        const info = LIMIT_INFO[name];
        if (!info) return NOT_DOCUMENTED;
        const rule = info[1] === 'ge' ? 'The measured value must be at least this' : 'The measured value must be at most this';
        return `${info[0]} ${rule} (${info[2]}).`;
    }

    const PATH_DESCRIPTIONS = {
        // DESIGN: eeg/contracts/scientific_design.py, run_timing.py; CFG comments.
        'design.refresh_rates_hz': 'The four headset refresh rates (Hz) the experiment compares.',
        'design.formal_run_count': 'How many formal Runs the Main experiment has (12 reversal pairs).',
        'design.epochs_per_run': 'How many retained epochs one Run keeps.',
        'design.master_baseline_duration_s': 'Length of the master baseline part of a Run at real timing (seconds).',
        'design.condition_duration_s': 'Length of one condition epoch at real timing (seconds).',
        'design.transition_duration_s': 'Length of the stabilisation pause between epochs at real timing (seconds).',
        'design.drill_condition_duration_s': 'Length of one condition epoch when a Run uses drill (shortened rehearsal) timing (seconds).',
        'design.drill_transition_duration_s': 'Length of the pause between epochs under drill timing (seconds).',
        'design.drill_master_baseline_duration_s': 'Master baseline length under drill timing (seconds). Must equal the real baseline multiplied by the drill condition scale.',
        // CONTACT: eeg/phantom_impedance_policy.py, docs/operator/protocol-and-signing.md.
        'phantom_contact_policy_frozen.preflight_absolute_max': 'Largest contact resistance (kOhm) any channel may show in the check before a Run. Watermelon phantom only.',
        'phantom_contact_policy_frozen.postflight_absolute_max': 'Largest contact resistance (kOhm) any channel may show in the check after a Run. Watermelon phantom only.',
        'phantom_contact_policy_frozen.within_scan_max_to_median_ratio': 'No channel may read more than this many times the median of all 16 channels in the same scan.',
        'phantom_contact_policy_frozen.postflight_to_preflight_max_ratio': 'No channel may rise by more than this factor between the check before and the check after a Run.',
        'phantom_contact_policy_frozen.measurement_frequency': 'Frequency (Hz) used for the contact measurement. Fixed by the frozen phantom contact policy; no further detail documented.',
        'approvals.impedance_measurement_method.record_ref': 'The approved record describing how contact resistance is measured.',
        'approvals.phantom_contact_policy.record_ref': 'The approved record holding the frozen phantom contact limits shown above.',
        // CFG: operational_qc_thresholds block comments.
        'operational_qc_thresholds.source': 'Where the real-hardware limits came from. "assumed" means placeholder numbers, not measured; real hardware refuses them until a quality-limits recording replaces them.',
        'operational_qc_thresholds.record.path': 'The quality-limits recording these numbers came from. Empty for placeholders.',
        'operational_qc_thresholds.record.digest': 'Fingerprint of that recording; if the recording file changes, the limits are refused.',
        'operational_qc_thresholds.rehearsal.source': 'Where the emulator limits came from. "emulator" means worked out from the emulator\'s own signal; valid for emulator runs only.',
        'operational_qc_thresholds.rehearsal.record.path': 'Always empty for the emulator set: it is never a recording.',
        'operational_qc_thresholds.rehearsal.record.digest': 'Always empty for the emulator set: it is never a recording.',
        'subject.kind': 'What is being recorded. Fixed to phantom; the study never uses a human here.',
        // CFG: refresh_settling_s comment (retired).
        'refresh_settling_s': 'Emulator-only default for the wait after a refresh-rate change. Real hardware uses the wait measured by the headset response check (Preparation, step 4), not this value.',
        // CFG: emulator block comments.
        'emulator.model_version': 'Label of the emulator model version.',
        'emulator.sample_rates_hz.authoritative_hz': 'The Cyton+Daisy\'s real ADC sample rate (Hz) that the emulator mimics.',
        'emulator.sample_rates_hz.wireless_hz': 'The live rate (Hz) BrainFlow delivers after the Daisy sample-pairing halves the ADC rate.',
        'emulator.mains.harmonic_amplitudes_uv': 'Source amplitudes (microvolts) of the first three mains harmonics (H1, H2, H3).',
        'emulator.mains.drift.enabled': 'Whether the emulated mains frequency wanders slowly. Off by default.',
        'emulator.mains.drift.amplitude_hz': 'Size of the slow sine wander of the mains frequency (Hz).',
        'emulator.mains.drift.period_s': 'Period of that sine wander (seconds).',
        'emulator.refresh.harmonic_amplitudes_uv': 'Source amplitudes (microvolts) of the first three harmonics (H1, H2, H3) of the emulated refresh-rate interference.',
        'emulator.refresh.transition.min_settle_s': 'Shortest settle window (seconds) after an emulated refresh-rate change. Provisional; its source could not be traced.',
        'emulator.refresh.transition.max_settle_s': 'Longest settle window (seconds) after an emulated refresh-rate change. Provisional; its source could not be traced.',
        'emulator.refresh.transition.model': 'Shape of the frequency ramp across the settle window (linear).',
    };

    function describePath(path) {
        if (Object.prototype.hasOwnProperty.call(PATH_DESCRIPTIONS, path)) return PATH_DESCRIPTIONS[path];
        const m = /^operational_qc_thresholds\.(?:rehearsal\.)?thresholds\.(.+)$/.exec(path);
        if (m) return limitDescription(m[1]);
        return NOT_DOCUMENTED;
    }

    function appendDesc(doc, row, text) {
        const desc = doc.createElement('span');
        desc.className = 'settings-desc';
        desc.textContent = text;
        row.appendChild(desc);
    }

    function isFieldFrozen(path, frozenPaths) {
        return Array.isArray(frozenPaths) && frozenPaths.indexOf(path) !== -1;
    }

    // A frozen field: value + a "frozen" badge, no input control at all --
    // not a disabled-looking one a user could re-enable via devtools. This
    // is the concrete DOM shape the design doc's tested-lock note (§e) and
    // the stage-3 proof test both describe.
    function buildFrozenRow(doc, label, path, value) {
        const row = doc.createElement('div');
        row.className = 'settings-row settings-row--frozen';
        row.dataset.path = path;

        const labelEl = doc.createElement('span');
        labelEl.className = 'settings-label';
        labelEl.textContent = label;

        const valueEl = doc.createElement('span');
        valueEl.className = 'settings-value';
        valueEl.textContent = formatValue(value);

        const badge = doc.createElement('span');
        badge.className = 'settings-badge settings-badge--frozen';
        badge.textContent = 'frozen';
        badge.title = COPY.frozenAttempt;

        row.appendChild(labelEl);
        row.appendChild(valueEl);
        row.appendChild(badge);
        appendDesc(doc, row, describePath(path));
        return row;
    }

    function buildReadOnlyRow(doc, label, path, value) {
        const row = doc.createElement('div');
        row.className = 'settings-row settings-row--readonly';
        row.dataset.path = path;

        const labelEl = doc.createElement('span');
        labelEl.className = 'settings-label';
        labelEl.textContent = label;

        const valueEl = doc.createElement('span');
        valueEl.className = 'settings-value';
        valueEl.textContent = formatValue(value);

        row.appendChild(labelEl);
        row.appendChild(valueEl);
        appendDesc(doc, row, describePath(path));
        return row;
    }

    // P24 (U-07): one OK/Cancel question before a value is changed, in the
    // same form as the dashboard's own (pre_run_campaign.js askConfirm). With
    // no way to ask, nothing is saved.
    function askConfirm(doc, text) {
        const view = doc && doc.defaultView;
        return !!(view && typeof view.confirm === 'function'
            && view.confirm(`${text}\n\nChoose OK to confirm, or Cancel to change nothing.`));
    }

    function changeConfirmText(label, path, before, after) {
        const isQualityLimit = String(path || '').indexOf('operational_qc_thresholds') === 0;
        return `Change ${label} from ${formatValue(before)} to ${formatValue(after)}? `
            + (isQualityLimit ? 'Runs are accepted or rejected against this limit. ' : '')
            + 'Your signature will stop counting and you must sign again.';
    }

    // type: 'number' | 'text' -- the two shapes this document's editable
    // leaves actually take (numeric thresholds, string provenance fields).
    function buildEditableRow(doc, label, path, value, type, onSave) {
        const row = doc.createElement('div');
        row.className = 'settings-row settings-row--editable';
        row.dataset.path = path;

        const labelEl = doc.createElement('span');
        labelEl.className = 'settings-label';
        labelEl.textContent = label;

        const input = doc.createElement('input');
        input.className = 'settings-input';
        input.type = type === 'number' ? 'number' : 'text';
        if (type === 'number') input.step = 'any';
        input.value = value === null || value === undefined ? '' : String(value);
        input.dataset.path = path;

        const saveButton = doc.createElement('button');
        saveButton.type = 'button';
        saveButton.className = 'settings-save';
        saveButton.textContent = 'Save';

        const status = doc.createElement('span');
        status.className = 'settings-row-status';

        let savedValue = value;
        let saveInFlight = false;
        saveButton.addEventListener('click', async () => {
            // One save at a time: a second press while one is pending asks nothing.
            if (saveInFlight) return;
            const raw = input.value.trim();
            let parsed = raw === '' ? null : raw;
            if (type === 'number' && raw !== '') {
                parsed = Number(raw);
                if (!Number.isFinite(parsed)) {
                    status.textContent = COPY.rejected(`'${path}' must be a number.`);
                    status.classList.add('settings-row-status--error');
                    return;
                }
            }
            status.textContent = '';
            status.classList.remove('settings-row-status--error');
            const before = savedValue === undefined ? null : savedValue;
            if (parsed === before || (parsed !== null && before !== null && String(parsed) === String(before))) {
                status.textContent = COPY.unchanged(formatValue(before));
                return;
            }
            if (!askConfirm(doc, changeConfirmText(label, path, before, parsed))) {
                status.textContent = COPY.notSaved;
                return;
            }
            saveInFlight = true;
            saveButton.disabled = true;
            try {
                await onSave(path, parsed, status);
                // The next question names the value now saved, not the one first shown.
                if (!status.classList.contains('settings-row-status--error')) savedValue = parsed;
            } finally {
                saveInFlight = false;
                saveButton.disabled = false;
            }
        });

        row.appendChild(labelEl);
        row.appendChild(input);
        row.appendChild(saveButton);
        row.appendChild(status);
        appendDesc(doc, row, describePath(path));
        return row;
    }

    // J8c (OF-04/05 front end) these three per-item
    // approval kinds (operational_qc_thresholds, impedance_measurement_
    // method, phantom_contact_policy) are retired as *separate* operator
    // actions now that eeg/protocol_signing.py provides one atomic
    // "Review and sign" action (see the protocol-signing section below)
    // that folds every approval item -- these three, plus refresh_settling
    // and the technical-validation evidence set -- into a single named
    // signature. The old per-kind `buildApprovalRow` path (name input +
    // "Approve as the operator" button, posting to the since-deleted
    // approve route) had no remaining caller once these three
    // rows switched to this function, so
    // it -- and `saveApproval` below -- were removed in this same change
    // rather than left orphaned (CLAUDE.md: legacy code is deleted in
    // the same PR as the change that supersedes it). This row is
    // read-only: the last approval recorded through that retired action,
    // no input, no button, plus a pointer at the overlay.
    function buildRetiredApprovalRow(doc, label, kind, entry, descText) {
        const row = doc.createElement('div');
        row.className = 'settings-row settings-row--approval settings-row--approval-retired';
        row.dataset.kind = kind;
        // Operator-readiness item 2b: components labelled "retired" are not
        // shown to the operator. The row stays in the DOM (records and tests
        // still find it); no setting is changed.
        row.hidden = true;
        row.setAttribute('aria-hidden', 'true');

        const labelEl = doc.createElement('span');
        labelEl.className = 'settings-label';
        labelEl.textContent = label;

        const status = doc.createElement('span');
        status.className = 'settings-value';
        status.textContent = entry && entry.approved
            ? `Approved by ${entry.by} on ${entry.date}`
            : 'Not yet approved';

        const badge = doc.createElement('span');
        badge.className = 'settings-badge settings-badge--retired';
        badge.textContent = 'retired';
        badge.title = 'Per-item approval is retired. Sign the whole protocol from "Review and sign" above.';

        const note = doc.createElement('span');
        note.className = 'settings-row-status settings-row-status--retired';
        note.textContent = 'Signing is now atomic -- see "Review and sign" above.';

        row.appendChild(labelEl);
        row.appendChild(status);
        row.appendChild(badge);
        row.appendChild(note);
        appendDesc(doc, row, descText || NOT_DOCUMENTED);
        return row;
    }

    function buildSection(doc, title) {
        const section = doc.createElement('section');
        section.className = 'settings-section';
        const heading = doc.createElement('h2');
        heading.textContent = title;
        section.appendChild(heading);
        return section;
    }

    const THRESHOLD_LABELS = {
        sync_anchors_min_count: 'Minimum valid sync anchors (count)',
        anchor_temporal_span_min_s: 'Minimum anchor time span (s)',
        effective_sd_rate_min_hz: 'Minimum effective SD rate (Hz)',
        effective_sd_rate_max_hz: 'Maximum effective SD rate (Hz)',
        absolute_drift_max_ppm: 'Maximum live-stream loss rate (ppm)',
        residual_rms_max_s: 'Maximum residual RMS (s)',
        median_absolute_residual_max_s: 'Maximum median absolute residual (s)',
        p95_absolute_residual_max_s: 'Maximum 95th-percentile absolute residual (s)',
        absolute_residual_max_s: 'Maximum single absolute residual (s)',
        changed_rate_boundary_timeout_max_s: 'Changed-rate boundary timeout (s)',
        same_rate_boundary_timeout_max_s: 'Same-rate boundary timeout (s)',
        adb_verification_timeout_max_s: 'ADB verification timeout (s)',
        screenshot_timeout_max_s: 'Screenshot timeout (s) - checked after the Run',
        marker_timestamp_readiness_timeout_max_s: 'Marker timestamp readiness timeout (s) - checked after the Run',
        post_restoration_settling_interval_min_s: 'Minimum settling wait at each condition boundary, after the white screen is restored (s)',
    };

    // Human-readable labels for the frozen "Study design" and "Phantom
    // contact policy" section keys (review) -- same
    // pattern as THRESHOLD_LABELS above, and for the same reason: these
    // raw snake_case keys (eeg/study_config.py's FROZEN_DESIGN and
    // FROZEN_PHANTOM_CONTACT_POLICY) were previously rendered verbatim as
    // the visible row label with no gloss at all.
    const FROZEN_DESIGN_LABELS = {
        refresh_rates_hz: 'Refresh rates (Hz)',
        formal_run_count: 'Formal run count',
        epochs_per_run: 'Epochs per run',
        master_baseline_duration_s: 'Master baseline duration (s)',
        condition_duration_s: 'Condition duration (s)',
        transition_duration_s: 'Transition duration (s)',
        drill_condition_duration_s: 'Drill condition duration (s)',
        drill_transition_duration_s: 'Drill transition duration (s)',
        drill_master_baseline_duration_s: 'Drill master baseline duration (s)',
    };

    const FROZEN_PHANTOM_CONTACT_POLICY_LABELS = {
        preflight_absolute_max: 'Preflight absolute maximum (kOhm)',
        postflight_absolute_max: 'Postflight absolute maximum (kOhm)',
        within_scan_max_to_median_ratio: 'Within-scan max-to-median ratio',
        postflight_to_preflight_max_ratio: 'Postflight-to-preflight max ratio',
        measurement_frequency: 'Measurement frequency (Hz)',
    };

    // / this page: which view opens first. Emulator if EITHER device
    // source is emulated (server's own device_provenance from the signing
    // snapshot), otherwise real hardware. The operator can always switch.
    function chooseInitialView(provenance) {
        const p = provenance && typeof provenance === 'object' ? provenance : null;
        if (p && (p.eeg_source === 'emulator' || p.quest_source === 'emulator' || p.emulator_sourced === true)) {
            return { view: 'emulator', reason: 'Opened on the Emulator view because the EEG board or the headset is an emulator.' };
        }
        if (p && p.eeg_source === 'hardware' && p.quest_source === 'hardware') {
            return { view: 'real', reason: 'Opened on the Real hardware view because both the EEG board and the headset are real.' };
        }
        return { view: 'real', reason: 'Opened on the Real hardware view (the device sources could not be read from the server). Use the switch to look at the Emulator view.' };
    }

    function flattenLeaves(node, prefix, out) {
        Object.keys(node).forEach((key) => {
            const value = node[key];
            const path = prefix ? `${prefix}.${key}` : key;
            if (value && typeof value === 'object' && !Array.isArray(value)) flattenLeaves(value, path, out);
            else out.push([path, value]);
        });
        return out;
    }

    function humanizeKey(path) {
        return path.split('.').slice(-1)[0].replace(/_/g, ' ');
    }

    // Renders the config sections into `rootEl`. `handlers` = {onSave(path,
    // value) -> Promise<{ok, error, field}>}. `opts` = {view: 'real' |
    // 'emulator' (default 'real'), customize: bool (default false),
    // advancedEl: optional separate container for the Advanced section}.
    // Read-only unless opts.customize; frozen rows never get an input,
    // whatever opts says (tested lock, front-end half).
    function renderSettingsScreen(doc, rootEl, payload, handlers, opts) {
        const options = opts || {};
        const view = options.view === 'emulator' ? 'emulator' : 'real';
        const customize = options.customize === true;
        const advancedHost = options.advancedEl || rootEl;
        rootEl.textContent = '';
        if (options.advancedEl) options.advancedEl.textContent = '';
        const config = payload.config;
        const frozenPaths = payload.frozen_paths || [];

        const wrap = async (path, value, statusEl) => {
            const result = await handlers.onSave(path, value);
            if (result.ok) {
                statusEl.textContent = COPY.savedOk;
                statusEl.classList.remove('settings-row-status--error');
            } else {
                // `result.error` is already a complete, correctly
                // field-naming sentence from the backend -- render it
                // directly rather than re-wrapping it.
                statusEl.textContent = COPY.rejected(result.error || `'${result.field || path}' could not be saved.`);
                statusEl.classList.add('settings-row-status--error');
            }
        };
        const limitRow = (label, path, value) => {
            if (customize && !isFieldFrozen(path, frozenPaths)) {
                return buildEditableRow(doc, label, path, value, 'number', (p, v, statusEl) => wrap(p, v, statusEl));
            }
            return buildReadOnlyRow(doc, label, path, value);
        };
        const frozenOrReadOnly = (label, path, value) => (
            isFieldFrozen(path, frozenPaths) || path.indexOf('design.') === 0
                ? buildFrozenRow(doc, label, path, value)
                : buildReadOnlyRow(doc, label, path, value)
        );

        const banner = doc.createElement('div');
        banner.className = 'settings-fingerprint';
        banner.textContent = `Configuration fingerprint: ${payload.fingerprint}`;
        rootEl.appendChild(banner);

        // ---- Study design (frozen) ----
        const designSection = buildSection(doc, 'Study design');
        Object.keys(config.design).forEach((name) => {
            const path = `design.${name}`;
            designSection.appendChild(buildFrozenRow(
                doc, FROZEN_DESIGN_LABELS[name] || humanizeKey(path), path, config.design[name].value,
            ));
        });
        rootEl.appendChild(designSection);

        // ---- Contact policy (frozen limits + approval records) ----
        const contactSection = buildSection(doc, 'Contact policy');
        const contactNote = doc.createElement('p');
        contactNote.className = 'muted';
        contactNote.innerHTML = '<strong>Experiment 1 phantom / watermelon only.</strong> These are not human scalp-EEG recommendations.';
        contactSection.appendChild(contactNote);
        Object.keys(config.phantom_contact_policy_frozen).forEach((name) => {
            const path = `phantom_contact_policy_frozen.${name}`;
            contactSection.appendChild(buildFrozenRow(
                doc, FROZEN_PHANTOM_CONTACT_POLICY_LABELS[name] || humanizeKey(path), path,
                config.phantom_contact_policy_frozen[name].value,
            ));
        });
        contactSection.appendChild(buildReadOnlyRow(
            doc, 'Impedance method record', 'approvals.impedance_measurement_method.record_ref',
            config.approvals.impedance_measurement_method.record_ref,
        ));
        contactSection.appendChild(buildRetiredApprovalRow(
            doc, 'Impedance measurement method', 'impedance_measurement_method',
            config.approvals.impedance_measurement_method,
            'Approval line for the impedance method; it is signed together with the rest under Signature.',
        ));
        contactSection.appendChild(buildReadOnlyRow(
            doc, 'Phantom contact policy record', 'approvals.phantom_contact_policy.record_ref',
            config.approvals.phantom_contact_policy.record_ref,
        ));
        contactSection.appendChild(buildRetiredApprovalRow(
            doc, 'Phantom contact policy', 'phantom_contact_policy',
            config.approvals.phantom_contact_policy,
            'Approval line for the frozen phantom limits; it is signed together with the rest under Signature.',
        ));
        rootEl.appendChild(contactSection);

        // ---- Quality limits (the set for the shown view) ----
        const qc = config.operational_qc_thresholds;
        const set = view === 'emulator' ? qc.rehearsal : qc;
        const setPrefix = view === 'emulator' ? 'operational_qc_thresholds.rehearsal' : 'operational_qc_thresholds';
        const qcSection = buildSection(doc, view === 'emulator' ? 'Quality limits (emulator set)' : 'Quality limits (real hardware set)');
        const qcNote = doc.createElement('p');
        qcNote.className = 'muted';
        qcNote.id = 'protocolQualityLimitsNote';
        qcNote.textContent = 'These fifteen configured values (rows 1-15 of the sixteen quality limits) are set by the quality-limits recording (Preparation step 3). '
            + (customize
                ? 'You are in Customize: a hand-edited number no longer matches the recording it came from.'
                : 'Hand-editing them is only possible after pressing Customize.');
        qcSection.appendChild(qcNote);
        qcSection.appendChild(buildReadOnlyRow(doc, 'Source', `${setPrefix}.source`, set.source));
        const rec = set.record || {};
        qcSection.appendChild(buildReadOnlyRow(doc, 'Recording path', `${setPrefix}.record.path`, rec.path));
        qcSection.appendChild(buildReadOnlyRow(doc, 'Recording fingerprint', `${setPrefix}.record.digest`, rec.digest));
        Object.keys(set.thresholds).forEach((name) => {
            qcSection.appendChild(limitRow(
                THRESHOLD_LABELS[name] || humanizeKey(name), `${setPrefix}.thresholds.${name}`, set.thresholds[name],
            ));
        });
        qcSection.appendChild(buildRetiredApprovalRow(
            doc, 'Approval', 'operational_qc_thresholds', config.approvals.operational_qc_thresholds,
            'The quality limits are signed with the protocol: signing approves them. This line is not used.',
        ));
        rootEl.appendChild(qcSection);

        // ---- Advanced (fine detail) ----
        const adv = doc.createElement('section');
        adv.className = 'settings-section settings-advanced';
        adv.id = 'protocolAdvanced';
        const advHeading = doc.createElement('h2');
        advHeading.textContent = 'Advanced';
        adv.appendChild(advHeading);
        const advDetails = doc.createElement('details');
        advDetails.open = options.advancedOpen === true;
        const advSummary = doc.createElement('summary');
        advSummary.textContent = 'Fine detail (references, provenance and emulator parameters)';
        advDetails.appendChild(advSummary);
        advDetails.appendChild(buildReadOnlyRow(doc, 'Subject kind', 'subject.kind', config.subject.kind));
        if (view === 'emulator') {
            if (config.refresh_settling_s) {
                advDetails.appendChild(buildFrozenRow(
                    doc, 'Emulator settling default (s)', 'refresh_settling_s', config.refresh_settling_s.value,
                ));
            }
            flattenLeaves(config.emulator || {}, 'emulator', []).forEach(([path, value]) => {
                const label = `Emulator: ${path.replace(/^emulator\./, '').replace(/[._]/g, ' ')}`;
                if (customize && typeof value === 'number' && !isFieldFrozen(path, frozenPaths)) {
                    advDetails.appendChild(buildEditableRow(doc, label, path, value, 'number', (p, v, st) => wrap(p, v, st)));
                } else {
                    advDetails.appendChild(buildReadOnlyRow(doc, label, path, value));
                }
            });
        }
        adv.appendChild(advDetails);
        advancedHost.appendChild(adv);
    }

    // The page controller: view switch + Customize toggle above the
    // sections, re-rendering on every change. State is in memory only --
    // nothing is stored in the browser. Returns {state, render}.
    function mountProtocolPage(doc, rootEl, payload, handlers, initial, extra) {
        const advancedEl = extra && extra.advancedEl ? extra.advancedEl : null;
        const state = {
            view: initial && initial.view === 'emulator' ? 'emulator' : 'real',
            customize: false,
            reason: (initial && initial.reason) || '',
        };
        rootEl.textContent = '';
        const bar = doc.createElement('div');
        bar.className = 'settings-controls';
        bar.id = 'protocolControls';
        const host = doc.createElement('div');
        host.className = 'settings-root';
        host.id = 'protocolSections';
        rootEl.appendChild(bar);
        rootEl.appendChild(host);

        function render() {
            bar.textContent = '';
            const group = doc.createElement('div');
            group.className = 'settings-viewswitch';
            group.setAttribute('role', 'group');
            group.setAttribute('aria-label', 'Which hardware view to show');
            [['real', 'protocolViewReal', 'Real hardware'], ['emulator', 'protocolViewEmulator', 'Emulator']].forEach(([key, id, text]) => {
                const b = doc.createElement('button');
                b.type = 'button';
                b.id = id;
                b.className = 'settings-save settings-viewbutton';
                b.textContent = text;
                b.setAttribute('aria-pressed', state.view === key ? 'true' : 'false');
                b.addEventListener('click', () => { state.view = key; render(); });
                group.appendChild(b);
            });
            const custom = doc.createElement('button');
            custom.type = 'button';
            custom.id = 'protocolCustomizeButton';
            custom.className = 'settings-save';
            custom.textContent = state.customize ? 'Lock again' : 'Customize';
            custom.setAttribute('aria-pressed', state.customize ? 'true' : 'false');
            custom.addEventListener('click', () => { state.customize = !state.customize; render(); });
            const note = doc.createElement('p');
            note.className = 'muted settings-controls-note';
            note.id = 'protocolViewNote';
            note.textContent = `${state.reason ? state.reason + ' ' : ''}`
                + (state.customize
                    ? 'Customize is on: only values that are not frozen can be changed; frozen values stay locked.'
                    : 'This page is read-only. Press Customize to change values that are not frozen.');
            bar.appendChild(group);
            bar.appendChild(custom);
            bar.appendChild(note);
            renderSettingsScreen(doc, host, payload, handlers, {
                view: state.view, customize: state.customize, advancedEl,
            });
        }
        render();
        return { state, render };
    }

    async function fetchConfig() {
        const response = await fetch('/api/settings/config', { cache: 'no-store' });
        const body = await response.json();
        if (!response.ok) {
            throw new Error(body.error || 'failed to load configuration');
        }
        return body;
    }

    async function saveEdit(path, value) {
        try {
            const response = await fetch('/api/settings/config', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ edits: { [path]: value } }),
            });
            const body = await response.json();
            if (!response.ok) {
                return { ok: false, error: body.error, field: body.field };
            }
            return { ok: true, config: body.config, fingerprint: body.fingerprint };
        } catch (err) {
            return { ok: false, error: String(err && err.message ? err.message : err) };
        }
    }

    // ------------------------------------------------------------------
    // J8c (OF-04/05 front end) the "Review and sign"
    // overlay against eeg/protocol_signing.py's atomic signing API
    // (eeg/routes_settings.py: GET /api/protocol/signing-snapshot, POST
    // /api/protocol/sign -- merged). This is the only place the
    // Protocol is signed; the three per-kind approval rows above are
    // retired (buildRetiredApprovalRow). The server is the only source of
    // truth here: no localStorage/sessionStorage is read or written
    // anywhere in this section, and every render below is rebuilt from
    // either a fresh GET response or the operator's own currently-typed
    // form values -- never from anything persisted across a reload.
    // ------------------------------------------------------------------

    const SIGN_POLL_INTERVAL_MS = 5000;

    function fmtSnapshotValue(value) {
        if (value === null || value === undefined || value === '') return '(not recorded)';
        if (typeof value === 'boolean') return value ? 'yes' : 'no';
        if (typeof value === 'object') return JSON.stringify(value);
        return String(value);
    }

    // what a signature is good for, in plain words, from the server's
    // own content.device_provenance (eeg/protocol_signing.py). Software
    // state ("Signed") and hardware scope (emulator vs real) must never be
    // confusable, so this line is always shown next to the status.
    const SIGNATURE_SCOPE_EMULATOR = 'hardware_system_test_or_rehearsal_only';
    const SIGNATURE_SCOPE_MAIN = 'main_and_hardware_system_test';
    const SIGNATURE_SCOPE_SYSTEM_TEST = 'hardware_system_test_only';

    // pm224: with technical-validation mode off (tv_mode: false) the purpose
    // hardware_system_test is the rig check Preparation runs, so the words
    // follow. TV mode is a server start option: the signing snapshot does not
    // carry it, so it is read from GET /api/server/mode (eeg main.py) until
    // that answers once. A tv_mode on the snapshot itself, if one ever comes,
    // wins. Not said anywhere: today's words.
    let settingsTvModeOff = false;
    let serverTvMode;          // true / false as /api/server/mode said; undefined = not said
    let serverTvModeRead = false;
    async function readServerTvMode() {
        if (serverTvModeRead) return;
        try {
            const response = await fetch('/api/server/mode', { cache: 'no-store' });
            if (!response.ok) return;
            const body = await response.json().catch(() => ({}));
            serverTvModeRead = true;
            serverTvMode = body && typeof body.tv_mode === 'boolean' ? body.tv_mode : undefined;
        } catch (_err) {
            // Unreachable: ask again on the next poll.
        }
    }
    function resolvedTvMode(snapshot) {
        if (snapshot && typeof snapshot.tv_mode === 'boolean') return snapshot.tv_mode;
        return serverTvMode;
    }
    function hstWords(text) {
        if (!settingsTvModeOff) return text;
        return String(text == null ? '' : text)
            .replace(/rehearsal\/system test/g, 'rehearsal/Preparation (rig check)')
            .replace(/hardware system tests?/gi, 'Preparation (rig check)');
    }
    function noteTvMode(snapshot) {
        settingsTvModeOff = !!snapshot && resolvedTvMode(snapshot) === false;
    }
    // pm224 S5: the server's own word on whether pressing Sign now would be
    // refused (sign_refusal on the signing snapshot); '' when it is null or absent.
    function signRefusalText(snapshot) {
        const refusal = snapshot && snapshot.sign_refusal;
        if (!refusal) return '';
        if (typeof refusal === 'string') return refusal;
        return String(refusal.message || 'Sign is not available right now.');
    }

    function signatureScopeText(provenance, signed, scopeIfSigned) {
        return hstWords(signatureScopeTextRaw(provenance, signed, scopeIfSigned));
    }
    function signatureScopeTextRaw(provenance, signed, scopeIfSigned) {
        if (!provenance || typeof provenance !== 'object') return '';
        const lead = signed ? 'Signed' : 'Will be signed';
        if (provenance.emulator_sourced === true || provenance.signature_scope === SIGNATURE_SCOPE_EMULATOR) {
            return `${lead} on emulators \u2014 valid for rehearsal/system test only, not Main.`;
        }
        if (provenance.signature_scope === SIGNATURE_SCOPE_MAIN && provenance.main_eligible === true) {
            // pm177 item 2(b): Sign can still refuse or limit the signature
            // (scope_if_signed, eeg/protocol_signing.py); before signing, never
            // promise Main unless the server says a signature now covers it.
            if (!signed && !(scopeIfSigned && scopeIfSigned.covers_main === true)) {
                return `${lead} on real hardware \u2014 can cover Main only after the timing check (step 3b) reads Done.`;
            }
            return `${lead} on real hardware \u2014 eligible for Main (Main still needs its own authorisation) and hardware system test.`;
        }
        if (provenance.signature_scope === SIGNATURE_SCOPE_SYSTEM_TEST) {
            return `${lead} on real hardware \u2014 valid for hardware system test only, not Main.`;
        }
        return '';
    }

    // D5: the warning shown when the signature would be (or is) limited to
    // hardware system tests because no Cyton-Daisy timing check is on record.
    const MAIN_SCOPE_WARNING_UNSIGNED = 'This signature will only cover hardware system tests, not Main: run the timing check (Preparation step 3b) first.';
    const MAIN_SCOPE_WARNING_SIGNED = 'This signature covers hardware system tests only, not Main: run the timing check (Preparation step 3b), then sign again.';
    function mainScopeWarningText(scopeIfSigned, status) {
        // pm156 (D-WALK-2 fix (c)): a timing check on record that did not finish
        // makes Sign refuse; say so, and how it ended, before Sign is pressed.
        if (scopeIfSigned && scopeIfSigned.limited_reason === 'timing_check_not_usable') {
            const stop = scopeIfSigned.timing_check_stop || 'unknown: no reason was recorded';
            // pm376: a check that waits only for its card file did not fail; say what it waits for.
            if (/^awaiting_sd:/.test(stop)) {
                return 'Sign will be refused: the last Cyton-Daisy timing check is waiting for its card file. Copy the file to the drop folder and press "Recheck matched SD" in Preparation step 3b until it reads Done.';
            }
            return `Sign will be refused: the last Cyton-Daisy timing check did not finish (${stop}). Run step 3b again until it reads Done.`;
        }
        if (!scopeIfSigned || scopeIfSigned.limited_to_hardware_system_test !== true) return '';
        return hstWords(status === 'signed' ? MAIN_SCOPE_WARNING_SIGNED : MAIN_SCOPE_WARNING_UNSIGNED);
    }

    function signStatusLine(state) {
        if (!state || !state.status) return 'Signature status unavailable.';
        if (state.status === 'unsigned') return 'Not yet signed.';
        if (state.status === 'signed') return `Signed by ${state.signed_by} at ${state.signed_at}.`;
        if (state.status === 'no_longer_current') {
            return `No longer current -- ${state.reason} Previously signed by ${state.signed_by} at ${state.signed_at}.`;
        }
        return `Status: ${state.status}`;
    }

    function buildKvRow(doc, label, value) {
        const row = doc.createElement('div');
        row.className = 'settings-row settings-row--readonly protocol-sign-kv';
        const labelEl = doc.createElement('span');
        labelEl.className = 'settings-label';
        labelEl.textContent = label;
        const valueEl = doc.createElement('span');
        valueEl.className = 'settings-value';
        valueEl.textContent = fmtSnapshotValue(value);
        row.appendChild(labelEl);
        row.appendChild(valueEl);
        return row;
    }

    function buildSnapshotSection(doc, title, rows) {
        const section = doc.createElement('section');
        section.className = 'settings-section protocol-sign-section';
        const heading = doc.createElement('h3');
        heading.textContent = title;
        section.appendChild(heading);
        rows.forEach(([label, value]) => section.appendChild(buildKvRow(doc, label, value)));
        return section;
    }

    // ---- Plain-English face of the signing page ------------------------
    // What the operator reads before signing: what is being approved, each
    // value in everyday words (what it is, why it matters), and what signing
    // does. Decision ids, record ids, digests, file paths and schema names
    // never appear here; they live in the collapsed "Technical details"
    // block built by renderTechnicalDetails below.

    function plainWords(value) {
        return String(value).replace(/_/g, ' ');
    }

    function yesNoWords(value, yesText, noText) {
        if (value === null || value === undefined) return '(not recorded)';
        return value ? yesText : noText;
    }

    const CONTACT_LIMIT_WORDS = {
        preflight_absolute_max: 'Largest contact resistance allowed before a run',
        postflight_absolute_max: 'Largest contact resistance allowed after a run',
    };

    // P24 (U-06): the policy's unit (kOhm) belongs to the two absolute limits
    // only. The two ratios are plain multiples and the rail rule is a rule,
    // so they are said in words (wording only; the values are the server's).
    const CONTACT_RATIO_WORDS = {
        within_scan_max_to_median_ratio: (v) => `Highest channel within one scan: at most ${v} times the median of the scan`,
        postflight_to_preflight_max_ratio: (v) => `Each channel after a run: at most ${v} times its value before the run`,
    };
    const CONTACT_RULE_WORDS = {
        fail_if_any_railing_or_saturation: 'any channel at the rail or saturated fails',
    };
    function contactLimitText(key, value, units) {
        const shown = fmtSnapshotValue(value);
        if (CONTACT_LIMIT_WORDS[key]) return `${CONTACT_LIMIT_WORDS[key]} ${shown}${units ? ` ${units}` : ''}`;
        if (CONTACT_RATIO_WORDS[key]) return CONTACT_RATIO_WORDS[key](shown);
        if (key === 'rail_and_saturation_rule') return `Rail and saturation: ${CONTACT_RULE_WORDS[value] || plainWords(String(value))}`;
        return `${plainWords(key)} ${typeof value === 'string' ? plainWords(value) : shown}`;
    }

    function buildPlainRow(doc, label, value, meaning, why) {
        const row = doc.createElement('div');
        row.className = 'protocol-sign-plain-row';
        const head = doc.createElement('p');
        head.className = 'protocol-sign-plain-head';
        const labelEl = doc.createElement('strong');
        labelEl.textContent = `${label}: `;
        head.appendChild(labelEl);
        head.appendChild(doc.createTextNode(value));
        row.appendChild(head);
        if (meaning || why) {
            const note = doc.createElement('p');
            note.className = 'muted protocol-sign-plain-note';
            note.textContent = [meaning, why].filter(Boolean).join(' ');
            row.appendChild(note);
        }
        return row;
    }

    function buildPlainSection(doc, title, intro) {
        const section = doc.createElement('section');
        section.className = 'settings-section protocol-sign-section protocol-sign-plain';
        const heading = doc.createElement('h3');
        heading.textContent = title;
        section.appendChild(heading);
        if (intro) {
            const p = doc.createElement('p');
            p.textContent = intro;
            section.appendChild(p);
        }
        return section;
    }

    // D18 (PM pm155 item 4): the server's own approval wording for an item
    // (snapshot.approval_statements, built from the method record, outside
    // the signed content), shown under the item's label as text only.
    // pm381: the method statement ("approved by the investigator (<date>); empirical validation
    // not performed: <three reasons>") is one line, its reasons folded under Details. Any other
    // shape is shown whole. Text only, never markup.
    const APPROVAL_STATEMENT_SPLIT = /^(.*?; empirical validation (?:not performed|passed)): ([\s\S]+)$/;
    function buildApprovalStatement(doc, statements, kind) {
        const text = statements && typeof statements === 'object' ? statements[kind] : null;
        if (typeof text !== 'string' || !text) return null;
        const parts = APPROVAL_STATEMENT_SPLIT.exec(text);
        if (!parts) {
            const el = doc.createElement('p');
            el.className = 'muted protocol-sign-approval-statement';
            el.dataset.approvalStatement = kind;
            el.textContent = text;
            return el;
        }
        const fold = doc.createElement('details');
        fold.className = 'muted protocol-sign-approval-statement';
        fold.dataset.approvalStatement = kind;
        const summary = doc.createElement('summary');
        summary.textContent = `${parts[1]} (Details)`;
        const body = doc.createElement('p');
        body.textContent = parts[2];
        fold.append(summary, body);
        return fold;
    }

    function renderPlainSummary(doc, container, content, statements) {
        const c = content || {};
        const protocol = c.protocol_identity || {};
        const software = protocol.software || {};
        const devices = c.device_identity || {};
        const evidence = c.evidence || {};
        const quality = evidence.quality_limits || {};
        const timing = evidence.timing_verdict || {};
        const contact = evidence.latest_contact || {};
        const policy = c.frozen_contact_policy || {};
        const items = Array.isArray(c.approval_items) ? c.approval_items : [];

        const approving = buildPlainSection(
            doc,
            'What you are approving',
            'You are approving this experiment setup exactly as listed below. Read each line; '
            + 'the grey note under it says what it means and why it matters.',
        );

        approving.appendChild(buildPlainRow(
            doc, 'Software',
            yesNoWords(software.tracked_worktree_clean,
                'the saved, unchanged version of the software',
                'the software has changes that are not saved in its version record'),
            'This is the program that will run the experiment.',
            'If it is not the saved version, what runs may differ from what was recorded.',
        ));
        approving.appendChild(buildPlainRow(
            doc, 'EEG board', fmtSnapshotValue(devices.board_identity) === '(not recorded)'
                ? '(not recorded)' : plainWords(devices.board_identity),
            'The amplifier that records the brain signals.',
            'The signature belongs to this board; a different board needs a new signature.',
        ));
        approving.appendChild(buildPlainRow(
            doc, 'Headset', fmtSnapshotValue(devices.headset_identity) === '(not recorded)'
                ? '(not recorded)' : plainWords(devices.headset_identity),
            'The VR headset that shows the screens.',
            'The signature belongs to this headset; a different one needs a new signature.',
        ));
        approving.appendChild(buildPlainRow(
            doc, 'Recording-quality limits',
            quality.evidence_id ? `set (${plainWords(quality.source || 'source not recorded')})` : '(not recorded)',
            'The limits that decide whether a recording is good enough to keep.',
            'Runs are accepted or rejected against these limits, so they must be the ones you intend.',
        ));
        approving.appendChild(buildPlainRow(
            doc, 'Headset timing check',
            timing.verdict
                ? `${plainWords(timing.verdict)}${timing.eligible === false ? ', not eligible for use' : (timing.eligible ? ', eligible for use' : '')}`
                : '(not recorded)',
            'A test that the headset changes its display speed when asked.',
            'The experiment depends on the display running at the speed it is meant to.',
        ));
        approving.appendChild(buildPlainRow(
            doc, 'Electrode contact scan',
            contact.verdict
                ? `${plainWords(contact.verdict)}${contact.passed === false ? ', did not pass' : (contact.passed ? ', passed' : '')}`
                : '(not recorded)',
            'A check that the electrodes touch the head (or test model) well enough.',
            'Poor contact makes the recording noisy and the result unreliable.',
        ));

        const settling = c.fixed_settling_rule;
        if (settling && typeof settling === 'object' && settling.value_s !== undefined) {
            approving.appendChild(buildPlainRow(
                doc, 'Wait after a display-speed change', `${fmtSnapshotValue(settling.value_s)} seconds`,
                'After the headset changes its display speed, the software waits this long before measuring.',
                'Measuring too early would capture the change itself instead of the steady display.',
            ));
        }

        const limitKeys = policy.limits && typeof policy.limits === 'object' ? Object.keys(policy.limits) : [];
        if (limitKeys.length) {
            approving.appendChild(buildPlainRow(
                doc, 'Electrode contact limits',
                limitKeys.map((k) => contactLimitText(k, policy.limits[k], policy.units)).join('; '),
                'How much resistance between electrode and skin is acceptable.',
                'These limits are fixed and cannot be changed from this page.',
            ));
        }
        container.appendChild(approving);

        if (items.length) {
            const covered = buildPlainSection(doc, 'Everything this signature covers');
            const list = doc.createElement('ul');
            items.forEach((item) => {
                const li = doc.createElement('li');
                li.textContent = (item && (item.label || plainWords(item.kind || ''))) || '(item)';
                const statement = buildApprovalStatement(doc, statements, item && item.kind);
                if (statement) li.appendChild(statement);
                list.appendChild(li);
            });
            covered.appendChild(list);
            container.appendChild(covered);
        }

        const consequence = buildPlainSection(doc, 'What happens when you sign');
        const list = doc.createElement('ul');
        [
            'Your name and the time are saved as the investigator’s signature for this exact setup.',
            'The signature covers only the setup shown above. If any of it changes (software, study '
            + 'settings, devices, or a setup check is run again), the signature stops counting and you '
            + 'will be asked to sign again.',
            'Signing only saves these approval records. It does not start a recording and does not change any device.',
        ].forEach((text) => {
            const li = doc.createElement('li');
            li.textContent = text;
            list.appendChild(li);
        });
        consequence.appendChild(list);
        container.appendChild(consequence);
    }

    // The new face of the snapshot: plain English first, then the verbatim
    // technical record in a collapsed block for anyone who wants to check it.
    function renderSnapshotContent(doc, container, content, statements) {
        container.textContent = '';
        renderPlainSummary(doc, container, content, statements);
        const details = doc.createElement('details');
        details.className = 'protocol-sign-technical';
        const summary = doc.createElement('summary');
        summary.textContent = 'Technical details';
        details.appendChild(summary);
        const host = doc.createElement('div');
        renderTechnicalDetails(doc, host, content, statements);
        details.appendChild(host);
        container.appendChild(details);
    }

    // Technical details: the snapshot verbatim (§OF-04/05): identity, evidence with
    // ids/digests, the settling rule, the frozen contact policy, and every
    // approval item -- exactly what `eeg/protocol_signing.py`'s
    // `content` returns, nothing summarised away or invented.
    // Plain words for the settling rule ids the server may send.
    const SETTLING_RULE_TEXT = {
        'D-50': 'Derived from the headset response check',
        'D-43': 'Fixed 1.5 s window (retired)',
    };

    function renderTechnicalDetails(doc, container, content, statements) {
        container.textContent = '';
        const c = content || {};
        const protocol = c.protocol_identity || {};
        const methodology = protocol.methodology || {};
        const software = protocol.software || {};
        const devices = c.device_identity || {};
        const evidence = c.evidence || {};
        const quality = evidence.quality_limits || {};
        const timing = evidence.timing_verdict || {};
        const contact = evidence.latest_contact || {};
        const policy = c.frozen_contact_policy || {};
        const items = Array.isArray(c.approval_items) ? c.approval_items : [];

        container.appendChild(buildSnapshotSection(doc, 'Identity', [
            ['Study configuration fingerprint', protocol.study_config_fingerprint],
            ['Methodology document', methodology.path],
            ['Preregistration digest (information only)', methodology.digest || 'file not present'],
            ['Software commit', software.commit],
            ['Tracked worktree clean', software.tracked_worktree_clean],
            ['EEG board identity', devices.board_identity],
            ['Headset identity', devices.headset_identity],
        ]));

        container.appendChild(buildSnapshotSection(doc, 'Applicable setup evidence', [
            ['Quality limits -- evidence id', quality.evidence_id],
            ['Quality limits -- digest', quality.digest],
            ['Quality limits -- source', quality.source],
            ['Timing verdict -- evidence id', timing.evidence_id],
            ['Timing verdict -- digest', timing.digest],
            ['Timing verdict -- result', timing.verdict],
            ['Timing verdict -- eligible', timing.eligible],
            ['Setup contact -- evidence id', contact.evidence_id],
            ['Setup contact -- digest', contact.digest],
            ['Setup contact -- result', contact.verdict],
            ['Setup contact -- passed', contact.passed],
        ]));

        // The settling rule: rendered from whatever shape the server
        // actually returns. As of this build the API still returns 's
        // fixed 1.5 s window under `fixed_settling_rule`
        // (value_s/source/decision/provenance); a parallel round
        // may move this to a derived-window rule under a different key --
        // if `fixed_settling_rule` is absent, fall back to rendering
        // whichever settling-shaped field IS present generically, so the
        // overlay never silently omits the settling rule rather than
        // blocking on the exact field name.
        const settlingRows = [];
        const settling = c.fixed_settling_rule;
        if (settling && typeof settling === 'object') {
            settlingRows.push(['Settling value (s)', settling.value_s]);
            settlingRows.push(['Source', settling.source]);
            // `decision` is a machine-readable rule id; the overlay names the
            // rule in plain words (the id stays in the signed record).
            settlingRows.push(['Rule', SETTLING_RULE_TEXT[settling.decision] || settling.decision]);
            settlingRows.push(['Provenance', settling.provenance]);
        } else {
            const altKey = Object.keys(c).find((k) => k !== 'fixed_settling_rule' && /settl/i.test(k));
            const alt = altKey ? c[altKey] : undefined;
            if (alt && typeof alt === 'object') {
                Object.keys(alt).forEach((k) => settlingRows.push([`${altKey}.${k}`, alt[k]]));
            } else if (altKey) {
                settlingRows.push([altKey, alt]);
            }
        }
        container.appendChild(buildSnapshotSection(doc, 'Settling rule', settlingRows));

        container.appendChild(buildSnapshotSection(doc, 'Frozen contact policy', [
            ['Policy id', policy.policy_id],
            ['Digest', policy.digest],
            ['Units', policy.units],
            ...(policy.limits && typeof policy.limits === 'object'
                ? Object.keys(policy.limits).map((k) => [k, policy.limits[k]])
                : []),
        ]));

        const approvalsSection = doc.createElement('section');
        approvalsSection.className = 'settings-section protocol-sign-section';
        const heading = doc.createElement('h3');
        heading.textContent = 'Approval items';
        approvalsSection.appendChild(heading);
        if (!items.length) {
            const empty = doc.createElement('p');
            empty.className = 'muted';
            empty.textContent = '(no approval items in this snapshot)';
            approvalsSection.appendChild(empty);
        }
        items.forEach((item) => {
            approvalsSection.appendChild(buildKvRow(
                doc,
                (item && item.label) || (item && item.kind) || '(item)',
                `${(item && item.record_id) || '(none)'} / ${(item && item.digest) || '(none)'}`,
            ));
            const statement = buildApprovalStatement(doc, statements, item && item.kind);
            if (statement) approvalsSection.appendChild(statement);
        });
        container.appendChild(approvalsSection);
    }

    // The always-visible summary line above #settingsRoot: current
    // signature status plus the "Review and sign" button that opens the
    // overlay. Rendered from `state.snapshot`/`state.error` only -- never
    // from a remembered prior render.
    function renderSignatureSummary(doc, liveContainer, state, handlers) {
        // Built off-screen, then only the differences reach the page.
        const container = NoRedraw.draft(liveContainer);
        const row = doc.createElement('div');
        row.className = 'settings-row protocol-sign-summary';

        const label = doc.createElement('span');
        label.className = 'settings-label';
        label.textContent = 'Investigator signature';

        const value = doc.createElement('span');
        value.className = 'settings-value';
        if (state.error) {
            value.textContent = state.error;
        } else if (!state.snapshot) {
            value.textContent = 'Loading...';
        } else {
            noteTvMode(state.snapshot);
            const sigState = state.snapshot.signature_state;
            const scope = signatureScopeText(
                state.snapshot.content && state.snapshot.content.device_provenance,
                !!(sigState && sigState.status === 'signed'),
                state.snapshot.scope_if_signed,
            );
            const base = scope
                ? `${signStatusLine(sigState)} ${scope}`
                : signStatusLine(sigState);
            // S5: say in the summary row too why Sign cannot be pressed now.
            const refusal = sigState && sigState.status === 'signed' ? '' : signRefusalText(state.snapshot);
            value.textContent = refusal ? `${base} Sign is not available now: ${refusal}` : base;
        }

        const button = doc.createElement('button');
        button.type = 'button';
        button.id = 'protocolSignOpenButton';
        button.className = 'settings-approve';
        button.textContent = 'Review and sign';
        button.addEventListener('click', handlers.onOpen);

        row.appendChild(label);
        row.appendChild(value);
        row.appendChild(button);
        container.appendChild(row);
        NoRedraw.commit(container);
    }

    // The overlay body: a plain-English summary plus the sign form.
    //
    // The form (name box, acknowledgement tick-box, Sign button) is built
    // ONCE while the protocol is unsigned and then left alone: later
    // repaints (a new snapshot, an error appearing or clearing, a signed
    // state) only redraw the parts above it and update the button and
    // status text in place. The name box and tick-box are therefore never
    // recreated, so typing, text and focus survive every poll. Only a
    // signed state removes the form; leaving that state builds a new one.
    const signOverlayUi = new WeakMap();

    function ensureSignOverlayShell(doc, container) {
        let ui = signOverlayUi.get(container);
        if (ui && ui.root.parentNode === container) return ui;
        container.textContent = '';
        const root = doc.createElement('div');
        const dynamic = doc.createElement('div');
        const formHost = doc.createElement('div');
        root.appendChild(dynamic);
        root.appendChild(formHost);
        container.appendChild(root);
        ui = {
            root, dynamic, formHost, form: null, handlers: null,
            lastSnapshotId: null, lastStatus: null,
        };
        signOverlayUi.set(container, ui);
        return ui;
    }

    function buildSignForm(doc, ui) {
        const formSection = doc.createElement('section');
        formSection.className = 'settings-section protocol-sign-form';

        const nameLabel = doc.createElement('label');
        nameLabel.className = 'protocol-sign-form-label';
        nameLabel.appendChild(doc.createTextNode('Your full name (as you want it recorded) '));
        const nameInput = doc.createElement('input');
        nameInput.type = 'text';
        nameInput.id = 'protocolSignName';
        nameInput.className = 'settings-input protocol-sign-name';
        nameInput.autocomplete = 'off';
        nameInput.maxLength = 200;
        nameLabel.appendChild(nameInput);

        const ackLabel = doc.createElement('label');
        ackLabel.className = 'protocol-sign-form-ack';
        const ackInput = doc.createElement('input');
        ackInput.type = 'checkbox';
        ackInput.id = 'protocolSignAck';
        ackLabel.appendChild(ackInput);
        ackLabel.appendChild(doc.createTextNode(
            ' I have read the setup above and I approve running the experiment with it.',
        ));

        const submitStatus = doc.createElement('p');
        submitStatus.className = 'settings-row-status';
        submitStatus.id = 'protocolSignSubmitStatus';

        const signButton = doc.createElement('button');
        signButton.type = 'button';
        signButton.id = 'protocolSignButton';
        signButton.className = 'settings-approve protocol-sign-button';
        signButton.textContent = 'Sign';
        signButton.addEventListener('click', () => {
            ui.handlers.onSign(nameInput.value, ackInput.checked);
        });

        formSection.appendChild(nameLabel);
        formSection.appendChild(ackLabel);
        formSection.appendChild(signButton);
        formSection.appendChild(submitStatus);
        return { section: formSection, nameInput, ackInput, signButton, submitStatus };
    }

    function renderSignOverlayBody(doc, container, state, handlers) {
        const ui = ensureSignOverlayShell(doc, container);
        ui.handlers = handlers;
        // The plain-English summary and the snapshot are built off-screen and
        // only their differences reach the page, so an open "Technical
        // details" fold stays open when the status changes.
        const dynamic = NoRedraw.draft(ui.dynamic);

        if (state.error) {
            const notice = doc.createElement('p');
            notice.className = 'settings-row-status settings-row-status--error';
            notice.textContent = state.error;
            dynamic.appendChild(notice);
        }
        if (!state.snapshot) {
            if (!state.error) {
                const notice = doc.createElement('p');
                notice.textContent = 'Loading the current protocol snapshot...';
                dynamic.appendChild(notice);
            }
            NoRedraw.commit(dynamic);
            return;
        }

        noteTvMode(state.snapshot);
        const sigState = state.snapshot.signature_state;
        const content = state.snapshot.content;
        const status = sigState && sigState.status;

        const statusBanner = doc.createElement('p');
        statusBanner.className = 'protocol-sign-status';
        statusBanner.id = 'protocolSignStatusLine';
        statusBanner.textContent = signStatusLine(sigState);
        if (status === 'no_longer_current') {
            statusBanner.classList.add('protocol-sign-status--stale');
        } else if (status === 'signed') {
            statusBanner.classList.add('protocol-sign-status--signed');
        }
        dynamic.appendChild(statusBanner);

        const scopeText = signatureScopeText(content && content.device_provenance, status === 'signed', state.snapshot && state.snapshot.scope_if_signed);
        if (scopeText) {
            const scopeLine = doc.createElement('p');
            scopeLine.className = 'protocol-sign-status protocol-sign-scope';
            scopeLine.id = 'protocolSignScopeLine';
            scopeLine.textContent = scopeText;
            dynamic.appendChild(scopeLine);
        }

        // D5 (pm146): signing on real hardware with no Cyton-Daisy timing check
        // gives a hardware-system-test-only signature. Say so before Sign, from
        // the server's own scope_if_signed (eeg/protocol_signing.py).
        const mainScopeWarning = mainScopeWarningText(state.snapshot.scope_if_signed, status);
        if (mainScopeWarning) {
            const warning = doc.createElement('p');
            warning.className = 'protocol-sign-status protocol-sign-status--stale protocol-sign-main-scope-warning';
            warning.id = 'protocolSignMainScopeWarning';
            warning.setAttribute('role', 'alert');
            warning.textContent = mainScopeWarning;
            dynamic.appendChild(warning);
        }

        // renderSnapshotContent clears the container it is given, so it
        // gets its own host element.
        const snapshotHost = doc.createElement('div');
        renderSnapshotContent(doc, snapshotHost, content, state.snapshot.approval_statements);
        dynamic.appendChild(snapshotHost);
        NoRedraw.commit(dynamic);

        if (status === 'signed') {
            // Signed: the sign form is gone entirely, not merely disabled.
            ui.form = null;
            ui.formHost.textContent = '';
            const done = doc.createElement('p');
            done.className = 'protocol-sign-status protocol-sign-status--signed';
            done.textContent = `Signed by ${sigState.signed_by} at ${sigState.signed_at}.`;
            ui.formHost.appendChild(done);
        } else {
            if (!ui.form) {
                ui.formHost.textContent = '';
                ui.form = buildSignForm(doc, ui);
                ui.formHost.appendChild(ui.form.section);
            }
            // A tick given for an earlier snapshot, or before the
            // signature was invalidated, never carries over: the operator
            // acknowledges what is on screen now.
            const snapshotChanged = ui.lastSnapshotId !== null && ui.lastSnapshotId !== state.snapshot.snapshot_id;
            if (snapshotChanged || (status === 'no_longer_current' && ui.lastStatus !== 'no_longer_current')) {
                ui.form.ackInput.checked = false;
            }
            // NoRedraw.text writes only a label that differs, so a repaint
            // for a new snapshot with the same text keeps the button as it is.
            NoRedraw.text(ui.form.signButton, state.submitting ? 'Signing...' : 'Sign');
            // While the page cannot reach the server, signing would act on
            // a snapshot that may be out of date: pause it and say why.
            // S5: while the server says Sign would be refused now, Sign stays
            // disabled and the reason is shown beside it; the next poll
            // without a refusal enables it again.
            const refusal = signRefusalText(state.snapshot);
            ui.form.signButton.disabled = Boolean(state.submitting || state.error || refusal);
            NoRedraw.text(ui.form.submitStatus, state.submitError
                || (state.error ? 'Signing is paused: this page cannot reach the server right now. It will be available again as soon as the connection is back.' : '')
                || (refusal ? `Sign is not available now: ${refusal}` : ''));
            ui.form.submitStatus.classList.toggle('settings-row-status--error', Boolean(state.submitError || state.error || refusal));
        }
        ui.lastSnapshotId = state.snapshot.snapshot_id;
        ui.lastStatus = status;
    }

    async function fetchSigningSnapshot() {
        const response = await fetch('/api/protocol/signing-snapshot', { cache: 'no-store' });
        const body = await response.json().catch(() => ({}));
        // fix 3: a held (recording) snapshot answer is named on the page.
        globalThis.PageSnapshotNotice?.observe('/api/protocol/signing-snapshot', body, response);
        if (!response.ok) {
            const err = new Error(body.error || `HTTP ${response.status}`);
            err.status = response.status;
            throw err;
        }
        return body; // {snapshot_id, content, signature_state}
    }

    async function submitSignature(snapshotId, name, acknowledged) {
        const response = await fetch('/api/protocol/sign', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ snapshot_id: snapshotId, name, acknowledged }),
        });
        const body = await response.json().catch(() => ({}));
        if (!response.ok) {
            const err = new Error(body.error || `HTTP ${response.status}`);
            err.status = response.status;
            throw err;
        }
        return body;
    }

    // Wires the summary line + overlay to the real endpoints and starts
    // polling. A no-op when the page has none of this markup (e.g. a test
    // harness that only mounts #settingsRoot), so it is safe to call
    // unconditionally from boot.
    function initProtocolSigning(doc) {
        const summaryEl = doc.getElementById('protocolSignatureSummary');
        const overlay = doc.getElementById('protocolSignOverlay');
        const overlayBody = doc.getElementById('protocolSignOverlayBody');
        if (!summaryEl) return null;
        // pm224: each mount asks the server for its start option afresh.
        serverTvMode = undefined;
        serverTvModeRead = false;

        const state = {
            open: false, loading: false, submitting: false,
            error: null, submitError: null, snapshot: null,
        };

        // What the screen currently shows is described by this key. A poll
        // that leaves it unchanged repaints nothing at all.
        const stats = { summaryPaints: 0, overlayPaints: 0 };

        function paintKey() {
            const snap = state.snapshot;
            const sig = (snap && snap.signature_state) || {};
            return JSON.stringify([
                state.open, snap ? snap.snapshot_id : null, state.error,
                sig.status, sig.signed_by, sig.signed_at, sig.reason,
                state.submitting, state.submitError,
                // pm224: outside the signed content, so they change without a new snapshot_id.
                snap ? signRefusalText(snap) : '', snap ? resolvedTvMode(snap) : null,
            ]);
        }

        function paint() {
            if (!NoRedraw.changed(summaryEl, paintKey())) return;
            stats.summaryPaints += 1;
            renderSignatureSummary(doc, summaryEl, state, { onOpen: openOverlay });
            if (overlayBody && state.open) {
                stats.overlayPaints += 1;
                renderSignOverlayBody(doc, overlayBody, state, { onSign: doSign });
            }
        }

        async function refresh() {
            await readServerTvMode();
            try {
                const snapshot = await fetchSigningSnapshot();
                const previousId = state.snapshot ? state.snapshot.snapshot_id : null;
                state.snapshot = snapshot;
                state.error = null;
                // A stale-snapshot submit error belongs to the snapshot_id
                // it was rejected against. Once a poll observes a
                // DIFFERENT snapshot_id, that error no longer describes
                // what is on screen -- clear it so the two-tab case
                // resolves itself on "the next poll" rather than leaving
                // a now-irrelevant message stuck under a fresh form.
                if (state.submitError && previousId !== null && snapshot.snapshot_id !== previousId) {
                    state.submitError = null;
                }
            } catch (err) {
                state.error = (err && err.message) ? err.message : 'Could not reach the server.';
            }
            paint();
        }

        function openOverlay() {
            if (!overlay) return;
            state.open = true;
            state.submitError = null;
            overlay.hidden = false;
            paint();
            refresh();
        }

        function closeOverlay() {
            state.open = false;
            state.submitError = null;
            if (overlay) overlay.hidden = true;
        }

        async function doSign(name, acknowledged) {
            if (!state.snapshot) return;
            state.submitting = true;
            state.submitError = null;
            paint();
            try {
                await submitSignature(state.snapshot.snapshot_id, name, acknowledged);
                state.submitting = false;
                await refresh();
            } catch (err) {
                state.submitting = false;
                // A stale-snapshot 409 (two-tab case) is resolved by the
                // next poll picking up the fresh snapshot_id -- this does
                // not force an immediate refetch, matching "snapshot
                // refreshed on next poll" rather than a second, racing
                // fetch right here.
                state.submitError = (err && err.message) ? err.message : 'Could not sign. Try again.';
                paint();
            }
        }

        if (overlay) {
            overlay.querySelectorAll('[data-protocol-sign-close]').forEach((el) => {
                el.addEventListener('click', closeOverlay);
            });
        }
        doc.addEventListener('keydown', (event) => {
            if (event.key === 'Escape' && state.open) closeOverlay();
        });

        refresh();
        const pollTimer = setInterval(() => {
            // Keep the summary line live even when the overlay is closed,
            // and keep the overlay itself truthful on every poll while
            // open -- signed / no-longer-current / a fetch failure must
            // all reach the operator without a manual reload.
            // B2: a hidden settings tab asks nothing; showing it reads once.
            if (doc.hidden) return;
            refresh();
        }, SIGN_POLL_INTERVAL_MS);
        const onVisibility = () => { if (!doc.hidden) refresh(); };
        doc.addEventListener('visibilitychange', onVisibility);

        return {
            refresh, openOverlay, closeOverlay, doSign, state, stats,
            stop() { clearInterval(pollTimer); doc.removeEventListener('visibilitychange', onVisibility); },
        };
    }

    async function boot(doc) {
        const rootEl = doc.getElementById('settingsRoot');
        const advancedEl = doc.getElementById('settingsAdvanced');
        const noticeEl = doc.getElementById('settingsNotice');
        try {
            // The signing snapshot carries the server's own view of which
            // device sources are emulated; failing to read it is not fatal.
            const [payload, snapshot] = await Promise.all([
                fetchConfig(),
                fetchSigningSnapshot().catch(() => null),
            ]);
            const provenance = snapshot && snapshot.content ? snapshot.content.device_provenance : null;
            mountProtocolPage(doc, rootEl, payload, { onSave: saveEdit }, chooseInitialView(provenance), { advancedEl });
            noticeEl.hidden = true;
        } catch (err) {
            noticeEl.hidden = false;
            noticeEl.textContent = `Could not load the configuration: ${htmlEscape(err.message || String(err))}`;
        }
        initProtocolSigning(doc);
    }

    const api = {
        htmlEscape,
        formatValue,
        COPY,
        THRESHOLD_LABELS,
        FROZEN_DESIGN_LABELS,
        FROZEN_PHANTOM_CONTACT_POLICY_LABELS,
        isFieldFrozen,
        buildFrozenRow,
        buildReadOnlyRow,
        buildEditableRow,
        contactLimitText,
        changeConfirmText,
        buildRetiredApprovalRow,
        renderSettingsScreen,
        mountProtocolPage,
        chooseInitialView,
        describePath,
        renderSnapshotContent,
        renderSignatureSummary,
        signatureScopeText,
        renderSignOverlayBody,
        fetchSigningSnapshot,
        submitSignature,
        initProtocolSigning,
        boot,
    };

    if (typeof module !== 'undefined' && module.exports) {
        module.exports = api;
    } else {
        root.Settings = api;
        if (typeof document !== 'undefined' && document.readyState !== 'loading') {
            boot(document);
        } else if (typeof document !== 'undefined') {
            document.addEventListener('DOMContentLoaded', () => boot(document));
        }
    }
})(typeof globalThis !== 'undefined' ? globalThis : this);
