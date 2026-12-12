(function preRunConsoleModule(root) {
    'use strict';

    // Hardware session 7: the Pre-run page had no console, so a step that
    // failed and then re-polled back to "Not yet run" left the operator no
    // record of why. Pre-run now has the app's standard page console
    // (#preRunLogConsole, a .log-console docked at the bottom of the page by
    // ui.js's pageConsoleDockConfig, exactly like the Flight decks). This
    // file is NOT a second console: report only formats one plain line --
    // step, HTTP status, the server's own reason, any extra facts -- and
    // hands it to the app's existing log (eeg_stream.js), which adds the
    // timestamp, the colour for the level and the 200-line cap. Entries stay
    // until the page is reloaded; a row resetting never removes them.
    //
    // Server text is escaped here and log is told {html: true}; any other
    // caller of log gets its message escaped by log itself.

    const CONSOLE_ID = 'preRunLogConsole';

    function esc(value) {
        return String(value ?? '').replace(/[&<>"']/g, ch => ({
            '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;',
        })[ch]);
    }

    // "409: Board not streaming" (the shape apiPost's thrown errors use)
    // -> { httpStatus: 409, reason: 'Board not streaming' }.
    function splitStatusPrefix(text) {
        const match = /^(\d{3}):\s*([\s\S]*)$/.exec(String(text ?? ''));
        return match ? { httpStatus: Number(match[1]), reason: match[2] } : { httpStatus: null, reason: String(text ?? '') };
    }

    // Display-only plain wording for two board messages the server decides (the server's
    // own text, codes and retry matching are unchanged; only what the operator reads here).
    const PLAIN_REASONS = [
        [/(?:Cyton )?refused to open an SD file because no usable FAT card was available\.?/gi,
            'The board could not open a file on its SD card: no usable card found. Check the card is in the board and formatted FAT32 (power the board off to insert it).'],
        [/(?:Cyton )?pre-command mode query did not prove default mode\.?/gi,
            'The board did not confirm it was ready before the test started. This often follows an SD-card problem: check the card, then power-cycle the board.'],
    ];
    function plainReason(text) {
        return PLAIN_REASONS.reduce((out, [pattern, plain]) => out.replace(pattern, plain), String(text ?? ''));
    }

    // pm383: a caller on another page names it (page label and its page console id, ui.js
    // pageConsoleDockConfig); the default stays the Preparation console.
    function formatParts({ step, httpStatus, reason, extra, page }) {
        const label = page || 'Preparation';
        const parts = [`${label} · ${step || label}`];
        if (httpStatus != null && httpStatus !== '') parts.push(`HTTP ${httpStatus}`);
        if (reason) parts.push(plainReason(reason));
        (Array.isArray(extra) ? extra : []).filter(Boolean).forEach(item => parts.push(plainReason(item)));
        return parts;
    }

    function format(entry) {
        return formatParts(entry || {}).join(' — ');
    }

    // An identical problem line that follows itself directly (a poll that keeps
    // failing the same way) is written once: the line gets "repeated N times,
    // last at HH:MM:SS" and keeps the time it was first seen. Any other line
    // written after it, from any caller, ends the run, so a problem that
    // comes back later is a new line.
    let lastLine = null;

    function report(entry = {}) {
        const text = format(entry);
        const doc = root.document;
        const target = doc ? doc.getElementById(entry.consoleId || CONSOLE_ID) : null;
        const writer = typeof root.log === 'function' ? root.log : null;
        if (target && writer) {
            const [head, ...rest] = formatParts(entry).map(esc);
            const html = [`<strong>${head}</strong>`, ...rest].join(' — ');
            const level = entry.level || 'error';
            if (lastLine && lastLine.target === target && lastLine.html === html && lastLine.level === level
                && target.lastElementChild === lastLine.el && lastLine.el.parentNode === target) {
                lastLine.count += 1;
                const stamp = new Date().toLocaleTimeString('en-GB', { hour12: false });
                lastLine.el.innerHTML = `${lastLine.base} <span class="repeat-count">— repeated ${lastLine.count} times, last at ${stamp}</span>`;
                return text;
            }
            writer(html, level, target, { html: true });
            const el = target.lastElementChild;
            lastLine = el ? { target, html, level, el, base: el.innerHTML, count: 1 } : null;
        }
        return text;
    }

    // For a problem that is re-read on a poll (e.g. the approvals row every
    // 5 s): writes only when the problem for that slot changes, so the
    // console does not fill up with the same line. clearSlot is called
    // when the slot is fine again, so the same problem coming back later is
    // written again.
    const lastBySlot = new Map();
    function reportOnChange(slot, key, entry) {
        if (lastBySlot.get(slot) === key) return null;
        lastBySlot.set(slot, key);
        return report(entry);
    }
    function clearSlot(slot) {
        lastBySlot.delete(slot);
    }

    root.PreRunConsole = { CONSOLE_ID, report, reportOnChange, clearSlot, format, splitStatusPrefix, plainReason };
})(typeof window !== 'undefined' ? window : globalThis);
