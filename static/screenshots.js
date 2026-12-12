const params = new URLSearchParams(window.location.search);
const hypothesis = params.get('hypothesis') || 'aliasing_nyquist_proof';
const runId = params.get('run_id') || '';

const titleEl = document.getElementById('shotsTitle');
const pathEl = document.getElementById('shotsPath');
const summaryEl = document.getElementById('shotsSummary');
const noticeEl = document.getElementById('shotsNotice');
const filmstripEl = document.getElementById('shotsFilmstrip');
const imageEl = document.getElementById('shotImage');
const emptyEl = document.getElementById('shotEmpty');
const detailEl = document.getElementById('shotDetail');
const prevButton = document.getElementById('prevButton');
const nextButton = document.getElementById('nextButton');
const positionEl = document.getElementById('shotPosition');
const refreshButton = document.getElementById('refreshShotsButton');

const state = { screenshots: [], index: -1 };

function htmlEscape(value) {
    return String(value ?? '').replace(/[&<>"']/g, char => ({
        '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;',
    }[char]));
}

function fmtNumber(value, digits = 2) {
    const num = Number(value);
    return Number.isFinite(num) ? num.toFixed(digits) : '--';
}

function setNotice(message) {
    noticeEl.hidden = !message;
    noticeEl.textContent = message || '';
}

function dotClass(validation) {
    if (!validation) return 'na';
    if (validation.passed) return validation.reason === 'not_applicable' ? 'na' : 'ok';
    return 'bad';
}

function badgeHtml(validation) {
    if (!validation) return '<span class="badge na">n/a</span>';
    if (validation.passed && validation.reason === 'not_applicable') {
        return '<span class="badge na">n/a</span>';
    }
    return validation.passed
        ? '<span class="badge ok">PASS</span>'
        : '<span class="badge bad">FAIL</span>';
}

function labelFor(item) {
    if (item.sequence_index != null) return `#${item.sequence_index} ${item.condition || ''}`;
    return item.label || 'session_start';
}

async function load() {
    setNotice('');
    if (!runId) {
        setNotice('Missing ?run_id= query parameter.');
        filmstripEl.innerHTML = '';
        return;
    }
    pathEl.textContent = `${hypothesis} / ${runId}`;
    titleEl.textContent = 'Headset Screengrabs';
    try {
        const res = await fetch(`/api/data/runs/${encodeURIComponent(hypothesis)}/${encodeURIComponent(runId)}/screenshots`);
        if (!res.ok) {
            const body = await res.json().catch(() => ({}));
            throw new Error(body.error || `HTTP ${res.status}`);
        }
        const data = await res.json();
        state.screenshots = data.screenshots || [];
        renderSummary(data);
        renderFilmstrip();
        if (state.screenshots.length) {
            select(0);
        } else {
            select(-1);
        }
    } catch (err) {
        setNotice(`Failed to load screengrabs: ${err.message}`);
        filmstripEl.innerHTML = '';
        select(-1);
    }
}

function renderSummary(data) {
    const chips = [
        `<span class="summary-chip">Total <strong>${data.count ?? 0}</strong></span>`,
        `<span class="summary-chip">Pass <strong>${data.passed ?? 0}</strong></span>`,
        `<span class="summary-chip">Fail <strong>${data.failed ?? 0}</strong></span>`,
    ];
    summaryEl.innerHTML = chips.join('');
}

function renderFilmstrip() {
    filmstripEl.innerHTML = '';
    state.screenshots.forEach((item, i) => {
        const row = document.createElement('div');
        row.className = 'filmstrip-item';
        row.addEventListener('click', () => select(i));
        const dot = document.createElement('span');
        dot.className = `dot ${dotClass(item.validation)}`;
        const thumb = document.createElement('img');
        thumb.className = 'filmstrip-thumb';
        thumb.alt = '';
        if (item.image_path) {
            thumb.src = `/api/data/image?path=${encodeURIComponent(item.image_path)}`;
            thumb.loading = 'lazy';
        }
        const meta = document.createElement('div');
        meta.className = 'filmstrip-meta';
        const label = document.createElement('span');
        label.className = 'filmstrip-label';
        label.textContent = labelFor(item);
        const sub = document.createElement('span');
        sub.className = 'filmstrip-sub';
        sub.textContent = item.refresh_rate_hz ? `${item.refresh_rate_hz} Hz` : (item.label || '');
        meta.appendChild(label);
        meta.appendChild(sub);
        row.appendChild(dot);
        row.appendChild(thumb);
        row.appendChild(meta);
        filmstripEl.appendChild(row);
    });
}

