// The EEG board's radio-link recovery is shown as ONE plain-words line in the Run
// console and in the EEG flight deck, from /api/board/configuration's radio_link.
// Real static/ files: real index.html DOM + real radio_link_notice.js in JSDOM.

const { test } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { JSDOM } = require('jsdom');

const root = path.join(__dirname, '..', 'static');
const indexHtml = fs.readFileSync(path.join(root, 'index.html'), 'utf8');
const moduleJs = fs.readFileSync(path.join(root, 'modules', 'features', 'radio_link_notice.js'), 'utf8');

const OK = 'The EEG board\'s radio link stopped returning replies (a known OpenBCI radio defect). The software reset the radio and restored the board\'s settings; recording continues.';
const FAIL = 'The EEG board\'s radio link stopped returning replies. Set EEG to Off in the side panel. Switch the EEG board off and on again.';

function makeDom(body) {
    const dom = new JSDOM(indexHtml.replace(/<script[\s\S]*?<\/script>/g, ''), { runScripts: 'outside-only' });
    const { window } = dom;
    window.fetch = async () => ({ ok: true, status: 200, json: async () => body });
    window.setInterval = () => 0;
    window.eval(moduleJs);
    window.document.dispatchEvent(new window.Event('DOMContentLoaded'));
    return window;
}
const flush = () => new Promise(resolve => setTimeout(resolve, 20));
const lines = window => [...window.document.querySelectorAll('[data-radio-link-notice]')];

test('the page has one notice line in the Run console and one in the EEG flight deck', () => {
    const window = makeDom({});
    const places = lines(window).map(el => el.closest('.view').id).sort();
    assert.deepEqual(places, ['view-eeg-flightdeck', 'view-experiments']);
});

test('no recovery: both lines stay hidden', async () => {
    const window = makeDom({ radio_link: { recovery_count: 0, operator_message: null, outcome: null } });
    await flush();
    for (const el of lines(window)) assert.equal(el.hidden, true);
});

test('recovered: both lines show the backend message, with no development ids', async () => {
    const window = makeDom({ radio_link: { recovery_count: 1, operator_message: OK, outcome: 'recovered' } });
    await flush();
    for (const el of lines(window)) {
        assert.equal(el.hidden, false);
        assert.equal(el.textContent.trim(), OK);
        assert.doesNotMatch(el.textContent, /\b[DT]-\d+\b|bench/i);
        assert.ok(!el.classList.contains('radio-link-notice--failed'));
    }
});

test('failed: both lines show the failure text and are marked as needing action', async () => {
    const window = makeDom({ radio_link: { recovery_count: 1, operator_message: FAIL, outcome: 'failed' } });
    await flush();
    for (const el of lines(window)) {
        assert.equal(el.hidden, false);
        assert.equal(el.textContent.trim(), FAIL);
        assert.ok(el.classList.contains('radio-link-notice--failed'));
        assert.equal(el.getAttribute('role'), 'alert');
    }
});

test('success without a backend message falls back to the agreed wording', async () => {
    const window = makeDom({ radio_link: { recovery_count: 1, operator_message: null, outcome: 'recovered' } });
    await flush();
    assert.equal(lines(window)[0].textContent.trim(), OK);
});
