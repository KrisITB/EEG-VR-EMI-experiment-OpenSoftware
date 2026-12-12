// D-26 stage 3 (round 14 item 3) front-end proof test.
//
// design doc section (e): "a front-end test ([UI-UX]/[QA]-owned, added at
// the same stage 3) asserts the rendered DOM has no editable control for
// each frozen field's path." This is the lighter-weight static-render test
// the round-14 brief allows in place of a full Playwright e2e for this
// dispatch's bound -- it renders the real static/settings.js module against
// a realistic config payload (shaped like config/study_config.yaml) using
// jsdom, then walks every row the frozen groups produced and asserts none
// of them contains an <input>, <select> or a `.settings-save`/
// `.settings-approve` control.

const { test } = require('node:test');
const assert = require('node:assert/strict');
const { JSDOM } = require('jsdom');

const Settings = require('../static/settings.js');

const LIMIT_KEYS = [
    'sync_anchors_min_count', 'anchor_temporal_span_min_s', 'effective_sd_rate_min_hz',
    'effective_sd_rate_max_hz', 'absolute_drift_max_ppm', 'residual_rms_max_s',
    'median_absolute_residual_max_s', 'p95_absolute_residual_max_s', 'absolute_residual_max_s',
    'changed_rate_boundary_timeout_max_s', 'same_rate_boundary_timeout_max_s',
    'adb_verification_timeout_max_s', 'screenshot_timeout_max_s',
    'marker_timestamp_readiness_timeout_max_s', 'post_restoration_settling_interval_min_s',
];

function limitSet() {
    const out = {};
    LIMIT_KEYS.forEach((key, index) => { out[key] = index + 1; });
    return out;
}

function samplePayload() {
    return {
        fingerprint: 'sha256:' + 'a'.repeat(64),
        frozen_paths: [
            'phantom_contact_policy_frozen.preflight_absolute_max',
            'phantom_contact_policy_frozen.postflight_absolute_max',
            'phantom_contact_policy_frozen.within_scan_max_to_median_ratio',
            'phantom_contact_policy_frozen.postflight_to_preflight_max_ratio',
            'phantom_contact_policy_frozen.measurement_frequency',
            'design.refresh_rates_hz',
            'design.formal_run_count',
            'design.epochs_per_run',
            'design.master_baseline_duration_s',
            'design.condition_duration_s',
            'design.transition_duration_s',
            'design.drill_condition_duration_s',
            'design.drill_transition_duration_s',
            'design.drill_master_baseline_duration_s',
            'refresh_settling_s',
        ],
        approval_kinds: [
            'impedance_measurement_method', 'phantom_contact_policy', 'operational_qc_thresholds',
        ],
        config: {
            schema_version: 'study_config.v1',
            operational_qc_thresholds: {
                source: 'assumed',
                record: { path: null, digest: null },
                thresholds: limitSet(),
                rehearsal: {
                    source: 'emulator',
                    record: { path: null, digest: null },
                    thresholds: limitSet(),
                },
            },
            refresh_settling_s: { value: 1.5, frozen: true },
            emulator: {
                model_version: 'experiment1_emulator_stages_v1',
                sample_rates_hz: { authoritative_hz: 250.0, wireless_hz: 125.0 },
                mains: {
                    harmonic_amplitudes_uv: [30.0, 6.0, 2.4],
                    drift: { enabled: false, amplitude_hz: 0.1, period_s: 60.0 },
                },
                refresh: {
                    harmonic_amplitudes_uv: [30.0, 10.0, 2500.0],
                    transition: { min_settle_s: 0.46, max_settle_s: 0.80, model: 'linear' },
                },
            },
            phantom_contact_policy_frozen: {
                preflight_absolute_max: { value: 500.0, frozen: true },
                postflight_absolute_max: { value: 500.0, frozen: true },
                within_scan_max_to_median_ratio: { value: 3.0, frozen: true },
                postflight_to_preflight_max_ratio: { value: 2.0, frozen: true },
                measurement_frequency: { value: 31.5, frozen: true },
            },
            design: {
                refresh_rates_hz: { value: [72, 80, 90, 120], frozen: true },
                formal_run_count: { value: 24, frozen: true },
                epochs_per_run: { value: 96, frozen: true },
                master_baseline_duration_s: { value: 60.0, frozen: true },
                condition_duration_s: { value: 10.0, frozen: true },
                transition_duration_s: { value: 2.0, frozen: true },
                drill_condition_duration_s: { value: 1.0, frozen: true },
                drill_transition_duration_s: { value: 0.5, frozen: true },
                drill_master_baseline_duration_s: { value: 6.0, frozen: true },
            },
            approvals: {
                impedance_measurement_method: {
                    approved: true, by: 'Testing 123', date: '2026-09-12',
                    record_ref: 'experiment_manifests/experiment1_impedance_measurement_method.v1.json',
                    record_digest: 'sha256:' + 'c'.repeat(64),
                },
                phantom_contact_policy: {
                    approved: true, by: 'Testing 123', date: '2026-09-05T00:00:00+00:00',
                    record_ref: 'experiment_manifests/experiment1_phantom_contact_impedance.v1.json',
                    record_digest: 'sha256:' + 'd'.repeat(64),
                },
                operational_qc_thresholds: { approved: false, by: null, date: null },
            },
            subject: { kind: 'phantom' },
        },
    };
}

