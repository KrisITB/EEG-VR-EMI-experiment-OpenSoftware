const params = new URLSearchParams(window.location.search);
const artifactPath = params.get('path') || '';
const state = { mode: 'table', payload: null };

const titleEl = document.getElementById('viewerTitle');
const pathEl = document.getElementById('viewerPath');
const metaEl = document.getElementById('viewerMeta');
const noticeEl = document.getElementById('viewerNotice');
const contentEl = document.getElementById('viewerContent');
const tableButton = document.getElementById('tableModeButton');
const rawButton = document.getElementById('rawModeButton');
const refreshButton = document.getElementById('refreshButton');

function htmlEscape(value) {
    return String(value ?? '').replace(/[&<>"']/g, char => ({
        '&': '&amp;',
        '<': '&lt;',
        '>': '&gt;',
        '"': '&quot;',
        "'": '&#39;',
    }[char]));
}

function formatBytes(value) {
    const bytes = Number(value);
    if(!Number.isFinite(bytes) || bytes < 0) return '--';
    if(bytes < 1024) return `${bytes} B`;
    if(bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
    return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
}

function setNotice(message) {
    noticeEl.hidden = !message;
    noticeEl.textContent = message || '';
}

function setMode(mode) {
    state.mode = mode;
    tableButton.classList.toggle('viewer-button--active', mode === 'table');
    rawButton.classList.toggle('viewer-button--active', mode === 'raw');
    renderContent();
}

function detectDelimiter(line) {
    const candidates = [',', '\t', ';'];
    let best = ',';
    let bestCount = -1;
    for(const candidate of candidates) {
        const count = splitCsvLine(line, candidate).length;
        if(count > bestCount) {
            best = candidate;
            bestCount = count;
        }
    }
    return best;
}

function splitCsvLine(line, delimiter) {
    const cells = [];
    let current = '';
    let quoted = false;
    for(let index = 0; index < line.length; index += 1) {
        const char = line[index];
        if(char === '"') {
            if(quoted && line[index + 1] === '"') {
                current += '"';
                index += 1;
            } else {
                quoted = !quoted;
            }
        } else if(char === delimiter && !quoted) {
            cells.push(current);
            current = '';
        } else {
            current += char;
        }
    }
    cells.push(current);
    return cells;
}

function parseCsv(text) {
    const lines = text.replace(/\r\n/g, '\n').replace(/\r/g, '\n').split('\n');
    const nonEmpty = lines.filter(line => line.length);
    const delimiter = detectDelimiter(nonEmpty[0] || '');
    return nonEmpty.map(line => splitCsvLine(line, delimiter));
}

function parseCsvObjects(text) {
    const rows = parseCsv(text);
    if(rows.length < 2) return { columns: rows[0] || [], records: [] };
    const columns = rows[0].map(column => String(column || '').trim());
    const records = rows.slice(1).map(row => {
        const record = {};
        columns.forEach((column, index) => {
            record[column] = row[index] ?? '';
        });
        return record;
    });
    return { columns, records };
}

function isImpedanceBaselinePayload(payload) {
    if(payload.kind !== 'csv') return false;
    const name = String(payload.filename || payload.path || '').toLowerCase();
    if(name.endsWith('impedance_baselines.csv')) return true;
    const { columns } = parseCsvObjects(payload.content || '');
    return ['pre_z_kohm', 'post_z_kohm', 'percent_change'].every(column => columns.includes(column));
}

function numberValue(value) {
    const number = Number(value);
    return Number.isFinite(number) ? number : null;
}

function formatNumber(value, digits = 2, suffix = '') {
    const number = numberValue(value);
    if(number === null) return '--';
    return `${number.toFixed(digits)}${suffix}`;
}

function mean(values) {
    const clean = values.map(numberValue).filter(value => value !== null);
    if(!clean.length) return null;
    return clean.reduce((sum, value) => sum + value, 0) / clean.length;
}

function firstPresent(records, key) {
    const row = records.find(item => String(item[key] || '').trim());
    return row ? String(row[key]).trim() : '--';
}

function headerCellHtml(parts = []) {
    const clean = parts.map(part => String(part || '').trim()).filter(Boolean);
    if(!clean.length) return '--';
    return `<span class="viewer-table__heading">${clean.map((part, index) => {
        const className = index === clean.length - 1 && clean.length > 1 ? ' class="viewer-table__unit"' : '';
        return `<span${className}>${htmlEscape(part)}</span>`;
    }).join('')}</span>`;
}

function impedanceColumnSpec(column) {
    const specs = {
        channel: { header: ['Channel'] },
        electrode: { header: ['Electrode'] },
        location: { header: ['Location'] },
        wire: { header: ['Wire'] },
        board: { header: ['Board'] },
        pre_cutoff_kohm: { group: 'Cut-off range', header: ['Pre', 'kOhm'] },
        post_cutoff_kohm: { group: 'Cut-off range', header: ['Post', 'kOhm'] },
        pre_z_kohm: { header: ['Pre impedance', 'kOhm'] },
        post_z_kohm: { header: ['Post impedance', 'kOhm'] },
        delta_kohm: { header: ['Impedance delta', 'kOhm'] },
        percent_change: { header: ['Impedance change', '%'] },
        pre_status: { header: ['Pre status'] },
        post_status: { header: ['Post status'] },
        pre_warning: { header: ['Pre warning'] },
        post_warning: { header: ['Post warning'] },
        pre_signal_rms_uv: { header: ['Pre signal RMS', 'uV'] },
        post_signal_rms_uv: { header: ['Post signal RMS', 'uV'] },
        signal_rms_percent_change: { header: ['Signal RMS change', '%'] },
        pre_signal_power_uv2: { header: ['Pre signal power', 'uV^2'] },
        post_signal_power_uv2: { header: ['Post signal power', 'uV^2'] },
        signal_power_ratio: { header: ['Signal power ratio'] },
        signal_power_loss_percent: { header: ['Signal power loss', '%'] },
    };
    return specs[column] || { header: [String(column || '').replace(/_/g, ' ')] };
}

const IMPEDANCE_META_COLUMNS = ['pre_recorded_at', 'post_recorded_at'];
const IMPEDANCE_CHECK_COLUMNS = ['pre_status', 'post_status', 'pre_warning', 'post_warning'];
const IMPEDANCE_INTERNAL_COLUMNS = ['pre_coupling_gain', 'post_coupling_gain'];
const IMPEDANCE_NUMERIC_EXCLUDED_COLUMNS = [
    ...IMPEDANCE_META_COLUMNS,
    ...IMPEDANCE_CHECK_COLUMNS,
    ...IMPEDANCE_INTERNAL_COLUMNS,
];

function renderImpedanceTable(records, columns, maxRows = 1000) {
    const displayColumns = columns.filter(column => !IMPEDANCE_NUMERIC_EXCLUDED_COLUMNS.includes(column));
    const table = document.createElement('table');
    table.className = 'viewer-table viewer-table--impedance';
    const thead = document.createElement('thead');
    const groupRow = document.createElement('tr');
    const labelRow = document.createElement('tr');
    const tbody = document.createElement('tbody');

    const numberHead = document.createElement('th');
    numberHead.textContent = '#';
    numberHead.rowSpan = 2;
    groupRow.appendChild(numberHead);

    for(let index = 0; index < displayColumns.length; index += 1) {
        const column = displayColumns[index];
        const spec = impedanceColumnSpec(column);
        if(spec.group) {
            const grouped = [column];
            let next = index + 1;
            while(next < displayColumns.length && impedanceColumnSpec(displayColumns[next]).group === spec.group) {
                grouped.push(displayColumns[next]);
                next += 1;
            }
            const groupHead = document.createElement('th');
            groupHead.className = 'viewer-table__group';
            groupHead.colSpan = grouped.length;
            groupHead.textContent = spec.group;
            groupRow.appendChild(groupHead);
            for(const groupedColumn of grouped) {
                const subHead = document.createElement('th');
                subHead.innerHTML = headerCellHtml(impedanceColumnSpec(groupedColumn).header);
                labelRow.appendChild(subHead);
            }
            index = next - 1;
        } else {
            const spacerHead = document.createElement('th');
            spacerHead.className = 'viewer-table__group viewer-table__group--empty';
            spacerHead.innerHTML = '&nbsp;';
            groupRow.appendChild(spacerHead);
            const labelHead = document.createElement('th');
            labelHead.innerHTML = headerCellHtml(spec.header);
            labelRow.appendChild(labelHead);
        }
    }
    thead.append(groupRow, labelRow);

    records.slice(0, maxRows).forEach((record, index) => {
        const tr = document.createElement('tr');
        const rowHead = document.createElement('td');
        rowHead.textContent = String(index + 1);
        tr.appendChild(rowHead);
        for(const column of displayColumns) {
            const td = document.createElement('td');
            td.textContent = record[column] ?? '';
            tr.appendChild(td);
        }
        tbody.appendChild(tr);
    });
    table.append(thead, tbody);
    return table;
}

function renderImpedanceChecksTable(records, maxRows = 1000) {
    const table = document.createElement('table');
    table.className = 'viewer-table viewer-table--checks';
    const thead = document.createElement('thead');
    const tbody = document.createElement('tbody');
    const header = document.createElement('tr');
    const columns = [
        { key: 'channel', header: ['Channel'] },
        { key: 'electrode', header: ['Electrode'] },
        { key: 'wire', header: ['Wire'] },
        { key: 'pre_status', header: ['Pre status'] },
        { key: 'post_status', header: ['Post status'] },
        { key: 'pre_warning', header: ['Pre warning'] },
        { key: 'post_warning', header: ['Post warning'] },
    ];

    for(const column of columns) {
        const th = document.createElement('th');
        th.innerHTML = headerCellHtml(column.header);
        header.appendChild(th);
    }
    thead.appendChild(header);

    records.slice(0, maxRows).forEach(record => {
        const tr = document.createElement('tr');
        for(const column of columns) {
            const td = document.createElement('td');
            td.textContent = record[column.key] ?? '';
            tr.appendChild(td);
        }
        tbody.appendChild(tr);
    });
    table.append(thead, tbody);

    const section = document.createElement('section');
    section.className = 'viewer-table-section';
    section.innerHTML = `
        <div class="viewer-table-section__header">
            <h3>Contact QC Checks</h3>
            <span>${records.length} channels</span>
        </div>
    `;
    section.appendChild(table);
    return section;
}

function renderImpedanceAnalysis(payload, table) {
    const { records } = parseCsvObjects(payload.content || '');
    const withBoth = records.filter(row => numberValue(row.pre_z_kohm) !== null && numberValue(row.post_z_kohm) !== null);
    const withPower = records.filter(
        row => numberValue(row.pre_signal_power_uv2) !== null && numberValue(row.post_signal_power_uv2) !== null
    );
    const improved = withBoth.filter(row => Number(row.post_z_kohm) < Number(row.pre_z_kohm)).length;
    const worsened = withBoth.filter(row => Number(row.post_z_kohm) > Number(row.pre_z_kohm)).length;
    const powerLossChannels = withPower.filter(row => Number(row.post_signal_power_uv2) < Number(row.pre_signal_power_uv2)).length;
    const preWarnings = records.filter(row => String(row.pre_warning).toLowerCase() === 'true').length;
    const postWarnings = records.filter(row => String(row.post_warning).toLowerCase() === 'true').length;
    const maxIncrease = withBoth.reduce((best, row) => {
        const delta = numberValue(row.delta_kohm);
        if(delta === null) return best;
        return best === null || delta > best.delta ? { delta, channel: row.channel || '--' } : best;
    }, null);
    const maxPowerLoss = withPower.reduce((best, row) => {
        const loss = numberValue(row.signal_power_loss_percent);
        if(loss === null) return best;
        return best === null || loss > best.loss ? { loss, channel: row.channel || '--' } : best;
    }, null);

    const panel = document.createElement('section');
    panel.className = 'viewer-analysis';
    panel.innerHTML = `
        <div class="viewer-analysis__header">
            <div>
                <p class="viewer-kicker">Impedance Baseline Analysis</p>
                <h2>Pre/Post Contact Drift</h2>
            </div>
            <span class="viewer-analysis__count">${withBoth.length} channels compared</span>
        </div>
        <div class="viewer-analysis-meta">
            <span><strong>Pre recorded</strong>${htmlEscape(firstPresent(records, 'pre_recorded_at'))}</span>
            <span><strong>Post recorded</strong>${htmlEscape(firstPresent(records, 'post_recorded_at'))}</span>
        </div>
        <div class="viewer-analysis-grid">
            <div class="viewer-analysis-card"><span>Mean pre</span><strong>${formatNumber(mean(withBoth.map(row => row.pre_z_kohm)), 2, ' kOhm')}</strong></div>
            <div class="viewer-analysis-card"><span>Mean post</span><strong>${formatNumber(mean(withBoth.map(row => row.post_z_kohm)), 2, ' kOhm')}</strong></div>
            <div class="viewer-analysis-card"><span>Mean change</span><strong>${formatNumber(mean(withBoth.map(row => row.percent_change)), 2, '%')}</strong></div>
            <div class="viewer-analysis-card"><span>Improved / worsened</span><strong>${improved} / ${worsened}</strong></div>
            <div class="viewer-analysis-card"><span>Pre warnings</span><strong>${preWarnings}</strong></div>
            <div class="viewer-analysis-card"><span>Post warnings</span><strong>${postWarnings}</strong></div>
            <div class="viewer-analysis-card"><span>Largest increase</span><strong>${maxIncrease ? `${htmlEscape(maxIncrease.channel)} +${maxIncrease.delta.toFixed(2)} kOhm` : '--'}</strong></div>
            <div class="viewer-analysis-card"><span>Mean signal power loss</span><strong>${formatNumber(mean(withPower.map(row => row.signal_power_loss_percent)), 2, '%')}</strong></div>
            <div class="viewer-analysis-card"><span>Power loss channels</span><strong>${powerLossChannels} / ${withPower.length}</strong></div>
            <div class="viewer-analysis-card"><span>Largest power loss</span><strong>${maxPowerLoss ? `${htmlEscape(maxPowerLoss.channel)} ${maxPowerLoss.loss.toFixed(2)}%` : '--'}</strong></div>
        </div>
    `;
    const wrapper = document.createElement('div');
    wrapper.className = 'viewer-analysis-stack';
    wrapper.append(panel, table, renderImpedanceChecksTable(records));
    contentEl.replaceChildren(wrapper);
}

function renderMeta(payload) {
    const chips = [
        payload.kind ? `Type: ${payload.kind.toUpperCase()}` : null,
        `Size: ${formatBytes(payload.size_bytes)}`,
        `Lines in preview: ${payload.line_count ?? '--'}`,
        payload.encoding ? `Encoding: ${payload.encoding}` : null,
        payload.modified_at ? `Modified: ${new Date(payload.modified_at).toLocaleString('en-GB', { hour12: false })}` : null,
    ].filter(Boolean);
    metaEl.innerHTML = '';
    for(const chip of chips) {
        const el = document.createElement('span');
        el.className = 'viewer-chip';
        el.textContent = chip;
        metaEl.appendChild(el);
    }
}

function renderRaw(content) {
    const pre = document.createElement('pre');
    pre.className = 'viewer-raw';
    pre.textContent = content || '';
    contentEl.replaceChildren(pre);
}

function renderTable(payload) {
    const rows = parseCsv(payload.content || '');
    if(!rows.length) {
        const empty = document.createElement('div');
        empty.className = 'viewer-empty';
        empty.textContent = 'No rows in this CSV preview.';
        contentEl.replaceChildren(empty);
        return;
    }

    const maxRows = 1000;
    if(isImpedanceBaselinePayload(payload)) {
        const { columns, records } = parseCsvObjects(payload.content || '');
        const table = renderImpedanceTable(records, columns, maxRows);
        renderImpedanceAnalysis(payload, table);
        if(records.length > maxRows) {
            setNotice(`Showing first ${maxRows} CSV rows in the table. Switch to Raw to inspect the text preview.`);
        }
        return;
    }

    const table = document.createElement('table');
    table.className = 'viewer-table';
    const thead = document.createElement('thead');
    const tbody = document.createElement('tbody');
    const header = document.createElement('tr');
    const numberHead = document.createElement('th');
    numberHead.textContent = '#';
    header.appendChild(numberHead);
    const columns = rows[0];
    for(const cell of columns) {
        const th = document.createElement('th');
        th.textContent = cell || '--';
        header.appendChild(th);
    }
    thead.appendChild(header);

    rows.slice(1, maxRows + 1).forEach((row, index) => {
        const tr = document.createElement('tr');
        const rowHead = document.createElement('td');
        rowHead.textContent = String(index + 1);
        tr.appendChild(rowHead);
        for(let column = 0; column < columns.length; column += 1) {
            const td = document.createElement('td');
            td.textContent = row[column] ?? '';
            tr.appendChild(td);
        }
        tbody.appendChild(tr);
    });
    table.append(thead, tbody);
    contentEl.replaceChildren(table);
    if(rows.length - 1 > maxRows) {
        setNotice(`Showing first ${maxRows} CSV rows in the table. Switch to Raw to inspect the text preview.`);
    }
}

function renderContent() {
    const payload = state.payload;
    if(!payload) return;
    const canTable = payload.kind === 'csv';
    tableButton.disabled = !canTable;
    if(!canTable && state.mode === 'table') state.mode = 'raw';
    tableButton.classList.toggle('viewer-button--active', state.mode === 'table');
    rawButton.classList.toggle('viewer-button--active', state.mode === 'raw');
    setNotice(payload.truncated ? `Preview is capped at ${formatBytes(payload.max_bytes)}. The original file is ${formatBytes(payload.size_bytes)}.` : '');
    if(canTable && state.mode === 'table') renderTable(payload);
    else renderRaw(payload.content);
}

async function loadPreview() {
    if(!artifactPath) {
        titleEl.textContent = 'No file selected';
        pathEl.textContent = 'Missing path parameter.';
        contentEl.innerHTML = '<div class="viewer-empty">No artifact path was provided.</div>';
        return;
    }
    titleEl.textContent = 'Loading artifact...';
    pathEl.textContent = artifactPath;
    contentEl.innerHTML = '<div class="viewer-empty">Loading preview...</div>';
    try {
        const response = await fetch(`/api/data/preview?path=${encodeURIComponent(artifactPath)}`, { cache: 'no-store' });
        const content = await response.text();
        if(!response.ok) {
            let message = content || `HTTP ${response.status}`;
            try {
                message = JSON.parse(content).error || message;
            } catch {}
            throw new Error(message);
        }
        const header = name => response.headers.get(name);
        const payload = {
            path: artifactPath,
            filename: header('X-EEG-Preview-Filename') || artifactPath.split('/').pop(),
            kind: header('X-EEG-Preview-Kind') || 'text',
            size_bytes: Number(header('X-EEG-Preview-Size-Bytes') || content.length),
            max_bytes: Number(header('X-EEG-Preview-Max-Bytes') || content.length),
            truncated: header('X-EEG-Preview-Truncated') === 'true',
            encoding: header('X-EEG-Preview-Encoding') || 'utf-8',
            line_count: Number(header('X-EEG-Preview-Line-Count') || 0),
            content,
        };
        state.payload = payload;
        titleEl.textContent = payload.filename || 'Data Artifact';
        pathEl.textContent = payload.path || artifactPath;
        renderMeta(payload);
        setMode(payload.kind === 'csv' ? 'table' : 'raw');
    } catch(error) {
        titleEl.textContent = 'Preview unavailable';
        setNotice(error.message);
        contentEl.innerHTML = '<div class="viewer-empty">The file could not be previewed.</div>';
    }
}

tableButton.addEventListener('click', () => setMode('table'));
rawButton.addEventListener('click', () => setMode('raw'));
refreshButton.addEventListener('click', loadPreview);
loadPreview();
