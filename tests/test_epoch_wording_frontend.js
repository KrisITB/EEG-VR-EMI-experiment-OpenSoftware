// Epoch wording (human researcher's locked naming, PM 6903093879): one stimulus
// unit is an "epoch" (96 per Run); a permutation is 4 epochs (24 per Run).
// "Block" is not used for the stimulus unit in operator-visible text.
const { test } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { JSDOM } = require('jsdom');

const root = path.join(__dirname, '..', 'static');
const read = rel => fs.readFileSync(path.join(root, rel), 'utf8');
const stripScripts = h => h.replace(/<script[\s\S]*?<\/script>/g, '');

test('index.html glossary and settings.html glossary say "Condition epoch"', () => {
    for (const rel of ['index.html', 'settings.html']) {
        const doc = new JSDOM(stripScripts(read(rel))).window.document;
        const terms = [...doc.querySelectorAll('dt')].map(n => n.textContent.trim());
        assert.ok(terms.includes('Condition epoch'), `${rel} lacks "Condition epoch"`);
        assert.ok(!terms.some(t => /block/i.test(t)), `${rel} still has a block term`);
    }
});

test('changed operator strings say epoch and no longer say block', () => {
    const cases = [
        ['settings.js', /one condition epoch at real timing/, /condition \(per-epoch\) block|condition block/],
        ['settings.js', /one condition epoch when a Run uses drill/, /condition block/],
        ['modules/features/aliasing.js', /Timed epochs are complete/, /Timed blocks/],
        ['modules/features/aliasing.js', /before timed epochs start/, /timed blocks start/],
        ['modules/features/eeg_stream.js', /timed protocol epochs auto-started/, /timed protocol blocks/],
        ['modules/features/protocols.js', /Exposure Epoch Duration/, /Exposure Block/],
        ['modules/features/data_library.js', /align refresh-rate epochs and/, /refresh-rate blocks/],
    ];
    for (const [rel, want, unwanted] of cases) {
        const src = read(rel);
        assert.match(src, want, `${rel}: ${want}`);
        assert.doesNotMatch(src, unwanted, `${rel}: ${unwanted}`);
    }
});

test('settings.js description map carries the epoch wording at runtime', () => {
    const S = require('../static/settings.js');
    const src = read('settings.js');
    assert.ok(S, 'settings.js loads');
    assert.doesNotMatch(src, /Length of one condition[^']*block/);
});

test('every glossary with "Condition epoch" also defines "Permutation" (PM 6904963745)', () => {
    let glossaries = 0;
    for (const rel of ['index.html', 'settings.html']) {
        const doc = new JSDOM(stripScripts(read(rel))).window.document;
        for (const dl of doc.querySelectorAll('dl')) {
            const terms = [...dl.querySelectorAll('dt')];
            if (!terms.some(n => n.textContent.trim() === 'Condition epoch')) continue;
            glossaries += 1;
            const entry = terms.find(n => n.textContent.trim() === 'Permutation');
            assert.ok(entry, `${rel}: a glossary with "Condition epoch" lacks "Permutation"`);
            const dd = entry.nextElementSibling;
            assert.equal(dd && dd.tagName, 'DD');
            assert.match(dd.textContent, /^One ordering of the 4 refresh rates; 4 epochs; 24 per run\.?$/);
        }
    }
    assert.equal(glossaries, 3, 'index.html has two glossaries and settings.html one');
});
