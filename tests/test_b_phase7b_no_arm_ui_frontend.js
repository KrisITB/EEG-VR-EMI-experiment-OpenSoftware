// Run-check redesign B, phase 7 step (b) (PM ruling 2026-11-18): no operator Arm
// step anywhere. The Arm, Resume-readiness, "Un-arm and reset", "Re-arm and
// resume" and "Go to Start" controls and the '#armStatusBanner' "Armed" line are
// gone; a paused campaign has ONE "Resume" button; Start is available when the
// other preconditions hold (the pre-run checks run when Start is pressed). Code
// identifiers (arm_*, #armRearmResumeButton, arm_control.js) stay; nothing an
// operator sees says Arm.
// Real static/ files: index.html DOM + pre_run_shared_state.js + arm_control.js in JSDOM.

const { test } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { JSDOM } = require('jsdom');

const root = path.join(__dirname, '..', 'static');
const read = rel => fs.readFileSync(path.join(root, rel), 'utf8');
const indexHtml = read('index.html');
const armJs = read('modules/features/arm_control.js');
// realign lane P: the running line uses the campaign module's shared Run words.
const campaignJs = read('modules/features/pre_run_campaign.js');
const sharedJs = read('modules/features/pre_run_shared_state.js');
const checklistJs = read('modules/features/pre_run_checklist.js');

// Operator words that may no longer appear (case-sensitive: code identifiers are lower-case).
const ARM_WORDS = /\bArm\b|\bArmed\b|\bArms\b|Re-arm|re-arm|Un-arm|un-arm|\barmed\b/;

const SHARED = {
    purpose: { purpose: 'hardware_system_test', locked_by_campaign: false },
    readiness_signature: { complete: true, digest: 'abc123def456', signed_at: '2026-10-10T10:00:00Z', signed_by: 'op' },
    arm: { armed: false },
};

function makeDom(armPost) {
    const dom = new JSDOM(indexHtml.replace(/<script[\s\S]*?<\/script>/g, ''), { runScripts: 'outside-only' });
    const { window } = dom;
    window.__posts = [];
    window.fetch = async (url, opts) => {
        const post = opts && opts.method === 'POST';
        if (post) window.__posts.push(String(url));
        const body = String(url).startsWith('/api/pre-run/') ? SHARED
            : (post ? (armPost || {}) : { armed: false, manifest: null, warnings: [], firmware_identity: null });
        return { ok: true, status: 200, json: async () => body };
    };
    window.setInterval = () => 0;
    window.eval(sharedJs);
    window.eval(campaignJs);
    window.eval(armJs);
    window.document.dispatchEvent(new window.Event('DOMContentLoaded'));
    return window;
}

const flush = () => new Promise(resolve => setTimeout(resolve, 20));

function visibleText(window) {
    const body = window.document.body.cloneNode(true);
    body.querySelectorAll('script, style, template').forEach(n => n.remove());
    return body.textContent.replace(/\s+/g, ' ');
}

test('the Arm controls and the Armed line are gone; one Resume button remains', async () => {
    const window = makeDom();
    await flush();
    const d = window.document;
    for (const id of ['armButton', 'armResumeButton', 'armRestartButton', 'armGoToStart', 'armStatusBanner']) {
        assert.equal(d.getElementById(id), null, `#${id} must be gone`);
    }
    const resume = d.getElementById('armRearmResumeButton');
    assert.ok(resume, 'the paused-campaign button stays (identifier kept)');
    assert.equal(resume.textContent.trim(), 'Resume');
    assert.ok(d.getElementById('armEndNewButton'), 'End this campaign and start a new one stays');
});

test('nothing the operator sees on the page says Arm (text, labels, titles)', async () => {
    const window = makeDom();
    await flush();
    const text = visibleText(window);
    const hit = text.match(new RegExp(`.{0,60}(${ARM_WORDS.source}).{0,60}`));
    assert.equal(hit, null, hit && hit[0]);
    window.document.querySelectorAll('[aria-label], [title], [placeholder]').forEach(el => {
        for (const attr of ['aria-label', 'title', 'placeholder']) {
            const value = el.getAttribute(attr);
            if (value) assert.doesNotMatch(value, ARM_WORDS, `${el.id || el.tagName} ${attr}="${value}"`);
        }
    });
});

