(function contactValueTableModule(root) {
    'use strict';

    // Campaign page: the contact values of every Main scan, one row per distinct
    // scan (GET /api/morning-after/contact-values, read only). Folded by default.
    // It reads when the table is opened and after a contact scan; never on a poll.
    // The colours only draw the eye: the pass rule is the server's, not this.

    const ROUTE = '/api/morning-after/contact-values';
    const NOTE_TEXT = {
        not_measured: 'Not measured: no result is saved for this scan.',
        unreadable: 'The saved record of this scan could not be read.',
    };
    let loading = null;
    let again = false;

    const el = id => root.document.getElementById(id);
    const esc = value => String(value ?? '').replace(/[&<>"']/g, char => ({
        '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;',
    })[char]);
    const isMain = () => root.__preRunSelectedPurpose === 'main';

    // 'red': 3 times the scan median or more, or a third of it or less.
    // 'orange': 2.5 times or more, or 1/2.5 or less.
    function highlight(value, median) {
        if (typeof value !== 'number' || typeof median !== 'number' || !(median > 0)) return '';
        if (value >= 3 * median || value * 3 <= median) return 'red';
        if (value >= 2.5 * median || value * 2.5 <= median) return 'orange';
        return '';
    }

    // A row for a scan with no saved result is not counted as a scan.
    function summaryText(rows) {
        if (!rows.length) return 'no scans recorded yet';
        const count = { red: 0, orange: 0 };
        const scans = rows.filter(row => !row.note);
        const noMedian = scans.filter(row => typeof row.median_kohm !== 'number').length;
        const notMeasured = rows.filter(row => row.note === 'not_measured').length;
        const unreadable = rows.length - scans.length - notMeasured;
        scans.forEach(row => {
            Object.values(row.values || {}).forEach(value => {
                const colour = highlight(value, row.median_kohm);
                if (colour) count[colour] += 1;
            });
        });
        return `${scans.length} scan${scans.length === 1 ? '' : 's'}: ${count.red} red, ${count.orange} orange`
            + (noMedian ? `, ${noMedian} without a median` : '')
            + (notMeasured ? `, ${notMeasured} not measured` : '')
            + (unreadable ? `, ${unreadable} unreadable` : '');
    }

    function rowHtml(row) {
        const when = row.recorded_at ? new Date(row.recorded_at) : null;
        const time = when && !Number.isNaN(when.getTime()) ? `<br><small>${esc(when.toLocaleString())}</small>` : '';
        const head = `<th scope="row">${esc(row.label)}${time}</th>`;
        if (row.note) return `<tr>${head}<td colspan="2">${esc(NOTE_TEXT[row.note] || NOTE_TEXT.unreadable)}</td></tr>`;
        const median = typeof row.median_kohm === 'number'
            ? `${row.median_kohm.toFixed(1)} kΩ`
            : 'No median: a channel has no value, so nothing is coloured.';
        const values = root.renderContactValues(row.values, [], [], {
            id: null,
            columns: 4,
            compare: (a, b) => a.localeCompare(b, undefined, { numeric: true }),
            mark: name => {
                const colour = highlight(row.values[name], row.median_kohm);
                return colour ? { className: `contact-value--${colour}`, note: colour } : {};
            },
        });
        return `<tr>${head}<td>${esc(median)}</td><td>${values}</td></tr>`;
    }

    function render(rows) {
        el('contactValuesSummary').textContent = summaryText(rows);
        el('contactValuesBody').innerHTML = rows.length
            ? '<table class="contact-values-table"><thead><tr><th scope="col">Scan</th><th scope="col">Scan median</th>'
                + `<th scope="col">Contact value per channel</th></tr></thead><tbody>${rows.map(rowHtml).join('')}</tbody></table>`
            : '';
    }

    async function read() {
        const message = el('contactValuesMessage');
        try {
            const response = await root.fetch(ROUTE, { cache: 'no-store' });
            if (!response.ok) throw new Error(`HTTP ${response.status}`);
            const body = await response.json();
            message.hidden = true;
            message.textContent = '';
            render(Array.isArray(body.rows) ? body.rows : []);
        } catch (error) {
            el('contactValuesSummary').textContent = 'could not be read';
            message.hidden = false;
            message.textContent = `The contact values could not be read from the server (${error.message}). `
                + 'Close this table and open it again. Anything shown below is from the last successful read.';
        }
    }

    // One read at a time; a request made during a read runs once after it.
    function load() {
        if (loading) {
            again = true;
            return loading;
        }
        loading = (async () => {
            do {
                again = false;
                await read();
            } while (again);
            loading = null;
        })();
        return loading;
    }

    function handleScanComplete() {
        return isMain() ? load() : null;
    }

    function syncVisibility() {
        ['contactValuesFold', 'preRunPairRecoveryContactLink'].forEach(id => {
            const node = el(id);
            if (node) node.hidden = !isMain();
        });
    }

    function openFromLink(event) {
        event.preventDefault();
        const fold = el('contactValuesFold');
        fold.open = true;
        fold.scrollIntoView?.({ block: 'start' });
    }

    root.ContactValueTable = { highlight, summaryText, load, handleScanComplete, syncVisibility };

    if (root.document) {
        const wire = () => {
            el('contactValuesFold')?.addEventListener('toggle', event => { if (event.target.open) load(); });
            el('preRunPairRecoveryContactLink')?.addEventListener('click', openFromLink);
            syncVisibility();
        };
        root.document.addEventListener('pre-run-purpose-changed', syncVisibility);
        if (root.document.readyState === 'loading') root.document.addEventListener('DOMContentLoaded', wire, { once: true });
        else wire();
    }
})(typeof window !== 'undefined' ? window : globalThis);
