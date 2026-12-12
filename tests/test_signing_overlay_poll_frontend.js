// Signing overlay stays usable while it polls (PM brief 6254161289 item 2),
// and its visible text is plain English (item 3).
//
// The overlay polls every 5 s. A poll that returns the same snapshot must
// do nothing; a poll that returns something different may redraw the
// summary, but must never recreate the name box or the acknowledgement
// tick-box (same element, same text, same focus).

const { test } = require('node:test');
const assert = require('node:assert/strict');
const { JSDOM } = require('jsdom');

const Settings = require('../static/settings.js');

function content(overrides = {}) {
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
        device_provenance: { emulator_sourced: true, main_eligible: false, signature_scope: 'hardware_system_test_or_rehearsal_only' },
        approval_items: [
            { kind: 'impedance_method', label: 'Impedance measurement method', record_id: 'im-1', digest: 'sha256:' + '7'.repeat(64) },
            { kind: 'refresh_settling', label: 'Fixed refresh-rate settling rule', record_id: 'D-43', digest: 'sha256:' + '8'.repeat(64) },
        ],
    }, overrides);
}

function setup(initial) {
    const dom = new JSDOM(`<!doctype html><body>
        <div id="protocolSignatureSummary"></div>
        <div id="protocolSignOverlay" hidden>
          <button data-protocol-sign-close></button>
          <div id="protocolSignOverlayBody"></div>
        </div></body>`);
    const { document } = dom.window;
    let response = initial;
    const savedFetch = globalThis.fetch;
    globalThis.fetch = async () => {
        if (response instanceof Error) throw response;
        return { ok: true, status: 200, json: async () => response };
    };
    const api = Settings.initProtocolSigning(document);
    return {
        document, api,
        set(next) { response = next; },
        async poll() { await api.refresh(); },
        done() { api.stop(); globalThis.fetch = savedFetch; dom.window.close(); },
    };
}

const snap = (id, state = { status: 'unsigned' }, c = content()) => ({ snapshot_id: id, content: c, signature_state: state });

// Runs fn against an opened overlay and ALWAYS stops the poll timer, so a
// failing assertion can never leave the interval alive and hang the runner.
function scenario(name, initial, fn) {
    test(name, async () => {
        const h = await opened(initial);
        try {
            await fn(h);
        } finally {
            h.done();
        }
    });
}

async function opened(initial) {
    const h = setup(initial);
    await h.poll();
    h.api.openOverlay();
    await h.poll();
    return h;
}

scenario('(a) polls that return the same snapshot repaint nothing', snap('s1'), async (h) => {
    const nameBefore = h.document.getElementById('protocolSignName');
    const before = { ...h.api.stats };
    await h.poll();
    await h.poll();
    await h.poll();
    assert.deepEqual(h.api.stats, before, 'no summary or overlay repaint on unchanged polls');
    assert.equal(h.document.getElementById('protocolSignName'), nameBefore);
});

scenario('(b) a different snapshot redraws the summary but keeps the typed name, tick-box and focus', snap('s1'), async (h) => {
    const name = h.document.getElementById('protocolSignName');
    const ack = h.document.getElementById('protocolSignAck');
    name.focus();
    name.value = 'Ada Lovelace';
    const before = h.api.stats.overlayPaints;
    const body = h.document.getElementById('protocolSignOverlayBody');
    assert.ok(!body.textContent.includes('quest-002'));

    h.set(snap('s2', { status: 'unsigned' }, content({ device_identity: { board_identity: 'cyton-daisy-001', headset_identity: 'quest-002' } })));
    await h.poll();

    assert.equal(h.api.stats.overlayPaints, before + 1, 'the changed snapshot is repainted once');
    assert.ok(body.textContent.includes('quest-002'), 'the summary shows the new value');
    assert.equal(h.document.getElementById('protocolSignName'), name, 'same name element');
    assert.equal(h.document.getElementById('protocolSignAck'), ack, 'same tick-box element');
    assert.equal(name.value, 'Ada Lovelace');
    assert.equal(h.document.activeElement, name, 'focus stays in the name box');
    assert.equal(ack.checked, false, 'a tick given for the old snapshot never carries to a new one');
});

