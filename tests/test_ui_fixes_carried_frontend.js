// Carried UI fixes (fix round 2026-10-18): wording that must match what the screen does.
const { test } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');

const read = rel => fs.readFileSync(path.join(__dirname, '..', 'static', rel), 'utf8');

test('the headset preview line does not claim to show one eye (the preview shows both)', () => {
    const js = read('modules/features/aliasing.js');
    assert.doesNotMatch(js, /Left-eye preview/i);
    assert.match(js, /Headset preview refreshed from \$\{source\}/);
});

test('"Press Connect both devices (Preparation step 2)" in the pre-run checks takes the operator to Preparation step 2, not the flightdeck', () => {
    const js = read('modules/features/arm_control.js');
    // Phase 7 step (b) (old -> successor): "then press Arm again." -> "then ${again}." (Start or Resume).
    const line = js.split('\n').find(l => l.includes('Press Connect both devices (Preparation step 2), then ${again}.'));
    assert.ok(line, 'sentence present');
    assert.match(line, /view: 'view-pre-run-validation'/);
    assert.match(line, /target: 'preRunSwitchDevicesToReal'/);
    assert.doesNotMatch(line, /flightdeck/i);
});
