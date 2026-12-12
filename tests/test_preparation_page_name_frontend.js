// The "Pre-run" page is now called "Preparation" in operator text (human researcher, 2026-11-15).
// Text only: the view id, nav targets, element ids and CSS classes are unchanged.
// Real static/index.html in JSDOM.

const { test } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { JSDOM } = require('jsdom');

const root = path.join(__dirname, '..', 'static');
const indexHtml = fs.readFileSync(path.join(root, 'index.html'), 'utf8');
const doc = new JSDOM(indexHtml).window.document;

test('the nav tab and the mobile menu option read "Preparation" and keep their target view id', () => {
    const tab = doc.querySelector('#topNav a.nav-tab[data-target="view-pre-run-validation"]');
    assert.ok(tab, 'nav tab keeps data-target="view-pre-run-validation"');
    assert.equal(tab.textContent.trim(), 'Preparation');
    const option = doc.querySelector('#topNavMobileSelect option[value="view-pre-run-validation"]');
    assert.ok(option, 'mobile option keeps its value');
    assert.equal(option.textContent.trim(), 'Preparation');
});

test('the page heading reads "Preparation" and the view and heading ids are unchanged', () => {
    const view = doc.getElementById('view-pre-run-validation');
    assert.ok(view, 'view id unchanged');
    const heading = doc.getElementById('preRunValidationBriefTitle');
    assert.ok(heading, 'heading id unchanged');
    assert.equal(heading.textContent.trim(), 'Preparation');
    assert.ok(view.contains(heading));
});

test('other element ids and classes of the page are unchanged', () => {
    for (const id of ['preRunPurposeSelect', 'preRunChecklistList', 'preRunLogConsole', 'preRunSwitchDevicesToReal', 'section-pre-run-validation', 'pre-run-step-approvals', 'runPageGateLink']) {
        assert.ok(doc.getElementById(id), `#${id} still present`);
    }
    assert.ok(doc.querySelector('.pre-run-checklist-item'));
});

test('the Campaign page link and gate wording name Preparation, not Pre-run', () => {
    const link = doc.getElementById('runPageGateLink');
    assert.equal(link.getAttribute('data-target-view'), 'view-pre-run-validation');
    assert.match(link.textContent, /Preparation not complete/);
    assert.equal(doc.getElementById('runPageGateStatus').textContent.trim(), 'Checking whether Preparation is complete…');
});

test('no visible text in index.html still names the page "Pre-run"', () => {
    const body = doc.body.cloneNode(true);
    body.querySelectorAll('script, style').forEach(n => n.remove());
    assert.doesNotMatch(body.textContent, /Pre-run/);
});
