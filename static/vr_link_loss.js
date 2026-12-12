/**
 * VR transport-boundary link-loss detector (51-VR).
 *
 * Polls GET /api/quest/link_status -- which checks both real-hardware
 * failure shapes server-side (`adb get-state` raising/erroring, and
 * `adb devices -l` returning empty while the ADB daemon is still up; see
 * vr/link_loss_detector.py) -- and drives the operator-facing red
 * "VR connection lost" banner (#vrLinkLossBanner in index.html).
 *
 * The banner element and its (currently inert) render stub
 * `renderVrLinkLossState` already exist in modules/features/eeg_stream.js,
 * added ahead of this dispatch specifically for it to drive -- see the
 * comment there ("wired to render only, with no detection driving it yet").
 * This file is deliberately self-contained (queries the DOM directly rather
 * than depending on that stub's internal state) so it keeps working even if
 * that file's load order changes; when the stub is present it is also
 * called, so any future logic added there still runs.
 */
(function () {
    'use strict';

    const POLL_INTERVAL_MS = 4000;
    const BANNER_ID = 'vrLinkLossBanner';
    const DETAIL_ID = 'vrLinkLossDetail';

    let pollTimer = null;
    let pollHandle = null;
    let lastLinkLost = null;

    function renderBanner(state) {
        const banner = document.getElementById(BANNER_ID);
        if (!banner) return;
        const linkLost = state && state.link_lost === true;
        banner.hidden = !linkLost;
        if (linkLost) {
            const detail = document.getElementById(DETAIL_ID);
            if (detail) {
                detail.textContent = describe(state);
            }
        }
        // Let a co-located render stub (modules/features/eeg_stream.js) also
        // react, if one has been wired up there since -- purely additive,
        // never required for the banner itself to show/hide correctly.
        if (typeof window.renderVrLinkLossState === 'function') {
            try {
                window.renderVrLinkLossState(linkLost, state || {});
            } catch (err) {
                // A defensive/optional hook failing must never suppress the
                // banner this module itself already rendered above.
            }
        }
        if (typeof window.reportEegDiagnostic === 'function' && linkLost !== lastLinkLost) {
            window.reportEegDiagnostic(
                'vr_link_loss',
                linkLost ? 'error' : 'info',
                linkLost ? 'VR connection lost' : 'VR connection restored',
                state || {},
            );
        }
        lastLinkLost = linkLost;
    }

    // UX_CLARITY_TEST_LIST.md state 23: the previous default text ("VR link
    // loss detected.") was circular -- it restated the headline instead of
    // saying what happened or what to do. One plain sentence per reason,
    // wording-only change (detection logic below is untouched).
    function describe(state) {
        const reason = state && state.reason;
        if (reason === 'adb_get_state_error' || reason === 'adb_get_state_raised') {
            return "The Quest headset is unreachable over USB. Check it's powered on and the cable is connected.";
        }
        if (reason === 'no_devices_listed') {
            return "The Quest headset disconnected. Check it's powered on and in range.";
        }
        if (reason === 'adb_status_raised') {
            return "Couldn't check the Quest headset's connection. Check it's powered on and try again.";
        }
        return "The Quest headset stopped responding. Check it's powered on and in range.";
    }

    async function pollOnce() {
        // While a Run is being recorded the server does not check the link
        // (static/modules/core/run_busy.js): no request until it may again.
        const busy = window.QuestRunBusy || null;
        // The link poll has its own short wait (the server's 5 s; with the 4 s
        // poll the link is checked again within about 8 s once the Run ends).
        if (busy && busy.active('link')) return;
        try {
            const response = await fetch('/api/quest/link_status', { cache: 'no-store' });
            if (!response.ok) return;
            const state = await response.json();
            // A busy answer is NOT a verdict: the link was not checked. Keep
            // whatever the banner shows (a lost link stays shown); never read
            // it as "connected".
            if (state && state.busy === true) {
                if (busy) busy.note(state, 'link');
                return;
            }
            if (busy) busy.note(state, 'link');
            renderBanner(state);
        } catch (err) {
            // A failed fetch to our own server is not itself evidence of a
            // VR link loss (it could be the server, not the headset) -- do
            // not flip the banner from a network hiccup against our own API.
        }
    }

    // Idle-polling gate: through VisiblePoll (paused while the tab is hidden;
    // one immediate check when it is shown again). Plain interval only where
    // VisiblePoll is not loaded.
    function start() {
        if (pollTimer !== null || pollHandle !== null) return;
        if (window.VisiblePoll) {
            pollHandle = window.VisiblePoll.start(pollOnce, POLL_INTERVAL_MS, { immediate: true });
            return;
        }
        pollOnce();
        pollTimer = window.setInterval(pollOnce, POLL_INTERVAL_MS);
    }

    function stop() {
        if (pollHandle !== null) {
            pollHandle.stop();
            pollHandle = null;
        }
        if (pollTimer === null) return;
        window.clearInterval(pollTimer);
        pollTimer = null;
    }

    window.VrLinkLossMonitor = { start, stop, pollOnce, renderBanner };

    if (document.readyState === 'loading') {
        document.addEventListener('DOMContentLoaded', start);
    } else {
        start();
    }
})();
