(function preRunCardNameModule(root) {
    'use strict';

    // pm406 item 2: the server's prediction of the next card file name
    // (GET /api/pre-run/shared-state -> card_file_prediction, eeg/card_file_counter.py),
    // shown beside Start (Campaign page) and on Preparation step 3b, the places a
    // recording opens a card file. DISPLAY ONLY: this module never disables,
    // enables or delays a button, and decides nothing. The words are the server's.
    // A warning also goes to the Preparation console once per change of its words:
    // the server's "(Shown as of ...)" note is not part of them (key_text).

    const SLOT = 'card-file-name';
    const WARNING_LEVELS = new Set(['warning', 'strong_warning']);
    // eeg-review N5: a block older than this (e.g. a page answer held while a Run
    // records) says when it was made. The server marks its own stale blocks.
    const OLD_AFTER_MS = 60 * 1000;

    function asOfNote(block) {
        const made = Date.parse(block && block.as_of);
        if (!Number.isFinite(made) || Date.now() - made <= OLD_AFTER_MS) return '';
        return ` (shown as of ${new Date(made).toISOString().slice(11, 19)} UTC)`;
    }

    // Each line names its part of the server block: data-card-name-prediction="start"
    // (the next collection) or "preparation" (Preparation's own recordings).
    function part(block, name) {
        const sub = block && block[name];
        return sub && typeof sub.text === 'string' ? sub : null;
    }

    // Writes the line by comparing with what the page shows (static/modules/core/no_redraw.js):
    // the same words write nothing, changed words patch the shown text in place. The server's
    // "(Shown as of ...)" note comes and goes as its records are read again; that is a change of
    // words, never a reason to remove and re-add the line's text (a strong warning is in <strong>).
    function setText(el, value) {
        const noRedraw = root.NoRedraw;
        if (noRedraw && typeof noRedraw.text === 'function') noRedraw.text(el, value);
        else if (el.textContent !== value) el.textContent = value;
    }

    function write(doc, node, text, bold) {
        const only = node.childNodes.length === 1 ? node.firstChild : null;
        const shownBold = !!only && only.nodeType === 1 && only.tagName === 'STRONG';
        if (bold) {
            if (shownBold) { setText(only, text); return; }
            const strong = doc.createElement('strong');
            strong.textContent = text;
            node.replaceChildren(strong);
            return;
        }
        if (shownBold) node.replaceChildren();
        setText(node, text);
    }

    // Pre-freeze polish item 1: the long prediction (names left, look-ahead, caveat) is not a Campaign
    // page paragraph. When it is only information, the Start line is one short line naming the next
    // card file and the full words go to the browser console, once per change. A warning keeps its
    // words on the page: they are about card files that may hold the only copy.
    let lastConsoleText = null;
    function startShortLine(block, sub, level) {
        const next = block && block.status === 'predicted' && typeof block.next_name === 'string' ? block.next_name : '';
        if (!next || WARNING_LEVELS.has(level)) return '';
        if (lastConsoleText !== sub.text) {
            lastConsoleText = sub.text;
            const c = root.console;
            if (c && typeof c.log === 'function') c.log(`[card file names] ${sub.text}`);
        }
        return `Next card file: ${next}`;
    }

    function render(block) {
        const doc = root.document;
        if (!doc) return;
        const warnings = {};
        const note = asOfNote(block);
        doc.querySelectorAll('[data-card-name-prediction]').forEach(node => {
            const sub = part(block, node.getAttribute('data-card-name-prediction'));
            const said = sub ? sub.text : '';
            const level = said ? String(sub.level || 'none') : '';
            const warn = WARNING_LEVELS.has(level);
            if (warn) warnings[node.getAttribute('data-card-name-prediction')] = sub.key_text || said;
            const short = said && node.getAttribute('data-card-name-prediction') === 'start' ? startShortLine(block, sub, level) : '';
            const text = short || (said && note && !/shown as of/i.test(said) ? said + note : said);
            write(doc, node, text, level === 'strong_warning');
            node.classList.toggle('pre-run-checklist-warning', warn);
            node.hidden = !text;
        });
        const consoleApi = root.PreRunConsole;
        if (!consoleApi) return;
        // One console line per change: the Start line's warning, else Preparation's.
        const said = warnings.start || warnings.preparation;
        if (said) {
            consoleApi.reportOnChange(SLOT, said, { step: 'Card file names', level: 'warning', reason: said });
        } else if (typeof consoleApi.clearSlot === 'function') consoleApi.clearSlot(SLOT);
    }

    root.PreRunCardName = { render };
})(typeof window !== 'undefined' ? window : globalThis);
