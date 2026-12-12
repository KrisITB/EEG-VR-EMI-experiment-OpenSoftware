// Arm stays allowed when the board firmware is UNKNOWN, but the Campaign page's Arm
// section (D-57: Arm moved off Pre-run) and the top-nav Campaign tab both show a loud
// warning (before and after pressing Arm); an established firmware gets a quiet line.
// Real static/ files: real index.html DOM + real arm_control.js in JSDOM.

const { test } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { JSDOM } = require('jsdom');

const root = path.join(__dirname, '..', 'static');
const indexHtml = fs.readFileSync(path.join(root, 'index.html'), 'utf8');
const armJs = fs.readFileSync(path.join(root, 'modules', 'features', 'arm_control.js'), 'utf8');
const sharedJs = fs.readFileSync(path.join(root, 'modules', 'features', 'pre_run_shared_state.js'), 'utf8');

// D-57: the server's answer for the shared Pre-run state (purpose + signature).
const SHARED = { purpose: { purpose: 'rehearsal', locked_by_campaign: false }, readiness_signature: { complete: true, digest: 'abc123def456', signed_at: '2026-10-10T10:00:00Z', signed_by: 'op' }, arm: { armed: false } };

function makeDom(armGet, armPost) {
    const dom = new JSDOM(indexHtml.replace(/<script[\s\S]*?<\/script>/g, ''), { runScripts: 'outside-only' });
    const { window } = dom;
    window.fetch = async (url, opts) => {
        const post = opts && opts.method === 'POST';
        const body = String(url).startsWith('/api/pre-run/') ? SHARED : (post ? armPost : armGet);
        return { ok: true, status: 200, json: async () => body };
    };
    window.setInterval = () => 0;
    window.eval(sharedJs);
    window.eval(armJs);
    window.document.dispatchEvent(new window.Event('DOMContentLoaded'));
    return window;
}

const flush = () => new Promise(resolve => setTimeout(resolve, 20));
const UNKNOWN_TEXT = /WARNING: the board's firmware version could not be read and is recorded as UNKNOWN\. The pre-run checks allow it\. This will be written into the session evidence\./;

test('defaulted_unknown firmware shows the loud warning on both surfaces before Arm', async () => {
    const window = makeDom({ armed: false, manifest: null, warnings: [], firmware_identity: { status: 'defaulted_unknown', identity: 'UNKNOWN' } }, {});
    await flush();
    const d = window.document;
    assert.match(d.getElementById('armFirmwareNotice').textContent, UNKNOWN_TEXT);
    assert.equal(d.getElementById('armTabFirmwareWarning').hidden, false);
    assert.ok(d.getElementById('armFirmwareNotice').classList.contains('arm-firmware-notice--warning'));
    // Phase 7 step (b) (old -> successor): there is no Arm button; the warning never gates Start.
    assert.equal(d.getElementById('armButton'), null);
});

test('warning persists after pressing Arm when the response carries firmware_identity_unknown', async () => {
    const window = makeDom(
        { armed: true, manifest: {}, warnings: [], firmware_identity: { status: 'established', identity: 'v3' } },
        { state: 'armed', attempts: [], manifest: {}, warnings: [{ code: 'firmware_identity_unknown', message: 'x' }] },
    );
    await flush();
    await window.pressArm();
    await flush();
    assert.match(window.document.getElementById('armFirmwareNotice').textContent, UNKNOWN_TEXT);
    assert.equal(window.document.getElementById('armTabFirmwareWarning').hidden, false);
});

test('established firmware gets a quiet line and no warning', async () => {
    const window = makeDom({ armed: false, manifest: null, warnings: [], firmware_identity: { status: 'established', identity: 'v3.1.1' } }, {});
    await flush();
    const d = window.document;
    assert.match(d.getElementById('armFirmwareNotice').textContent, /v3\.1\.1/);
    assert.doesNotMatch(d.getElementById('armFirmwareNotice').textContent, /WARNING/);
    assert.ok(d.getElementById('armFirmwareNotice').classList.contains('arm-firmware-notice--quiet'));
    assert.equal(d.getElementById('armTabFirmwareWarning').hidden, true);
});

