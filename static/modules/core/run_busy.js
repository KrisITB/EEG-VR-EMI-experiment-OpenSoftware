// While a Run is being recorded the server does not query the headset: it
// answers the headset status polls (GET /api/quest/link_status and
// GET /api/quest/adb_status) with {busy: true, retry_after_s}. A busy answer
// says nothing about the link or the headset -- it is neither "connected"
// nor "lost" -- so pollers keep what they showed and ask again only after
// retry_after_s.
//
// Two waits:
//   - the shared one (no channel): the headset-card ADB poll. Any busy
//     answer holds it for at least DEFAULT_RETRY_S (30 s).
//   - the 'link' channel: the red "VR connection lost" banner's poll, a
//     safety indicator, waits only its own retry_after_s (the server sends
//     5 s): with the 4 s poll, the link is checked again within about 8 s once
//     the Run has ended.
// Any non-busy answer ends both waits (the Run is over).
//
// API (window.QuestRunBusy; also module.exports for the node tests):
//   note(body, channel?) -> true for a busy answer (starts the wait(s)); any
//                           other answer ends every wait and returns false.
//   active(channel?)     -> true while that wait is running (skip the request).
//   clear              -> end every wait now.
(function runBusyModule(root) {
    'use strict';

    const DEFAULT_RETRY_S = 30;
    const MAX_RETRY_S = 300;
    const SHARED = 'shared';
    const until = Object.create(null);
    const now = () => (root.Date || Date).now();

    function clear() {
        Object.keys(until).forEach(key => { delete until[key]; });
    }

    function note(body, channel) {
        if (!body || body.busy !== true) {
            clear();
            return false;
        }
        const asked = Number(body.retry_after_s);
        const seconds = Number.isFinite(asked) && asked > 0 ? Math.min(asked, MAX_RETRY_S) : DEFAULT_RETRY_S;
        const t = now();
        const key = channel || SHARED;
        until[key] = t + seconds * 1000;
        if (key !== SHARED) {
            // A Run is being recorded: the headset-card poll backs off too.
            until[SHARED] = Math.max(until[SHARED] || 0, t + DEFAULT_RETRY_S * 1000);
        }
        return true;
    }

    function active(channel) {
        return now() < (until[channel || SHARED] || 0);
    }

    const api = { note, active, clear, DEFAULT_RETRY_S, MAX_RETRY_S };
    root.QuestRunBusy = api;
    if (typeof module !== 'undefined' && module.exports) module.exports = api;
})(typeof window !== 'undefined' ? window : globalThis);