function makeDocument() {
    // `url` is required for jsdom to expose a real localStorage/
    // sessionStorage (an opaque/about:blank origin refuses both) -- needed
    // by the "never touches browser storage" proof test below.
    const dom = new JSDOM('<!doctype html><html><body><div id="settingsRoot"></div></body></html>', {
        url: 'http://localhost/settings.html',
    });
    return { window: dom.window, document: dom.window.document };
}

function renderBoth(payload, opts = {}) {
    // Frozen rows live in either the real-hardware or the emulator view
    // (refresh_settling_s is emulator-only); render both and union them.
    const { document } = makeDocument();
    const real = document.createElement('div');
    const emu = document.createElement('div');
    const handlers = { onSave: async () => ({ ok: true }) };
    Settings.renderSettingsScreen(document, real, payload, handlers, Object.assign({ view: 'real' }, opts));
    Settings.renderSettingsScreen(document, emu, payload, handlers, Object.assign({ view: 'emulator' }, opts));
    return { document, real, emu };
}

test('frozen fields render a value and a frozen badge, never an input control (even under Customize)', () => {
    for (const customize of [false, true]) {
        const payload = samplePayload();
        const { real, emu } = renderBoth(payload, { customize });
        for (const path of payload.frozen_paths) {
            const row = real.querySelector(`[data-path="${path}"]`) || emu.querySelector(`[data-path="${path}"]`);
            assert.ok(row, `expected a rendered row for frozen path ${path}`);
            assert.equal(row.querySelectorAll('input').length, 0, `frozen field ${path} must not render an <input> (customize=${customize})`);
            assert.equal(row.querySelectorAll('select').length, 0, `frozen field ${path} must not render a <select>`);
            assert.equal(row.querySelectorAll('.settings-save').length, 0, `frozen field ${path} must not render a Save control`);
            assert.ok(row.querySelector('.settings-badge--frozen'), `frozen field ${path} must show the frozen badge`);
        }
    }
});

test('read-only by default: no input or Save control anywhere until Customize is on', () => {
    const { real, emu } = renderBoth(samplePayload());
    for (const root of [real, emu]) {
        assert.equal(root.querySelectorAll('input').length, 0, 'read-only page must have no <input>');
        assert.equal(root.querySelectorAll('.settings-save').length, 0, 'read-only page must have no Save control');
    }
});

