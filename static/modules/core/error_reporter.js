// there
// is no global front-end error reporter anywhere in this codebase today --
// a JS exception during a real hardware session (for example the impedance
// per-channel kOhm values and cutoff Hardware Session 3 lost, only ever
// shown in the browser) can go completely unlogged. This module is a
// catch-all: it listens for `window.error` and `window.unhandledrejection`
// and posts a bounded summary to the existing `/api/diagnostics/client`
// endpoint (eeg/routes_diagnostics.py) so it lands in the server log
// (`logs/errors.log`/`logs/app.log`) even though nobody was watching the
// browser console at the time.
//
// Deliberately minimal: no new backend route, no new client dependency,
// reuses the payload shape `ingest_client_diagnostic` already accepts
// ({level, event, message, stack, url, context}). Rate-limited so a tight
// error loop (the exact failure mode a broken error handler could itself
// cause) cannot flood the server log or the network.

(function errorReporterModule(root) {
    'use strict';

    // At most this many reports in any rolling RATE_WINDOW_MS window --
    // generous enough to capture a real burst of related errors, bounded
    // enough that a runaway loop cannot turn this into its own incident.
    const RATE_LIMIT_MAX = 10;
    const RATE_WINDOW_MS = 60_000;

    function createReporter({ post = defaultPost, now = () => Date.now() } = {}) {
        const sentTimestamps = [];

        function withinRateLimit() {
            const cutoff = now() - RATE_WINDOW_MS;
            while (sentTimestamps.length && sentTimestamps[0] < cutoff) {
                sentTimestamps.shift();
            }
            if (sentTimestamps.length >= RATE_LIMIT_MAX) return false;
            sentTimestamps.push(now());
            return true;
        }

        function report(event, detail = {}) {
            if (!withinRateLimit()) return false;
            const payload = {
                level: 'error',
                event: String(event || 'client_error').slice(0, 120),
                message: String(detail.message || '').slice(0, 8000),
                stack: String(detail.stack || '').slice(0, 32000),
                url: typeof location !== 'undefined' ? String(location.href || '') : '',
                context: detail.context || {},
            };
            try {
                post(payload);
            } catch (_err) {
                // Never let the reporter itself throw -- that would be the
                // exact failure mode this module exists to catch.
            }
            return true;
        }

        function handleError(evt) {
            const err = evt && evt.error;
            report('window_error', {
                message: (err && err.message) || (evt && evt.message) || 'unknown window error',
                stack: err && err.stack,
                context: {
                    filename: evt && evt.filename,
                    lineno: evt && evt.lineno,
                    colno: evt && evt.colno,
                },
            });
        }

        function handleRejection(evt) {
            const reason = evt && evt.reason;
            const message = reason instanceof Error
                ? reason.message
                : String(reason === undefined ? 'unhandled promise rejection' : reason);
            report('unhandled_rejection', {
                message,
                stack: reason instanceof Error ? reason.stack : undefined,
            });
        }

        return { report, handleError, handleRejection };
    }

    function defaultPost(payload) {
        if (typeof fetch !== 'function') return;
        fetch('/api/diagnostics/client', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(payload),
            // Best-effort: never block or retry -- a diagnostics post must
            // not itself become a reason the page hangs.
            keepalive: true,
        }).catch(() => {});
    }

    const api = { createReporter, RATE_LIMIT_MAX, RATE_WINDOW_MS };

    if (typeof module !== 'undefined' && module.exports) {
        module.exports = api;
    } else {
        root.ErrorReporter = api;
        if (typeof window !== 'undefined' && typeof window.addEventListener === 'function') {
            const reporter = createReporter();
            window.addEventListener('error', reporter.handleError);
            window.addEventListener('unhandledrejection', reporter.handleRejection);
            root.__errorReporter = reporter;
        }
    }
})(typeof globalThis !== 'undefined' ? globalThis : this);
