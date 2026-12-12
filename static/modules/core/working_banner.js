(function workingBannerModule(root) {
    'use strict';

    // Pre-freeze polish items 9 and 10. A NON-MODAL "Working" banner: it never covers or disables a control
    // (Stop stays reachable). It is shown while a long request this page made is outstanding, and
    // "Loading the current state..." until the page's first status has arrived. Display only.
    //
    // One shared hook: window.fetch is wrapped once; a non-GET request to one of the long routes below
    // is tracked until it settles (success or failure). One shared serial runner (extractAll) sends the
    // per-Run extraction requests strictly one after another and names the Run in flight.

    const LONG_ROUTES = [
        [/\/api\/research-provenance\/extractions\/runs/, 'extracting a Run'],
        [/\/api\/research-provenance\/(datasets|analyses)/, 'building the dataset and running the analysis'],
        [/\/api\/research-provenance\/reports/, 'generating the report'],
        [/\/study-state\/unlock(?!-preview)/, 'unlocking the analysis'],
        [/\/api\/morning-after\/import-and-check/, 'importing and checking the card data'],
        [/\/sd\/(upload|scan)|\/sd-dropzone|dropzone\/upload/, 'scanning the card file'],
        [/\/api\/campaign\/(start|rearm|resume)/, 'running the pre-run checks'],
    ];

    const jobs = new Map();   // id -> { what, startedAt }
    let seq = 0;
    let groupText = null;     // set while a serial run owns the banner text
    let loading = false;
    let timer = null;
    let node = null;
    const finished = [];      // what the tab saw end, for the optional notification (not used for any decision)

    function now() { return Date.now(); }
    function ensureNode() {
        const doc = root.document;
        if (!doc) return null;
        if (node && node.isConnected !== false) return node;
        node = doc.getElementById('workingBanner');
        if (!node && doc.body) {
            node = doc.createElement('div');
            node.id = 'workingBanner';
            node.className = 'working-banner';
            node.setAttribute('role', 'status');
            node.setAttribute('aria-live', 'polite');
            node.hidden = true;
            doc.body.insertBefore(node, doc.body.firstChild);
        }
        return node;
    }

    function elapsedText(ms) {
        const s = Math.max(0, Math.floor(ms / 1000));
        return s < 60 ? `${s} s` : `${Math.floor(s / 60)} min ${String(s % 60).padStart(2, '0')} s`;
    }

    function bannerText() {
        if (jobs.size || groupText) {
            const first = [...jobs.values()].sort((a, b) => a.startedAt - b.startedAt)[0];
            const what = groupText || first.what;
            const since = first ? first.startedAt : groupStartedAt;
            return `Working: ${what} - nothing for you to do, please wait. Elapsed: ${elapsedText(now() - since)}.`;
        }
        return loading ? 'Loading the current state...' : '';
    }
    let groupStartedAt = 0;

    function render() {
        const el = ensureNode();
        if (!el) return;
        const text = bannerText();
        if (el.textContent !== text) el.textContent = text;
        el.hidden = !text;
        const active = Boolean(jobs.size || groupText || loading);
        if (active && !timer && typeof root.setInterval === 'function') timer = root.setInterval(render, 1000);
        if (!active && timer) { root.clearInterval(timer); timer = null; }
    }

    // begin(what) -> end(ok): the one place a job is counted.
    function begin(what) {
        const id = ++seq;
        jobs.set(id, { what, startedAt: now() });
        render();
        return function end(ok = true) {
            if (!jobs.has(id)) return;
            jobs.delete(id);
            finished.push({ what, ok });
            notify(what, ok);
            render();
        };
    }

    function labelFor(url, method) {
        if (String(method || 'GET').toUpperCase() === 'GET') return '';
        const u = String(url || '');
        const hit = LONG_ROUTES.find(([re]) => re.test(u));
        return hit ? hit[1] : '';
    }

    function setLoading(on) { loading = Boolean(on); render(); }

    // Optional: a browser notification when the tab is in the background. Permission is asked only from
    // the operator's own click (requestNotifications), never on its own.
    function notifyText(text) {
        try {
            const N = root.Notification;
            const doc = root.document;
            if (!N || N.permission !== 'granted' || !doc || doc.visibilityState !== 'hidden') return;
            new N(text);
        } catch (err) { /* a notification is a convenience only */ }
    }
    function notify(what, ok) {
        if (serialRunning) return;   // a serial run sends one summary notification at its end, not one per Run
        notifyText(ok ? `${what} finished` : `${what} failed`);
    }
    // Asks the browser once, and only while it has not been decided; call it only from the operator's own click.
    function requestNotifications() {
        const N = root.Notification;
        if (N && N.permission === 'default' && typeof N.requestPermission === 'function') {
            try { const p = N.requestPermission(); if (p && typeof p.catch === 'function') p.catch(() => {}); } catch (err) { /* convenience only */ }
        }
    }

    // fetch hook: one wrapper, installed once.
    function install() {
        if (typeof root.fetch !== 'function' || root.fetch.__workingBanner) return;
        const original = root.fetch.bind(root);
        const wrapped = function (input, init) {
            const url = typeof input === 'string' ? input : (input && input.url) || '';
            const method = (init && init.method) || (input && input.method) || 'GET';
            const what = labelFor(url, method);
            if (!what) return original(input, init);
            const end = begin(what);
            let result;
            try { result = original(input, init); } catch (err) { end(false); throw err; }
            return Promise.resolve(result).then(
                response => { end(Boolean(response && response.ok !== false)); return response; },
                err => { end(false); throw err; });
        };
        wrapped.__workingBanner = true;
        root.fetch = wrapped;
    }

    // Item 10: the one serial runner for "Extract all accepted Runs" (Campaign finish panel and Data
    // Management). items: [{ run_id, attempt_id, number }] in order, only Runs still to extract;
    // total: how many accepted Runs there are. The next request starts only when the previous one
    // returned; the first refusal or error stops the run and names that Run. extractRun is the existing
    // per-Run request (MainFinishActions.extractRun).
    let serialRunning = false;
    async function extractAll(items, { extractRun, total, label, onRun = null } = {}) {
        if (serialRunning) return { ok: false, busy: true, done: [], failed: null };
        const list = Array.isArray(items) ? items : [];
        serialRunning = true;
        const done = [];
        let failed = null;
        groupStartedAt = now();
        try {
            for (const item of list) {
                const name = label ? label(item) : `Run ${item.number}`;
                groupText = `extracting ${name} of ${total || list.length}`;
                if (typeof onRun === 'function') onRun(item);
                render();
                let answer;
                try {
                    answer = await extractRun(item.run_id, item.attempt_id);
                } catch (err) {
                    failed = { item, text: err && err.message ? err.message : String(err) };
                    break;
                }
                if (answer && (answer.reason_code || answer.error)) {
                    failed = { item, text: String(answer.message || answer.error || answer.reason_code) };
                    break;
                }
                done.push(item);
            }
        } finally {
            groupText = null;
            serialRunning = false;
            if (typeof onRun === 'function') onRun(null);
            render();
            if (list.length) {
                notifyText(failed ? `Extraction stopped at Run ${failed.item.number || failed.item.run_id}`
                    : `Extraction finished (${done.length} of ${list.length})`);
            }
        }
        return { ok: !failed, done, failed };
    }

    root.WorkingBanner = { begin, labelFor, setLoading, extractAll, requestNotifications, install, render, __jobs: () => jobs.size, __finished: finished };

    install();
    if (root.document) {
        // "Loading the current state..." until the page's first status (or a short safety time) has arrived.
        setLoading(true);
        const stop = () => setLoading(false);
        for (const name of ['pre-run-campaign-status', 'morning-after-status']) root.document.addEventListener(name, stop, { once: true });
        if (typeof root.setTimeout === 'function') root.setTimeout(stop, 15000);
    }
})(typeof window !== 'undefined' ? window : globalThis);