scenario('(c) an error appearing and clearing each repaint, and the form survives both', snap('s1'), async (h) => {
    const name = h.document.getElementById('protocolSignName');
    name.value = 'Ada Lovelace';
    const body = h.document.getElementById('protocolSignOverlayBody');
    const n = h.api.stats.overlayPaints;

    h.set(new Error('Could not reach the server.'));
    await h.poll();
    assert.equal(h.api.stats.overlayPaints, n + 1);
    assert.ok(body.textContent.includes('Could not reach the server.'));
    await h.poll();
    assert.equal(h.api.stats.overlayPaints, n + 1, 'the same error again does not repaint');

    h.set(snap('s1'));
    await h.poll();
    assert.equal(h.api.stats.overlayPaints, n + 2);
    assert.ok(!body.textContent.includes('Could not reach the server.'));
    assert.equal(h.document.getElementById('protocolSignName'), name);
    assert.equal(name.value, 'Ada Lovelace');
});

scenario('signed state removes the form; no_longer_current brings it back with the tick cleared', snap('s1'), async (h) => {
    h.document.getElementById('protocolSignAck').checked = true;
    h.set(snap('s1', { status: 'signed', signed_by: 'Ada', signed_at: 'T' }));
    await h.poll();
    assert.equal(h.document.getElementById('protocolSignName'), null);
    assert.ok(h.document.getElementById('protocolSignOverlayBody').textContent.includes('Signed by Ada'));

    // T-352: the reasons here were the setup re-test text PR #664 removed; now a current reason text.
    h.set(snap('s1', { status: 'no_longer_current', signed_by: 'Ada', signed_at: 'T', reason: 'The headset identity changed since signing.' }));
    await h.poll();
    assert.ok(h.document.getElementById('protocolSignName'));
    assert.equal(h.document.getElementById('protocolSignAck').checked, false);
});

scenario('the name box passes any 200-character text straight through (no name check in the page)', snap('s1'), async (h) => {
    const sent = [];
    globalThis.fetch = async (url, opts) => {
        if (opts && opts.method === 'POST') { sent.push(JSON.parse(opts.body)); return { ok: true, status: 200, json: async () => ({}) }; }
        return { ok: true, status: 200, json: async () => snap('s1') };
    };
    h.document.getElementById('protocolSignName').value = 'x'.repeat(200);
    h.document.getElementById('protocolSignAck').checked = true;
    h.document.getElementById('protocolSignButton').click();
    await new Promise((r) => setTimeout(r, 10));
    assert.equal(sent.length, 1);
    assert.equal(sent[0].name.length, 200);
});

// ---- plain English -------------------------------------------------

function visibleText(root) {
    const clone = root.cloneNode(true);
    clone.querySelectorAll('details').forEach((d) => d.remove());
    return clone.textContent;
}

scenario('visible (non-collapsed) signing text has no decision ids, digests or joined_identifiers', snap('s1'), async (h) => {
    const body = h.document.getElementById('protocolSignOverlayBody');
    const text = visibleText(body);
    assert.doesNotMatch(text, /D-\d+/);
    assert.doesNotMatch(text, /sha256:/);
    assert.doesNotMatch(text, /\b[A-Za-z0-9]+_[A-Za-z0-9_]+\b/, 'no underscore-joined identifiers');
    assert.match(text, /What you are approving/);
    assert.match(text, /What happens when you sign/);
    const details = body.querySelector('details.protocol-sign-technical');
    assert.ok(details, 'technical details are in a collapsed <details>');
    assert.equal(details.open, false);
    assert.match(details.textContent, /D-43/);
    assert.match(details.textContent, /sha256:/);
    assert.match(details.textContent, /preregistration_experiment1_checkpoint_v0_12\.md/);
});

