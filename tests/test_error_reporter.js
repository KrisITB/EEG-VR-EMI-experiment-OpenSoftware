// Round-33 item 2 (PM ruling, GitHub issue #2, comment 5733437341):
// tests for the catch-all front-end error reporter
// (static/modules/core/error_reporter.js).

const { test } = require('node:test');
const assert = require('node:assert/strict');

const ErrorReporter = require('../static/modules/core/error_reporter.js');

test('window error events are posted to /api/diagnostics/client with a bounded payload', () => {
    const posted = [];
    const reporter = ErrorReporter.createReporter({ post: (payload) => posted.push(payload) });

    reporter.handleError({
        error: new Error('boom'),
        message: 'boom',
        filename: 'app.js',
        lineno: 42,
        colno: 7,
    });

    assert.equal(posted.length, 1);
    assert.equal(posted[0].event, 'window_error');
    assert.equal(posted[0].level, 'error');
    assert.match(posted[0].message, /boom/);
    assert.ok(posted[0].stack.length > 0, 'expected a stack trace to be forwarded');
    assert.equal(posted[0].context.filename, 'app.js');
    assert.equal(posted[0].context.lineno, 42);
});

test('unhandled promise rejections are posted with their own event name', () => {
    const posted = [];
    const reporter = ErrorReporter.createReporter({ post: (payload) => posted.push(payload) });

    reporter.handleRejection({ reason: new Error('rejected') });

    assert.equal(posted.length, 1);
    assert.equal(posted[0].event, 'unhandled_rejection');
    assert.match(posted[0].message, /rejected/);
});

test('a non-Error rejection reason is still reported as a plain string', () => {
    const posted = [];
    const reporter = ErrorReporter.createReporter({ post: (payload) => posted.push(payload) });

    reporter.handleRejection({ reason: 'plain string reason' });

    assert.equal(posted.length, 1);
    assert.equal(posted[0].message, 'plain string reason');
    assert.equal(posted[0].stack, '');
});

test('rate limiting: no more than RATE_LIMIT_MAX reports within RATE_WINDOW_MS', () => {
    const posted = [];
    let clock = 0;
    const reporter = ErrorReporter.createReporter({
        post: (payload) => posted.push(payload),
        now: () => clock,
    });

    for (let i = 0; i < ErrorReporter.RATE_LIMIT_MAX + 5; i += 1) {
        reporter.report('loop_error', { message: `error ${i}` });
    }

    assert.equal(posted.length, ErrorReporter.RATE_LIMIT_MAX, 'a tight error loop must be capped');
});

test('rate limiting: the window rolls forward, so a later burst after RATE_WINDOW_MS is allowed again', () => {
    const posted = [];
    let clock = 0;
    const reporter = ErrorReporter.createReporter({
        post: (payload) => posted.push(payload),
        now: () => clock,
    });

    for (let i = 0; i < ErrorReporter.RATE_LIMIT_MAX; i += 1) {
        reporter.report('burst_1', { message: `error ${i}` });
    }
    assert.equal(posted.length, ErrorReporter.RATE_LIMIT_MAX);

    // Still inside the window: refused.
    reporter.report('burst_1_overflow', { message: 'should be dropped' });
    assert.equal(posted.length, ErrorReporter.RATE_LIMIT_MAX);

    // Advance past the window: allowed again.
    clock += ErrorReporter.RATE_WINDOW_MS + 1;
    reporter.report('burst_2', { message: 'after the window' });
    assert.equal(posted.length, ErrorReporter.RATE_LIMIT_MAX + 1);
});

test('a throwing post callback never propagates out of report()', () => {
    const reporter = ErrorReporter.createReporter({
        post: () => { throw new Error('network is down'); },
    });

    assert.doesNotThrow(() => reporter.report('window_error', { message: 'boom' }));
});

test('index.html loads the error reporter module before any other module script', () => {
    const fs = require('node:fs');
    const path = require('node:path');
    const html = fs.readFileSync(path.join(__dirname, '../static/index.html'), 'utf8');

    const reporterIndex = html.indexOf('modules/core/error_reporter.js');
    const stateIndex = html.indexOf('modules/core/state.js');
    assert.ok(reporterIndex !== -1, 'expected index.html to load modules/core/error_reporter.js');
    assert.ok(stateIndex !== -1, 'expected index.html to load modules/core/state.js');
    assert.ok(reporterIndex < stateIndex, 'the error reporter must load before other modules');
});

test('applyAuthoritativeDeviceState re-enables Check All by calling setBoardUi()', () => {
    const fs = require('node:fs');
    const path = require('node:path');
    const apiJs = fs.readFileSync(path.join(__dirname, '../static/modules/core/api_and_help.js'), 'utf8');
    const fn = apiJs.match(/function applyAuthoritativeDeviceState[\s\S]*?\nwindow\.applyAuthoritativeDeviceState/)?.[0] || '';

    assert.ok(fn, 'expected to find applyAuthoritativeDeviceState in api_and_help.js');
    assert.match(fn, /setBoardUi\(\)/);
});