test('the 15 s poll never erases the operator-visible pre-run checks result line (F1)', async () => {
    let intervalFn = null;
    const dom = new JSDOM(indexHtml.replace(/<script[\s\S]*?<\/script>/g, ''), { runScripts: 'outside-only' });
    const { window } = dom;
    window.fetch = async () => ({ ok: true, status: 200, json: async () => ({ armed: false, manifest: null, warnings: [], firmware_identity: { status: 'defaulted_unknown', identity: 'UNKNOWN' } }) });
    window.setInterval = fn => { intervalFn = fn; return 0; };
    window.eval(sharedJs);
    window.eval(armJs);
    window.document.dispatchEvent(new window.Event('DOMContentLoaded'));
    await flush();
    assert.equal(typeof intervalFn, 'function');
    // Phase 7 step (b) (old -> successor): '#armStatusBanner' and the Arm button are
    // gone; the result line is '#preRunChecksResult', the control is Resume.
    const banner = window.document.getElementById('preRunChecksResult');
    const resume = window.document.getElementById('armRearmResumeButton');
    for (const msg of ['A pre-run check failed: see the failed check below.', 'The pre-run checks are already in progress.']) {
        banner.textContent = msg;
        resume.disabled = true;
        window.document.getElementById('armFirmwareNotice').textContent = '';
        intervalFn();
        await flush();
        assert.equal(banner.textContent, msg);
        assert.equal(resume.disabled, true);
        assert.match(window.document.getElementById('armFirmwareNotice').textContent, UNKNOWN_TEXT);
    }
});

test('while armed the stored UNKNOWN warning persists after live firmware becomes established (F2)', async () => {
    const window = makeDom({ armed: true, manifest: {}, warnings: [{ code: 'firmware_identity_unknown', message: 'x' }], firmware_identity: { status: 'established', identity: 'v3' } }, {});
    await flush();
    assert.match(window.document.getElementById('armFirmwareNotice').textContent, UNKNOWN_TEXT);
    assert.equal(window.document.getElementById('armTabFirmwareWarning').hidden, false);
});

// Item 8: the Arm step shows the headset's build fingerprint and the SystemUX /
// VrShell / Guardian versions (recorded, never a gate).
const HEADSET_PREP = {
    prepared: true,
    build_fingerprint: 'oculus/hollywood/hollywood:14/UP1A.231005.007.A1/52175280039900150:user/release-keys',
    package_versions: { systemux: '204.0.0.200.1183', vrshell: '204.0.0.704.431', guardian: '204.0.0.236.430' },
};

test('Arm step shows the headset firmware identity after pressing Arm', async () => {
    const window = makeDom(
        { armed: false, manifest: null, warnings: [], firmware_identity: { status: 'established', identity: 'v3' } },
        { state: 'armed', attempts: [], manifest: {}, warnings: [], headset_preparation: HEADSET_PREP },
    );
    await flush();
    assert.equal(window.document.getElementById('armHeadsetFirmware').textContent, '');
    await window.pressArm();
    await flush();
    const text = window.document.getElementById('armHeadsetFirmware').textContent;
    assert.match(text, /oculus\/hollywood\/hollywood:14\/UP1A\.231005\.007\.A1/);
    assert.match(text, /SystemUX 204\.0\.0\.200\.1183/);
    assert.match(text, /VrShell 204\.0\.0\.704\.431/);
    assert.match(text, /Guardian 204\.0\.0\.236\.430/);
});

test('Arm step shows the stored firmware identity while armed and says "not read" for a missing value', async () => {
    const prep = { prepared: true, build_fingerprint: null, package_versions: { systemux: null, vrshell: '1.2', guardian: null } };
    const window = makeDom({ armed: true, manifest: {}, warnings: [], firmware_identity: { status: 'established', identity: 'v3' }, headset_preparation: prep }, {});
    await flush();
    const text = window.document.getElementById('armHeadsetFirmware').textContent;
    assert.match(text, /build fingerprint not read/);
    assert.match(text, /SystemUX not read/);
    assert.match(text, /VrShell 1\.2/);
});

test('a legacy armed record without firmware fields shows no line and does not error', async () => {
    const window = makeDom({ armed: true, manifest: {}, warnings: [], firmware_identity: { status: 'established', identity: 'v3' }, headset_preparation: { prepared: true } }, {});
    await flush();
    assert.equal(window.document.getElementById('armHeadsetFirmware').textContent, '');
});