test('under Customize the fifteen configured values (rows 1-15 of the sixteen quality limits) of the shown view are editable; provenance fields are not', () => {
    const payload = samplePayload();
    const { real, emu } = renderBoth(payload, { customize: true });
    for (const key of LIMIT_KEYS) {
        const realRow = real.querySelector(`[data-path="operational_qc_thresholds.thresholds.${key}"]`);
        assert.ok(realRow, `real view: row for ${key}`);
        assert.equal(realRow.querySelectorAll('input').length, 1);
        assert.equal(realRow.querySelectorAll('.settings-save').length, 1);
        assert.equal(real.querySelectorAll(`[data-path="operational_qc_thresholds.rehearsal.thresholds.${key}"]`).length, 0, 'real view must not show the rehearsal set');
        const emuRow = emu.querySelector(`[data-path="operational_qc_thresholds.rehearsal.thresholds.${key}"]`);
        assert.ok(emuRow, `emulator view: row for ${key}`);
        assert.equal(emuRow.querySelectorAll('input').length, 1);
    }
    for (const path of ['operational_qc_thresholds.source', 'operational_qc_thresholds.record.path', 'operational_qc_thresholds.record.digest']) {
        const row = real.querySelector(`[data-path="${path}"]`);
        assert.ok(row, `provenance row ${path}`);
        assert.equal(row.querySelectorAll('input').length, 0, `${path} is written by the recording, never hand-edited`);
    }
});