test('a paused campaign shows Resume and a note that names Resume, never Arm', async () => {
    const window = makeDom();
    await flush();
    const d = window.document;
    d.dispatchEvent(new window.CustomEvent('campaign-status-updated', {
        detail: { paused: true, status: { completed_runs: 2, run_count: 6 } },
    }));
    const resume = d.getElementById('armRearmResumeButton');
    assert.equal(resume.hidden, false);
    const note = d.getElementById('armCampaignPausedNote').textContent;
    assert.match(note, /Press "Resume"/);
    assert.doesNotMatch(note, ARM_WORDS);
    d.dispatchEvent(new window.CustomEvent('campaign-status-updated', { detail: { paused: false, running: false } }));
    assert.equal(resume.hidden, true, 'Resume only for a paused campaign');
});

test('a running campaign line says nothing about an Arm area', async () => {
    const window = makeDom();
    await flush();
    const d = window.document;
    d.dispatchEvent(new window.CustomEvent('campaign-status-updated', {
        detail: { running: true, status: { state: 'running', completed_runs: 1, run_count: 6 } },
    }));
    const note = d.getElementById('armCampaignPausedNote').textContent;
    assert.match(note, /The campaign is running: Run 2 of 6/);
    assert.doesNotMatch(note, ARM_WORDS);
});

test('Start is not hidden until Armed: it is available when the other preconditions hold', () => {
    const start = new JSDOM(indexHtml).window.document.getElementById('preRunGoToStart');
    assert.ok(start);
    assert.equal(start.hasAttribute('hidden'), false, 'Start is no longer hidden in the page source');
    assert.equal(start.dataset.requiresPrerun, 'gate-only', 'the Preparation gate still disables it');
    assert.doesNotMatch(checklistJs, /startButton\.hidden\s*=\s*!armed/);
    assert.doesNotMatch(checklistJs, /until Armed/);
    assert.doesNotMatch(checklistJs, /getElementById\('armGoToStart'\)|getElementById\('armStatusBanner'\)/);
    assert.match(checklistJs, /the pre-run checks run when you press Start/);
});

// Every string literal in the operator modules (comments stripped).
function stringLiterals(source) {
    const noComments = source
        .replace(/\/\*[\s\S]*?\*\//g, '')
        .split('\n').map(line => line.replace(/(^|[^:'"`\\])\/\/.*$/, '$1')).join('\n');
    const out = [];
    const re = /'(?:[^'\\\n]|\\.)*'|"(?:[^"\\\n]|\\.)*"|`(?:[^`\\]|\\.)*`/g;
    let m;
    while ((m = re.exec(noComments)) !== null) out.push(m[0]);
    return out;
}

const OPERATOR_MODULES = [
    'modules/features/arm_control.js',
    'modules/features/pre_run_checklist.js',
    'modules/features/pre_run_campaign.js',
    'modules/features/pre_run_shared_state.js',
];

for (const rel of OPERATOR_MODULES) {
    test(`no operator string in ${rel} says Arm`, () => {
        // A bare lower-case value ('armed', the server's state name) is data, not text.
        const offending = stringLiterals(read(rel)).filter(s => ARM_WORDS.test(s) && !/^['"`][a-z0-9_-]*['"`]$/.test(s));
        assert.deepEqual(offending, []);
    });
}

test('Resume runs the pre-run checks through the same server path (POST /api/arm while paused)', async () => {
    const window = makeDom({ state: 'armed', attempts: [], manifest: {} });
    await flush();
    window.PreRunCampaign = { rearmAndResume: () => window.pressArm() };
    const d = window.document;
    d.dispatchEvent(new window.CustomEvent('campaign-status-updated', {
        detail: { paused: true, status: { completed_runs: 2, run_count: 6 } },
    }));
    d.getElementById('armRearmResumeButton').click();
    await flush();
    assert.deepEqual(window.__posts, ['/api/arm']);
    const progress = d.getElementById('armLastAttempt').textContent;
    assert.doesNotMatch(progress, ARM_WORDS);
});
