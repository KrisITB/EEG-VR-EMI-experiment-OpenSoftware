// fix 3 (PM pm385/pm389): the server serves the polled page reads from one shared
// snapshot (eeg/page_snapshot.py). While a Run records the snapshot is held, not
// rebuilt, and the answer carries `page_snapshot` ({recording_hold, inputs_changed,
// built_at, message}). This module shows ONE plain line while any answer on the page
// is held, so a held value is never shown as if it were checked now. Sign, Arm and
// every other press still check live on the server. Any fresh answer whose
// X-Page-Snapshot header says `recording=none` (the campaign status poll carries it)
// clears the line at once, also for a held read that is no longer polled.
(function () {
    'use strict';
    const held = new Map(); // endpoint path -> page_snapshot block
    const NOTICE_ID = 'pageSnapshotNotice';

    function pathOf(endpoint) {
        try { return new URL(String(endpoint), window.location.href).pathname; } catch (_) { return String(endpoint); }
    }

    function timeOf(iso) {
        const when = iso ? new Date(iso) : null;
        return when && !Number.isNaN(when.getTime()) ? when.toLocaleTimeString() : null;
    }

    function noticeNode() {
        let node = document.getElementById(NOTICE_ID);
        if (!node && document.body) {
            node = document.createElement('p');
            node.id = NOTICE_ID;
            node.className = 'page-snapshot-notice';
            node.setAttribute('role', 'status');
            // Inline, so no stylesheet version changes (same palette as the Arm warning notice).
            node.style.cssText = 'margin:0;padding:.5rem .8rem;font-weight:700;border:2px solid #b45309;'
                + 'background:#fef3c7;color:#7c2d12;';
            node.hidden = true;
            document.body.insertBefore(node, document.body.firstChild);
        }
        return node;
    }

    function render() {
        const node = noticeNode();
        if (!node) return;
        if (!held.size) {
            if (!node.hidden) { node.hidden = true; node.textContent = ''; }
            return;
        }
        const blocks = Array.from(held.values());
        const changed = blocks.find(block => block.inputs_changed);
        const shown = changed || blocks[0];
        const oldest = blocks.map(block => block.built_at).filter(Boolean).sort()[0];
        const at = timeOf(oldest);
        const text = `${shown.message || 'A Run is recording; some values on this page are held until it ends.'}${at ? ` (Values as of ${at}.)` : ''}`;
        if (node.textContent !== text) node.textContent = text;
        node.classList.toggle('page-snapshot-notice--changed', Boolean(changed));
        node.hidden = false;
    }

    function nothingRecords(response) {
        const header = response && response.headers && typeof response.headers.get === 'function'
            ? response.headers.get('X-Page-Snapshot') : null;
        return typeof header === 'string' && /(?:^|;)\s*recording=none\s*(?:;|$)/.test(header);
    }

    // Called with every parsed answer of a polled read (and its response, when the caller
    // has it): a held answer is listed, a fresh one clears its endpoint, and a fresh
    // answer saying nothing records clears every endpoint.
    function observe(endpoint, body, response) {
        const block = body && typeof body === 'object' ? body.page_snapshot : null;
        const key = pathOf(endpoint);
        if (block && (block.recording_hold || block.inputs_changed)) held.set(key, block);
        else if (nothingRecords(response) && held.size) held.clear();
        else if (!held.delete(key)) return;
        render();
    }

    window.PageSnapshotNotice = { observe, held: () => new Map(held) };
})();
