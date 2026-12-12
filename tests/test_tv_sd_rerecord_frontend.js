// W6 (D-104 (6)): the technical-validation "SD file missing or unusable" button on the data page.
// The server decides; this page shows the offered Runs, sends one request, shows the answer.
const { test, after } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { JSDOM } = require('jsdom');

const root = path.join(__dirname, '..', 'static');
const html = fs.readFileSync(path.join(root, 'index.html'), 'utf8');
const source = fs.readFileSync(path.join(root, 'modules', 'features', 'data_library.js'), 'utf8');
const openWindows = [];
after(() => openWindows.forEach(w => w.close()));

function page(status, post) {
    const dom = new JSDOM(html, { runScripts: 'outside-only', url: 'http://localhost/' });
    const { window } = dom;
    openWindows.push(window);
    const calls = [];
    window.apiGet = async (url) => { calls.push(['GET', url]); return status; };
    window.apiPost = async (url, body) => { calls.push(['POST', url, body]); return post(body); };
    window.dataPageLog = () => {};
    window.confirmed = [];
    window.confirm = (text) => { window.confirmed.push(text); return true; };
    window.eval(`var apiGet = window.apiGet, apiPost = window.apiPost; var log = function() {};\n${source}\n;window.__tvTest = { refreshTvSdRerecord };`);
    return { window, calls };
}

test('the button section is hidden until the server offers a Run, then lists it', async () => {
    const { window } = page({ offered: [] }, () => ({}));
    await window.refreshTvSdRerecord();
    assert.equal(window.document.getElementById('tvSdRerecord').hidden, true);
    const second = page({ offered: [{ run_id: 'run_003', run_number: 3 }] }, () => ({}));
    await second.window.refreshTvSdRerecord();
    const doc = second.window.document;
    assert.equal(doc.getElementById('tvSdRerecord').hidden, false);
    assert.deepEqual([...doc.getElementById('tvSdRerecordRun').options].map(o => o.value), ['run_003']);
});

test('pressing it needs a reason and a name, then sends exactly one request to the technical-validation route', async () => {
    const { window, calls } = page({ offered: [{ run_id: 'run_003', run_number: 3 }] }, () => ({ message: 'The pair will be recorded again.' }));
    const doc = window.document;
    await window.refreshTvSdRerecord();
    await window.reportTvSdFileUnusable();
    assert.match(doc.getElementById('tvSdRerecordResult').textContent, /enter a reason/i);
    doc.getElementById('tvSdRerecordReason').value = 'card file absent';
    await window.reportTvSdFileUnusable();
    assert.match(doc.getElementById('tvSdRerecordResult').textContent, /name/i);
    doc.getElementById('tvSdRerecordOperator').value = 'op-1';
    await window.reportTvSdFileUnusable();
    const posts = calls.filter(c => c[0] === 'POST');
    assert.equal(posts.length, 1);
    assert.equal(posts[0][1], '/api/campaign/sd-file-unusable');
    assert.deepEqual(JSON.parse(JSON.stringify(posts[0][2])), { operator_identity: 'op-1', run_id: 'run_003', reason_code: 'sd_file_missing', reason: 'card file absent' });
    assert.match(doc.getElementById('tvSdRerecordResult').textContent, /recorded again/);
});

test('a refusal after the analysis started is shown in plain words', async () => {
    const { window } = page({ offered: [{ run_id: 'run_003', run_number: 3 }] }, () => {
        throw new Error('analysis_already_started: nope');
    });
    const doc = window.document;
    await window.refreshTvSdRerecord();
    doc.getElementById('tvSdRerecordReason').value = 'x';
    doc.getElementById('tvSdRerecordOperator').value = 'op';
    await window.reportTvSdFileUnusable();
    assert.match(doc.getElementById('tvSdRerecordResult').textContent, /analysis has already started/);
});

const OFFERED = { offered: [{ run_id: 'run_003', run_number: 3 }] };

async function press(status, post, { code, reason = 'card file absent' } = {}) {
    const { window, calls } = page(status, post);
    const doc = window.document;
    await window.refreshTvSdRerecord();
    if (code) doc.getElementById('tvSdRerecordCode').value = code;
    doc.getElementById('tvSdRerecordReason').value = reason;
    doc.getElementById('tvSdRerecordOperator').value = 'op-1';
    await window.reportTvSdFileUnusable();
    return { window, doc, calls };
}

test('the button is labelled differently from the heading, like Main', () => {
    const { window } = page(OFFERED, () => ({}));
    const doc = window.document;
    assert.equal(doc.getElementById('tvSdRerecordButton').textContent.trim(), 'Record this pair again');
    assert.notEqual(doc.querySelector('#tvSdRerecord h3').textContent.trim(), 'Record this pair again');
    assert.equal(doc.getElementById('tvSdRerecordOperator').required, true);
});