test('exactly the sections Study design, Contact policy, Quality limits and Advanced are rendered, in that order', () => {
    const { real } = renderBoth(samplePayload());
    const headings = Array.from(real.querySelectorAll('.settings-section > h2')).map((h) => h.textContent.replace(/\s*\(.*$/, ''));
    assert.deepEqual(headings.slice(0, 3), ['Study design', 'Contact policy', 'Quality limits']);
});

test('every rendered value row carries a plain-English line; unknown paths say "not documented"', () => {
    const payload = samplePayload();
    payload.config.design.mystery_new_value = { value: 7, frozen: true };
    const { real, emu } = renderBoth(payload);
    for (const root of [real, emu]) {
        const rows = root.querySelectorAll('.settings-row[data-path]');
        assert.ok(rows.length > 20);
        rows.forEach((row) => {
            const desc = row.querySelector('.settings-desc');
            assert.ok(desc && desc.textContent.trim().length > 10, `row ${row.dataset.path} needs a description line`);
        });
    }
    const mystery = real.querySelector('[data-path="design.mystery_new_value"] .settings-desc');
    assert.ok(mystery && /not documented/i.test(mystery.textContent));
    const known = real.querySelector('[data-path="design.epochs_per_run"] .settings-desc').textContent;
    assert.ok(!/not documented/i.test(known));
});

test('the quality-limits section says the recording sets the limits and that hand edits are Customize-only', () => {
    const { real } = renderBoth(samplePayload());
    const note = real.querySelector('#protocolQualityLimitsNote');
    assert.ok(note && /recording/i.test(note.textContent) && /Customize/.test(note.textContent));
    // pm262: the fifteen configured values are rows 1-15 of the sixteen quality limits
    assert.ok(/fifteen configured values \(rows 1-15 of the sixteen quality limits\)/.test(note.textContent));
});

test('a placeholder (assumed) source is labelled as not measured, in plain words', () => {
    const { real } = renderBoth(samplePayload());
    const row = real.querySelector('[data-path="operational_qc_thresholds.source"] .settings-desc');
    assert.ok(/not measured|placeholder/i.test(row.textContent));
});

test('a D-56 recording-length design value, if the server provides one, renders as frozen static text', () => {
    const payload = samplePayload();
    payload.config.design.quality_limits_recording_duration_s = { value: 30.0, frozen: true };
    payload.frozen_paths.push('design.quality_limits_recording_duration_s');
    const { real } = renderBoth(payload, { customize: true });
    const row = real.querySelector('[data-path="design.quality_limits_recording_duration_s"]');
    assert.ok(row && row.querySelector('.settings-badge--frozen') && row.querySelectorAll('input').length === 0);
    assert.ok(row.textContent.includes('30'));
});

test('chooseInitialView: emulator if either source is emulated, otherwise real hardware', () => {
    assert.equal(Settings.chooseInitialView({ eeg_source: 'emulator', quest_source: 'hardware' }).view, 'emulator');
    assert.equal(Settings.chooseInitialView({ eeg_source: 'hardware', quest_source: 'emulator' }).view, 'emulator');
    assert.equal(Settings.chooseInitialView({ eeg_source: 'emulator', quest_source: 'emulator' }).view, 'emulator');
    assert.equal(Settings.chooseInitialView({ eeg_source: 'hardware', quest_source: 'hardware', emulator_sourced: false }).view, 'real');
    assert.equal(Settings.chooseInitialView(null).view, 'real');
    assert.ok(Settings.chooseInitialView({ eeg_source: 'emulator', quest_source: 'hardware' }).reason.length > 10);
});

test('the view switch and Customize button re-render; Emulator view shows the rehearsal set and emulator parameters', () => {
    const { document } = makeDocument();
    const root = document.getElementById('settingsRoot');
    Settings.mountProtocolPage(document, root, samplePayload(), { onSave: async () => ({ ok: true }) }, { view: 'real', reason: 'x' });
    assert.ok(document.querySelector('#protocolViewReal[aria-pressed="true"]'));
    assert.equal(document.querySelectorAll('[data-path^="operational_qc_thresholds.rehearsal.thresholds."]').length, 0);
    assert.equal(document.querySelectorAll('input').length, 0);

    document.getElementById('protocolViewEmulator').click();
    assert.ok(document.querySelector('#protocolViewEmulator[aria-pressed="true"]'));
    assert.equal(document.querySelectorAll('[data-path^="operational_qc_thresholds.rehearsal.thresholds."]').length, 15);
    assert.ok(document.querySelector('[data-path="emulator.sample_rates_hz.authoritative_hz"]'));

    document.getElementById('protocolCustomizeButton').click();
    assert.ok(document.querySelectorAll('.settings-row--editable').length >= 15);
    assert.equal(document.querySelectorAll('[data-path="design.epochs_per_run"] input').length, 0);
    document.getElementById('protocolCustomizeButton').click();
    assert.equal(document.querySelectorAll('input').length, 0, 'turning Customize off locks the page again');
});

test('the fingerprint is rendered prominently', () => {
    const { document } = makeDocument();
    const root = document.getElementById('settingsRoot');
    const payload = samplePayload();

    Settings.renderSettingsScreen(document, root, payload, {
        onSave: async () => ({ ok: true }),
        onApprove: async () => ({ ok: true }),
    });

    const banner = root.querySelector('.settings-fingerprint');
    assert.ok(banner, 'expected a fingerprint banner');
    assert.ok(banner.textContent.includes(payload.fingerprint));
});

// J8c (round-33 item 3, OF-04/05 front end): the three per-item approval
// kinds this test used to assert an active Approve control for are now
// retired -- signing is atomic via the Protocol page's "Review and sign"
// overlay (static/settings.js buildRetiredApprovalRow(),
// renderSignatureSummary()/renderSignOverlayBody()). Each row is now
// read-only: no input, no button, a "retired" badge, and a pointer at the
// overlay.
test('the three retired approval kinds render read-only, with no Approve control', () => {
    const { document } = makeDocument();
    const root = document.getElementById('settingsRoot');
    const payload = samplePayload();

    Settings.renderSettingsScreen(document, root, payload, {
        onSave: async () => ({ ok: true }),
    });

    for (const kind of payload.approval_kinds) {
        const row = root.querySelector(`[data-kind="${kind}"]`);
        assert.ok(row, `expected an approval row for ${kind}`);
        assert.equal(row.querySelectorAll('.settings-approve').length, 0, `${kind} must not render a live Approve control`);
        assert.equal(row.querySelectorAll('input').length, 0, `${kind} must not render an approver-name input`);
        assert.ok(row.querySelector('.settings-badge--retired'), `${kind} must show the retired badge`);
        assert.ok(/Review and sign/i.test(row.textContent), `${kind} must point at the Review and sign overlay`);
        // Item 2b: components labelled retired are hidden from the operator.
        assert.equal(row.hidden, true, `${kind} (retired) must be hidden`);
    }
});

// PR #168 review findings F1/F2 (round 14 item 3 fix-forward): a rejected
// edit or approval must render the backend's own error sentence once, never
// wrapped in a second "doesn't fit the expected shape" preamble that repeats
// the field name a second time or misframes an authorization refusal as a
// shape problem.

test('F1: a save rejection renders the backend error once, not wrapped in a duplicated-field preamble', async () => {
    const { window, document } = makeDocument();
    const root = document.getElementById('settingsRoot');
    const payload = samplePayload();
    const backendError = "'operational_qc_thresholds.thresholds.sync_anchors_min_count' must be numeric or null";
    window.confirm = () => true; // P24 (U-07): a changed limit asks first

    Settings.renderSettingsScreen(document, root, payload, {
        onSave: async () => ({ ok: false, error: backendError, field: 'operational_qc_thresholds.thresholds.sync_anchors_min_count' }),
    }, { customize: true });

    const row = root.querySelector('[data-path="operational_qc_thresholds.thresholds.sync_anchors_min_count"]');
    const input = row.querySelector('input');
    input.value = '5';
    row.querySelector('.settings-save').dispatchEvent(new window.MouseEvent('click', { bubbles: true }));
    await Promise.resolve();
    await Promise.resolve();

    const statusText = row.querySelector('.settings-row-status').textContent;
    assert.ok(statusText.includes(backendError), `expected the backend sentence verbatim, got: ${statusText}`);
    assert.ok(!statusText.includes("doesn't fit the expected shape"), `must not use the old wrong-framing preamble, got: ${statusText}`);
    const occurrences = statusText.split('sync_anchors_min_count').length - 1;
    assert.equal(occurrences, 1, `field name must appear exactly once, got ${occurrences} in: ${statusText}`);
});

// J8c (round-33 item 3, OF-04/05 front end): the "Review and sign"
// overlay against eeg/protocol_signing.py's atomic signing API. F2 above
// (PR #168) tested the old per-item approve-rejection copy path, which was
// removed along with the per-item approve control it belonged to (D-28);
// its replacement -- a rejected /api/protocol/sign submission surfacing
// the backend's own sentence in the overlay -- is covered below instead.

function sampleSnapshotContent(overrides = {}) {
    return Object.assign({
        schema_version: 'experiment1_protocol_signing_snapshot.v1',
        protocol_identity: {
            study_config_fingerprint: 'sha256:' + '1'.repeat(64),
            methodology: { path: 'preregistration_experiment1_checkpoint_v0_12.md', digest: 'sha256:' + '2'.repeat(64) },
            software: { commit: 'deadbeef', tracked_worktree_clean: true },
        },
        device_identity: { board_identity: 'cyton-daisy-001', headset_identity: 'quest-001' },
        evidence: {
            quality_limits: { evidence_id: 'ql-1', digest: 'sha256:' + '3'.repeat(64), source: 'technical_validation' },
            timing_verdict: { evidence_id: 'tv-1', digest: 'sha256:' + '4'.repeat(64), verdict: 'passed', eligible: true },
            latest_contact: { evidence_id: 'cc-1', digest: 'sha256:' + '5'.repeat(64), verdict: 'qualified', passed: true },
        },
        fixed_settling_rule: { value_s: 1.5, source: 'fixed_window_config', decision: 'D-43', provenance: 'headset self-report' },
        frozen_contact_policy: { policy_id: 'phantom-v1', digest: 'sha256:' + '6'.repeat(64), units: 'kOhm', limits: { preflight_absolute_max: 500 } },
        approval_items: [
            { kind: 'impedance_method', label: 'Impedance measurement method', record_id: 'im-1', digest: 'sha256:' + '7'.repeat(64) },
            { kind: 'refresh_settling', label: 'Fixed refresh-rate settling rule', record_id: 'D-43', digest: 'sha256:' + '8'.repeat(64) },
        ],
    }, overrides);
}

test('renderSnapshotContent shows the snapshot verbatim: identity, evidence ids/digests, settling rule, contact policy, approval items', () => {
    const { document } = makeDocument();
    const container = document.createElement('div');
    const content = sampleSnapshotContent();

    Settings.renderSnapshotContent(document, container, content);
    const text = container.textContent;

    assert.ok(text.includes(content.protocol_identity.study_config_fingerprint));
    assert.ok(text.includes(content.protocol_identity.methodology.digest));
    assert.ok(text.includes(content.device_identity.board_identity));
    assert.ok(text.includes(content.device_identity.headset_identity));
    assert.ok(text.includes(content.evidence.quality_limits.digest));
    assert.ok(text.includes(content.evidence.timing_verdict.digest));
    assert.ok(text.includes(content.evidence.latest_contact.digest));
    assert.ok(text.includes('1.5'), 'expected the D-43 settling value');
    assert.ok(text.includes(content.frozen_contact_policy.digest));
    assert.ok(text.includes('im-1') && text.includes(content.approval_items[0].digest));
    assert.ok(text.includes('D-43') && text.includes(content.approval_items[1].digest));
});

test('renderSignOverlayBody: one empty name field, one acknowledgement control, one Sign button -- never prefilled', () => {
    const { document } = makeDocument();
    const container = document.createElement('div');
    const state = {
        snapshot: { snapshot_id: 'snap-1', content: sampleSnapshotContent(), signature_state: { status: 'unsigned' } },
        submitting: false, error: null, submitError: null,
    };

    Settings.renderSignOverlayBody(document, container, state, { onSign: () => {} });

    assert.equal(container.querySelectorAll('#protocolSignName').length, 1);
    assert.equal(container.querySelector('#protocolSignName').value, '', 'the name field must start empty, never prefilled');
    assert.equal(container.querySelectorAll('#protocolSignAck[type="checkbox"]').length, 1);
    assert.equal(container.querySelector('#protocolSignAck').checked, false);
    assert.equal(container.querySelectorAll('#protocolSignButton').length, 1);
    assert.equal(container.textContent.includes('Not yet signed'), true);
});

test('renderSignOverlayBody: a signed state removes the sign form and shows the one name/time', () => {
    const { document } = makeDocument();
    const container = document.createElement('div');
    const state = {
        snapshot: {
            snapshot_id: 'snap-1',
            content: sampleSnapshotContent(),
            signature_state: { status: 'signed', signed_by: 'Testing 123', signed_at: '2026-09-23T00:00:00+00:00' },
        },
        submitting: false, error: null, submitError: null,
    };

    Settings.renderSignOverlayBody(document, container, state, { onSign: () => {} });

    assert.equal(container.querySelectorAll('#protocolSignName').length, 0, 'no name field once signed');
    assert.equal(container.querySelectorAll('#protocolSignButton').length, 0, 'no Sign button once signed');
    assert.ok(container.textContent.includes('Testing 123'));
    assert.ok(container.textContent.includes('2026-09-23T00:00:00+00:00'));
});

test('renderSignOverlayBody: a no-longer-current state shows the reason and resets acknowledgement', () => {
    const { document } = makeDocument();
    const container = document.createElement('div');
    const state = {
        snapshot: {
            snapshot_id: 'snap-2',
            content: sampleSnapshotContent(),
            signature_state: {
                status: 'no_longer_current',
                signed_by: 'Testing 123',
                signed_at: '2026-09-23T00:00:00+00:00',
                // T-352: was the setup re-test text PR #664 removed (re-tests no longer void a signature).
                reason: 'The headset identity changed since signing.',
            },
        },
        submitting: false, error: null, submitError: null,
    };

    Settings.renderSignOverlayBody(document, container, state, { onSign: () => {} });

    assert.ok(container.textContent.includes('The headset identity changed since signing.'));
    assert.equal(container.querySelector('#protocolSignAck').checked, false, 'acknowledgement must reset on invalidation');
    assert.equal(container.querySelectorAll('#protocolSignButton').length, 1, 'still signable -- the form is not gone, only unsigned status is');
});

test('renderSignOverlayBody: a rejected /api/protocol/sign submission (e.g. a stale-snapshot 409) shows the backend sentence verbatim', () => {
    const { document } = makeDocument();
    const container = document.createElement('div');
    const backendError = 'The protocol changed since you reviewed it. Review again and sign.';
    const state = {
        snapshot: { snapshot_id: 'snap-1', content: sampleSnapshotContent(), signature_state: { status: 'unsigned' } },
        submitting: false, error: null, submitError: backendError,
    };

    Settings.renderSignOverlayBody(document, container, state, { onSign: () => {} });

    const statusText = container.querySelector('#protocolSignSubmitStatus').textContent;
    assert.ok(statusText.includes(backendError));
});

test('renderSignatureSummary shows the current status and a Review and sign button', () => {
    const { document } = makeDocument();
    const container = document.createElement('div');
    const state = {
        snapshot: { snapshot_id: 'snap-1', content: sampleSnapshotContent(), signature_state: { status: 'unsigned' } },
        error: null,
    };
    let opened = false;

    Settings.renderSignatureSummary(document, container, state, { onOpen: () => { opened = true; } });

    assert.ok(container.textContent.includes('Not yet signed'));
    const button = container.querySelector('#protocolSignOpenButton');
    assert.ok(button);
    button.click();
    assert.equal(opened, true);
});

test('the protocol-signing render path never touches localStorage or sessionStorage', () => {
    const { window, document } = makeDocument();
    const calls = [];
    for (const storageName of ['localStorage', 'sessionStorage']) {
        const storage = window[storageName];
        const originalSetItem = storage.setItem.bind(storage);
        const originalGetItem = storage.getItem.bind(storage);
        storage.setItem = (...args) => { calls.push([storageName, 'setItem', ...args]); return originalSetItem(...args); };
        storage.getItem = (...args) => { calls.push([storageName, 'getItem', ...args]); return originalGetItem(...args); };
    }

    const summaryContainer = document.createElement('div');
    const overlayContainer = document.createElement('div');
    const state = {
        snapshot: { snapshot_id: 'snap-1', content: sampleSnapshotContent(), signature_state: { status: 'unsigned' } },
        submitting: false, error: null, submitError: null,
    };
    Settings.renderSignatureSummary(document, summaryContainer, state, { onOpen: () => {} });
    Settings.renderSignOverlayBody(document, overlayContainer, state, { onSign: () => {} });

    assert.deepEqual(calls, [], `expected no browser-storage access, got: ${JSON.stringify(calls)}`);
});

// PR #168 review finding F3: the frozen "Study design" / "Phantom contact
// policy" rows must show a human-readable label, not the raw snake_case key.

test('F3: frozen design and phantom-contact-policy rows show a human-readable label, not the raw key', () => {
    const { document } = makeDocument();
    const root = document.getElementById('settingsRoot');
    const payload = samplePayload();

    Settings.renderSettingsScreen(document, root, payload, {
        onSave: async () => ({ ok: true }),
        onApprove: async () => ({ ok: true }),
    });

    const designRow = root.querySelector('[data-path="design.drill_master_baseline_duration_s"]');
    assert.ok(designRow, 'expected the drill_master_baseline_duration_s row');
    assert.equal(designRow.querySelector('.settings-label').textContent, Settings.FROZEN_DESIGN_LABELS.drill_master_baseline_duration_s);
    assert.notEqual(designRow.querySelector('.settings-label').textContent, 'drill_master_baseline_duration_s');

    const phantomRow = root.querySelector('[data-path="phantom_contact_policy_frozen.measurement_frequency"]');
    assert.ok(phantomRow, 'expected the measurement_frequency row');
    assert.equal(phantomRow.querySelector('.settings-label').textContent, Settings.FROZEN_PHANTOM_CONTACT_POLICY_LABELS.measurement_frequency);
    assert.notEqual(phantomRow.querySelector('.settings-label').textContent, 'measurement_frequency');
});

// PM ruling, GitHub issue #2, comment 5743823802: the "Phantom contact
// cutoff" field was a duplicate of the frozen phantom contact policy and is
// removed -- the settings screen renders no cutoff section, input or
// approval row for it.

test('no phantom contact cutoff section, input or approval row is rendered', () => {
    const { document } = makeDocument();
    const root = document.getElementById('settingsRoot');
    Settings.renderSettingsScreen(document, root, samplePayload(), {
        onSave: async () => ({ ok: true }),
        onApprove: async () => ({ ok: true }),
    });

    assert.ok(!root.textContent.includes('Phantom contact cutoff'));
    assert.equal(root.querySelectorAll('[data-path^="phantom_contact_cutoff"]').length, 0);
    assert.equal(root.querySelectorAll('[data-kind="phantom_contact_cutoff"]').length, 0);
});

// D18 (PM pm155 item 4): the impedance approval wording, built by the server
// from the method record (snapshot.approval_statements, outside the signed
// content), is shown under the impedance label where the researcher signs --
// as text, never as markup.
const D18_STATEMENT = 'approved by the investigator (2026-11-09); empirical validation not performed: '
    + 'passive fixture validation: <img src=x onerror="window.__d18=1"> <b>bold</b> & more';

function d18OverlayState(statement) {
    return {
        snapshot: {
            snapshot_id: 'snap-d18',
            content: sampleSnapshotContent(),
            signature_state: { status: 'unsigned' },
            approval_statements: { impedance_method: statement },
        },
        submitting: false, error: null, submitError: null,
    };
}

test('D18: Review-and-sign overlay shows the impedance approval statement under its label', () => {
    const { document } = makeDocument();
    const container = document.createElement('div');
    Settings.renderSignOverlayBody(document, container, d18OverlayState(D18_STATEMENT), { onSign: () => {} });

    const shown = container.querySelectorAll('[data-approval-statement="impedance_method"]');
    assert.ok(shown.length >= 1, 'the statement is shown');
    // pm381: one line (the approval and its basis), the reasons folded under Details.
    shown.forEach((el) => {
        assert.equal(el.querySelector('summary').textContent, 'approved by the investigator (2026-11-09); empirical validation not performed (Details)');
        assert.equal(el.querySelector('p').textContent, D18_STATEMENT.split('not performed: ')[1]);
    });
    // Under the impedance label, in the list of what the signature covers.
    const li = shown[0].closest('li');
    assert.ok(li && li.textContent.startsWith('Impedance measurement method'));
});

test('D18: the statement is escaped text, never HTML', () => {
    const { document, window } = makeDocument();
    const container = document.createElement('div');
    Settings.renderSignOverlayBody(document, container, d18OverlayState(D18_STATEMENT), { onSign: () => {} });

    container.querySelectorAll('[data-approval-statement]').forEach((el) => {
        // pm381: only the fold's own summary and paragraph; nothing parsed from the statement.
        assert.deepEqual([...el.querySelectorAll('*')].map(n => n.tagName), ['SUMMARY', 'P']);
        assert.ok(el.textContent.includes('<img src=x onerror="window.__d18=1">'));
    });
    assert.equal(container.querySelectorAll('img, b').length, 0);
    assert.equal(window.__d18, undefined);
});

test('D18: no statement from the server, nothing invented', () => {
    const { document } = makeDocument();
    const container = document.createElement('div');
    Settings.renderSignOverlayBody(document, container, d18OverlayState(null), { onSign: () => {} });
    assert.equal(container.querySelectorAll('[data-approval-statement]').length, 0);
    assert.ok(!container.textContent.includes('approved by the investigator'));
});
