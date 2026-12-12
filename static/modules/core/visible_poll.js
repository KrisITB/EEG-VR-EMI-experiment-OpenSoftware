// Poll only while someone can see the panel.
//
// An operator page that asks the server for fresh state every few seconds
// must not keep doing so while its browser tab is hidden or while the panel
// it feeds is on another page or folded away: that traffic buys nothing and
// competes with the server's event loop during a Run. This is the one shared
// way to poll (-approved, idle-polling gate).
//
// API (window.VisiblePoll; also module.exports for the node tests)
//   VisiblePoll.start(fn, periodMs, options) -> handle
//     fn the poll callback. If it returns a promise, no second call
//               starts until that promise settles (no overlapping fetches),
//               unless it has been pending longer than max(30 s, 3 x period)
//               it is then treated as hung and the next tick starts a new call.
//     periodMs time between calls while the panel is active.
//     options.views array of view ids (e.g. ['view-experiments']); the
//                     poll runs only while one of those `.view` pages is the
//                     active page. Omit for a poll that belongs to every page
//                     (it then pauses only while the tab is hidden).
//     options.panel element, element id or function returning a boolean
//                     the poll runs only while that element exists and is not
//                     inside a closed <details> (a folded panel).
//     options.immediate call fn once right away on start (default false).
//   handle.stop end the poll for good.
//   handle.recheck re-evaluate now (called automatically on
//                      visibilitychange, page switches and fold toggles).
//   handle.isActive true while the poll is allowed to run.
//   VisiblePoll.panelShown(panel) the panel test above on its own (element,
//                      id or function): false when missing or inside a closed
//                      <details>. Used by renderers that are not polls (B2).
//
// Behaviour: while active, fn runs every periodMs. When the poll stops being
// active its timer is cleared (nothing runs, no request is made). When it
// becomes active again fn runs ONCE immediately and the cadence restarts from
// that moment.
(function visiblePollModule(root) {
    'use strict';

    const STALE_MIN_MS = 30000;
    const doc = () => root.document || null;

    function resolvePanel(panel) {
        if (typeof panel === 'function') return panel;
        return () => {
            const d = doc();
            const el = typeof panel === 'string' ? (d && d.getElementById(panel)) : panel;
            if (!el) return false;
            const folded = el.closest ? el.closest('details:not([open])') : null;
            if (folded && folded !== el) return false;
            if (folded === el) return false;
            return true;
        };
    }

    function viewActive(views) {
        const d = doc();
        if (!d) return true;
        return views.some(id => {
            const el = d.getElementById(id);
            return Boolean(el && el.classList.contains('active'));
        });
    }

    function start(fn, periodMs, options) {
        const opts = options || {};
        const views = Array.isArray(opts.views) && opts.views.length ? opts.views : null;
        const panelOk = opts.panel ? resolvePanel(opts.panel) : null;
        let timer = null;
        let inFlight = false;
        let wasActive = false;
        let stopped = false;
        let generation = 0;
        let startedAt = 0;
        const staleMs = Math.max(STALE_MIN_MS, 3 * periodMs);
        const now = () => (root.Date || Date).now();

        function isActive() {
            const d = doc();
            if (stopped) return false;
            if (d && d.hidden) return false;
            if (views && !viewActive(views)) return false;
            if (panelOk && !panelOk()) return false;
            return true;
        }

        function run() {
            // A call that has not settled for far longer than the period is
            // treated as hung: the next tick starts a fresh call and the late
            // answer of the old one only clears its own flag.
            if (inFlight && now() - startedAt <= staleMs) return;
            let result;
            try { result = fn(); } catch (_err) { return; }
            if (result && typeof result.then === 'function') {
                const token = ++generation;
                inFlight = true;
                startedAt = now();
                const done = () => { if (token === generation) inFlight = false; };
                result.then(done, done);
            } else {
                inFlight = false;
            }
        }

        function clearTimer() {
            if (timer !== null) { root.clearTimeout(timer); timer = null; }
        }

        function schedule() {
            clearTimer();
            timer = root.setTimeout(tick, periodMs);
        }

        function tick() {
            timer = null;
            if (stopped) return;
            if (!isActive()) { wasActive = false; return; } // paused: no timer until recheck
            run();
            schedule();
        }

        function recheck() {
            if (stopped) return;
            const active = isActive();
            if (active && !wasActive) {
                wasActive = true;
                run();       // ONE immediate fetch on resume
                schedule();  // then the normal cadence
            } else if (!active && wasActive) {
                wasActive = false;
                clearTimer();
            }
        }

        const d = doc();
        const listeners = [];
        function listen(target, type, capture) {
            target.addEventListener(type, recheck, capture);
            listeners.push([target, type, capture]);
        }
        const observers = [];
        if (d) {
            listen(d, 'visibilitychange', false);
            listen(d, 'toggle', true); // <details> fold/unfold does not bubble
            if (views && typeof root.MutationObserver === 'function') {
                const attach = () => views.forEach(id => {
                    const el = d.getElementById(id);
                    if (!el) return;
                    const mo = new root.MutationObserver(recheck);
                    mo.observe(el, { attributes: true, attributeFilter: ['class'] });
                    observers.push(mo);
                });
                if (d.readyState === 'loading') d.addEventListener('DOMContentLoaded', () => { attach(); recheck(); }, { once: true });
                else attach();
            }
        }

        const handle = {
            recheck,
            isActive,
            stop() {
                stopped = true;
                clearTimer();
                listeners.forEach(([t, ty, c]) => t.removeEventListener(ty, recheck, c));
                observers.forEach(mo => mo.disconnect());
            },
        };

        if (opts.immediate) recheck();
        else {
            // Not an immediate call: arm the cadence if already active.
            if (isActive()) { wasActive = true; schedule(); }
        }
        return handle;
    }

    const api = { start, panelShown: panel => resolvePanel(panel)() };
    root.VisiblePoll = api;
    if (typeof module !== 'undefined' && module.exports) module.exports = api;
})(typeof window !== 'undefined' ? window : globalThis);