scenario('the acknowledgement tick survives an unchanged poll and an error; only a new snapshot or no_longer_current clears it', snap('s1'), async (h) => {
    const ack = h.document.getElementById('protocolSignAck');
    ack.checked = true;
    await h.poll();
    assert.equal(ack.checked, true, 'unchanged poll keeps the tick');
    h.set(new Error('Could not reach the server.'));
    await h.poll();
    assert.equal(h.document.getElementById('protocolSignAck'), ack);
    assert.equal(ack.checked, true, 'an error appearing keeps the tick');
    h.set(snap('s1'));
    await h.poll();
    assert.equal(ack.checked, true, 'the error clearing keeps the tick');
    h.set(snap('s2'));
    await h.poll();
    assert.equal(ack.checked, false, 'a different snapshot clears it');
    ack.checked = true;
    h.set(snap('s2', { status: 'no_longer_current', signed_by: 'Ada', signed_at: 'T', reason: 'The headset identity changed since signing.' }));
    await h.poll();
    assert.equal(ack.checked, false, 'no_longer_current clears it');
});

scenario('the Sign button is disabled with a plain reason while a fetch error is showing', snap('s1'), async (h) => {
    const button = h.document.getElementById('protocolSignButton');
    assert.equal(button.disabled, false);
    h.set(new Error('Could not reach the server.'));
    await h.poll();
    assert.equal(button.disabled, true);
    assert.match(h.document.getElementById('protocolSignSubmitStatus').textContent, /Signing is paused/);
    h.set(snap('s1'));
    await h.poll();
    assert.equal(button.disabled, false);
    assert.equal(h.document.getElementById('protocolSignSubmitStatus').textContent, '');
});

// Jargon must not slip in through other values.
const JARGON_FIXTURES = [
    ['unsigned, odd labels and underscored values', snap('j1', { status: 'unsigned' }, content({
        device_identity: { board_identity: 'cyton_daisy_001', headset_identity: 'quest_two_001' },
        evidence: {
            quality_limits: { evidence_id: 'ql_1', digest: 'sha256:' + '3'.repeat(64), source: 'technical_validation' },
            timing_verdict: { evidence_id: 'tv_1', digest: 'sha256:' + '4'.repeat(64), verdict: 'passed_with_warnings', eligible: true },
            latest_contact: { evidence_id: 'cc_1', digest: 'sha256:' + '5'.repeat(64), verdict: 'not_qualified', passed: false },
        },
        frozen_contact_policy: { policy_id: 'p_1', digest: 'sha256:' + '6'.repeat(64), units: 'kOhm', limits: { some_new_limit_max: 5 } },
        approval_items: [
            { kind: 'operational_qc_policy', record_id: 'ql_1', digest: 'sha256:' + '9'.repeat(64) },
            { kind: 'technical_validation_set', label: 'Applicable setup-validation evidence set', record_id: 'protocol_snapshot', digest: 'sha256:' + 'b'.repeat(64) },
        ],
    }))],
    ['no_longer_current with a reason', snap('j2', { status: 'no_longer_current', signed_by: 'Ada', signed_at: '2026-10-18T10:00:00+00:00', reason: 'The headset identity changed since signing.' })],
    ['signed', snap('j3', { status: 'signed', signed_by: 'Ada', signed_at: '2026-10-18T10:00:00+00:00' })],
    ['dirty software, not eligible, no settling value', snap('j4', { status: 'unsigned' }, content({
        protocol_identity: { methodology: { path: 'a_b.md', digest: 'sha256:x' }, software: { commit: 'abc', tracked_worktree_clean: false } },
        fixed_settling_rule: undefined,
        evidence: { timing_verdict: { verdict: 'failed', eligible: false } },
    }))],
];
for (const [label, fixture] of JARGON_FIXTURES) {
    scenario(`no jargon in visible text: ${label}`, fixture, async (h) => {
        const text = visibleText(h.document.getElementById('protocolSignOverlayBody'));
        assert.doesNotMatch(text, /D-\d+/);
        assert.doesNotMatch(text, /sha256:/);
        assert.doesNotMatch(text, /\b[A-Za-z0-9]+_[A-Za-z0-9_]+\b/);
        assert.doesNotMatch(text, /experiment1_|schema|record_id|digest/i);
    });
}