function select(index) {
    state.index = index;
    const items = filmstripEl.querySelectorAll('.filmstrip-item');
    items.forEach((row, i) => row.classList.toggle('active', i === index));
    if (index < 0 || !state.screenshots.length) {
        imageEl.hidden = true;
        emptyEl.hidden = false;
        emptyEl.textContent = state.screenshots.length ? 'Select a screengrab.' : 'No screengrabs for this run.';
        detailEl.innerHTML = '';
        prevButton.disabled = nextButton.disabled = true;
        positionEl.textContent = `0 / 0`;
        return;
    }
    const item = state.screenshots[index];
    imageEl.hidden = false;
    emptyEl.hidden = true;
    imageEl.src = item.image_path
        ? `/api/data/image?path=${encodeURIComponent(item.image_path)}&t=${Date.now()}`
        : '';
    imageEl.alt = `Screengrab ${labelFor(item)}`;
    prevButton.disabled = index <= 0;
    nextButton.disabled = index >= state.screenshots.length - 1;
    positionEl.textContent = `${index + 1} / ${state.screenshots.length}`;
    renderDetail(item);
}

function renderDetail(item) {
    const v = item.validation || {};
    const meanRgb = Array.isArray(v.mean_rgb) ? v.mean_rgb.map(x => fmtNumber(x, 1)).join(', ') : '--';
    const stdRgb = Array.isArray(v.std_rgb) ? v.std_rgb.map(x => fmtNumber(x, 1)).join(', ') : '--';
    detailEl.innerHTML = `
        <h2>${htmlEscape(labelFor(item))}</h2>
        <div class="detail-row"><span class="detail-key">Validation</span><span class="detail-val">${badgeHtml(v)}</span></div>
        <div class="detail-row"><span class="detail-key">Reason</span><span class="detail-val">${htmlEscape(v.reason || '--')}</span></div>
        <div class="detail-row"><span class="detail-key">Expected</span><span class="detail-val">${htmlEscape(v.expected_state || 'WHITE')} @ ${v.expected_brightness_percent ?? 100}%</span></div>
        <div class="detail-row"><span class="detail-key">Mean RGB</span><span class="detail-val">${meanRgb}</span></div>
        <div class="detail-row"><span class="detail-key">Std RGB</span><span class="detail-val">${stdRgb}</span></div>
        <div class="detail-row"><span class="detail-key">Condition</span><span class="detail-val">${htmlEscape(item.condition || '--')}</span></div>
        <div class="detail-row"><span class="detail-key">Refresh</span><span class="detail-val">${item.refresh_rate_hz ?? '--'} Hz</span></div>
        <div class="detail-row"><span class="detail-key">Seq index</span><span class="detail-val">${item.sequence_index ?? '--'}</span></div>
        <div class="detail-row"><span class="detail-key">LSL ts</span><span class="detail-val">${fmtNumber(item.lsl_timestamp, 3)}</span></div>
        <div class="detail-row"><span class="detail-key">Synthetic</span><span class="detail-val">${item.synthetic ? 'yes' : 'no'}</span></div>
        <div class="detail-row"><span class="detail-key">File</span><span class="detail-val">${htmlEscape(item.filename || '--')}</span></div>
    `;
}

prevButton.addEventListener('click', () => select(state.index - 1));
nextButton.addEventListener('click', () => select(state.index + 1));
refreshButton.addEventListener('click', load);

document.addEventListener('keydown', (event) => {
    if (event.key === 'ArrowLeft') select(state.index - 1);
    if (event.key === 'ArrowRight') select(state.index + 1);
});

load();