test('the confirm text and the result name the cost and say immediate (open) or next sitting (finished)', async () => {
    const open = await press({ ...OFFERED, campaign_state: 'paused' }, () => ({}));
    const text = open.window.confirmed[0];
    assert.match(text, /pre-run checks again/); // Phase 7 step (a) (old -> successor): /Re-arm/
    assert.match(text, /contact check \(about 6 minutes\)/);
    assert.match(text, /headset placement/);
    assert.match(text, /recorded next after you run the pre-run checks and press Resume/);
    assert.match(open.doc.getElementById('tvSdRerecordResult').textContent, /contact check \(about 6 minutes\)/);
    const done = await press({ ...OFFERED, campaign_state: 'complete' }, () => ({}));
    assert.match(done.window.confirmed[0], /after you Resume/);
    assert.match(done.doc.getElementById('tvSdRerecordResult').textContent, /after you Resume/);
});

test('the list is refreshed after every press, accepted or refused', async () => {
    const ok = await press(OFFERED, () => ({}));
    assert.equal(ok.calls.filter(c => c[0] === 'GET').length, 2);  // on load and after the press
    const refused = await press(OFFERED, () => { throw new Error('pair_already_queued: x'); });
    assert.equal(refused.calls.filter(c => c[0] === 'GET').length, 2);
});

test('the declared test needs no reason, and its wording is exactly the recorded text', async () => {
    const run = await press(OFFERED, () => ({}), { code: 'declared_test_of_rerecord_flow', reason: '' });
    const option = run.doc.querySelector('#tvSdRerecordCode option[value="declared_test_of_rerecord_flow"]');
    assert.equal(option.textContent.trim(), 'Declared test of the re-record flow; not an objective failure.');
    const post = run.calls.find(c => c[0] === 'POST');
    assert.equal(post[2].reason_code, 'declared_test_of_rerecord_flow');
    assert.equal(post[2].reason, 'Declared test of the re-record flow; not an objective failure.');
});

test('every refusal the page can show is plain English, never a raw code', async () => {
    const codes = ['pair_in_flight', 'boundary_contact_blocked', 'pair_already_queued', 'campaign_not_reopenable',
        'campaign_running', 'sd_button_not_offered', 'file_now_imports', 'analysis_already_started', 'some_new_unknown_code'];
    for (const code of codes) {
        const run = await press(OFFERED, () => { throw new Error(`${code}: raw server wording`); });
        const shown = run.doc.getElementById('tvSdRerecordResult').textContent;
        assert.ok(shown.length > 20, code);
        assert.doesNotMatch(shown, /_|raw server wording/, code);
    }
});

// M1 (T-357, follow-up of PR #669): when the campaign itself refuses every press (for example an ended
// campaign), the server sends offered: [] with offer_closed { reason_code, message }. The page says why in
// plain words instead of showing nothing.
const CLOSED = {
    offered: [],
    offer_closed: {
        reason_code: 'campaign_not_reopenable',
        message: 'The campaign is ended; a pair can only be re-recorded while it is paused or complete (an ended campaign cannot be reopened).',
    },
};

test('with nothing offered and the offer closed, the page shows the server reason in plain words', async () => {
    const { window } = page(CLOSED, () => ({}));
    await window.refreshTvSdRerecord();
    const doc = window.document;
    assert.equal(doc.getElementById('tvSdRerecord').hidden, true);
    const note = doc.getElementById('tvSdRerecordClosed');
    assert.ok(note, 'a closed-offer note exists on the data page');
    assert.equal(note.hidden, false);
    assert.match(note.textContent, /not offered/i);
    assert.ok(note.textContent.includes(CLOSED.offer_closed.message), note.textContent);
    assert.doesNotMatch(note.textContent, /campaign_not_reopenable|\bArm\b/);
});

test('a closed offer without a usable message falls back to the plain text for its reason', async () => {
    for (const message of ['', 'campaign_not_reopenable']) {
        const { window } = page({ offered: [], offer_closed: { reason_code: 'campaign_not_reopenable', message } }, () => ({}));
        await window.refreshTvSdRerecord();
        const note = window.document.getElementById('tvSdRerecordClosed');
        assert.equal(note.hidden, false);
        assert.match(note.textContent, /has been ended/);
        assert.doesNotMatch(note.textContent, /_/);
    }
});

test('the closed-offer note is hidden when a Run is offered, when the offer is open, and when the read fails', async () => {
    const offered = page({ ...OFFERED, offer_closed: null }, () => ({}));
    await offered.window.refreshTvSdRerecord();
    assert.equal(offered.window.document.getElementById('tvSdRerecordClosed').hidden, true);
    const open = page({ offered: [], offer_closed: null }, () => ({}));
    await open.window.refreshTvSdRerecord();
    assert.equal(open.window.document.getElementById('tvSdRerecordClosed').hidden, true);
    const failed = page(CLOSED, () => ({}));
    await failed.window.refreshTvSdRerecord();
    failed.window.apiGet = async () => { throw new Error('offline'); };
    failed.window.eval('apiGet = window.apiGet;');
    await failed.window.refreshTvSdRerecord();
    assert.equal(failed.window.document.getElementById('tvSdRerecordClosed').hidden, true);
});
