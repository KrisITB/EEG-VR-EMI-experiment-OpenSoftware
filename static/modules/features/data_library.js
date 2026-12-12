function dataPageLog(message, level = 'info') {
    log(message, level, dataLogConsole || logConsole);
}

function dataNumericDetail(value, suffix, transform = current => current) {
    if(value === null || value === undefined || value === '') return null;
    const numeric = Number(value);
    if(!Number.isFinite(numeric)) return null;
    return `${transform(numeric)} ${suffix}`;
}

function dataRunGroups(runs = [], experiments = []) {
    if(experiments.length) return experiments;
    return Object.values(runs.reduce((acc, run) => {
        const key = run.hypothesis_name || 'unknown';
        acc[key] = acc[key] || {
            hypothesis_name: key,
            display_name: key.replace(/_/g, ' '),
            run_count: 0,
            active_run_count: 0,
            inactive_run_count: 0,
            extracted_run_count: 0,
            pending_extraction_count: 0,
            runs: [],
        };
        acc[key].runs.push(run);
        acc[key].run_count += 1;
        if(run.extraction_status?.state === 'extracted') acc[key].extracted_run_count += 1;
        else acc[key].pending_extraction_count += 1;
        return acc;
    }, {}));
}

function formatDataDate(value) {
    if(!value) return '--';
    const date = new Date(value);
    if(Number.isNaN(date.getTime())) return String(value);
    return date.toLocaleString('en-GB', {
        year: 'numeric',
        month: '2-digit',
        day: '2-digit',
        hour: '2-digit',
        minute: '2-digit',
        second: '2-digit',
        hour12: false,
    });
}

function formatBytes(value) {
    const bytes = Number(value);
    if(!Number.isFinite(bytes) || bytes <= 0) return '';
    if(bytes < 1024) return `${bytes} B`;
    if(bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
    return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
}

function sdStatusLabel(status) {
    const labels = {
        missing: 'missing',
        attached: 'attached',
        converted: 'converted',
        marked: 'marked',
        needs_review: 'needs review',
    };
    return labels[status] || status || 'missing';
}

const DATA_ARTIFACT_DESCRIPTIONS = {
    live_eeg: 'Host-side LSL EEG recording captured during the protocol run. This is the required 125 Hz live stream for analysis.',
    markers: 'Host marker log with condition starts, condition stops, stabilization buffers, impedance gates, and run lifecycle events.',
    epoch_map: 'Epoch interval map used to align refresh-rate epochs and stabilization periods during analysis.',
    stimulus_sequence: 'Full backend-owned 96-epoch formal-Run sequence (all 24 four-condition permutations) stored once per acquisition record and referenced by compact LSL markers; the 24-Run experiment contains 2,304 retained epochs.',
    timing_qc: 'Monotonic deadline timing audit with scheduled versus actual interval starts, ends, duration error, and QC alarms.',
    impedance_baselines: 'Pre-flight and post-flight impedance baselines with per-channel delta and percent change.',
    raw_sd: 'Original copied OpenBCI SD-card recording before conversion.',
    sd_csv: 'Parsed SD-card recording converted to CSV at the SD sample rate.',
    marked_sd_csv: 'Converted SD-card CSV with host markers and epoch structure joined for analysis.',
    report: 'Latest analysis report artifact generated for this run.',
};

function artifactRoleDescription(role) {
    return DATA_ARTIFACT_DESCRIPTIONS[role] || 'Run artifact associated with this dataset.';
}

function dataArtifactPath(run = {}, artifact = {}) {
    if(!artifact.path) return '';
    const base = run.relative_path || `${run.hypothesis_name || ''}/${run.run_id || ''}`;
    if(!base || base === '/') return artifact.path;
    return `${String(base).replace(/\\/g, '/').replace(/\/+$/, '')}/${String(artifact.path).replace(/^\/+/, '')}`;
}

function dataArtifactOpenUrl(path) {
    return `/data_viewer.html?path=${encodeURIComponent(path)}`;
}

function artifactTooltip(artifact = {}, run = {}) {
    const state = artifact.present === true ? 'present' : 'missing';
    const parts = [
        `${artifact.label || artifact.role || 'Artifact'}: ${state}`,
        artifactRoleDescription(artifact.role),
        artifact.required ? 'Required for analysis.' : null,
        artifact.sample_rate_hz ? `Sample rate: ${artifact.sample_rate_hz} Hz.` : null,
        artifact.size_bytes ? `Size: ${formatBytes(artifact.size_bytes)}.` : null,
        artifact.path ? `Path: ${dataArtifactPath(run, artifact)}` : 'No file path recorded yet.',
    ].filter(Boolean);
    return parts.join(' ');
}

function renderDataArtifactLegend() {
    const el = document.getElementById('dataArtifactLegend');
    if(!el) return;
    const roles = [
        ['live_eeg', 'Live EEG'],
        ['markers', 'Markers'],
        ['epoch_map', 'Epoch map'],
        ['stimulus_sequence', 'Stimulus sequence'],
        ['timing_qc', 'Timing QC'],
        ['impedance_baselines', 'Impedance pre/post'],
        ['raw_sd', 'Raw SD'],
        ['sd_csv', 'SD CSV'],
        ['marked_sd_csv', 'Marked SD CSV'],
        ['report', 'Report'],
    ];
    el.innerHTML = `
        <div class="data-artifact-legend__status">
            <span><span class="data-artifact-dot data-artifact-dot--present"></span> Present</span>
            <span><span class="data-artifact-dot"></span> Missing</span>
            <span>Click a present tag to open it in the file viewer.</span>
            <span class="data-artifact-legend__hint"><strong>Right-click</strong> a present tag for a menu: <em>Open viewer in new tab</em> or <em>Show in Explorer</em>.</span>
        </div>
        <div class="data-artifact-legend__roles">
            ${roles.map(([role, label]) => `
                <span class="data-artifact-chip data-artifact-chip--legend" title="${escapeHtml(artifactRoleDescription(role))}">
                    <span class="data-artifact-dot data-artifact-dot--present"></span>
                    <span>${escapeHtml(label)}</span>
                </span>
            `).join('')}
        </div>
    `;
}

function ensureDataArtifactMenu() {
    let menu = document.getElementById('dataArtifactContextMenu');
    if(menu) return menu;
    menu = document.createElement('div');
    menu.id = 'dataArtifactContextMenu';
    menu.className = 'data-artifact-menu';
    menu.hidden = true;
    document.body.appendChild(menu);
    return menu;
}

window.hideDataArtifactMenu = function() {
    const menu = document.getElementById('dataArtifactContextMenu');
    if(menu) menu.hidden = true;
}

window.openDataArtifact = function(path) {
    if(!path) return;
    window.open(dataArtifactOpenUrl(path), '_blank', 'noopener');
}

window.revealDataArtifact = async function(path) {
    if(!path) return;
    try {
        const res = await apiPost('/api/data/reveal', { path });
        if(res.error) {
            dataPageLog(`Explorer reveal failed: ${res.error}`, 'error');
            return;
        }
        dataPageLog(`Opened in Explorer: ${res.path || path}`, 'success');
    } catch(err) {
        dataPageLog(`Explorer reveal error: ${err.message}`, 'error');
    } finally {
        window.hideDataArtifactMenu();
    }
}

window.showDataArtifactMenu = function(event, path, label) {
    if(event) {
        event.preventDefault();
        event.stopPropagation();
    }
    if(!path) return false;
    const menu = ensureDataArtifactMenu();
    menu.innerHTML = '';
    const title = document.createElement('div');
    title.className = 'data-artifact-menu__title';
    title.textContent = label || 'Artifact';
    const openButton = document.createElement('button');
    openButton.type = 'button';
    openButton.textContent = 'Open viewer in new tab';
    openButton.addEventListener('click', () => { window.openDataArtifact(path); window.hideDataArtifactMenu(); });
    const revealButton = document.createElement('button');
    revealButton.type = 'button';
    revealButton.textContent = 'Show in Explorer';
    revealButton.addEventListener('click', () => window.revealDataArtifact(path));
    menu.append(title, openButton, revealButton);
    const x = Math.min(event?.clientX || 0, window.innerWidth - 240);
    const y = Math.min(event?.clientY || 0, window.innerHeight - 150);
    menu.style.left = `${Math.max(8, x)}px`;
    menu.style.top = `${Math.max(8, y)}px`;
    menu.hidden = false;
    return false;
}


function artifactChipHtml(artifact = {}, run = {}) {
    const present = artifact.present === true;
    const label = artifact.label || artifact.role || 'Artifact';
    const dataPath = present ? dataArtifactPath(run, artifact) : '';
    const title = artifactTooltip(artifact, run);
    const actionAttrs = dataPath
        ? `onclick="openDataArtifact('${escapeHtml(jsArg(dataPath))}')" oncontextmenu="return showDataArtifactMenu(event, '${escapeHtml(jsArg(dataPath))}', '${escapeHtml(jsArg(label))}')"`
        : 'disabled aria-disabled="true"';
    return `
        <button type="button" class="data-artifact-chip ${present ? 'data-artifact-chip--present' : 'data-artifact-chip--missing'}" title="${escapeHtml(title)}" ${actionAttrs}>
            <span class="data-artifact-dot"></span>
            <span>${escapeHtml(label)}</span>
        </button>
    `;
}

function runCompletionHtml(run = {}) {
    if(run.valid === false) {
        return '<span class="data-run-quality data-run-quality--invalid">INVALID</span>';
    }
    const state = run.extraction_status?.state || 'ready';
    if(run.provenance_format === 'ordinary') {
        const ordinaryLabel = state === 'extracted' ? 'EXTRACTED' : state === 'ready' ? 'READY' : state === 'no_main_qc' ? 'NO MAIN QC' : 'QC REQUIRED';
        return `<span class="data-run-quality data-run-quality--${escapeHtml(state)}">${ordinaryLabel}</span>`;
    }
    const label = state === 'extracted'
        ? 'EXTRACTED'
        : state === 'awaiting_sd' ? 'CORE SEALED' : 'SEALED';
    return `<span class="data-run-quality data-run-quality--${escapeHtml(state)}">${label}</span>`;
}
function analysisReadinessHtml(run = {}) {
    if(run.valid === false) {
        return '<span class="data-readiness" title="Invalid/corrupt current record; scientific actions are blocked.">QUARANTINED</span>';
    }
    const accepted = String(run.status || '').toLowerCase() === 'accepted';
    const analysisAvailable = run.analysis_stage?.available === true;
    if(!accepted || !analysisAvailable) {
        return '<span class="data-readiness" title="Available for provenance inspection only. Scientific analysis authority remains governed by the complete accepted-dataset gate.">INSPECTION ONLY</span>';
    }
    return `
        <span class="data-readiness" title="Scientific analysis and saved-value reporting use explicit ordinary datasets and IDs in the Analysis workspace.">ANALYSIS WORKSPACE</span>
    `;
}
function isCleanlyEndedRun(run = {}) {
    const status = String(run.status || '').toLowerCase();
    const completion = run.run_completion || run.analysis_readiness?.run_completion || {};
    return completion.complete === true || ['ended', 'complete'].includes(status);
}

function dataRunStatusLabel(run = {}) {
    const status = String(run.status || '').toLowerCase();
    if(isCleanlyEndedRun(run)) return 'completed';
    if(status === 'stopped') return 'stopped';
    return run.status || '--';
}

function dataRunStopLabel(run = {}) {
    return isCleanlyEndedRun(run) ? 'Ended' : 'Stopped';
}

function dataRunDurationLabel(run = {}) {
    const started = Date.parse(run.started_at || '');
    const stopped = Date.parse(run.stopped_at || '');
    if(!Number.isFinite(started) || !Number.isFinite(stopped) || stopped < started) return '--';
    const totalSeconds = Math.round((stopped - started) / 1000);
    const hours = Math.floor(totalSeconds / 3600);
    const minutes = Math.floor((totalSeconds % 3600) / 60);
    const seconds = totalSeconds % 60;
    if(hours > 0) return `${hours} h ${minutes} min ${seconds} s`;
    if(minutes > 0) return `${minutes} min ${seconds} s`;
    return `${seconds} s`;
}

// Data Library layout (operator feedback) "Current campaign" (exactly one, the open one) and a
// folded "Archive". Each Run is a foldable row: colour chip, name, slot/attempt, one-line status; the details
// are in a grid inside. Archiving only sets a flag on the campaign (nothing is deleted); delete exists only
// through "Move to Bin" for non-hardware records.
function dataRunCompletionInfo(run = {}) {
    if(run.valid === false) return { tone: 'bad', label: 'INVALID' };
    const state = run.extraction_status?.state || 'ready';
    if(run.provenance_format === 'ordinary') {
        return {
            tone: state === 'extracted' ? 'ok' : state === 'ready' ? 'info' : 'warn',
            label: state === 'extracted' ? 'EXTRACTED' : state === 'ready' ? 'READY' : state === 'no_main_qc' ? 'NO MAIN QC' : 'QC REQUIRED',
        };
    }
    return {
        tone: state === 'extracted' ? 'ok' : 'info',
        label: state === 'extracted' ? 'EXTRACTED' : state === 'awaiting_sd' ? 'CORE SEALED' : 'SEALED',
    };
}

function dataRunSdInfo(run = {}) {
    const sdStatus = run.effective_sd_status || 'missing';
    const backendLabel = typeof run.sd_state_label === 'string' ? run.sd_state_label.trim() : '';
    const label = backendLabel || `SD ${sdStatusLabel(sdStatus)}`;
    let tone = ['marked', 'converted', 'attached'].includes(sdStatus) ? 'ok' : 'warn';
    if(/reject|full|unusable|unreadable/i.test(backendLabel)) tone = 'bad';
    return { tone, label, sdStatus };
}

function dataRunAttemptInCampaign(run = {}) {
    const n = run.attempt_in_campaign;
    const total = run.attempts_in_campaign;
    return Number.isInteger(n) && n >= 1 ? { n, total: Number.isInteger(total) ? total : null } : null;
}

const DATA_ATTEMPT_INFO = "Counts this campaign's attempts at this Run. The folder name on disk (attempt_41) counts every attempt of any campaign.";

function dataRunSlotText(run = {}) {
    const slot = run.slot ?? run.run_number ?? run.slot_number;
    const inCampaign = dataRunAttemptInCampaign(run);
    return [
        slot !== undefined && slot !== null && slot !== '' ? `slot ${slot}` : null,
        inCampaign ? `attempt ${inCampaign.n} in this campaign` : (run.attempt_id || null),
        run.pair_generation != null && run.pair_generation !== '' ? `pair generation ${run.pair_generation}` : null,
    ].filter(Boolean).join(' / ') || '--';
}

function dataRunSlotHtml(run = {}) {
    const info = dataRunAttemptInCampaign(run) ? ` <span class="dl-info" tabindex="0" role="img" aria-label="${escapeHtml(DATA_ATTEMPT_INFO)}" title="${escapeHtml(DATA_ATTEMPT_INFO)}">&#9432;</span>` : '';
    return `${escapeHtml(dataRunSlotText(run))}${info}`;
}

function dataRunFieldHtml(label, valueHtml, title) {
    return `<div class="dl-field"${title ? ` title="${escapeHtml(title)}"` : ''}><span class="dl-field__label">${escapeHtml(label)}:</span> <span class="dl-field__value">${valueHtml}</span></div>`;
}

function dataRunKey(run = {}) {
    return `${run.hypothesis_name || ''}/${run.run_id || ''}/${run.attempt_id || ''}`;
}

// pm115 (d): an attempt that can never be offered a re-record (aborted: no card file was expected).
function dataRunIsAborted(run = {}) {
    return String(run.status || '').toLowerCase() === 'aborted' || /^Aborted\b/.test(String(run.sd_state_label || ''));
}

// pm116: the export selection (select_final_attempts) set this attempt aside; it is kept for the record only.
function dataRunIsSetAside(run = {}) {
    return run.campaign_selection === 'set_aside';
}

function renderDataRun(run = {}, { setAside = false } = {}) {
    const path = run.relative_path || `${run.hypothesis_name}/${run.run_id}`;
    const uploadId = `sdUpload-${run.run_id}`.replace(/[^a-zA-Z0-9_-]/g, '_');
    const extraction = run.extraction_status || {};
    const completeness = extraction.completeness || {};
    const structural = completeness.structural_extractability || {};
    const extractionTitle = extraction.state === 'extracted'
        ? `Extraction ${extraction.extraction_id || ''}; Live ${completeness.live_extracted_epochs ?? '--'}/96; SD ${completeness.sd_extracted_epochs ?? '--'}/96; paired ${completeness.paired_extractable_epochs ?? '--'}/96.`
        : extraction.can_extract === false
            ? (extraction.message || 'This Run is not yet available for extraction.')
            : run.provenance_format === 'historical_sealed'
                ? 'This non-current format is inspection-only and is not current authority.'
                : `Extract explicit ${run.run_id || '--'} / ${run.attempt_id || '--'}.`;
    const extractionControl = extraction.state === 'extracted'
        ? `<span class="data-preprocess-ready-tag" title="${escapeHtml(extractionTitle)}">EXTRACTED</span>`
        : extraction.can_extract === false
            ? `<span class="data-preprocess-ready-tag" title="${escapeHtml(extractionTitle)}">${extraction.state === 'invalid' ? 'INVALID' : extraction.state === 'historical_read_only' ? 'HISTORICAL' : extraction.state === 'qc_required' ? 'QC REQUIRED' : extraction.state === 'no_main_qc' ? 'NO MAIN QC' : 'AWAITING SD'}</span>`
            : `<button class="btn btn--secondary btn--level-tertiary data-preprocess-button" title="${escapeHtml(extractionTitle)}" onclick="extractDataRun('${escapeHtml(jsArg(run.run_id))}','${escapeHtml(jsArg(run.attempt_id))}',this)">EXTRACT</button>`;
    const completion = setAside ? { tone: 'info', label: 'SET ASIDE' } : dataRunCompletionInfo(run);
    const sd = setAside
        ? { tone: 'info', label: 'Kept for the record', sdStatus: 'set-aside' }
        : dataRunSdInfo(run);
    const manualAttach = run.pending_sd === true && !setAside;
    const offerable = run.scientific_purpose === 'TECHNICAL_VALIDATION' && !setAside && !dataRunIsAborted(run);
    const offerKey = run.attempt_key || run.run_id || '';
    const hardware = run.is_hardware_record === true;
    const canMoveToBin = run.can_move_to_bin === true && !hardware;
    const provenanceFields = run.valid === false
        ? dataRunFieldHtml('Invalid/corrupt current record', `${escapeHtml(run.reason_code || 'invalid_current_record')} — ${escapeHtml(run.message || 'Verification failed.')}`)
        : run.provenance_format === 'ordinary'
        ? [
            dataRunFieldHtml('Folder', escapeHtml(run.attempt_id || '--'), 'The attempt folder name on disk. It counts every attempt of any campaign.'),
            run.reversal_pair_id ? dataRunFieldHtml('Reversal pair', escapeHtml(run.reversal_pair_id)) : '',
            run.pair_generation != null ? dataRunFieldHtml('Pair generation', escapeHtml(run.pair_generation)) : '',
            run.reversal_role ? dataRunFieldHtml('Reversal role', escapeHtml(run.reversal_role)) : '',
            dataRunFieldHtml('Raw checksum', escapeHtml(run.raw_checksum_status || '--')),
            dataRunFieldHtml('QC', escapeHtml(run.qc_status || '--')),
        ].join('')
        : [
            dataRunFieldHtml('Folder', escapeHtml(run.attempt_id || '--'), 'The attempt folder name on disk. It counts every attempt of any campaign.'),
            dataRunFieldHtml('Core sealed', `<time datetime="${escapeHtml(run.sealed_at || '')}">${escapeHtml(formatDataDate(run.sealed_at))}</time>`),
            dataRunFieldHtml('Bundle revision', escapeHtml(run.bundle_revision_id || '--')),
            dataRunFieldHtml('Bundle seal', escapeHtml(run.bundle_seal_digest || '--')),
        ].join('');
    const summaryLine = `${dataRunStatusLabel(run)} · started ${formatDataDate(run.started_at)}`;

    return `
        <details class="data-run-row dl-run dl-run--${escapeHtml(sd.tone === 'ok' ? completion.tone : sd.tone)}" data-run-key="${escapeHtml(dataRunKey(run))}" data-dl-run="${escapeHtml(run.run_id || '')}"${hardware ? ' data-hardware-record="true"' : ''}>
            <summary class="dl-run__summary">
                <span class="dl-chip dl-chip--${completion.tone}" title="Overall state of this Run record">${escapeHtml(completion.label)}</span>
                <span class="data-run-id dl-run__name">${escapeHtml(run.run_id || '--')}</span>
                <span class="dl-run__slot muted">${dataRunSlotHtml(run)}</span>
                <span class="dl-run__line">${escapeHtml(summaryLine)}</span>
                <span class="dl-chip dl-chip--${sd.tone} data-sd-status data-sd-status--${escapeHtml(sd.sdStatus)}" title="State of this Run's SD card file">${escapeHtml(sd.label)}</span>
                ${offerable ? `<span class="dl-offer-badge" data-tv-sd-badge="${escapeHtml(offerKey)}" data-tv-sd-campaign="${escapeHtml(run.campaign_id || '')}" hidden>Re-record offered</span>` : ''}
            </summary>
            <div class="dl-run__body">
                <div class="dl-grid">
                    <section class="dl-group">
                        <h5 class="dl-group__title">Run</h5>
                        ${dataRunFieldHtml('Status', escapeHtml(dataRunStatusLabel(run)))}
                        ${dataRunFieldHtml('Started', `<time datetime="${escapeHtml(run.started_at || '')}">${escapeHtml(formatDataDate(run.started_at))}</time>`)}
                        ${dataRunFieldHtml(dataRunStopLabel(run), `<time datetime="${escapeHtml(run.stopped_at || '')}">${escapeHtml(formatDataDate(run.stopped_at))}</time>`)}
                        ${dataRunFieldHtml('Run duration', escapeHtml(dataRunDurationLabel(run)))}
                        ${dataRunFieldHtml('Purpose', escapeHtml(run.scientific_purpose || '--'))}
                        ${setAside ? dataRunFieldHtml('Set aside', escapeHtml(run.set_aside_reason || 'not used by the analysis or the export'), 'This attempt is kept for the record only. The analysis and the export do not use it; the reason says why.') : ''}
                        ${dataRunFieldHtml('Analysis', analysisReadinessHtml(run))}
                    </section>
                    <section class="dl-group">
                        <h5 class="dl-group__title">Identity and provenance</h5>
                        ${provenanceFields}
                    </section>
                    <section class="dl-group">
                        <h5 class="dl-group__title">SD card</h5>
                        ${dataRunFieldHtml('SD state', `<span class="data-sd-status data-sd-status--${escapeHtml(sd.sdStatus)}">${escapeHtml(sd.label)}</span>`)}
                        ${dataRunFieldHtml('Expected card file', escapeHtml(run.expected_card_filename || 'not recorded'), "The file name the board reported for this Run's card recording.")}
                    </section>
                    <section class="dl-group">
                        <h5 class="dl-group__title">Extraction</h5>
                        ${dataRunFieldHtml('Extraction', setAside ? '<span class="data-preprocess-ready-tag">SET ASIDE</span>' : extractionControl)}
                        ${dataRunFieldHtml('Extraction ID', escapeHtml(extraction.extraction_id || '--'))}
                        ${dataRunFieldHtml('Completeness', `Live ${escapeHtml(completeness.live_extracted_epochs ?? '--')}/96; SD ${escapeHtml(completeness.sd_extracted_epochs ?? '--')}/96; paired ${escapeHtml(completeness.paired_extractable_epochs ?? '--')}/96`)}
                        ${dataRunFieldHtml('Structural', `paired ${escapeHtml(structural.paired_extractable ?? '--')}, Live-only ${escapeHtml(structural.live_only_extractable ?? '--')}, SD-only ${escapeHtml(structural.sd_only_extractable ?? '--')}, unavailable ${escapeHtml(structural.not_extractable ?? '--')}`)}
                        ${dataRunFieldHtml('Extraction QC failures', escapeHtml(completeness.extraction_qc_failures ?? '--'))}
                        ${dataRunFieldHtml('Upstream evidence failures', escapeHtml(completeness.upstream_evidence_failures ?? '--'))}
                        ${dataRunFieldHtml('Issues', escapeHtml(completeness.issue_count ?? '--'))}
                    </section>
                    <section class="dl-group dl-group--wide dl-group--actions">
                        <h5 class="dl-group__title">Actions</h5>
                        <div class="dl-actions">
                            <button class="btn btn--secondary btn--level-tertiary data-icon-button data-icon-button--labelled" aria-label="Download run bundle" title="Download run bundle" onclick="downloadDataPath('${escapeHtml(jsArg(path))}')"><span class="data-action-icon" aria-hidden="true">&#x2913;</span><span>Download run bundle</span></button>
                            ${manualAttach ? `
                                <input type="file" id="${escapeHtml(uploadId)}" accept=".txt,.csv" hidden onchange="uploadSdForRun('${escapeHtml(jsArg(run.hypothesis_name))}','${escapeHtml(jsArg(run.run_id))}','${escapeHtml(jsArg(uploadId))}')">
                                <button class="btn btn--secondary btn--level-tertiary" onclick="document.getElementById('${escapeHtml(jsArg(uploadId))}')?.click()">Attach SD file manually</button>
                            ` : ''}
                            ${canMoveToBin ? `
                                <button class="btn btn--danger data-run-trash-button" aria-label="Move test run to Bin" title="Move this pending non-main-experiment Run to Bin" onclick="moveDataRunToBin('${escapeHtml(jsArg(run.hypothesis_name))}','${escapeHtml(jsArg(run.run_id))}')"><span class="data-action-icon" aria-hidden="true">&#x1F5D1;&#xFE0E;</span><span>Move to Bin</span></button>
                            ` : ''}
                            ${hardware ? '<span class="dl-hardware-note muted">Hardware record: kept as evidence (archive only)</span>' : ''}
                        </div>
                        ${tvSdRowSlotHtml(run.run_id, run.campaign_id, offerable, 'panel', run.attempt_key)}
                    </section>
                </div>
            </div>
        </details>
    `;
}

// P22 (g): a display filter only ("this campaign" / "all"); it hides rows, it never moves or deletes anything.
let dataRunsCache = { runs: [], experiments: [] };
let dataRunsCurrentCampaignId = null;
// S4 (pm224): the state of that campaign from GET /api/campaign/status. A finished campaign
// (idle/ended/complete/collection_complete/collection_ended) is never labelled current or ACTIVE.
let dataRunsCurrentCampaignState = null;
const DATA_CAMPAIGN_FINISHED_STATES = ['idle', 'ended', 'complete', 'collection_complete', 'collection_ended'];
function dataCurrentCampaignFinished() {
    return DATA_CAMPAIGN_FINISHED_STATES.includes(String(dataRunsCurrentCampaignState || ''));
}
function dataFinishedCampaignChip() {
    const state = String(dataRunsCurrentCampaignState || '');
    return state === 'complete' || state === 'collection_complete' ? 'COMPLETE' : 'ENDED';
}
let dataCampaignArchive = new Map();   // campaign_id -> {archived_at, archived_by}; from GET /api/data-library/campaign-archive
// pm444 item 6: the purpose of the current campaign (GET /api/campaign/status "purpose").
let dataRunsCurrentCampaignPurpose = null;

// Whether a Run record belongs to the current campaign. A technical-validation campaign stamps its id on
// each Run (campaign_id). A Main collection's status id is its controller session ("main-collection-..."),
// while each Main Run record carries its own marker scope ("single-run-...",
// eeg/protocol_start_service.py _semantic_campaign_scope), so the ids never match: the Main campaign's Runs
// are the MAIN_EXPERIMENT records (Main has one collection per study). Display only.
function dataRunInCurrentCampaign(run = {}) {
    if(!dataRunsCurrentCampaignId) return false;
    if(dataRunsCurrentCampaignPurpose === 'main') return run.scientific_purpose === 'MAIN_EXPERIMENT';
    return run.campaign_id === dataRunsCurrentCampaignId;
}

function dataRunsFilterValue() {
    return document.getElementById('dataRunsCampaignFilter')?.value === 'campaign' ? 'campaign' : 'all';
}

function updateDataRunsFilterNote(shown, total) {
    const note = document.getElementById('dataRunsCampaignFilterNote');
    if(!note) return;
    if(dataRunsFilterValue() !== 'campaign') {
        note.textContent = `Showing all ${total} Run record${total === 1 ? '' : 's'}.`;
    } else if(!dataRunsCurrentCampaignId) {
        note.textContent = 'No campaign is open, so no Run belongs to "this campaign". Choose "All Runs" to see every record.';
    } else {
        note.textContent = `Showing ${shown} of ${total} Run records (campaign ${dataRunsCurrentCampaignId}). Nothing is removed; choose "All Runs" to see the rest.`;
    }
}

function dataCampaignGroups(runs = []) {
    const groups = new Map();
    runs.forEach(run => {
        const id = run.campaign_id || '';
        if(!groups.has(id)) groups.set(id, { campaign_id: id, runs: [] });
        groups.get(id).runs.push(run);
    });
    return [...groups.values()];
}

function dataCampaignIsArchived(group) {
    if(group.campaign_id && dataCampaignArchive.has(group.campaign_id)) return true;
    return group.runs.length > 0 && group.runs.every(run => run.archived === true);
}

function dataCampaignTitle(group) {
    return group.campaign_id ? `Campaign ${String(group.campaign_id).slice(0, 8)}` : 'Records without a campaign';
}

function dataCampaignHeaderHtml(group, { current = false, archived = false } = {}) {
    const hardware = group.runs.some(run => run.is_hardware_record === true);
    const hypotheses = [...new Set(group.runs.map(run => run.hypothesis_name).filter(Boolean))];
    const record = group.campaign_id ? dataCampaignArchive.get(group.campaign_id) : null;
    const canArchive = Boolean(group.campaign_id) && !current;
    return `
        <div class="dl-campaign__head">
            <div class="dl-campaign__title">${escapeHtml(dataCampaignTitle(group))}${current ? (dataCurrentCampaignFinished() ? ` <span class="dl-chip dl-chip--info">${dataFinishedCampaignChip()}</span>` : ' <span class="dl-chip dl-chip--ok">ACTIVE</span>') : ''}${archived ? ' <span class="dl-chip dl-chip--info">ARCHIVED</span>' : ''}${hardware ? ' <span class="dl-chip dl-chip--info" title="Real-hardware recording">HARDWARE</span>' : ''}</div>
            <div class="dl-campaign__meta muted">${group.runs.length} Run record${group.runs.length === 1 ? '' : 's'}${record?.archived_at ? ` | archived ${escapeHtml(formatDataDate(record.archived_at))}${record.archived_by ? ` by ${escapeHtml(record.archived_by)}` : ''}` : ''}${hardware ? ' | Hardware record: kept as evidence (archive only)' : ''}</div>
            <div class="dl-campaign__actions">
                ${hypotheses.map(name => `<button class="btn btn--secondary btn--level-tertiary data-icon-button data-icon-button--header data-icon-button--labelled" aria-label="Download protocol bundle" title="Download protocol bundle" onclick="downloadDataPath('${escapeHtml(jsArg(name))}')"><span class="data-action-icon" aria-hidden="true">&#x2913;</span><span>Download protocol bundle</span></button>`).join('')}
                ${canArchive && !archived ? `<button class="btn btn--secondary btn--level-tertiary" type="button" data-dl-archive-campaign="${escapeHtml(group.campaign_id)}" data-dl-archive-value="true" title="Moves this campaign to the Archive at the bottom of the page. Nothing is deleted.">Archive</button>` : ''}
                ${canArchive && archived ? `<button class="btn btn--secondary btn--level-tertiary" type="button" data-dl-archive-campaign="${escapeHtml(group.campaign_id)}" data-dl-archive-value="false" title="Moves this campaign back to Records. Nothing is deleted.">Move back to Records</button>` : ''}
            </div>
        </div>
    `;
}

// pm116: the campaign's main list shows only the attempts the export selection takes; the attempts it set
// aside (a pair restart or re-record, an aborted attempt) are kept, folded, for the record.
function dataCampaignRunsHtml(group, openSetAside = new Set()) {
    const main = group.runs.filter(run => !dataRunIsSetAside(run));
    const aside = group.runs.filter(dataRunIsSetAside);
    const key = escapeHtml(group.campaign_id || '');
    const asideHtml = aside.length ? `
        <details class="dl-set-aside" data-dl-set-aside="${key}"${openSetAside.has(group.campaign_id || '') ? ' open' : ''}>
            <summary class="dl-set-aside__summary">Set aside (kept for the record) <span class="muted">(${aside.length})</span></summary>
            <p class="muted">The analysis and the export do not use these attempts; each one says why. Nothing is deleted.</p>
            <div class="dl-runs">${aside.map(run => renderDataRun(run, { setAside: true })).join('')}</div>
        </details>` : '';
    return `<div class="dl-runs">${main.map(run => renderDataRun(run)).join('')}</div>${asideHtml}`;
}

// Legacy rows: a record with no purpose and no campaign id cannot be read as part of any campaign.
function dataRunIsLegacy(run = {}) {
    return !run.campaign_id && !run.scientific_purpose;
}

// An attempt of a reversal pair whose pair generation is older than another attempt of the same pair in the
// same campaign was replaced by a re-record of the pair: it is kept for the record, not used, and is shown as
// SET ASIDE (never READY) with the generation. Display only: it reads the registry's own pair_generation,
// reversal_pair_id and campaign_id fields the route already carries, and never overrides a mark the server
// already made (campaign_selection).
function markSupersededGenerations(rows = []) {
    const newest = new Map();
    const keyOf = run => (run.campaign_id && run.reversal_pair_id ? `${run.campaign_id}|${run.reversal_pair_id}` : null);
    for(const run of rows) {
        const key = keyOf(run);
        const generation = Number(run.pair_generation);
        if(key && Number.isInteger(generation)) newest.set(key, Math.max(newest.get(key) ?? 0, generation));
    }
    for(const run of rows) {
        const key = keyOf(run);
        const generation = Number(run.pair_generation);
        if(!key || !Number.isInteger(generation) || run.campaign_selection) continue;
        const latest = newest.get(key);
        if(generation < latest) {
            run.campaign_selection = 'set_aside';
            run.set_aside_reason = `Set aside: pair re-recorded. This attempt is generation ${generation} of its pair; generation ${latest} replaced it.`;
        }
    }
    return rows;
}

function renderDataRuns(allRuns = [], allExperiments = []) {
    const listEl = document.getElementById('dataRunsList');
    const archiveEl = document.getElementById('dataArchiveList');
    if(!listEl) return;
    markSupersededGenerations(allRuns);
    dataRunsCache = { runs: allRuns, experiments: allExperiments };
    const narrow = dataRunsFilterValue() === 'campaign';
    const keep = run => !narrow || dataRunInCurrentCampaign(run);
    const runs = allRuns.filter(keep);
    updateDataRunsFilterNote(runs.length, allRuns.length);
    if(!runs.length) {
        listEl.innerHTML = narrow && allRuns.length
            ? '<div class="data-empty-state">No Run of this campaign is recorded yet. Choose "All Runs" to see every record.</div>'
            : '<div class="data-empty-state">No protocol run folders found.</div>';
        if(archiveEl) archiveEl.innerHTML = '';
        return;
    }
    // keep what the operator had unfolded across a refresh
    const scope = [listEl, archiveEl].filter(Boolean);
    const queryAll = selector => scope.flatMap(node => [...node.querySelectorAll(selector)]);
    const openRuns = new Set(queryAll('details.dl-run[open]').map(node => node.dataset.runKey));
    const openCampaigns = new Set(queryAll('details.dl-campaign[open]').map(node => node.dataset.campaignKey));
    const openLegacy = queryAll('details.dl-legacy[open]').length > 0;
    const openSetAside = new Set(queryAll('details.dl-set-aside[open]').map(node => node.dataset.dlSetAside));
    const archiveWasOpen = archiveEl?.querySelector('details.dl-archive')?.open === true;

    const legacyRuns = runs.filter(dataRunIsLegacy);
    const campaignRuns = runs.filter(run => !dataRunIsLegacy(run));
    const currentRuns = campaignRuns.filter(dataRunInCurrentCampaign);
    const currentGroup = currentRuns.length ? { campaign_id: dataRunsCurrentCampaignId, runs: currentRuns } : null;
    const earlier = dataCampaignGroups(campaignRuns.filter(run => !dataRunInCurrentCampaign(run)));
    const records = earlier.filter(group => !dataCampaignIsArchived(group));
    const archived = earlier.filter(group => dataCampaignIsArchived(group));
    const plural = (n, word) => `${n} ${word}${n === 1 ? '' : 's'}`;

    const finished = dataCurrentCampaignFinished();
    const currentTitle = finished ? 'Last campaign (finished)' : 'Current campaign';
    const currentHtml = `
        <section class="dl-section dl-section--current" data-dl-section="current" aria-label="${currentTitle}">
            <h3 class="dl-section__title">${currentTitle}</h3>
            ${currentGroup
                ? `<div class="dl-campaign dl-campaign--current">${dataCampaignHeaderHtml(currentGroup, { current: true })}${dataCampaignRunsHtml(currentGroup, openSetAside)}</div>`
                : (dataRunsCurrentCampaignId
                    ? (finished
                        ? `<p class="muted dl-empty">The last campaign (${escapeHtml(String(dataRunsCurrentCampaignId).slice(0, 8))}, finished) has no Run record.</p>`
                        : `<p class="muted dl-empty">The open campaign (${escapeHtml(String(dataRunsCurrentCampaignId).slice(0, 8))}) has no Run record yet.</p>`)
                    : '<p class="muted dl-empty">No active campaign. Earlier campaigns are under Records and Archive below.</p>')}
        </section>`;

    const campaignDetails = (group, isArchived) => `
        <details class="dl-campaign dl-campaign--earlier" data-campaign-key="${escapeHtml(group.campaign_id)}"${openCampaigns.has(group.campaign_id) ? ' open' : ''}>
            <summary class="dl-campaign__summary">${dataCampaignHeaderHtml(group, { archived: isArchived })}</summary>
            ${dataCampaignRunsHtml(group, openSetAside)}
        </details>`;
    const archivableCount = records.filter(group => group.campaign_id).length;
    const legacyHtml = legacyRuns.length ? `
        <details class="dl-campaign dl-legacy" data-dl-legacy="true"${openLegacy ? ' open' : ''}>
            <summary class="dl-campaign__summary"><div class="dl-campaign__head"><div class="dl-campaign__title">Unreadable legacy records (${legacyRuns.length})</div><div class="dl-campaign__meta muted">Old records with no purpose and no campaign. Kept as they are; nothing is deleted.</div></div></summary>
            ${dataCampaignRunsHtml({ runs: legacyRuns })}
        </details>` : '';
    const recordsHtml = `
        <section class="dl-section dl-section--records" data-dl-section="records" aria-label="Records">
            <h3 class="dl-section__title">Records <span class="muted">(${plural(records.length, 'earlier campaign')}, not archived)</span></h3>
            ${archivableCount ? `
                <div class="dl-archive__toolbar">
                    <span class="muted">Archiving only moves a campaign to the Archive at the bottom of the page; nothing is deleted.</span>
                    <button class="btn btn--secondary btn--level-tertiary" type="button" data-dl-archive-all="true">Archive all ${plural(archivableCount, 'earlier campaign')}</button>
                </div>` : ''}
            ${records.length ? records.map(group => campaignDetails(group, false)).join('') : '<p class="muted dl-empty">No earlier campaigns in Records.</p>'}
            ${legacyHtml}
        </section>`;
    const archiveHtml = `
        <details class="dl-section dl-archive" data-dl-section="archive"${archiveWasOpen ? ' open' : ''}>
            <summary class="dl-section__title dl-archive__summary">Archive <span class="muted">(${plural(archived.length, 'campaign')}, ${plural(archived.reduce((n, group) => n + group.runs.length, 0), 'Run record')})</span></summary>
            <div class="dl-archive__body">
                <p class="muted dl-empty">Old campaigns you moved out of Records. Nothing here is deleted.</p>
                ${archived.map(group => campaignDetails(group, true)).join('')}
            </div>
        </details>`;
    listEl.innerHTML = currentHtml + recordsHtml + (archiveEl ? '' : archiveHtml);
    if(archiveEl) archiveEl.innerHTML = archiveHtml;
    queryAll('details.dl-run').forEach(node => { if(openRuns.has(node.dataset.runKey)) node.open = true; });
    applyTvSdRowActions();
}

async function setDataCampaignArchived(campaignIds, archived) {
    const ids = [].concat(campaignIds).filter(Boolean);
    if(!ids.length) return;
    const count = ids.length;
    const verb = archived ? 'Archive' : 'Move back to Records:';
    if(!window.confirm(`${verb} ${count} campaign${count === 1 ? '' : 's'}? ${archived ? 'They move to the Archive at the bottom of the page. Nothing is deleted.' : 'They move back to Records.'}`)) return;
    const name = (window.prompt('Your name (recorded with this change):', dataArchiveOperatorName) || '').trim();
    if(!name) { dataPageLog('Archive change cancelled: a name is needed.', 'warning'); return; }
    dataArchiveOperatorName = name;
    try {
        for(const id of ids) {
            const res = await apiPost('/api/data-library/campaign-archive', { campaign_id: id, archived_by: name, archived });
            if(res && res.error) throw new Error(res.error);
        }
        dataPageLog(`${archived ? 'Archived' : 'Restored'} ${count} campaign${count === 1 ? '' : 's'}.`, 'success');
    } catch(err) {
        dataPageLog(`Archive change failed: ${err.message}`, 'error');
    }
    await refreshDataManagement();
}
let dataArchiveOperatorName = '';

function renderDataBin(items = []) {
    const listEl = document.getElementById('dataBinList');
    if(!listEl) return;
    if(!items.length) {
        listEl.innerHTML = '<div class="data-empty-state">Bin is empty.</div>';
        return;
    }
    const removableCount = items.filter(item => item.can_delete_permanently === true).length;
    const toolbar = `
        <div class="data-bin-toolbar">
            <span>${items.length} removed dataset${items.length === 1 ? '' : 's'}; ${removableCount} eligible for permanent deletion.</span>
            ${removableCount ? `<button class="btn btn--danger" onclick="permanentlyDeleteAllDataRuns(${removableCount})">Delete all removable</button>` : ''}
        </div>
    `;
    listEl.innerHTML = toolbar + items.map(item => {
        const sdStatus = item.effective_sd_status || 'missing';
        return `
            <article class="data-bin-row">
                <div class="data-bin-main">
                    <div>
                        <div class="data-run-id">${escapeHtml(item.run_id || item.trash_id || '--')}</div>
                        <div class="data-run-meta">
                            <span>${escapeHtml(item.scientific_purpose || item.source_hypothesis_name || '--')}</span>
                            <span>Started ${escapeHtml(formatDataDate(item.started_at))}</span>
                            <span>Moved ${escapeHtml(formatDataDate(item.deleted_at))}</span>
                        </div>
                    </div>
                    <span class="data-sd-status data-sd-status--${escapeHtml(sdStatus)}">SD ${escapeHtml(sdStatusLabel(sdStatus))}</span>
                </div>
                <div class="data-bin-actions">
                    <button class="btn btn--secondary btn--level-tertiary" onclick="restoreDataRunFromBin('${escapeHtml(jsArg(item.hypothesis_name))}','${escapeHtml(jsArg(item.trash_id))}')">Restore</button>
                    ${item.can_delete_permanently === true ? `
                        <button class="btn btn--danger" aria-label="Delete test run permanently" title="Permanently delete this non-main-experiment Run" onclick="permanentlyDeleteDataRun('${escapeHtml(jsArg(item.hypothesis_name))}','${escapeHtml(jsArg(item.trash_id))}','${escapeHtml(jsArg(item.run_id || item.trash_id))}')"><span class="data-action-icon" aria-hidden="true">&#x1F5D1;&#xFE0E;</span><span>Delete permanently</span></button>
                    ` : ''}
                </div>
            </article>
        `;
    }).join('');
}

function dropzoneIdentifiedRunId(file = {}) {
    return file.selected_run_id || file.run_signature_match?.canonical_run_id || '';
}

// P22 (b): the attach step's own reason, in plain words (never the signature matcher's reason).
function dropzoneAttachFailureText(file = {}) {
    const detail = String(file.attach_status?.reason || file.attach_status?.message || '').trim();
    if(/already has an imported original SD file/i.test(detail)) {
        return 'This Run already has its SD file; nothing was changed.';
    }
    if(/final attempt disposition/i.test(detail)) {
        return 'This Run attempt is closed (aborted, excluded or accepted), so it cannot take a card file; nothing was changed.';
    }
    const plainDetail = detail.replace(/^[A-Za-z]+(Error|Exception):\s*/, '');
    return `The file could not be attached and stays in the drop zone.${plainDetail ? ` Detail: ${plainDetail}` : ''}`;
}

function dropzoneCampaignStateUnknown(file = {}) {
    return ((file && file.campaign_closure) || {}).reason_code === 'campaign_state_unknown';
}

function dropzoneReviewLabel(action, signature = {}, file = {}) {
    if(action === 'attached') {
        const runId = dropzoneIdentifiedRunId(file) || signature.canonical_run_id || '';
        return runId ? `Attached to ${runId}` : 'Attached';
    }
    if(action === 'attach_failed') return 'Not attached';
    if(action === 'matched') return 'Matched';
    if(action === 'duplicate') return 'Exact duplicate';
    // -11-16 (STRICT) the campaign's ended/not-ended state cannot be read -> not attached.
    if(action === 'ended_campaign' && dropzoneCampaignStateUnknown(file)) return 'Campaign state unknown — not attached';
    if(action === 'ended_campaign') return 'Ended campaign — not attached';
    if(signature.state === 'corrupt_signature' || action === 'unreadable_signature') return 'Unreadable signature — not attached';
    if(signature.state === 'matched_incomplete') return 'Identified — incomplete evidence';
    if(signature.state === 'ambiguous' || action === 'ambiguous') return 'Ambiguous — not attached';
    if(['no_confident_match', 'unmatched'].includes(action)) return 'No safe automatic match';
    if(action === 'unsupported') return 'Unsupported file';
    return action || 'Checked';
}

function renderDropzoneReview(res = {}) {
    const el = document.getElementById('sdDropzoneStatus');
    if(!el) return;
    // Review F7: the same result also arrives over the WebSocket (eeg_stream.js, sd_dropzone),
    // possibly after the HTTP answer drew the S3 "Finished (N s)" line: redraw the review but keep
    // that line. A new scan or upload replaces the whole status with its own progress first.
    const keptFinished = typeof el.querySelector === 'function' ? el.querySelector('.dl-scan-finished') : null;
    renderDropzoneReviewBody(el, res);
    if(keptFinished && typeof el.prepend === 'function' && !el.querySelector('.dl-scan-finished')) el.prepend(keptFinished);
}

function renderDropzoneReviewBody(el, res = {}) {
    const files = res.files || [];
    if(!files.length) {
        lastDropzoneFileCount = 0;
        el.innerHTML = `
            <div class="dropzone-review__state dropzone-review__state--clean">
                <strong>No SD files waiting</strong>
                <span>Copy OpenBCI SD files into <code>data/sd_dropzone/</code>, or choose a file here when you already have it on this machine.</span>
            </div>
        `;
        return;
    }

    const rows = files.map(file => {
        const action = file.action || 'checked';
        const signature = file.run_signature_match || {};
        const identifiedRunId = signature.canonical_run_id || '';
        // P22 (a)/(b): a file that is attached, or whose attach was refused, offers no attach button.
        const attachableSignature = !['duplicate', 'attached', 'attach_failed', 'ended_campaign'].includes(action)
            && ['matched_complete', 'matched_incomplete'].includes(signature.state)
            && identifiedRunId;
        const incomplete = signature.state === 'matched_incomplete';
        const attachedRunId = dropzoneIdentifiedRunId(file);
        const reason = action === 'attach_failed'
            ? dropzoneAttachFailureText(file)
            : action === 'attached'
                ? `The card file matched ${attachedRunId || 'its Run'} and was attached to it.`
                : file.reason || signature.reason || 'No unique Run signature was found.';
        const retainedDuplicate = file.duplicate_of || '';
        const nextStep = action === 'attached'
            ? 'Nothing to do. The Run has its copy; the original was moved to the drop zone\'s _attached folder.'
            : action === 'attach_failed'
            ? 'The file stays in the drop zone. Check the Run list below; if the Run already has its card file, this copy is not needed.'
            : action === 'duplicate'
            ? `Clear this extra copy; ${retainedDuplicate || 'the retained original'} will not be deleted.`
            : action === 'ended_campaign' && dropzoneCampaignStateUnknown(file)
            ? 'The campaign\'s state cannot be read, so the file is not attached; it stays in the drop zone untouched.'
            : action === 'ended_campaign'
            ? 'Nothing to do. The campaign has ended, so the file is not attached; it stays in the drop zone untouched.'
            : incomplete
                ? `The run-start identifies ${identifiedRunId}. Attach only as incomplete diagnostic evidence; it will remain invalid for confirmatory inference.`
                : attachableSignature
                    ? `Review the identified Run, then attach the existing file without uploading another copy.`
                    : signature.state === 'ambiguous' || action === 'ambiguous'
                        ? 'Leave the file unattached until one Run can be identified uniquely.'
                        : 'Keep the file in the dropzone and inspect its marker signature; automatic attachment remains blocked.';
        const measurements = [
            dataNumericDetail(file.sample_rate_hz, 'Hz'),
            dataNumericDetail(file.duration_s, 's', value => Math.round(value)),
        ].filter(Boolean).join(' | ');
        return `
            <div class="dropzone-file dropzone-file--${escapeHtml(action)}">
                <div class="dropzone-file__identity">
                    <span>${escapeHtml(file.filename || '--')}</span>
                    <strong>${escapeHtml(dropzoneReviewLabel(action, signature, file))}</strong>
                    ${measurements ? `<small>${escapeHtml(measurements)}</small>` : ''}
                </div>
                <div class="dropzone-file__review">
                    <small><strong>Why:</strong> ${escapeHtml(reason)}</small>
                    <small><strong>Next:</strong> ${escapeHtml(nextStep)}</small>
                </div>
                <div class="dropzone-file__actions">
                    ${attachableSignature ? `
                        <button class="btn btn--secondary btn--level-tertiary" onclick="attachIdentifiedDropzoneFile('${escapeHtml(jsArg(file.filename))}','${escapeHtml(jsArg(identifiedRunId))}','${escapeHtml(jsArg(signature.state))}',this)">
                            ${incomplete ? 'Attach as incomplete diagnostic evidence' : 'Attach identified file'}
                        </button>
                    ` : ''}
                    ${action === 'duplicate' && retainedDuplicate ? `
                        <button class="btn btn--danger" onclick="clearExactDropzoneDuplicate('${escapeHtml(jsArg(file.filename))}','${escapeHtml(jsArg(retainedDuplicate))}',this)">Clear duplicate</button>
                    ` : ''}
                    ${tvSdRowSlotHtml(attachedRunId, signature.campaign_id, !['attached', 'duplicate'].includes(action) && Boolean(attachedRunId), undefined, signature.attempt_key)}
                </div>
                <div class="dropzone-file__feedback" aria-live="polite"></div>
            </div>
        `;
    }).join('');
    el.innerHTML = `
        <div class="dropzone-review__summary">
            <strong>SD dropzone checked</strong>
            <span>${files.length} file${files.length === 1 ? '' : 's'} found${res.uploaded_file ? ` after choosing ${escapeHtml(res.uploaded_file)}` : ''}.</span>
        </div>
        <div class="dropzone-file-list">${rows}</div>
    `;
    lastDropzoneFileCount = files.length;
    applyTvSdRowActions();
}

window.attachIdentifiedDropzoneFile = async function(filename, runId, signatureState, control) {
    const incomplete = signatureState === 'matched_incomplete';
    const warning = incomplete
        ? `The SD run-start signature identifies ${runId}, but its run-end signature is missing. Attach ${filename} as explicitly incomplete diagnostic evidence? It will remain scientifically invalid and cannot support confirmatory inference.`
        : `Attach ${filename} to ${runId} and create its sealed diagnostic bundle?`;
    if(!window.confirm(warning)) return;
    const originalText = control?.textContent || 'Attach identified file';
    if(control) {
        control.disabled = true;
        control.textContent = 'Attaching...';
    }
    dataPageLog(`Attaching existing dropzone file ${filename} to ${runId} (${signatureState})...`, 'info');
    try {
        const res = await apiPost('/api/data/sd_dropzone/attach-identified', {
            filename,
            run_id: runId,
            operator_identity: 'dashboard-explicit-identified-attachment',
            confirmation: true,
        });
        if(res.error) throw new Error(res.error);
        renderDropzoneReview(res);
        dataPageLog(`Created sealed diagnostic bundle for ${runId}; source file archived from the dropzone.`, 'success');
        await refreshDataManagement();
        await refreshAnalysisRuns();
    } catch(err) {
        const guidance = err.message.includes('Phase 6B or screenshot evidence')
            ? 'The sealed Run is missing its Quest refresh-rate evidence. The SD file was preserved and the Run is still awaiting its SD file; restart the software and try again so it can be catalogued as incomplete diagnostic evidence.'
            : `The SD file was preserved and nothing was attached. ${err.message}`;
        const feedback = control?.closest('.dropzone-file')?.querySelector('.dropzone-file__feedback');
        if(feedback) {
            feedback.textContent = guidance;
            feedback.className = 'dropzone-file__feedback dropzone-file__feedback--error';
        }
        dataPageLog(`Identified SD attachment failed: ${guidance}`, 'error');
    } finally {
        if(control?.isConnected) {
            control.disabled = false;
            control.textContent = originalText;
        }
    }
}

window.clearExactDropzoneDuplicate = async function(filename, retainedFilename, control) {
    if(!filename || !retainedFilename) return;
    if(!window.confirm(`Delete only duplicate ${filename}? ${retainedFilename} will be retained unchanged.`)) return;
    const originalText = control?.textContent || 'Clear duplicate';
    if(control) {
        control.disabled = true;
        control.textContent = 'Verifying exact copy...';
    }
    try {
        const endpoint = `/api/data/sd_dropzone/duplicates/${encodeURIComponent(filename)}?duplicate_of=${encodeURIComponent(retainedFilename)}`;
        const res = await apiDelete(endpoint);
        if(res.error) throw new Error(res.error);
        renderDropzoneReview(res);
        dataPageLog(`Deleted exact duplicate ${filename}; retained ${retainedFilename}.`, 'success');
    } catch(err) {
        const feedback = control?.closest('.dropzone-file')?.querySelector('.dropzone-file__feedback');
        if(feedback) {
            feedback.textContent = `Duplicate was not deleted: ${err.message}`;
            feedback.className = 'dropzone-file__feedback dropzone-file__feedback--error';
        }
        dataPageLog(`Duplicate cleanup failed: ${err.message}`, 'error');
    } finally {
        if(control?.isConnected) {
            control.disabled = false;
            control.textContent = originalText;
        }
    }
}

// Idle-polling gate: the server pushes "something changed" events all the time
// (every protocol status). Re-reading the whole library and the report for each
// one is heavy and pointless while nobody can see the Run library / Analysis
// page, so the refresh is deferred (not lost): it runs once when the tab or the
// page becomes visible again.
let dataLibraryRefreshDeferred = false;
function dataLibraryPagesVisible() {
    if(document.hidden) return false;
    return ['view-data-management', 'view-analysis'].some(id =>
        document.getElementById(id)?.classList.contains('active') === true);
}
function flushDeferredDataLibraryRefresh() {
    if(dataLibraryRefreshDeferred && dataLibraryPagesVisible()) {
        dataLibraryRefreshDeferred = false;
        scheduleDataLibraryRefresh();
    }
}
document.addEventListener('visibilitychange', flushDeferredDataLibraryRefresh);
['view-data-management', 'view-analysis'].forEach(id => {
    const el = document.getElementById(id);
    if(el && typeof MutationObserver === 'function') {
        new MutationObserver(flushDeferredDataLibraryRefresh).observe(el, { attributes: true, attributeFilter: ['class'] });
    }
});

function scheduleDataLibraryRefresh() {
    if(!dataLibraryPagesVisible()) {
        dataLibraryRefreshDeferred = true;
        return;
    }
    if(dataLibraryRefreshTimer) clearTimeout(dataLibraryRefreshTimer);
    dataLibraryRefreshTimer = setTimeout(async () => {
        dataLibraryRefreshTimer = null;
        await refreshDataManagement();
        await refreshAnalysisRuns();
        await window.refreshAnalysisResults();
    }, 150);
}

// the technical-validation "SD file missing or unusable" button. The server decides everything
// (which Runs are offered, the rules, the guard); this only shows its answer and sends the one request.
const TV_SD_ERROR_TEXT = {
    analysis_already_started: 'The analysis has already started, so no pair can be recorded again.',
    pair_already_queued: 'This pair is already waiting to be recorded again. Resume the campaign.',
    pair_in_flight: 'Another pair is being recorded right now. Let that pair finish, then press the button.',
    boundary_contact_blocked: 'A contact scan has failed and is not resolved yet. Resolve it first (repeat the pair or re-gel and scan), then press the button.',
    campaign_not_reopenable: 'This campaign has been ended, so a pair can no longer be recorded again in it.',
    campaign_running: 'A Run is being recorded right now. Press the button after it ends.',
    collection_in_progress: 'A Run is being recorded right now. Press the button after it ends.',
    campaign_slot_not_recorded: 'That Run has not been recorded in this campaign.',
    file_now_imports: 'The card file for this Run can be imported now. Press Scan SD dropzone instead.',
    file_links_within_tolerance: 'The card file for this Run links within the allowed marker-loss tolerance (at most 3 onsets lost). Press Scan SD dropzone to link it instead.',
    sd_button_not_offered: 'The button is not offered for this Run any more. The list has been refreshed.',
    not_a_technical_validation_run: 'This button is only for technical-validation Runs.',
    run_not_found: 'That Run was not found. The list has been refreshed.',
    reason_required: 'Enter a reason first.',
    operator_required: 'Enter your name first.',
    unknown_reason_code: 'Choose what is wrong with the file.',
    sd_rerecord_blocked: 'The pair could not be recorded again. Nothing was changed.',
};
const TV_SD_COST_TEXT = 'You will need to run the pre-run checks again, repeat the contact check (about 6 minutes) and confirm the headset placement again before they can be recorded.';
let tvSdCampaignState = null;
// Review of 87c75937 (4): the last Scan's result could not be stored, so the offers shown are from an older Scan.
let tvSdLastScanSaveFailed = false;
const TV_SD_SAVE_FAILED_TEXT = 'The last Scan could not be saved; offers may be out of date. Press Scan SD dropzone again.';

function tvSdWhenText() {
    // The server's campaign state decides: a paused (open) campaign records the pair next; a finished one is reopened paused, also for an immediate Re-arm.
    return tvSdCampaignState === 'complete'
        ? 'The campaign is finished and will be reopened, so this pair is recorded after you Resume.'
        : 'The campaign is open and paused, so this pair is recorded next after you run the pre-run checks and press Resume.';
}

// the server's plain reason when the campaign refuses every press (offer_closed). Its own message
// is shown; when it is empty or reads like a code, the plain text for its reason code is shown instead.
const TV_SD_CLOSED_LEAD = 'Recording a pair again is not offered now.';
function tvSdClosedText(closed) {
    if(!closed) return '';
    const message = String(closed.message || '').trim();
    const plain = message && !/_/.test(message)
        ? message
        : (TV_SD_ERROR_TEXT[closed.reason_code] || 'The campaign does not accept it at the moment.');
    return `${TV_SD_CLOSED_LEAD} ${plain}`;
}

// pm224: technical-validation mode as the server said it (pre_run_shared_state.js); false only when
// the server said tv_mode: false. Absent (older server, stand-in): today's behaviour.
function dataTvModeOff() {
    const shared = window.PreRunSharedState;
    return Boolean(shared && typeof shared.tvModeOff === 'function' && shared.tvModeOff());
}

function renderTvSdClosed(status) {
    const note = document.getElementById('tvSdRerecordClosed');
    if(!note) return;
    // pm224: with TV mode off and no technical-validation record offered, the TV block says nothing.
    const text = status && !(status.offered || []).length && !dataTvModeOff() ? tvSdClosedText(status.offer_closed) : '';
    note.textContent = text;
    note.hidden = !text;
}

// pm115 (e): the offer is the stored result of the last Scan; say when that was, and when the drop zone has
// changed since (a new Scan is needed). Before any Scan the drop-zone status already says "Not scanned yet".
function renderTvSdScanAsOf(scan) {
    const note = document.getElementById('tvSdScanAsOf');
    if(!note) return;
    const failed = tvSdLastScanSaveFailed ? ` ${TV_SD_SAVE_FAILED_TEXT}` : '';
    if(!scan || !scan.scanned_at) { note.textContent = failed.trim(); note.hidden = !failed; return; }
    const when = typeof formatDataDate === 'function' ? formatDataDate(scan.scanned_at) : scan.scanned_at;
    note.textContent = `As of the last Scan at ${when}.` + (scan.stale
        ? ' The drop zone has changed since that Scan; press Scan SD dropzone again before recording a pair again.'
        : '') + failed;
    note.hidden = false;
}

function tvSdPlainError(err) {
    const code = String(err?.message || '').split(':')[0].trim();  // apiPost: "<reason_code>: <message>"
    return TV_SD_ERROR_TEXT[code] || 'The request was refused. Nothing was changed.';
}

// P22 (c): beside a file row that the campaign offers the re-record for, a "Go to the re-record form" button
// that only selects that Run in the form below. On a Run's own panel (mode "panel") the backend's problem is
// shown read-only with the name field and the one button (U1); if the backend cannot tell what is wrong, the
// panel falls back to the "Go to the re-record form" button and the operator picks in the form.
let tvSdOfferedRuns = [];
let tvSdOfferedItems = [];
let tvSdCampaignId = null;
let tvSdPanelName = '';
let lastDropzoneFileCount = null;

// pm115 (d): offers are per ATTEMPT. A slot or badge carries the attempt key when it has one, and matches only
// the offered item of that attempt; without a key on both sides it falls back to the Run id.
function tvSdOfferKey(item = {}) {
    return item.attempt_key || item.run_id || '';
}

function tvSdOfferedItemFor(key, campaign) {
    if(!key || (campaign && tvSdCampaignId && campaign !== tvSdCampaignId)) return null;
    return tvSdOfferedItems.find(entry => tvSdOfferKey(entry) === key) || null;
}

function tvSdRowSlotHtml(runId, campaignId, eligible, mode, attemptKey) {
    if(!eligible || !runId) return '';
    return `<span class="tv-sd-row-slot${mode === 'panel' ? ' dl-rerecord-slot' : ''}" data-tv-sd-run="${escapeHtml(runId)}" data-tv-sd-key="${escapeHtml(attemptKey || runId)}" data-tv-sd-campaign="${escapeHtml(campaignId || '')}"${mode === 'panel' ? ' data-tv-sd-mode="panel"' : ''}></span>`;
}

function tvSdProblemText(problem) {
    if(!problem) return '';
    return [problem.label, problem.evidence].filter(Boolean).join(' — ');
}

function buildTvSdPanel(item, runId) {
    const box = document.createElement('div');
    box.className = 'dl-rerecord';
    const title = document.createElement('h5');
    title.className = 'dl-group__title';
    title.textContent = 'This pair needs to be recorded again';
    const problem = document.createElement('p');
    problem.className = 'dl-rerecord__problem';
    const label = document.createElement('strong');
    label.textContent = item.problem.label || 'The card file is unusable';
    problem.append(label);
    if(item.problem.evidence) problem.append(` — ${item.problem.evidence}`);
    const row = document.createElement('div');
    row.className = 'dl-rerecord__row';
    const nameLabel = document.createElement('label');
    nameLabel.textContent = 'Your name ';
    const name = document.createElement('input');
    name.type = 'text';
    name.maxLength = 200;
    name.size = 20;
    name.required = true;
    name.autocomplete = 'name';
    name.className = 'dl-rerecord__name';
    name.value = tvSdPanelName;
    name.addEventListener('input', () => { tvSdPanelName = name.value; });
    nameLabel.append(name);
    const button = document.createElement('button');
    button.type = 'button';
    button.className = 'btn';
    button.textContent = 'Record this pair again';
    const out = document.createElement('p');
    out.className = 'pre-run-checklist-detail';
    out.setAttribute('role', 'status');
    out.setAttribute('aria-live', 'polite');
    button.addEventListener('click', () => tvSdSendRerecord({
        runId, operator: name.value.trim(), useProblem: true, out, button,
    }));
    row.append(nameLabel, button);
    box.append(title, problem, row, out);
    return box;
}

function applyTvSdRowActions() {
    document.querySelectorAll('.tv-sd-row-slot').forEach(slot => {
        const runId = slot.dataset.tvSdRun;
        const item = tvSdOfferedItemFor(slot.dataset.tvSdKey || runId, slot.dataset.tvSdCampaign);
        if(!item) { slot.replaceChildren(); return; }
        if(slot.dataset.tvSdMode === 'panel' && item.problem) {
            if(slot.querySelector('.dl-rerecord')) return;
            slot.replaceChildren(buildTvSdPanel(item, runId));
            return;
        }
        if(slot.querySelector('button')) return;
        const button = document.createElement('button');
        button.type = 'button';
        button.className = 'btn btn--secondary';
        button.textContent = 'Go to the re-record form';
        button.title = `Opens the technical-validation form below with ${runId} selected. Nothing is sent until you fill in the form and press its button.`;
        button.addEventListener('click', () => window.focusTvSdRerecord(runId));
        slot.replaceChildren(button);
    });
    document.querySelectorAll('[data-tv-sd-badge]').forEach(badge => {
        badge.hidden = !tvSdOfferedItemFor(badge.dataset.tvSdBadge, badge.dataset.tvSdCampaign);
    });
}

window.focusTvSdRerecord = function(runId) {
    const section = document.getElementById('tvSdRerecord');
    const select = document.getElementById('tvSdRerecordRun');
    if(!section || !select || section.hidden) return false;
    if([...select.options].some(option => option.value === runId)) select.value = runId;
    syncTvSdProblemFields();
    section.scrollIntoView?.({ behavior: 'smooth', block: 'center' });
    document.getElementById('tvSdRerecordCode')?.focus?.();
    return true;
};

// When the backend knows what is wrong, the form shows it read-only; otherwise the operator picks as before.
function syncTvSdProblemFields() {
    const select = document.getElementById('tvSdRerecordRun');
    const code = document.getElementById('tvSdRerecordCode');
    const reason = document.getElementById('tvSdRerecordReason');
    if(!select || !code || !reason) return null;
    const item = tvSdOfferedItems.find(entry => entry.run_id === select.value);
    const problem = item?.problem || null;
    if(problem) {
        if(problem.reason_code && ![...code.options].some(option => option.value === problem.reason_code)) {
            const option = document.createElement('option');
            option.value = problem.reason_code;
            option.textContent = problem.label || problem.reason_code;
            code.append(option);
        }
        if(problem.reason_code) code.value = problem.reason_code;
        reason.value = tvSdProblemText(problem);
    } else if(code.disabled || reason.readOnly) {
        reason.value = '';
    }
    code.disabled = Boolean(problem);
    reason.readOnly = Boolean(problem);
    return problem;
}

async function refreshTvSdRerecord() {
    const section = document.getElementById('tvSdRerecord');
    const select = document.getElementById('tvSdRerecordRun');
    if(!section || !select) return null;
    let status = null;
    try {
        status = await apiGet('/api/campaign/sd-file-unusable');
    } catch(err) {
        section.hidden = true;
        renderTvSdClosed(null);
        renderTvSdScanAsOf(null);
        tvSdOfferedRuns = [];
        tvSdOfferedItems = [];
        applyTvSdRowActions();
        return null;
    }
    tvSdCampaignState = status.campaign_state || null;
    const offered = status.offered || [];
    tvSdOfferedItems = offered;
    tvSdOfferedRuns = [...new Set(offered.map(item => item.run_id))];
    tvSdCampaignId = status.campaign_id || null;
    section.hidden = !offered.length;
    renderTvSdClosed(status);
    // pm224: TV mode off and no TV record offered: the whole TV block stays out of sight.
    if(dataTvModeOff() && !offered.length) renderTvSdScanAsOf(null);
    else renderTvSdScanAsOf(status.scan);
    const previous = select.value;
    const listed = offered.filter((item, index) => offered.findIndex(other => other.run_id === item.run_id) === index);
    select.replaceChildren(...listed.map(item => {
        const option = document.createElement('option');
        option.value = item.run_id;
        option.textContent = `Run ${item.run_number}`;
        return option;
    }));
    if(offered.some(item => item.run_id === previous)) select.value = previous;
    syncTvSdProblemFields();
    applyTvSdRowActions();
    return status;
}
window.refreshTvSdRerecord = refreshTvSdRerecord;
document.getElementById('tvSdRerecordRun')?.addEventListener('change', syncTvSdProblemFields);

// One sender for the form and for a Run's own panel. With a backend-known problem the reason is left out and
// the server fills it from the same problem (contract item 2); the operator supplies only their name.
async function tvSdSendRerecord({ runId, operator, useProblem, code, reason, out, button }) {
    if(!runId || (button && button.disabled)) return null;
    if(!operator) { if(out) out.textContent = TV_SD_ERROR_TEXT.operator_required; return null; }
    if(!window.confirm(`Record the pair containing ${runId} again? Both Runs of the pair will be recorded again. ${TV_SD_COST_TEXT} ${tvSdWhenText()} This cannot be undone.`)) return null;
    if(button) button.disabled = true;
    const body = { operator_identity: operator, run_id: runId };
    if(!useProblem) {
        body.reason_code = code;
        body.reason = reason || 'Declared test of the re-record flow; not an objective failure.';
    }
    const formOut = document.getElementById('tvSdRerecordResult');
    try {
        const data = await apiPost('/api/campaign/sd-file-unusable', body);
        const text = `The pair will be recorded again. ${TV_SD_COST_TEXT} ${tvSdWhenText()}`;
        if(out) out.textContent = text;
        if(formOut && formOut !== out) formOut.textContent = text;
        const field = document.getElementById('tvSdRerecordReason');
        if(field && !field.readOnly) field.value = '';
        dataPageLog(`Technical validation: pair of ${runId} will be recorded again.`, 'info');
        return data;
    } catch(err) {
        const text = tvSdPlainError(err);
        if(out) out.textContent = text;
        if(formOut && formOut !== out) formOut.textContent = text;
        return null;
    } finally {
        if(button) button.disabled = false;
        await refreshTvSdRerecord();  // the list is refreshed after every press, accepted or refused
    }
}

window.reportTvSdFileUnusable = async function() {
    const runId = document.getElementById('tvSdRerecordRun')?.value;
    const reason = (document.getElementById('tvSdRerecordReason')?.value || '').trim();
    const operator = (document.getElementById('tvSdRerecordOperator')?.value || '').trim();
    const out = document.getElementById('tvSdRerecordResult');
    const button = document.getElementById('tvSdRerecordButton');
    if(!runId || (button && button.disabled)) return null;
    const useProblem = Boolean(tvSdOfferedItems.find(entry => entry.run_id === runId)?.problem);
    const code = document.getElementById('tvSdRerecordCode')?.value || 'sd_other';
    const isTest = code === 'declared_test_of_rerecord_flow';
    if(!useProblem && !reason && !isTest) { if(out) out.textContent = TV_SD_ERROR_TEXT.reason_required; return null; }
    return tvSdSendRerecord({ runId, operator, useProblem, code, reason, out, button });
};

window.moveDataRunToBin = async function(hypothesisName, runId) {
    if(!hypothesisName || !runId) return;
    if(!confirm(`Move test Run ${runId} to Bin? It can be restored before permanent deletion.`)) return;
    try {
        const res = await apiPost(`/api/data/runs/${encodeURIComponent(hypothesisName)}/${encodeURIComponent(runId)}/bin`);
        if(res.error) {
            dataPageLog(`Move to Bin failed: ${res.error}`, 'error');
            return;
        }
        dataPageLog(`Moved ${runId} to Bin`, 'success');
        await refreshDataManagement();
        await refreshAnalysisRuns();
    } catch(err) {
        dataPageLog(`Move to Bin error: ${err.message}`, 'error');
    }
}

window.restoreDataRunFromBin = async function(hypothesisName, trashId) {
    if(!hypothesisName || !trashId) return;
    try {
        const res = await apiPost(`/api/data/bin/${encodeURIComponent(hypothesisName)}/${encodeURIComponent(trashId)}/restore`);
        if(res.error) {
            dataPageLog(`Restore failed: ${res.error}`, 'error');
            return;
        }
        dataPageLog(`Restored ${res.run_id || trashId} from Bin`, 'success');
        await refreshDataManagement();
        await refreshAnalysisRuns();
    } catch(err) {
        dataPageLog(`Restore error: ${err.message}`, 'error');
    }
}

window.permanentlyDeleteDataRun = async function(hypothesisName, trashId, label) {
    if(!hypothesisName || !trashId) return;
    if(!confirm(`Permanently delete ${label || trashId}? This cannot be undone.`)) return;
    try {
        const res = await apiDelete(`/api/data/bin/${encodeURIComponent(hypothesisName)}/${encodeURIComponent(trashId)}`);
        if(res.error) {
            dataPageLog(`Permanent deletion failed: ${res.error}`, 'error');
            return;
        }
        dataPageLog(`Permanently deleted ${label || trashId}`, 'success');
        await refreshDataManagement();
        await refreshAnalysisRuns();
    } catch(err) {
        dataPageLog(`Permanent deletion error: ${err.message}`, 'error');
    }
}

window.permanentlyDeleteAllDataRuns = async function(removableCount) {
    const count = Number(removableCount) || 0;
    if(!count) return;
    if(!confirm(`Permanently delete all ${count} removable non-main-experiment dataset${count === 1 ? '' : 's'} from Bin? This cannot be undone.`)) return;
    try {
        const res = await apiDelete('/api/data/bin');
        if(res.error) {
            dataPageLog(`Delete-all failed: ${res.error}`, 'error');
            return;
        }
        dataPageLog(`Permanently deleted ${res.deleted_count || 0} Bin dataset(s); ${res.skipped_count || 0} protected item(s) skipped.`, res.skipped_count ? 'warning' : 'success');
        await refreshDataManagement();
        await refreshAnalysisRuns();
    } catch(err) {
        dataPageLog(`Delete-all error: ${err.message}`, 'error');
    }
}

async function refreshDataManagement() {
    try {
        const [runs, bin, campaign, archive] = await Promise.all([
            apiGet('/api/data/runs'),
            apiGet('/api/data/bin'),
            // P22 (g): read-only, only to know which campaign "this campaign" means (the one current campaign).
            apiGet('/api/campaign/status').catch(() => null),
            // Which campaigns the operator archived; missing endpoint degrades to "none archived".
            apiGet('/api/data-library/campaign-archive').catch(() => null),
        ]);
        dataRunsCurrentCampaignId = campaign?.campaign_id || null;
        dataRunsCurrentCampaignState = campaign?.state ?? null;
        dataRunsCurrentCampaignPurpose = campaign?.purpose ?? null;
        dataCampaignArchive = new Map((archive?.archived || []).filter(item => item?.campaign_id).map(item => [item.campaign_id, item]));
        renderDataArtifactLegend();
        renderDataRuns(runs.runs || [], runs.experiments || []);
        renderDataBin(bin.items || []);
        // B: the re-record offer comes from the server and must follow every refresh (an SD scan links
        // Runs); a stale list would keep offering "Record this pair again" for a Run that is now linked.
        if(typeof refreshTvSdRerecord === 'function') await refreshTvSdRerecord();
    } catch(err) {
        setText('dataRunsList', `Error: ${err.message}`);
    }
}

// Main planned Run count (pm162): the server's planned_run_count (older server: 24) and the
// plain refusal line shown while a Main collection is incomplete (only when the server says so).
function mainPlannedRunsOf(...sources) {
    for(const source of sources) {
        const n = Number(source && source.planned_run_count);
        if(Number.isInteger(n) && n > 0) return n;
    }
    return 24;
}
function mainCollectedRunsOf(...sources) {
    for(const source of sources) {
        if(!source) continue;
        for(const key of ['accepted_run_count', 'accepted_main_runs', 'accepted_count']) {
            const n = Number(source[key]);
            if(source[key] != null && Number.isFinite(n)) return n;
        }
    }
    return 0;
}
function mainIncompleteText(...sources) {
    if(!sources.some(source => source && Number.isInteger(Number(source.planned_run_count)) && Number(source.planned_run_count) > 0)) return '';
    const planned = mainPlannedRunsOf(...sources);
    const collected = mainCollectedRunsOf(...sources);
    return collected < planned ? `planned ${planned}, collected ${collected}; analysis needs all planned runs` : '';
}

// The study phase the Analysis page acts on: the last read, except that an unlock this page has seen recorded
// (one-way) is not taken back by an older read that still says "collection complete".
function analysisKnownPhase() {
    return window.unlockAnalysis?.isUnlocked?.()
        ? 'analysis_unlocked' : (analysisDataCache.studyState?.study_phase || 'development');
}

function analysisReadyRuns() {
    const phase = analysisKnownPhase();
    if(phase !== 'analysis_unlocked' || mainCollectedRunsOf(analysisDataCache.studyState) !== mainPlannedRunsOf(analysisDataCache.studyState)) return [];
    return [{dataset_id: 'create_from_accepted_attempts', dataset_scope: 'complete_24_run_set', scientific_purpose: 'MAIN_EXPERIMENT', analysis_status: 'explicit_dataset_ready'}];
}

function renderAnalysisAuthorityControls() {
    const study = analysisDataCache.studyState || {};
    const refs = study.record_refs || {};
    const phase = study.study_phase || 'development';
    const freezePresent = Boolean(
        refs.freeze_record_digest
    );
    setText('analysisStudyPhase', phase);
    setText(
        'analysisPreregistrationFreeze',
        freezePresent ? 'investigator record present' : 'not supplied'
    );
    setText(
        'analysisCollectionStatus',
        `${mainCollectedRunsOf(study)} / ${mainPlannedRunsOf(study)} accepted Runs; ${study.collection_lock ? 'production acquisition locked' : 'pre-collection'}`
    );
    setText(
        'analysisLockStatus',
        study.analysis_lock ? 'scientific output blocked' : 'analysis unlocked'
    );
    const message = document.getElementById('analysisAuthorityMessage');
    if(message) {
        message.textContent = phase === 'collection_active'
            ? (mainIncompleteText(study) ? `${mainIncompleteText(study)}. ` : '') + 'Main collection is active: analysis and reports are blocked until collection is complete.'
            : (mainIncompleteText(study) ? `Main analysis is not available: ${mainIncompleteText(study)}. ` : '') + 'Main analysis opens once collection is complete and analysis is unlocked. '
                + (dataTvModeOff() ? '' : 'Technical-validation recordings can be analysed as a pipeline test, never as a result: choose their campaign under Analysis source. ')
                + 'Reports read saved analysis results only.';
    }
    if(analysisSourceIsTv()) applyTvAnalysisAuthorityText();
    // --- Unlock analysis card hook (unlock_analysis.js, pm144; lane 1) ---
    // The card follows the study state read above; it requests nothing itself on load.
    if(window.unlockAnalysis) window.unlockAnalysis.setStudyState(study);
    // --- end Unlock analysis card hook ---
}

function experimentDisplayName(hypothesisName) {
    const found = (analysisDataCache.experiments || []).find(experiment => experiment.hypothesis_name === hypothesisName);
    return found?.display_name || String(hypothesisName || '').replace(/_/g, ' ');
}

function selectedAnalysisHypothesis() {
    return 'experiment1.v1';
}

window.renderAnalysisDatasetSelections = function() {
    if(analysisSourceIsTv()) return renderTvAnalysisPanel();
    const list = document.getElementById('analysisDatasetList');
    if(!list) return;
    const hypothesisName = selectedAnalysisHypothesis();

    const extractions = analysisReadyRuns();
    if(!extractions.length) {
        list.textContent = analysisDataCache.studyState?.study_phase === 'collection_active'
            ? 'Scientific analysis is blocked while main-experiment collection is active.'
            : 'A complete accepted-attempt dataset is required before running analysis.';
        return;
    }
    list.innerHTML = `
        <div class="analysis-dataset-group">
            <div class="analysis-dataset-title">${escapeHtml(experimentDisplayName(hypothesisName))} (${extractions.length})</div>
            ${extractions.map((extraction, index) => `
                <label class="analysis-dataset-row">
                    <input type="radio" name="experimentExtraction" class="analysis-extraction-radio"
                        data-dataset-id="${escapeHtml(extraction.dataset_id)}"
                        data-purpose="${escapeHtml(extraction.scientific_purpose)}"
                        data-scope="${escapeHtml(extraction.dataset_scope)}"
                        onchange="updateAnalyseButtonState(); refreshAnalysisResults()" ${index === 0 ? 'checked' : ''}>
                    <span>
                        ${escapeHtml(extraction.dataset_scope)} · ${escapeHtml(extraction.scientific_purpose)}
                        <span class="analysis-dataset-meta">explicit accepted-attempt dataset · ${escapeHtml(extraction.analysis_status)}</span>
                    </span>
                </label>
            `).join('')}
        </div>`;
}

function selectedAnalysisDatasets() {
    const input = document.querySelector('.analysis-extraction-radio:checked');
    if(!input) return null;
    const purpose = String(input.dataset.purpose || '').toUpperCase();
    return {
        dataset_id: input.dataset.datasetId,
        ...MAIN_DATASET_SELECTION,
        scientific_purpose: purpose,
        dataset_scope: input.dataset.scope,
        analysis_config_id: 'experiment1_run_level_scientific_analysis_v2',
    };
}

window.updateAnalyseButtonState = function() {
    if(analysisSourceIsTv()) return updateTvAnalyseButtonState();
    const button = document.getElementById('btnAnalyse');
    if(!button) return;
    const selected = selectedAnalysisDatasets();
    // The unlock is one-way: once this page (or the finish panel) has seen it recorded, a slower, older read
    // of the study state does not lock Analyse again.
    const phase = analysisKnownPhase();
    const collectionBlocked = phase === 'collection_active';
    const mainLocked = selected?.scientific_purpose === 'MAIN_EXPERIMENT' && phase !== 'analysis_unlocked';
    button.disabled = !selected || collectionBlocked || mainLocked;
    button.textContent = 'Analyse';
    button.title = collectionBlocked
        ? 'Scientific analysis is blocked while main collection is active.'
        : mainLocked
            ? 'Main-experiment analysis requires the investigator freeze record, all planned Runs accepted, completed collection, and analysis_unlocked.'
            : button.disabled
                ? (mainIncompleteText(analysisDataCache.studyState) || 'Complete and accept all planned Runs.')
                : `Run ${selected.analysis_config_id} from the explicit dataset.`;
    const methodTitle = document.getElementById('analysisMethodTitle');
    const methodDescription = document.getElementById('analysisMethodDescription');
    if(methodTitle) {
        methodTitle.textContent = MAIN_ANALYSIS_METHOD_TITLE;
    }
    if(methodDescription) {
        methodDescription.textContent = mainAnalysisMethodText(analysisDataCache.studyState);
    }
}

// pm442 B4: the four confirmatory families of D-178 (eeg/analysis/confirmatory_families.py
// CONFIRMATORY_FAMILIES; the same names as eeg/content.py HELP_ANALYSE_ITEM), and the campaign's planned
// Run count from the study state (mainPlannedRunsOf: 24 when the server gives none).
const MAIN_ANALYSIS_METHOD_TITLE = 'Experiment 1 confirmatory analysis (four confirmatory families: H1, H2a.1, H2a.2 and H2b.2, plus two exploratory third-harmonic families (H2a.3, H2b.3), computed and reported, with no claim from them)';
function mainAnalysisMethodText(study) {
    return `New analysis needs the complete accepted-attempt dataset (the ${mainPlannedRunsOf(study)} accepted Runs). Main analysis opens once collection is complete and analysis is unlocked.`;
}
// The Main dataset line. pm442 B4: at "collection complete" every planned Run is accepted but the
// dataset stays locked until the Unlock analysis step (which needs every accepted Run extracted first),
// so the line says that rather than "not yet available".
function mainDatasetCountText() {
    if(analysisReadyRuns().length) return 'Complete accepted-attempt dataset available under the current study-phase lock.';
    const study = analysisDataCache.studyState || {};
    const planned = mainPlannedRunsOf(study);
    if(study.study_phase === 'collection_complete' && mainCollectedRunsOf(study) >= planned) {
        return `All ${planned} planned Runs are accepted. The dataset opens for analysis after "Unlock analysis" below, which needs every accepted Run extracted first (on the Data Management page).`;
    }
    return 'Accepted-attempt dataset is not yet available.';
}

window.updateAnalysisReportButtonState = function() {
    const button = document.getElementById('btnGenerateAnalysis');
    if(!button) return;
    const selected = analysisResultsCache.find(result => result.analysis_id === selectedAnalysisResultId);
    const ordinary = /^analysis_[0-9]{8}_[0-9]{3}$/.test(String(selected?.analysis_id || ''));
    const collectionBlocked = analysisDataCache.studyState?.study_phase === 'collection_active';
    const technicalValidation = ['TECHNICAL_VALIDATION'].includes(
        String(selected?.scientific_purpose || '').toUpperCase()
    );
    const currentValid = selected?.valid !== false && selected?.verified !== false;
    button.disabled = analysisReportInFlight || !ordinary || !currentValid || collectionBlocked || technicalValidation;
    button.textContent = analysisReportInFlight ? 'Generating report…' : 'Generate Report';
    button.title = collectionBlocked
        ? 'Scientific reporting is blocked while main collection is active.'
        : technicalValidation
            ? 'A technical-validation result is reported from its own campaign source, as a pipeline test, never as a result.'
            : button.disabled
                ? 'Select an exact verified saved analysis.'
                : 'Render a new ordinary report from this explicit saved analysis without scientific recomputation.';
}

let analysisRunsReadSeq = 0, analysisRunsAppliedSeq = 0;
async function refreshAnalysisRuns() {
    const list = document.getElementById('analysisDatasetList');
    const countEl = document.getElementById('analysisProtocolRunCount');
    if(!list && !countEl) return;
    const tvCampaignsLoaded = refreshTvAnalysisCampaigns();   // never throws; Main's own reads are unchanged
    const mySeq = ++analysisRunsReadSeq;
    try {
        const [res, studyState] = await Promise.all([
            apiGet('/api/data/runs'),
            apiGet('/api/experiments/experiment1.v1/study-state'),
        ]);
        await tvCampaignsLoaded;
        // An older read that returns after a newer one has been drawn never draws over it.
        if(mySeq < analysisRunsAppliedSeq) return;
        analysisRunsAppliedSeq = mySeq;
        analysisDataCache = {
            runs: res.runs || [],
            experiments: res.experiments || [],
            studyState,
        };
        renderAnalysisAuthorityControls();

        if(countEl) countEl.textContent = mainDatasetCountText();
        applyAnalysisSourceVisibility();
        window.renderAnalysisDatasetSelections();
        updateAnalyseButtonState();
        updateAnalysisReportButtonState();
        await window.refreshAnalysisResults();
    } catch(err) {
        if(countEl) countEl.textContent = 'Dataset load failed';
        if(list) list.textContent = `Dataset load failed: ${err.message}`;
        updateAnalyseButtonState();
        updateAnalysisReportButtonState();
    }
}

function formatAnalysisTimestamp(value) {
    if(!value) return '--';
    const date = new Date(value);
    if(Number.isNaN(date.getTime())) return String(value);
    return date.toLocaleString('en-GB', {
        year: 'numeric', month: '2-digit', day: '2-digit',
        hour: '2-digit', minute: '2-digit', second: '2-digit', hour12: false,
    });
}

function analysisResultKindLabel(result = {}) {
    if(analysisSourceIsTv()) return tvAnalysisResultKindLabel(result);
    return `${result.result_states?.dataset_scope || 'saved scope'} · ordinary analysis`;
}

function analysisResultText(result = {}, outcome = '') {
    if(result.valid === false) {
        return `Invalid/corrupt current record: ${result.reason_code || 'invalid_analysis'} — ${result.message || 'Verification failed.'}`;
    }
    const ordinaryOutcome = outcome ? ` (${outcome})` : '';
    return [
        `Ordinary saved analysis ${result.analysis_id || '--'}${ordinaryOutcome}`,
        `Authority: ${result.result_states?.run_count ?? '--'} accepted Runs; explicit named saved outputs verified.`,
        'The reporting layer reads saved results only and does not rerun scientific calculations.',
        'Select this analysis to generate a new ordinary report.',
    ].join('\n');
}

// Display only, never saved, no decision uses it: what the server has just answered OK, until a re-read
// that STARTED after that answer returns real state (the same rule as finish_campaign.js, #853). A stale
// or failed re-read never takes it back.
let analysisListReadSeq = 0, analysisListAppliedSeq = 0, analysisReportReadSeq = 0, analysisReportAppliedSeq = 0;
let analysisJustSaved = null;    // { analysisId, answeredAt }
let analysisJustReport = null;   // { analysisId, answeredAt, report }
let analysisListStale = false;
let analysisHoldRetry = null;
function analysisHoldActive() { return Boolean(analysisJustSaved || analysisJustReport); }
function scheduleAnalysisHoldRetry() {
    if(analysisHoldRetry || !analysisHoldActive() || typeof window.setTimeout !== 'function') return;
    analysisHoldRetry = window.setTimeout(() => {
        analysisHoldRetry = null;
        if(analysisHoldActive()) window.refreshAnalysisResults();
    }, 15000);
}

function renderAnalysisResultsList() {
    const list = document.getElementById('analysisResultsList');
    if(!list) return;
    const heldRow = analysisJustSaved && !analysisResultsCache.some(result => result.analysis_id === analysisJustSaved.analysisId)
        ? `<div class="analysis-result-row analysis-result-row--pending" data-analysis-updating="true"><span class="analysis-result-body"><span class="analysis-result-title">Analysis finished.</span> <span class="analysis-result-meta">${analysisListStale ? 'The list could not be updated yet; it will try again.' : 'Updating the list\u2026'}</span></span></div>`
        : '';
    if(!analysisResultsCache.length) {
        list.innerHTML = heldRow || 'No analysis results yet. Run <strong>Analyse</strong> above to create one.';
        return;
    }
    list.innerHTML = heldRow + analysisResultsCache.map(result => {
        const id = result.analysis_id;
        const selected = id === selectedAnalysisResultId;
        if(result.valid === false) {
            return `
                <div class="analysis-result-row analysis-result-row--invalid">
                    <span class="analysis-result-body">
                        <span class="analysis-result-title">${escapeHtml(id || '--')} — INVALID</span>
                        <span class="analysis-result-meta">Invalid/corrupt current record: ${escapeHtml(result.reason_code || 'invalid_analysis')} — ${escapeHtml(result.message || 'Verification failed.')}</span>
                    </span>
                </div>`;
        }
        const status = String(result.result_states?.analysis_execution_status || 'complete');
        const hasReport = analysisReportsCache.some(report => report.analysis_id === id && report.valid !== false && report.verified !== false);
        const hasInvalidReport = analysisReportsCache.some(report => report.analysis_id === id && report.valid === false);
        const reportHeld = Boolean(analysisJustReport && analysisJustReport.analysisId === id);   // built, not yet confirmed by a later read
        const reportBadge = `<span class="analysis-result-badge"${reportHeld ? ' data-report-updating="true"' : ''}>${reportHeld ? (analysisListStale ? 'Report built. The list could not be updated yet; it will try again.' : 'Report built. Updating the list\u2026') : hasReport ? 'Verified report available' : hasInvalidReport ? 'Invalid report quarantined' : 'Report not generated'}</span>`;
        return `
            <label class="analysis-result-row${selected ? ' analysis-result-row--selected' : ''}">
                <input type="radio" name="analysisResult" class="analysis-result-radio"
                    value="${escapeHtml(id)}" ${selected ? 'checked' : ''}
                    onchange="selectAnalysisResult('${escapeHtml(jsArg(id))}')">
                <span class="analysis-result-body">
                    <span class="analysis-result-title">${escapeHtml(formatAnalysisTimestamp(result.created_at))}</span>
                    <span class="analysis-result-meta">
                        ${escapeHtml(analysisResultKindLabel(result))}
                        <span class="analysis-status-pill analysis-status-pill--${escapeHtml(status)}">${escapeHtml(status)}</span>
                        ${reportBadge}
                    </span>
                </span>
            </label>
        `;
    }).join('');
}

window.selectAnalysisResult = function(id) {
    selectedAnalysisResultId = id || null;
    renderAnalysisResultsList();
    updateAnalysisReportButtonState();
    refreshSelectedAnalysisReports();
};

function selectedAnalysisResult() {
    return analysisResultsCache.find(result => result.analysis_id === selectedAnalysisResultId) || null;
}

window.getSelectedAnalysisExactRef = function() {
    const analysis = selectedAnalysisResult();
    return analysis?.valid !== false && analysis?.verified !== false && /^analysis_[0-9]{8}_[0-9]{3}$/.test(String(analysis?.analysis_id || ''))
        ? {analysis_id: analysis.analysis_id}
        : null;
};

window.getSelectedExperimentExtractionExactRef = function() {
    const selected = selectedAnalysisDatasets();
    if(!selected) return null;
    return {dataset_id: selected.dataset_id};
};

function reportArtifactUrl(reportId, artifactKey) {
    return `/api/reports/${encodeURIComponent(reportId)}/artifacts/${encodeURIComponent(artifactKey)}`;
}

function renderReportParentWarning(report = {}) {
    const warning = document.getElementById('analysisReportWarning');
    if(!warning) return;
    const marking = (report.markings || [])[0];
    warning.hidden = !marking;
    warning.textContent = marking?.full_text || '';
}

// PM pm446 item 10: the saved report's files, folded into a few named groups instead of one long
// row of buttons. The page lists each figure once (its SVG); the PDF copies made for the TeX
// version stay in the report folder and the export bundle. Groups are matched on the saved
// path (the descriptor's relative_path; `path` only as a fallback for older rows), never on a
// guessed name. The report PDF, when one was made, is the first file of the open Report group.
const REPORT_ARTIFACT_FIGURE_NOTE = 'PDF copies of each figure are in the export bundle.';
const REPORT_ARTIFACT_GROUPS = [
    {title: 'Report', open: true, first: 'report.pdf', match: path => /^report\.(pdf|md|tex)$|^report_summary\.|^technical_summary\./.test(path)},
    {title: 'Appendix', match: path => /^report_appendix\./.test(path)},
    {title: 'Figures (main report)', note: REPORT_ARTIFACT_FIGURE_NOTE, match: path => path.startsWith('figures/')},
    {title: 'Figures (appendix)', note: REPORT_ARTIFACT_FIGURE_NOTE, match: path => path.startsWith('appendix_figures/')},
    {title: 'Decision index', match: path => /^decision_index\./.test(path)},
];
const REPORT_ARTIFACT_PAGE_SKIPS = path => path === 'report.html' || path.startsWith('figures_pdf/') || path.startsWith('appendix_figures_pdf/');

function reportArtifactPath(item) {
    return String(item.relative_path || item.path || '');
}

function reportArtifactLabel(path) {
    return String(path).split('/').pop();
}

function reportArtifactGroupsHtml(report, inventory) {
    const listed = inventory.filter(item => !REPORT_ARTIFACT_PAGE_SKIPS(reportArtifactPath(item)));
    const used = new Set();
    const link = (item, title) => {
        const label = reportArtifactLabel(reportArtifactPath(item) || item.artifact_key);
        return `<a class="btn btn--secondary analysis-report-artifact" href="${escapeHtml(reportArtifactUrl(report.report_id, item.artifact_key))}" aria-label="${escapeHtml(`${title}: ${label}`)}" download>${escapeHtml(label)}</a>`;
    };
    const groups = REPORT_ARTIFACT_GROUPS.map(group => {
        const members = listed.filter(item => !used.has(item) && group.match(reportArtifactPath(item)));
        members.forEach(item => used.add(item));
        if(group.first) {
            const lead = members.filter(item => reportArtifactPath(item) === group.first);
            return {...group, members: [...lead, ...members.filter(item => !lead.includes(item))]};
        }
        return {...group, members};
    });
    const rest = listed.filter(item => !used.has(item));
    if(rest.length) groups.push({title: 'Other files', members: rest});
    return groups.filter(group => group.members.length).map(group => `
        <details class="analysis-report-artifact-group"${group.open ? ' open' : ''}>
            <summary>${escapeHtml(group.title)} (${group.members.length})</summary>
            <div class="analysis-report-artifacts" role="group" aria-label="${escapeHtml(group.title)}">${group.members.map(item => link(item, group.title)).join('')}</div>${group.note ? `
            <p class="analysis-report-artifact-note">${escapeHtml(group.note)}</p>` : ''}
        </details>`).join('');
}

function renderVerifiedReport(report = {}) {
    const output = document.getElementById('analysisReportOutput');
    if(!output) return;
    renderReportParentWarning(report);
    const inventory = (report.artifacts || []).map(item => ({...item, artifact_key: item.role}));
    const reportHtmlUrl = reportArtifactUrl(report.report_id, 'report_html');
    const links = reportArtifactGroupsHtml(report, inventory);
    output.classList.remove('analysis-report-empty');
    // The preview frame is created only when the report's identity (its saved-report address) changes. A re-read that
    // returns the same report redraws the text around it but keeps the same frame node: no reload, no lost scroll.
    // The frame is never removed or moved while its src is unchanged (removing an iframe destroys its browsing
    // context): only the other children are replaced, new ones inserted before it.
    const keptFrame = Array.from(output.children).find(el => el.classList?.contains('analysis-report-frame') && el.getAttribute('src') === reportHtmlUrl) || null;
    const frameHtml = `<iframe class="analysis-report-frame" title="Verified scientific report preview" sandbox src="${escapeHtml(reportHtmlUrl)}"></iframe>`;
    const topHtml = `
        <div class="analysis-report-meta">
            <strong>${analysisSourceIsTv() ? 'Pipeline-test report ready (PIPELINE TEST, not a scientific result)' : 'Scientific report ready'}</strong>
            <span>Report: ${escapeHtml(report.report_id || '--')}</span>
            <span>Analysis: ${escapeHtml(report.analysis_id || report.analysis?.analysis_id || report.source_analysis?.analysis_id || '--')}</span>
            <span>Configuration: ${escapeHtml(report.report_configuration?.report_config_id || report.report_policy_id || '--')}</span>
            <span>Renderer: ${escapeHtml(report.renderer?.renderer_id || report.report_identity?.renderer_id || '--')}</span>
            <span>Creation: ${escapeHtml(report.outcome || 'discovered')}</span>
        </div>
        <div class="analysis-report-print-actions">
            <a class="btn btn--primary analysis-report-print" href="${escapeHtml(reportHtmlUrl)}" target="_blank" rel="noopener">Open full report for PDF</a>
            <span>Open the complete saved report, then use Print → Save to PDF. Do not print the embedded preview below.</span>
        </div>
        <div class="analysis-report-artifact-groups" aria-label="Report artifact downloads">${links}</div>`;
    if(!keptFrame) { output.innerHTML = topHtml + frameHtml; return; }
    Array.from(output.childNodes).forEach(node => { if(node !== keptFrame) node.remove(); });
    const holder = document.createElement('div');
    holder.innerHTML = topHtml;
    while(holder.firstChild) output.insertBefore(holder.firstChild, keptFrame);
}

window.refreshSelectedAnalysisReports = async function() {
    analysisReportsCache = [];
    selectedReportId = null;
    const selected = selectedAnalysisResult();
    if(!selected) {
        renderReportParentWarning({});
        updateAnalysisReportButtonState();
        return;
    }
    const mySeq = ++analysisReportReadSeq;
    const hold = () => (analysisJustReport && analysisJustReport.analysisId === selected.analysis_id ? analysisJustReport : null);
    try {
        const response = await apiGet(`/api/reports?analysis_id=${encodeURIComponent(selected.analysis_id)}`);
        // the operator picked another analysis (or source) meanwhile: this answer is for the old one
        if(selectedAnalysisResultId !== selected.analysis_id) return;
        // an older read that returns after a newer one was drawn never draws over it
        if(mySeq < analysisReportAppliedSeq) return;
        analysisReportAppliedSeq = mySeq;
        analysisReportsCache = response.reports || [];
        const held = hold();
        if(held) {
            if(mySeq > held.answeredAt) analysisJustReport = null;      // real state, read after the answer
            else if(!analysisReportsCache.some(item => item.report_id === held.report.report_id)) analysisReportsCache = [held.report, ...analysisReportsCache];
        }
        analysisListStale = false;
        const report = analysisReportsCache.find(item => item.valid !== false && item.verified !== false);
        if(report) {
            selectedReportId = report.report_id;
            renderVerifiedReport({...report, outcome: 'discovered_verified'});
        }
        const invalidReports = analysisReportsCache.filter(item => item.valid === false);
        if(invalidReports.length) {
            const output = document.getElementById('analysisReportOutput');
            const notice = document.createElement('div');
            notice.className = 'analysis-report-invalid-notice';
            notice.textContent = invalidReports.map(item => `Invalid/corrupt current record ${item.report_id || '--'}: ${item.reason_code || 'invalid_report'} — ${item.message || 'Verification failed.'}`).join(' | ');
            output?.appendChild(notice);
        }
        renderAnalysisResultsList();
        window.syncResearchExportSelections?.();
    } catch(err) {
        const held = hold();
        if(held) {
            // The report was built; a failed re-read does not take that back.
            analysisReportsCache = [held.report];
            selectedReportId = held.report.report_id;
            analysisListStale = true;
            renderAnalysisResultsList();
            scheduleAnalysisHoldRetry();
        } else setText('analysisReportOutput', `Report discovery failed: ${err.message}`);
    }
    updateAnalysisReportButtonState();
};

window.refreshAnalysisResults = async function() {
    if(analysisSourceIsTv()) return refreshTvAnalysisResults();
    const list = document.getElementById('analysisResultsList');
    if(!list) return;
    const selected = selectedAnalysisDatasets();
    // The current list and selection stay until the new list has arrived (see refreshTvAnalysisResults).
    const context = analysisResultsContext;
    const mySeq = ++analysisListReadSeq;
    try {
        const ordinaryResponse = await apiGet('/api/research-provenance/analyses');
        if(context !== analysisResultsContext) return;
        // an older read that returns after a newer one was drawn never draws over it
        if(mySeq < analysisListAppliedSeq) return;
        analysisListAppliedSeq = mySeq;
        analysisReportsCache = [];
        selectedReportId = null;
        analysisResultsCache = ordinaryResponse.analyses || [];
        analysisListStale = false;
        if(analysisJustSaved && mySeq > analysisJustSaved.answeredAt) analysisJustSaved = null;   // real state, read after the answer
        // the operator's current pick if it is still listed and usable, else the first usable one
        const current = selectedAnalysisResultId;
        const usable = analysisResultsCache.filter(result => result.valid !== false && result.verified !== false);
        selectedAnalysisResultId = (usable.find(result => result.analysis_id === current) || usable[0])?.analysis_id || null;
        renderAnalysisResultsList();
        if(selectedAnalysisResultId) {
            const result = selectedAnalysisResult();
            setText('analysisReportOutput', analysisResultText(result));
            await refreshSelectedAnalysisReports();
        } else {
            finishAnalysisOutput(ANALYSIS_OUTPUT_NONE_TEXT);
        }
        window.syncResearchExportSelections?.();
    } catch(err) {
        if(context !== analysisResultsContext) return;   // an old context's failure, not this list's
        if(analysisHoldActive()) {
            // What the server just answered OK stays shown; the list is read again later.
            analysisListStale = true;
            renderAnalysisResultsList();
            scheduleAnalysisHoldRetry();
            updateAnalysisReportButtonState();
            return;
        }
        clearAnalysisResultSelection();
        list.textContent = `Analysis discovery failed: ${err.message}`;
        finishAnalysisOutput(ANALYSIS_OUTPUT_FAILED_TEXT);
    }
    updateAnalysisReportButtonState();
};

// A failed discovery leaves no list and no selection (the state the refreshers started from before).
function clearAnalysisResultSelection() {
    analysisResultsCache = [];
    selectedAnalysisResultId = null;
    analysisReportsCache = [];
    selectedReportId = null;
}

// A new context (another source, another campaign dataset): nothing of the old one stays selected or
// labelled, the button cannot send a report for it, and a list answer still in flight for the old
// context is dropped when it arrives (refreshes keep their selection only within one context).
let analysisResultsContext = 0;
function resetAnalysisResultContext() {
    analysisResultsContext += 1;
    clearAnalysisResultSelection();
    renderReportParentWarning({});
    setText('analysisReportOutput', ANALYSIS_OUTPUT_LOADING_TEXT);
    updateAnalysisReportButtonState();
}
// The report area's own lines while the new context's list loads, and when it ends with nothing to
// show (no usable analysis, or the list could not be read): the refreshers write the final one.
const ANALYSIS_OUTPUT_LOADING_TEXT = 'Loading the analyses of this source…';
const ANALYSIS_OUTPUT_NONE_TEXT = 'Select a saved analysis result, then generate its report.';
const ANALYSIS_OUTPUT_FAILED_TEXT = 'The saved analyses could not be read; see the message above.';
// Replaces only the loading line, so a message the page wrote meanwhile (e.g. a refusal) stays.
function finishAnalysisOutput(text) {
    if(document.getElementById('analysisReportOutput')?.textContent === ANALYSIS_OUTPUT_LOADING_TEXT) {
        setText('analysisReportOutput', text);
    }
}

// The page's own switches back to Main (campaign no longer offered, TV mode off) are the same new
// context as a switch by hand. Returns whether the source changed.
function setAnalysisSourceAutomatically(value) {
    if(value === analysisSource) return false;
    analysisSource = value;
    resetAnalysisResultContext();
    return true;
}

// ---------------------------------------------------------------------------------------------------
// pm132 item 4: the Analysis page path for a completed technical-validation campaign.
// The source selector defaults to Main; Main's own functions, text and request bodies are unchanged
// (each branches to the functions below at its top only when a campaign is the source). A campaign goes
// through the same steps: Build dataset (its own route) -> Analyse (the unchanged analyses route, with
// the pipeline-test feature configuration) -> Generate report (Main's own button and request).
// The server decides eligibility, counts and wording of every refusal; this only shows its answer.
const TV_ANALYSIS_METHOD_TEXT = "Technical-validation pipeline test: not a scientific result. This analysis runs the same services as Main on the campaign's counted attempts; its report is marked PIPELINE TEST and never joins Main.";
const TV_ANALYSIS_CONFIG_ID = 'experiment1_run_level_scientific_analysis_v2';
const TV_FEATURE_CONFIG_ID = 'experiment1_continuous_full_10s_features_v3';
let analysisSource = 'main';                 // 'main' | 'tv:<campaign_id>'
let tvAnalysisCampaigns = [];                // GET /api/analysis/tv-campaigns -> campaigns
let tvAnalysisLoadError = null;
let tvSelectedDatasetId = null;              // the dataset radio picked in the campaign card
let tvDatasetBuild = null;                   // {campaign_id, inFlight, text} for the Build dataset status line
let tvAnalysisInFlight = false;

function analysisSourceIsTv() {
    return analysisSource.startsWith('tv:');
}

function tvShortId(campaignId) {
    return String(campaignId || '').slice(0, 8);
}

function selectedTvCampaign() {
    if(!analysisSourceIsTv()) return null;
    const id = analysisSource.slice(3);
    return tvAnalysisCampaigns.find(item => item.campaign_id === id) || null;
}

function selectedTvDataset(campaign = selectedTvCampaign()) {
    const datasets = campaign?.datasets || [];
    return datasets.find(item => item.dataset_id === tvSelectedDatasetId) || datasets[0] || null;
}

function tvPlainRefusal(message) {
    // apiPost appends " (reason code: x)" for the log; the operator reads the server's own sentence
    return String(message || '').replace(/\s*\(reason code: [^)]*\)\s*$/, '').replace(/\s*\(HTTP status \d+\)\s*$/, '');
}

function tvCountsText(counts = {}) {
    const n = value => (value === null || value === undefined ? '--' : value);
    return `${n(counts.attempted)} attempts recorded, ${n(counts.repeated)} repeated, ${n(counts.not_used)} not used`;
}

function tvDispositionText(disposition) {
    return disposition === 'qc_passed' ? 'passed QC' : String(disposition || '--').replace(/_/g, ' ');
}

function renderAnalysisSourceSelector() {
    const select = document.getElementById('analysisSourceSelect');
    // pm224: TV mode off -> no TV analysis source row (Main stays the only source).
    const row = document.getElementById('analysisSourceRow');
    if(row) row.hidden = dataTvModeOff();
    if(!select) return;
    if(analysisSourceIsTv() && !selectedTvCampaign()) setAnalysisSourceAutomatically('main');
    const options = [{ value: 'main', text: 'Main', disabled: false, title: 'The experiment.' }];
    tvAnalysisCampaigns.forEach(item => {
        const label = `Technical validation campaign ${tvShortId(item.campaign_id)}`;
        const reason = item.gate?.message || 'It cannot be analysed now.';
        options.push({
            value: `tv:${item.campaign_id}`,
            text: item.eligible ? label : `${label} (not available: ${reason})`,
            disabled: !item.eligible,
            title: `Campaign ${item.campaign_id}${item.eligible ? '' : `: ${reason}`}`,
        });
    });
    select.innerHTML = options.map(option => `<option value="${escapeHtml(option.value)}"${option.disabled ? ' disabled' : ''} title="${escapeHtml(option.title)}">${escapeHtml(option.text)}</option>`).join('');
    select.value = analysisSource;
}

async function refreshTvAnalysisCampaigns() {
    // pm224: TV mode off -> no TV analysis: nothing is fetched and Main is the source.
    if(dataTvModeOff()) {
        tvAnalysisCampaigns = [];
        tvAnalysisLoadError = null;
        if(analysisSourceIsTv()) setAnalysisSourceAutomatically('main');
        renderAnalysisSourceSelector();
        return;
    }
    try {
        const response = await apiGet('/api/analysis/tv-campaigns');
        tvAnalysisCampaigns = Array.isArray(response?.campaigns) ? response.campaigns : [];
        tvAnalysisLoadError = null;
    } catch(err) {
        tvAnalysisCampaigns = [];
        tvAnalysisLoadError = err.message;
    }
    renderAnalysisSourceSelector();
}

function applyAnalysisSourceVisibility() {
    const tv = analysisSourceIsTv();
    const list = document.getElementById('analysisDatasetList');
    const panel = document.getElementById('analysisTvPanel');
    if(list) list.hidden = tv;
    if(panel) panel.hidden = !tv;
    const countEl = document.getElementById('analysisProtocolRunCount');
    const campaign = selectedTvCampaign();
    if(tv && countEl && campaign) {
        countEl.textContent = `Technical validation campaign ${tvShortId(campaign.campaign_id)}: pipeline test, ${campaign.run_count ?? '--'} Runs.`;
    }
}

function applyTvAnalysisAuthorityText() {
    const message = document.getElementById('analysisAuthorityMessage');
    if(message) message.textContent = TV_ANALYSIS_METHOD_TEXT;
}

window.selectAnalysisSource = async function(value) {
    const wanted = String(value || 'main');
    analysisSource = wanted.startsWith('tv:') && tvAnalysisCampaigns.some(item => `tv:${item.campaign_id}` === wanted) ? wanted : 'main';
    tvSelectedDatasetId = null;
    renderAnalysisSourceSelector();
    renderAnalysisAuthorityControls();
    if(!analysisSourceIsTv()) {
        // Main again: its own count line and dataset list, exactly as refreshAnalysisRuns renders them
        const countEl = document.getElementById('analysisProtocolRunCount');
        if(countEl) countEl.textContent = mainDatasetCountText();
    }
    applyAnalysisSourceVisibility();
    window.renderAnalysisDatasetSelections();
    updateAnalyseButtonState();
    resetAnalysisResultContext();
    await window.refreshAnalysisResults();
};

function tvCampaignCardHtml(campaign) {
    const gate = campaign.gate || {};
    const gateHtml = gate.passed
        ? '<span class="analysis-tv-gate--passed">Gate: passed</span> — every Run has a counted attempt and the campaign can be analysed.'
        : `<span class="analysis-tv-gate--blocked">Gate: not passed</span> — ${escapeHtml(gate.message || 'It cannot be analysed now.')}`;
    const counted = (campaign.counted || []).map(row => `
        <tr><td>Run ${escapeHtml(row.slot)}</td><td>${escapeHtml(row.attempt_id)}</td><td>${escapeHtml(tvDispositionText(row.disposition))}</td></tr>`).join('');
    const pairs = [];
    for(let pair = 1; pair <= Number(campaign.pair_count || 0); pair += 1) {
        pairs.push(`<li>Pair ${pair}: Runs ${2 * pair - 1} and ${2 * pair}</li>`);
    }
    const setAside = (campaign.set_aside || []).map(row =>
        `<li>${escapeHtml(row.run_id)} ${escapeHtml(row.attempt_id)}: ${escapeHtml(row.reason || String(row.reason_code || '').replace(/_/g, ' '))}</li>`).join('');
    const datasets = campaign.datasets || [];
    const chosen = selectedTvDataset(campaign);
    const datasetsHtml = datasets.length
        ? datasets.map(item => `
            <label class="analysis-tv-dataset-row">
                <input type="radio" name="analysisTvDataset" class="analysis-tv-dataset-radio" value="${escapeHtml(item.dataset_id)}"
                    onchange="selectTvAnalysisDataset(this.value)" ${item.dataset_id === chosen?.dataset_id ? 'checked' : ''}>
                <span>${escapeHtml(item.dataset_id)} · built ${escapeHtml(formatAnalysisTimestamp(item.created_at))} · ${escapeHtml(item.run_count ?? '--')} Runs · ${escapeHtml(tvCountsText(item.counts))}</span>
            </label>`).join('')
        : '<p class="muted">No dataset has been built for this campaign yet. Press Build dataset.</p>';
    const closeText = campaign.analysis_will_close_rerecording
        ? '<p class="analysis-tv-warning">The first analysis of this campaign closes re-recording for good. After it, no pair of this campaign can be recorded again.</p>'
        : '<p class="muted">Re-recording of this campaign was already closed by its first analysis. Analysing again changes nothing on the campaign.</p>';
    const building = tvDatasetBuild?.campaign_id === campaign.campaign_id ? tvDatasetBuild : null;
    return `
        <h4 title="${escapeHtml(campaign.campaign_id)}">Technical validation campaign ${escapeHtml(tvShortId(campaign.campaign_id))}</h4>
        <p>${gateHtml}</p>
        <p>${escapeHtml(campaign.run_count ?? '--')} Runs in ${escapeHtml(campaign.pair_count ?? '--')} pairs. Attempts: ${escapeHtml(tvCountsText({ attempted: campaign.attempted, repeated: campaign.repeated, not_used: campaign.not_used }))}.</p>
        <table class="analysis-tv-counted" aria-label="Counted attempt per Run">
            <thead><tr><th>Run</th><th>Counted attempt</th><th>Disposition</th></tr></thead>
            <tbody>${counted || '<tr><td colspan="3">No counted attempts (the gate did not pass).</td></tr>'}</tbody>
        </table>
        ${pairs.length ? `<ul class="analysis-tv-pairs">${pairs.join('')}</ul>` : ''}
        <div><strong>Set aside (not used)</strong>${setAside ? `<ul>${setAside}</ul>` : '<p class="muted">None.</p>'}</div>
        <div><strong>Datasets of this campaign</strong>${datasetsHtml}</div>
        <div class="analysis-generate-row">
            <button class="btn btn--secondary" id="btnTvBuildDataset" type="button" onclick="buildTvAnalysisDataset()"
                ${!campaign.eligible || tvDatasetBuild?.inFlight ? 'disabled' : ''}>${building?.inFlight ? 'Building dataset…' : 'Build dataset'}</button>
            <span id="analysisTvBuildStatus" role="status">${escapeHtml(building?.text || '')}</span>
        </div>
        ${closeText}`;
}

function renderTvAnalysisPanel() {
    const panel = document.getElementById('analysisTvPanel');
    const campaign = selectedTvCampaign();
    applyAnalysisSourceVisibility();
    if(!panel) return;
    if(!campaign) {
        panel.textContent = tvAnalysisLoadError
            ? `Technical-validation campaigns could not be loaded: ${tvAnalysisLoadError}`
            : 'No technical-validation campaign is selected.';
        return;
    }
    panel.innerHTML = tvCampaignCardHtml(campaign);
}

window.selectTvAnalysisDataset = function(datasetId) {
    tvSelectedDatasetId = datasetId || null;
    updateAnalyseButtonState();
    resetAnalysisResultContext();
    window.refreshAnalysisResults();
};

function tvBuildStepText(data, campaign) {
    const of = campaign?.run_count ?? '--';
    const step = data.step && data.of ? ` (step ${data.step} of ${data.of})` : '';
    if(data.stage === 'extract_run') return `Extracting Run ${data.slot} of ${of} …${step}`;
    if(data.stage === 'build_run_features') return `Building features for Run ${data.slot} of ${of} …${step}`;
    if(data.stage === 'build_experiment_extraction') return `Building dataset …${step}`;
    return `Working …${step}`;
}

window.handleTvDatasetProgress = function(data) {
    if(!data || data.type !== 'tv_dataset_progress') return;
    if(!tvDatasetBuild?.inFlight || data.campaign_id !== tvDatasetBuild.campaign_id) return;
    const campaign = tvAnalysisCampaigns.find(item => item.campaign_id === data.campaign_id);
    tvDatasetBuild.text = tvBuildStepText(data, campaign);
    const done = data.status === 'completed' ? Number(data.step) : Number(data.step) - 1;
    if(Number(data.of) > 0) setAnalysisOverallProgress(100 * Math.max(0, done) / Number(data.of), { show: true });
    const status = document.getElementById('analysisTvBuildStatus');
    if(status) status.textContent = tvDatasetBuild.text;
};

window.buildTvAnalysisDataset = async function() {
    const campaign = selectedTvCampaign();
    if(!campaign || !campaign.eligible || tvDatasetBuild?.inFlight) return;
    tvDatasetBuild = { campaign_id: campaign.campaign_id, inFlight: true, text: 'Starting … (this takes about five minutes for 4 Runs)' };
    setAnalysisOverallProgress(0, { show: true });
    renderTvAnalysisPanel();
    updateAnalyseButtonState();
    const consoleEl = document.getElementById('analysisLogConsole');
    try {
        const dataset = await apiPost(`/api/analysis/tv-campaigns/${encodeURIComponent(campaign.campaign_id)}/dataset`, {});
        tvSelectedDatasetId = dataset.dataset_id || null;
        tvDatasetBuild.text = `Dataset ${dataset.dataset_id} built: ${dataset.run_count ?? '--'} Runs; ${tvCountsText(dataset.counts)}.`;
        // the new dataset is listed at once, before the server's own refresh broadcast arrives
        tvAnalysisCampaigns = tvAnalysisCampaigns.map(item =>
            item.campaign_id !== campaign.campaign_id || (item.datasets || []).some(row => row.dataset_id === dataset.dataset_id)
                ? item
                : { ...item, datasets: [dataset, ...(item.datasets || [])] });
        setAnalysisOverallProgress(100, { show: true });
        log(`Pipeline-test dataset ${dataset.dataset_id} built for campaign ${campaign.campaign_id}`, 'success', consoleEl);
    } catch(err) {
        tvDatasetBuild.text = `The dataset was not built: ${tvPlainRefusal(err.message)}`;
        log(`Pipeline-test dataset not built: ${err.message}`, 'error', consoleEl);
    } finally {
        tvDatasetBuild.inFlight = false;
        if(selectedTvCampaign()?.campaign_id === campaign.campaign_id) renderTvAnalysisPanel();
        updateAnalyseButtonState();
    }
};

function updateTvAnalyseButtonState() {
    const button = document.getElementById('btnAnalyse');
    const campaign = selectedTvCampaign();
    const dataset = selectedTvDataset(campaign);
    if(button) {
        button.disabled = !campaign || !campaign.eligible || !dataset || tvAnalysisInFlight || Boolean(tvDatasetBuild?.inFlight);
        button.textContent = tvAnalysisInFlight ? 'Analysing…' : 'Analyse';
        button.title = !campaign
            ? 'Select a technical-validation campaign.'
            : !campaign.eligible
                ? (campaign.gate?.message || 'This campaign cannot be analysed now.')
                : !dataset
                    ? 'Build the dataset first.'
                    : `Run the pipeline-test analysis of ${dataset.dataset_id}.`;
    }
    const methodTitle = document.getElementById('analysisMethodTitle');
    const methodDescription = document.getElementById('analysisMethodDescription');
    if(methodTitle) methodTitle.textContent = 'Technical-validation pipeline test';
    if(methodDescription) methodDescription.textContent = TV_ANALYSIS_METHOD_TEXT;
}

function tvAnalysisResultText(result = {}, outcome = '') {
    return [
        `PIPELINE TEST analysis ${result.analysis_id || '--'}${outcome ? ` (${outcome})` : ''} of dataset ${result.dataset_id || result.experiment_dataset?.dataset_id || '--'}.`,
        'Technical-validation pipeline test: not a scientific result.',
        'Select this analysis to generate its report.',
    ].join('\n');
}

async function analyseTvDataset() {
    const campaign = selectedTvCampaign();
    const dataset = selectedTvDataset(campaign);
    if(!campaign || !campaign.eligible || !dataset || tvAnalysisInFlight) return;
    const willClose = dataset.analysis_will_close_rerecording ?? campaign.analysis_will_close_rerecording;
    if(willClose && !window.confirm(
        `After this analysis, no pair of campaign ${tvShortId(campaign.campaign_id)} can be re-recorded. This cannot be undone. Continue?\n\nChoose OK to analyse anyway, or Cancel to change nothing.`
    )) return;
    tvAnalysisInFlight = true;
    updateAnalyseButtonState();
    setAnalysisOverallProgress(0, { show: true });
    setText('analysisReportOutput', `Running the pipeline-test analysis of ${dataset.dataset_id}…`);
    try {
        const result = await apiPost('/api/research-provenance/analyses', {
            dataset_id: dataset.dataset_id,
            analysis_config_id: TV_ANALYSIS_CONFIG_ID,
            feature_config_id: TV_FEATURE_CONFIG_ID,
        });
        if(result.reason_code) throw new Error(`${result.reason_code}: ${result.message || ''}`);
        await refreshAnalysisRuns();
        setText('analysisReportOutput', tvAnalysisResultText(result, result.outcome));
        await refreshTvAnalysisResults({ keepOutput: true, prefer: result.analysis_id });
    } catch(err) {
        setText('analysisReportOutput', `Analysis failed closed: ${tvPlainRefusal(err.message)}`);
        log(`Analysis failed: ${err.message}`, 'error', document.getElementById('analysisLogConsole'));
    } finally {
        tvAnalysisInFlight = false;
        updateAnalyseButtonState();
    }
}

function tvAnalysisResultKindLabel(result = {}) {
    return `pipeline test · technical-validation dataset ${result.experiment_dataset?.dataset_id || '--'} · ${result.result_states?.run_count ?? '--'} Runs`;
}

// The purpose a saved analysis records (its manifest's purpose, or its result states'): one reader for
// the pipeline-test filter here and the Main check of the Finish panel (MainFinishActions below).
function analysisPurposeOf(result = {}) {
    return String(result.purpose || result.result_states?.scientific_purpose || result.scientific_purpose || '').toUpperCase();
}

function tvAnalysisIsPipelineTest(result = {}) {
    return analysisPurposeOf(result) === 'PIPELINE_TEST';
}

async function refreshTvAnalysisResults({ keepOutput = false, prefer = null } = {}) {
    const list = document.getElementById('analysisResultsList');
    if(!list) return;
    const campaign = selectedTvCampaign();
    const ids = new Set((campaign?.datasets || []).map(item => item.dataset_id));
    // The current list and selection stay until the new list has arrived, so a Generate Report press
    // while this refresh is in flight is not dropped (gate fault, 2026-12-06).
    const context = analysisResultsContext;
    try {
        const response = await apiGet('/api/research-provenance/analyses');
        if(context !== analysisResultsContext) return;
        analysisReportsCache = [];
        selectedReportId = null;
        analysisResultsCache = (response.analyses || []).filter(result =>
            result.valid !== false && tvAnalysisIsPipelineTest(result) && ids.has(result.experiment_dataset?.dataset_id));
        const usable = analysisResultsCache.filter(result => result.verified !== false);
        // a just-made analysis first, then the operator's current pick if it is still listed
        const current = selectedAnalysisResultId;
        selectedAnalysisResultId = (usable.find(result => result.analysis_id === prefer)
            || usable.find(result => result.analysis_id === current) || usable[0])?.analysis_id || null;
        renderAnalysisResultsList();
        if(!analysisResultsCache.length) {
            list.textContent = 'No pipeline-test analysis of this campaign yet. Build the dataset, then press Analyse.';
        }
        if(selectedAnalysisResultId) {
            if(!keepOutput) setText('analysisReportOutput', tvAnalysisResultText(selectedAnalysisResult()));
            await refreshSelectedAnalysisReports();
        } else {
            finishAnalysisOutput(ANALYSIS_OUTPUT_NONE_TEXT);
        }
        window.syncResearchExportSelections?.();
    } catch(err) {
        if(context !== analysisResultsContext) return;   // an old context's failure, not this list's
        clearAnalysisResultSelection();
        list.textContent = `Analysis discovery failed: ${err.message}`;
        finishAnalysisOutput(ANALYSIS_OUTPUT_FAILED_TEXT);
    }
    updateAnalysisReportButtonState();
}

window.refreshDataManagement = refreshDataManagement;
function handleDataLibraryClick(event) {
    // a button inside a folding header acts without also folding or unfolding it
    if(event.target.closest?.('summary button')) event.preventDefault();
    const one = event.target.closest?.('[data-dl-archive-campaign]');
    if(one) {
        setDataCampaignArchived(one.dataset.dlArchiveCampaign, one.dataset.dlArchiveValue === 'true');
        return;
    }
    if(event.target.closest?.('[data-dl-archive-all]')) {
        const ids = dataCampaignGroups(dataRunsCache.runs.filter(run => !dataRunIsLegacy(run) && !dataRunInCurrentCampaign(run)))
            .filter(group => group.campaign_id && group.campaign_id !== dataRunsCurrentCampaignId && !dataCampaignIsArchived(group))
            .map(group => group.campaign_id);
        setDataCampaignArchived(ids, true);
    }
}
document.getElementById('dataRunsList')?.addEventListener('click', handleDataLibraryClick);
document.getElementById('dataArchiveList')?.addEventListener('click', handleDataLibraryClick);
document.getElementById('dataRunsCampaignFilter')?.addEventListener('change', () => {
    renderDataRuns(dataRunsCache.runs, dataRunsCache.experiments);
});

// P22 (h) "this page is out of date" banner. The server names the build it is running
// (GET /api/pre-run/shared-state -> build.runtime_fingerprint, the boot runtime fingerprint).
// The tab remembers the value it was loaded with; a different value later means the server was
// restarted on new code and this tab still runs the old page. An unknown value never shows the banner.
let servedBuildAtLoad = null;

async function servedBuildNow() {
    try {
        const shared = await apiGet('/api/pre-run/shared-state');
        const value = shared?.build?.runtime_fingerprint;
        return typeof value === 'string' && value ? value : null;
    } catch(_err) {
        return null;
    }
}

window.captureServedBuild = async function() {
    servedBuildAtLoad = await servedBuildNow();
    return servedBuildAtLoad;
};

window.checkServedBuild = async function() {
    const banner = document.getElementById('dataPageStaleBanner');
    if(!servedBuildAtLoad) return false;
    const now = await servedBuildNow();
    const stale = Boolean(now) && now !== servedBuildAtLoad;
    if(banner) banner.hidden = !stale;
    return stale;
};

window.addEventListener?.('load', () => { refreshTvSdRerecord(); window.captureServedBuild(); });

function sdDropzoneStatusText(res = {}) {
    const lines = [
        `Dropzone ${res.dropzone_dir || '--'}: ${(res.files || []).length} file(s), ${res.run_count ?? 0} pending Run(s), ${res.duplicate_count ?? 0} exact duplicate(s).`,
        res.uploaded_file ? `Uploaded: ${res.uploaded_file}` : null,
    ].filter(Boolean);
    (res.files || []).forEach(file => {
        const attach = file.attach_status || {};
        const signature = file.run_signature_match || {};
        const identified = file.selected_run_id || signature.canonical_run_id;
        const details = [
            file.sample_rate_hz ? `${file.sample_rate_hz} Hz` : null,
            file.duration_s ? `${Math.round(file.duration_s)} s` : null,
            attach.parsed_file ? `parsed: ${attach.parsed_file}` : null,
            attach.marked_file ? `marked: ${attach.marked_file}` : null,
            attach.marker_alignment?.status ? `markers: ${attach.marker_alignment.status}` : null,
            file.reason || null,
        ].filter(Boolean).join(' | ');
        lines.push(`${file.filename}: ${dropzoneReviewLabel(file.action, signature, file)}${identified ? `; Run ${identified}` : ''}${details ? `; ${details}` : ''}`);
    });
    if(!(res.files || []).length) {
        lines.push('No files found. Copy or upload SD card TXT/CSV files, then scan again.');
    }
    return lines.join('\n');
}

function readFileAsBase64(file) {
    return new Promise((resolve, reject) => {
        const reader = new FileReader();
        reader.onload = () => resolve(String(reader.result).split(',')[1] || '');
        reader.onerror = () => reject(reader.error || new Error('File read failed'));
        reader.readAsDataURL(file);
    });
}

async function postSdFileStream(endpoint, file, parameters = {}) {
    const query = new URLSearchParams({ filename: file.name, ...parameters });
    const response = await fetch(`${endpoint}?${query}`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/octet-stream' },
        body: file,
    });
    let result;
    try {
        result = await response.json();
    } catch(_error) {
        throw new Error(`SD stream upload returned HTTP ${response.status}`);
    }
    if(!response.ok || result?.error) {
        throw new Error(result?.error || `SD stream upload returned HTTP ${response.status}`);
    }
    return result;
}

async function streamSdFileToDropzone(file) {
    return postSdFileStream('/api/data/sd_dropzone/upload-stream', file);
}

async function streamSdFileToPhase7Run(file, runId) {
    return postSdFileStream(
        `/api/data/runs/${encodeURIComponent(runId)}/sd/finalize-upload-stream`,
        file,
        {
            operator_identity: 'dashboard-manual-attachment',
            idempotency_key: `manual:${runId}:${file.name}:${file.size}:${file.lastModified}`,
        },
    );
}

let sdUploadPolicyPromise = null;

async function assertSdFileFitsInlineUpload(file) {
    if(!sdUploadPolicyPromise) {
        sdUploadPolicyPromise = apiGet('/api/data/sd-upload-policy').catch(err => {
            sdUploadPolicyPromise = null;
            throw err;
        });
    }
    const policy = await sdUploadPolicyPromise;
    const limit = Number(policy?.max_decoded_file_bytes || 0);
    if(limit > 0 && Number(file?.size || 0) > limit) {
        throw new Error(
            `${file.name} is ${formatBytes(file.size)} and exceeds the ${formatBytes(limit)} SD-upload limit. ` +
            'Copy it into data/sd_dropzone/ and scan after increasing the explicit policy when justified.'
        );
    }
}

// the server updates a per-file status during an explicit scan; the progress text reads it.
let sdScanServerStatus = null;
let sdScanStatusInFlight = false;
let sdScanStatusLastPoll = 0;
function pollSdScanStatus() {
    const now = Date.now();
    if(sdScanStatusInFlight || now - sdScanStatusLastPoll < 2000 || typeof apiGet !== 'function') return;
    sdScanStatusInFlight = true;
    sdScanStatusLastPoll = now;
    Promise.resolve(apiGet('/api/data/sd_scan_status'))
        .then(status => { sdScanServerStatus = status; })
        .catch(() => {})
        .finally(() => { sdScanStatusInFlight = false; });
}
function sdScanFileProgressText(startedAt) {
    const s = sdScanServerStatus;
    if(!s || !s.running || !(s.total > 0) || !(s.current_index > 0)) return '';
    if(Number(s.started_at) * 1000 < startedAt - 5000) return '';
    return `Scanning file ${s.current_index} of ${s.total}: ${s.current_name || ''}. `;
}

function sdScanProgressText(startedAt) {
    pollSdScanStatus();
    const elapsed = window.ProtocolStatus.elapsedWords((Date.now() - startedAt) / 1000);
    const count = Number.isFinite(lastDropzoneFileCount) && lastDropzoneFileCount > 0
        ? ` (${lastDropzoneFileCount} file${lastDropzoneFileCount === 1 ? '' : 's'} at the last scan)`
        : '';
    return `${sdScanFileProgressText(startedAt)}Scanning the SD drop zone${count}... this can take several minutes (each card file is read in full). Keep this page open. Elapsed: ${elapsed}.`;
}

// S3 (pm224): once the answer is in, the progress line stops and the result stays: "Finished (N s)",
// then per file what happened (renderDropzoneReview). Later ticks and a slow refresh never overwrite it.
function sdScanFinishedText(startedAt, res = {}, fileName = '') {
    const elapsed = window.ProtocolStatus.elapsedWords((Date.now() - startedAt) / 1000);
    const scope = res && res.scan_scope === 'chosen_file'
        ? ` Only the chosen file${fileName ? ` (${fileName})` : ''} was checked; the rest of the drop zone was not scanned.`
        : '';
    return `Finished (${elapsed}).${scope}`;
}
function showSdScanFinished(el, startedAt, res, fileName) {
    if(!el || typeof el.prepend !== 'function' || typeof document === 'undefined') return;
    const line = document.createElement('p');
    line.className = 'dl-scan-finished';
    line.setAttribute('role', 'status');
    line.textContent = sdScanFinishedText(startedAt, res, fileName);
    el.prepend(line);
}

// Scan and Choose share one busy state so a second press cannot start a parallel scan.
function setSdDropzoneBusy(busy) {
    ['sdDropzoneScanButton', 'sdDropzoneChooseButton'].forEach(id => {
        const control = document.getElementById(id);
        if(control) control.disabled = busy;
    });
}

window.scanSdDropzone = async function() {
    const el = document.getElementById('sdDropzoneStatus');
    // P22 (h): the scan is one request with no progress of its own, so show the elapsed time.
    const startedAt = Date.now();
    const progress = () => (typeof sdScanProgressText === 'function' ? sdScanProgressText(startedAt) : 'Scanning SD dropzone...');
    if(el) el.textContent = progress();
    let progressTimer = typeof setInterval === 'function'
        ? setInterval(() => { if(el) el.textContent = progress(); }, 1000)
        : null;
    const stopProgress = () => { if(progressTimer !== null) clearInterval(progressTimer); progressTimer = null; };
    if(typeof setSdDropzoneBusy === 'function') setSdDropzoneBusy(true);
    dataPageLog('Scanning the SD dropzone...', 'info');
    try {
        const res = await apiPost('/api/data/sd_dropzone/scan', { auto_attach: true });
        stopProgress();
        renderDropzoneReview(res);
        showSdScanFinished(el, startedAt, res);
        tvSdLastScanSaveFailed = res?.tv_sd_scan_result?.recorded === false;
        if(tvSdLastScanSaveFailed && el) {
            const line = document.createElement('p');
            line.className = 'dl-scan-save-failed';
            line.setAttribute('role', 'alert');
            line.textContent = TV_SD_SAVE_FAILED_TEXT;
            el.append(line);
        }
        dataPageLog(`SD dropzone scan complete: ${sdDropzoneStatusText(res)}`, 'success');
        await refreshDataManagement();
        await refreshAnalysisRuns();
    } catch(err) {
        stopProgress();
        if(el && !(typeof el.querySelector === 'function' && el.querySelector('.dl-scan-finished'))) el.textContent = `Dropzone scan failed: ${err.message}`;
        dataPageLog(`SD dropzone scan failed: ${err.message}`, 'error');
    } finally {
        stopProgress();
        if(typeof setSdDropzoneBusy === 'function') setSdDropzoneBusy(false);
    }
}

window.uploadSdDropzoneFile = async function(input) {
    const file = input?.files?.[0];
    const el = document.getElementById('sdDropzoneStatus');
    if(!file) return;
    const startedAt = Date.now();
    const progress = () => `Copying ${file.name} into the SD drop zone, then checking that file and attaching it to its Run... ` + sdScanProgressText(startedAt);
    if(el) el.textContent = progress();
    let progressTimer = typeof setInterval === 'function'
        ? setInterval(() => { if(el) el.textContent = progress(); }, 1000)
        : null;
    const stopProgress = () => { if(progressTimer !== null) clearInterval(progressTimer); progressTimer = null; };
    setSdDropzoneBusy(true);
    dataPageLog(`Streaming ${file.name} (${formatBytes(file.size)}) to the SD dropzone...`, 'info');
    try {
        await assertSdFileFitsInlineUpload(file);
        const res = await streamSdFileToDropzone(file);
        stopProgress();
        if(res.error) {
            if(el) el.textContent = `SD dropzone upload failed: ${res.error}`;
            dataPageLog(`SD dropzone upload failed: ${res.error}`, 'error');
            return;
        }
        renderDropzoneReview(res);
        showSdScanFinished(el, startedAt, res, file.name);
        dataPageLog(`SD file streamed through dropzone: ${file.name}`, 'success');
        await refreshDataManagement();
        await refreshAnalysisRuns();
    } catch(err) {
        stopProgress();
        if(el && !(typeof el.querySelector === 'function' && el.querySelector('.dl-scan-finished'))) el.textContent = `SD dropzone upload failed: ${err.message}`;
        dataPageLog(`SD dropzone upload error: ${err.message}`, 'error');
    } finally {
        stopProgress();
        setSdDropzoneBusy(false);
        if(input) input.value = '';
    }
}

window.downloadDataPath = function(path) {
    window.open(`/api/data/download?path=${encodeURIComponent(path)}`, '_blank');
}

// pm443/pm444 (Finish the campaign panel): the ONE request each Main step sends, shared by this page's
// own buttons and by finish_campaign.js, so the panel can never send a different body or skip a check.
function postRunExtraction(runId, attemptId) {
    return apiPost('/api/research-provenance/extractions/runs', {
        run_id: runId,
        attempt_id: attemptId,
        extraction_config_id: 'experiment1_continuous_primary_v2',
    });
}
const MAIN_DATASET_SELECTION = {
    dataset_config_id: 'experiment1_accepted_main_v1',
    extraction_config_id: 'experiment1_continuous_primary_v2',
};
// Builds the dataset, then the analysis; returns the analysis answer, or {reason_code, message} of the
// first refusal (the dataset's or the analysis's), exactly as the server sent it.
async function postMainDatasetAndAnalysis(selection = MAIN_DATASET_SELECTION) {
    const dataset = await apiPost('/api/research-provenance/datasets', {
        dataset_config_id: selection.dataset_config_id,
        extraction_config_id: selection.extraction_config_id,
    });
    if(dataset.reason_code) return { ...dataset, failed_step: 'dataset' };
    return apiPost('/api/research-provenance/analyses', {
        dataset_id: dataset.dataset_id,
        analysis_config_id: 'experiment1_run_level_scientific_analysis_v2',
        feature_config_id: 'experiment1_continuous_full_10s_features_v3',
    });
}
function postMainReport(analysisId) {
    return apiPost('/api/research-provenance/reports', {
        analysis_id: analysisId,
        report_config_id: 'experiment1_scientific_report.v7',
        renderer_id: 'experiment1_scientific_report_renderer.v7',
    });
}
window.MainFinishActions = {
    extractRun: postRunExtraction,
    analyse: () => postMainDatasetAndAnalysis(),
    generateReport: postMainReport,
    reportUrl: reportId => reportArtifactUrl(reportId, 'report_html'),
    // The Analysis page's own export groups (LaTeX, figures, PDF ...) for a saved report: same links, same routes.
    reportArtifactsHtml: report => reportArtifactGroupsHtml(report, (report.artifacts || []).map(item => ({...item, artifact_key: item.role}))),
    isPipelineTest: result => tvAnalysisIsPipelineTest(result),
    isMainExperiment: result => analysisPurposeOf(result) === 'MAIN_EXPERIMENT',
};

// Display only: while one extraction (or the list re-read after it) is in flight every EXTRACT button is
// off, and after a successful answer the Run's own button says so instead of going back to "EXTRACT"
// while the (slow) list is re-read. A failure is written next to the button in plain words.
let dataExtractInFlight = false;
function dataExtractButtons() {
    return typeof document !== 'undefined' ? [...document.querySelectorAll('.data-preprocess-button, #dataExtractAllRuns')] : [];
}
function dataExtractNote(control, text) {
    if(!control || !control.parentNode || typeof document === 'undefined') return;
    let note = control.parentNode.querySelector ? control.parentNode.querySelector('.data-extract-note') : null;
    if(!note) {
        note = document.createElement('div');
        note.className = 'data-extract-note muted';
        note.setAttribute('role', 'status');
        control.parentNode.appendChild(note);
    }
    note.textContent = text;
}
window.extractDataRun = async function(runId, attemptId, control) {
    if(!runId || !attemptId || dataExtractInFlight) return;
    dataExtractInFlight = true;
    const originalText = control?.textContent;
    const others = dataExtractButtons();
    others.forEach(b => { b.disabled = true; });
    if(control) control.textContent = 'EXTRACTING';
    let extracted = false;
    try {
        const res = await postRunExtraction(runId, attemptId);
        if(res.error || res.reason_code) {
            const why = res.message || res.error || res.reason_code;
            dataPageLog(`Extraction failed for ${runId}: ${why}`, 'error');
            dataExtractNote(control, `Not extracted: ${why}. Fix this, then press EXTRACT again.`);
            return;
        }
        extracted = true;
        if(control) control.textContent = 'Extracted. Updating the list\u2026';
        dataPageLog(`Extracted ${runId}: ${res.extraction_id} (${res.outcome})`, 'success');
        await refreshDataManagement();
        await refreshAnalysisRuns();
    } catch(err) {
        dataPageLog(`Extraction error for ${runId}: ${err.message}`, 'error');
        if(!extracted) dataExtractNote(control, `Not extracted: ${err.message}. Press EXTRACT again.`);
    } finally {
        dataExtractInFlight = false;
        others.forEach(b => { if(b !== control || !extracted) b.disabled = false; });
        if(control && !extracted) control.textContent = originalText || 'EXTRACT';
    }
}

// Item 10: the same "Extract all accepted Runs" for Data Management, through the shared serial runner
// (working_banner.js) and the one per-Run request (postRunExtraction). Accepted Runs not yet extracted only.
window.extractAllAcceptedRuns = async function(button) {
    const banner = window.WorkingBanner;
    const accepted = (dataRunsCache.runs || []).filter(run => String(run.status || '').toLowerCase() === 'accepted'
        && !dataRunIsSetAside(run) && run.attempt_id);
    const items = accepted.filter(run => {
        const extraction = run.extraction_status || {};
        return extraction.state !== 'extracted' && extraction.can_extract !== false;
    }).map(run => ({ run_id: run.run_id, attempt_id: run.attempt_id, number: Number((/(\d+)$/.exec(run.run_id) || [])[1]) || 0 }));
    if(!banner || !items.length) { dataPageLog('Every accepted Run is already extracted (or none can be extracted yet); nothing was sent.', 'info'); return null; }
    if(dataExtractInFlight) return null;
    dataExtractInFlight = true;
    // Asked only from the operator's own click, once, and only while the browser has not decided.
    if(typeof banner.requestNotifications === 'function') banner.requestNotifications();
    const others = dataExtractButtons();
    others.forEach(b => { b.disabled = true; });
    if(button) button.disabled = true;
    try {
        const result = await banner.extractAll(items, { extractRun: postRunExtraction, total: accepted.length });
        if(result.failed) dataPageLog(`Extraction stopped at ${result.failed.item.run_id}: ${result.failed.text}`, 'error');
        else dataPageLog(`Extracted ${result.done.length} Run(s), one after another.`, 'success');
        await refreshDataManagement();
        await refreshAnalysisRuns();
        return result;
    } finally {
        dataExtractInFlight = false;
        others.forEach(b => { b.disabled = false; });
        if(button) button.disabled = false;
    }
};

window.uploadSdForRun = async function(hypothesisName, runId, inputId) {
    const input = document.getElementById(inputId);
    const file = input?.files?.[0];
    if(!file) {
        dataPageLog('No SD file was selected; nothing was uploaded or changed.', 'info');
        return;
    }
    const container = input.closest('.data-run-row');
    const statusTag = container?.querySelector('.data-sd-status');
    if(statusTag) {
        statusTag.innerHTML = `Loading ${escapeHtml(file.name)}...`;
        statusTag.className = 'data-sd-status data-sd-status--running';
    }
    try {
        await assertSdFileFitsInlineUpload(file);
        const phase7Run = String(runId || '').startsWith('experiment1.v1-');
        let res;
        if(phase7Run) {
            dataPageLog(`Streaming ${file.name} directly to ${runId}...`, 'info');
            res = await streamSdFileToPhase7Run(file, runId);
        } else {
            const endpoint = `/api/data/runs/${encodeURIComponent(hypothesisName)}/${encodeURIComponent(runId)}/sd/upload`;
            const content_base64 = await readFileAsBase64(file);
            res = await apiPost(endpoint, { filename: file.name, content_base64 });
        }
        if(res.error) dataPageLog(`SD upload failed: ${res.error}`, 'error');
        else dataPageLog(`SD upload attached: ${res.raw_file || res.revision?.bundle_revision_id || file.name}`, 'success');
        await refreshDataManagement();
        await refreshAnalysisRuns();
    } catch(err) {
        dataPageLog(`SD upload error: ${err.message}`, 'error');
    }
}


function analysisStepIcon(state) {
    if(state === 'complete') return '✓';   // check
    if(state === 'processing') return '●'; // filled dot
    if(state === 'failed') return '✗';     // cross
    return '○';                            // hollow dot (pending)
}

function renderAnalysisChecklist() {
    const list = document.getElementById('analysisProgressChecklist');
    if(!list) return;
    if(!analysisReportSteps.length) { list.innerHTML = ''; return; }
    list.innerHTML = analysisReportSteps.map(step => {
        const status = analysisReportStepStatus[step.key] || { state: 'pending' };
        const state = status.state || 'pending';
        const pct = (state === 'processing' && Number.isFinite(status.step_pct))
            ? ` ${Math.round(status.step_pct)}%`
            : '';
        const statusText = {
            pending: 'pending', processing: `processing${pct}`, complete: 'done', failed: 'failed',
        }[state] || state;
        const packages = (step.packages || []).join(', ');
        return `<li class="analysis-check-item state-${state}" title="${escapeHtml(step.description || '')}">
            <span class="analysis-check-icon">${analysisStepIcon(state)}</span>
            <span class="analysis-check-label">${escapeHtml(step.label)}
                <span class="analysis-check-packages">${escapeHtml(packages)}</span>
            </span>
            <span class="analysis-check-status">${escapeHtml(statusText)}</span>
        </li>`;
    }).join('');
}

function setAnalysisOverallProgress(pct, { show = true } = {}) {
    const wrap = document.getElementById('analysisProgressOverall');
    const fill = document.getElementById('analysisProgressBarFill');
    const label = document.getElementById('analysisProgressLabel');
    if(wrap) wrap.hidden = !show;
    if(fill) fill.style.width = `${Math.max(0, Math.min(100, pct || 0))}%`;
    if(label) label.textContent = `${Math.round(pct || 0)}%`;
}

window.loadAnalysisReportSteps = async function() {
    analysisReportSteps = [];
    analysisReportStepStatus = {};
    renderAnalysisChecklist();
};

window.handleAnalysisProgress = function(data) {
    if(!data || data.type !== 'analysis_progress') return;
    const stages = {
        authority_verification_started: 5,
        run_features_started: 15,
        run_features_complete: 60,
        run_features_reused: 60,
        model_evaluation_started: 75,
        complete: 100,
    };
    const percentage = stages[data.stage] ?? 0;
    setAnalysisOverallProgress(percentage, { show: true });
    const console = document.getElementById('analysisLogConsole');
    log(`Analysis: ${String(data.stage || 'progress').replace(/_/g, ' ')}`, data.stage === 'complete' ? 'success' : 'info', console);
};

window.handleReportProgress = function(data) {
    if(!data || data.type !== 'report_progress') return;
    const percentages = {
        authority_verification: 8, source_projection: 22, model_validation: 35,
        format_rendering: 55, marking_validation: 68, artifact_validation: 78,
        publishing: 90, complete: 100, failed: 100,
    };
    setAnalysisOverallProgress(percentages[data.stage] ?? 0, { show: true });
    const console = document.getElementById('analysisLogConsole');
    const level = data.stage === 'failed' ? 'error' : (data.stage === 'complete' ? 'success' : 'info');
    log(`Report: ${String(data.stage || 'progress').replace(/_/g, ' ')}`, level, console);
};

window.analyseSelectedDatasets = async function() {
    if(analysisSourceIsTv()) return analyseTvDataset();
    const selection = selectedAnalysisDatasets();
    if(!selection) return;
    const button = document.getElementById('btnAnalyse');
    if(button) {
        button.disabled = true;
        button.textContent = 'Analysing…';
    }
    setAnalysisOverallProgress(0, { show: true });
    setText(
        'analysisReportOutput',
        'Verifying the exact 24-Run v2 authority and running the frozen exploratory analysis…'
    );
    try {
        const result = await postMainDatasetAndAnalysis(selection);
        if(result.reason_code) throw new Error(`${result.reason_code}: ${result.message || ''}`);
        setText('analysisReportOutput', analysisResultText(result, result.outcome));
        if(result.analysis_id) analysisJustSaved = { analysisId: result.analysis_id, answeredAt: analysisListReadSeq };
        renderAnalysisResultsList();
        await refreshAnalysisRuns();
        await window.refreshAnalysisResults();
    } catch(err) {
        setText('analysisReportOutput', `Analysis failed closed: ${err.message}`);
        log(`Analysis failed: ${err.message}`, 'error', document.getElementById('analysisLogConsole'));
    } finally {
        if(button) button.textContent = 'Analyse';
        updateAnalyseButtonState();
    }
};

window.generateSelectedAnalysisReport = async function() {
    const analysis = selectedAnalysisResult();
    if(!/^analysis_[0-9]{8}_[0-9]{3}$/.test(String(analysis?.analysis_id || ''))) return;
    analysisReportInFlight = true;
    updateAnalysisReportButtonState();
    setAnalysisOverallProgress(0, { show: true });
    setText('analysisReportOutput', 'Verifying the explicit saved analysis and rendering saved values…');
    try {
        const report = await postMainReport(analysis.analysis_id);
        if(report.reason_code) throw new Error(`${report.reason_code}: ${report.message || ''}`);
        analysisReportsCache = [report];
        selectedReportId = report.report_id;
        renderVerifiedReport(report);
        analysisJustReport = { analysisId: analysis.analysis_id, answeredAt: analysisReportReadSeq, report };
        renderAnalysisResultsList();
        await window.refreshSelectedAnalysisReports();
    } catch(err) {
        setText('analysisReportOutput', `Report generation failed closed: ${err.message}`);
        log(`Report failed: ${err.message}`, 'error', document.getElementById('analysisLogConsole'));
    } finally {
        analysisReportInFlight = false;
        updateAnalysisReportButtonState();
    }
}

const RESEARCH_EXPORT_STAGE_PROGRESS = {
    source_authority_verification: 12,
    package_assembly: 40,
    file_inventory: 82,
    complete: 100,
};
let researchExportSourceSet = null;

function researchExportOutputRoot() {
    return document.getElementById('researchExportOutputRoot')?.value?.trim() || '.releases/operator';
}

function researchExportPolicyState() {
    const evidence = document.getElementById('researchExportEvidenceClass')?.value || 'PIPELINE_TEST_SYNTHETIC';
    const profile = document.getElementById('researchExportProfile')?.value || 'experiment1_export_analysis_ready.v1';
    return {
        evidence, profile,
        synthetic: evidence === 'PIPELINE_TEST_SYNTHETIC',
        qcOnly: evidence === 'TECHNICAL_VALIDATION_QC' || profile === 'experiment1_export_technical_validation_qc.v1',
        main: evidence === 'MAIN_EXPERIMENT',
    };
}

function renderResearchExportPolicy() {
    const state = researchExportPolicyState();
    const syntheticWarning = document.getElementById('researchExportSyntheticWarning');
    const qcWarning = document.getElementById('researchExportQcWarning');
    if(syntheticWarning) syntheticWarning.hidden = !state.synthetic;
    if(qcWarning) qcWarning.hidden = !state.qcOnly;
    const includeReport = document.getElementById('researchExportIncludeReport');
    const reportSelect = document.getElementById('researchExportReport');
    if(includeReport) {
        includeReport.disabled = state.qcOnly;
        if(state.qcOnly) includeReport.checked = false;
    }
    if(reportSelect) reportSelect.disabled = state.qcOnly;
    if(state.qcOnly) {
        setText('researchExportAllowed', 'Packet/row integrity, markers, synchronization, impedance, rails, refresh, privacy-approved screenshots, and file verification only.');
        setText('researchExportBlocked', 'All condition-separated PSD, target powers, contrasts, models, cluster and FDR outputs.');
    } else {
        setText('researchExportAllowed', state.synthetic ? 'Software-neutral CSV and HDF5 for independent analysis in SPSS, MATLAB, R, Python or other tools; optional helpers, OSF assembly, and safe code/report.' : 'Software-neutral files containing exact accepted MAIN_EXPERIMENT values allowed by the current phase and privacy policy.');
        setText('researchExportBlocked', state.main ? 'Scientific result export before analysis_unlocked; unreviewed identifying material.' : 'Empirical-evidence labels, production eligibility, and technical-validation mixing.');
    }
    const phase = analysisDataCache.studyState?.study_phase || 'unknown';
    const phaseBlocked = state.main && phase !== 'analysis_unlocked';
    const sourceMismatch = researchExportSourceSet && researchExportSourceSet.evidence_class !== state.evidence;
    const button = document.getElementById('generateResearchExport');
    if(button) button.disabled = !researchExportSourceSet || phaseBlocked || sourceMismatch || state.qcOnly;
    setText('researchExportMetadataStatus', phaseBlocked
        ? `blocked: MAIN_EXPERIMENT scientific export requires analysis_unlocked (current: ${phase})`
        : 'investigator_required - validation-ready is not public-release-ready');
}

window.syncResearchExportSelections = function() {
    const analysisSelect = document.getElementById('researchExportAnalysis');
    const reportSelect = document.getElementById('researchExportReport');
    if(!analysisSelect || !reportSelect) return;
    const previous = analysisSelect.value;
    analysisSelect.innerHTML = '<option value="">Select an ordinary analysis</option>' + analysisResultsCache.filter(result => /^analysis_[0-9]{8}_[0-9]{3}$/.test(String(result.analysis_id || ''))).map(result =>
        `<option value="${escapeHtml(result.analysis_id)}">${escapeHtml(result.analysis_id)} - ${escapeHtml(result.scientific_purpose || 'unknown')}</option>`
    ).join('');
    analysisSelect.value = analysisResultsCache.some(item => item.analysis_id === previous) ? previous : (selectedAnalysisResultId || '');
    reportSelect.innerHTML = '<option value="">Do not include a report</option>' + analysisReportsCache.map(report =>
        `<option value="${escapeHtml(report.report_id)}">${escapeHtml(report.report_id)}</option>`
    ).join('');
    reportSelect.value = selectedReportId || '';
    if(analysisSelect.value) window.resolveResearchExportSources();
    else {
        researchExportSourceSet = null;
        setText('researchExportSourceAuthority', 'Select an exact saved analysis.');
        renderResearchExportPolicy();
    }
};

window.resolveResearchExportSources = async function() {
    const analysisId = document.getElementById('researchExportAnalysis')?.value;
    const reportId = document.getElementById('researchExportReport')?.value;
    if(!analysisId) {
        researchExportSourceSet = null;
        renderResearchExportPolicy();
        return;
    }
    try {
        const query = reportId ? `?report_id=${encodeURIComponent(reportId)}` : '';
        researchExportSourceSet = await apiGet(`/api/research-exports/source-sets/analysis/${encodeURIComponent(analysisId)}${query}`);
        const evidence = document.getElementById('researchExportEvidenceClass');
        if(evidence) evidence.value = researchExportSourceSet.evidence_class;
        const lines = (researchExportSourceSet.source_display || []).map(item => {
            const id = item.run_id || item.dataset_id || item.analysis_id || item.report_id || '--';
            return `${item.source_kind}: ${id}${item.attempt_id ? ` / ${item.attempt_id}` : ''}`;
        });
        setText('researchExportSourceAuthority', `${researchExportSourceSet.source_count} explicit source(s)\n${lines.join('\n')}`);
    } catch(error) {
        researchExportSourceSet = null;
        setText('researchExportSourceAuthority', `Source resolution blocked: ${error.message}`);
    }
    renderResearchExportPolicy();
};

function researchExportArtifactUrl(exportId, relativePath, outputRoot) {
    return `/api/research-exports/${encodeURIComponent(exportId)}/artifacts?relative_path=${encodeURIComponent(relativePath)}&output_root=${encodeURIComponent(outputRoot)}`;
}

function renderResearchExportInspection(inspection, outputRoot) {
    const manifest = inspection.manifest || {};
    const inventory = inspection.file_inventory?.artifacts || [];
    const bytes = inventory.reduce((total, item) => total + Number(item.byte_size || 0), 0);
    const links = inventory.slice(0, 20).map(item =>
        `<a class="btn btn--secondary" download href="${escapeHtml(researchExportArtifactUrl(manifest.export_id, item.relative_path, outputRoot))}">${escapeHtml(item.relative_path)}</a>`
    ).join('');
    const result = document.getElementById('researchExportResult');
    if(result) result.innerHTML = `
        <div class="card-header"><span class="card-title">Verified research-data package</span></div>
        <dl class="diagnostics-facts">
            <dt>Export ID</dt><dd>${escapeHtml(manifest.export_id || '--')}</dd>
            <dt>Profile / evidence</dt><dd>${escapeHtml(manifest.profile || '--')} / ${escapeHtml(manifest.evidence_class || '--')}</dd>
            <dt>File inventory</dt><dd>SHA-256 and byte-size verification passed</dd>
            <dt>Package size</dt><dd>${escapeHtml(formatBytes(bytes) || `${bytes} B`)}</dd>
            <dt>Privacy</dt><dd>${escapeHtml(manifest.privacy_scan_status?.status || '--')}</dd>
            <dt>Metadata</dt><dd>${escapeHtml(manifest.release_metadata_status || 'investigator_required')} - public_release_ready: ${manifest.public_release_ready === true ? 'yes' : 'no'}</dd>
            <dt>Interoperability</dt><dd>${escapeHtml(manifest.software_neutral_research_data_status || 'verified')} — CSV/HDF5 structural and round-trip verification: ${escapeHtml(manifest.csv_hdf5_structural_and_round_trip_verification || 'passed')}</dd>
            <dt>Native helpers</dt><dd>SPSS native execution: ${escapeHtml(manifest.native_spss_execution_status || 'not_tested_optional')}<br>MATLAB native execution: ${escapeHtml(manifest.native_matlab_execution_status || 'not_tested_optional')}</dd>
        </dl>
        <p><button class="btn btn--secondary btn--level-secondary" type="button" onclick="revealResearchExport('${escapeHtml(jsArg(manifest.export_id))}')">Open package folder</button>
        <button class="btn btn--danger" type="button" onclick="cleanupResearchExport('${escapeHtml(jsArg(manifest.export_id))}')">Clean up selected export package</button>
        <a class="btn btn--secondary" download href="${escapeHtml(researchExportArtifactUrl(manifest.export_id, 'release_manifest.v1.json', outputRoot))}">Download release manifest</a></p>
        <div class="analysis-report-artifacts">${links}</div>`;
    setText('researchExportEstimate', `${formatBytes(bytes) || bytes + ' B'} verified; ${inventory.length} inventoried files`);
}

window.inspectResearchExport = async function(exportId) {
    const outputRoot = researchExportOutputRoot();
    try {
        const inspection = await apiGet(`/api/research-exports/${encodeURIComponent(exportId)}?output_root=${encodeURIComponent(outputRoot)}`);
        renderResearchExportInspection(inspection, outputRoot);
    } catch(error) {
        setText('researchExportResult', `Package inspection failed: ${error.message}`);
    }
};

window.revealResearchExport = async function(exportId) {
    try {
        await apiPost(`/api/research-exports/${encodeURIComponent(exportId)}/reveal`, {output_root: researchExportOutputRoot()});
    } catch(error) {
        dataPageLog(`Open package folder failed: ${error.message}`, 'error');
    }
};

window.cleanupResearchExport = async function(exportId) {
    if(!window.confirm('Delete only this verified research export package? Upstream source data is preserved.')) return;
    try {
        const response = await fetch(`/api/research-exports/${encodeURIComponent(exportId)}?output_root=${encodeURIComponent(researchExportOutputRoot())}`, {method: 'DELETE'});
        const result = await response.json();
        if(!response.ok) throw new Error(`${result.reason_code || response.status}: ${result.message || 'cleanup blocked'}`);
        setText('researchExportResult', `Selected export package deleted. Upstream evidence changed: ${result.upstream_evidence_changed === true ? 'yes' : 'no'}.`);
        await window.refreshResearchExports();
    } catch(error) {
        setText('researchExportResult', `Export cleanup blocked: ${error.message}`);
    }
};

window.refreshResearchExports = async function() {
    const node = document.getElementById('researchExportPackages');
    if(!node) return;
    try {
        const response = await apiGet(`/api/research-exports?output_root=${encodeURIComponent(researchExportOutputRoot())}`);
        const exports = response.exports || [];
        node.innerHTML = exports.length ? exports.map(item => `
            <button type="button" class="analysis-result-row" onclick="inspectResearchExport('${escapeHtml(jsArg(item.export_id || ''))}')">
                <span class="analysis-result-body"><strong>${escapeHtml(item.profile || 'invalid package')}</strong>
                <span>${escapeHtml(item.evidence_class || item.reason_code || '--')} - ${escapeHtml(item.verification_status || '--')}</span></span>
            </button>`).join('') : '<p class="muted">No verified packages in this output workspace.</p>';
    } catch(error) {
        node.textContent = `Package discovery failed: ${error.message}`;
    }
};

window.handleResearchExportProgress = function(data) {
    if(!data || data.type !== 'research_export_progress') return;
    const percent = RESEARCH_EXPORT_STAGE_PROGRESS[data.stage] ?? 5;
    const progress = document.getElementById('researchExportProgress');
    if(progress) progress.hidden = false;
    const fill = document.getElementById('researchExportProgressFill');
    if(fill) fill.style.width = `${percent}%`;
    setText('researchExportProgressLabel', `${percent}% ${String(data.stage || '').replace(/_/g, ' ')}`);
    const stages = document.getElementById('researchExportProgressStages');
    if(stages && !Array.from(stages.children).some(item => item.dataset.stage === data.stage)) {
        const item = document.createElement('li');
        item.dataset.stage = data.stage;
        item.textContent = String(data.stage || '').replace(/_/g, ' ');
        stages.appendChild(item);
    }
};

window.generateResearchExport = async function() {
    if(!researchExportSourceSet) return;
    const button = document.getElementById('generateResearchExport');
    const state = researchExportPolicyState();
    if(button) button.disabled = true;
    const stageList = document.getElementById('researchExportProgressStages');
    if(stageList) stageList.innerHTML = '';
    window.handleResearchExportProgress({type: 'research_export_progress', stage: 'source_authority_verification'});
    try {
        const formats = Array.from(document.querySelectorAll('#researchExportFormats input:checked')).map(input => input.value).filter(Boolean);
        const response = await fetch('/api/research-exports', {
            method: 'POST', headers: {'Content-Type': 'application/json'},
            body: JSON.stringify({
                evidence_class: state.evidence, profile: state.profile, sources: researchExportSourceSet.sources,
                formats, include_raw_evidence: document.getElementById('researchExportIncludeRaw')?.checked === true,
                include_report: document.getElementById('researchExportIncludeReport')?.checked === true,
                include_safe_code_archive: document.getElementById('researchExportIncludeCode')?.checked === true,
                output_root: researchExportOutputRoot(), privacy_review_status: 'investigator_required',
                release_metadata_status: 'investigator_required', license_status: 'investigator_required',
                study_phase: analysisDataCache.studyState?.study_phase || 'technical_validation',
            }),
        });
        const result = await response.json();
        if(!response.ok) throw new Error(`${result.reason_code || response.status}: ${result.message || 'export blocked'}`);
        dataPageLog(`Research export ${result.outcome}: ${result.export_id}`, 'success');
        await window.inspectResearchExport(result.export_id);
        await window.refreshResearchExports();
    } catch(error) {
        setText('researchExportResult', `Research export blocked: ${error.message}`);
    } finally {
        renderResearchExportPolicy();
    }
};

document.getElementById('researchExportAnalysis')?.addEventListener('change', window.resolveResearchExportSources);
document.getElementById('researchExportReport')?.addEventListener('change', window.resolveResearchExportSources);
document.getElementById('researchExportEvidenceClass')?.addEventListener('change', renderResearchExportPolicy);
document.getElementById('researchExportProfile')?.addEventListener('change', event => {
    const evidence = document.getElementById('researchExportEvidenceClass');
    if(event.target.value === 'experiment1_export_technical_validation_qc.v1' && evidence) evidence.value = 'TECHNICAL_VALIDATION_QC';
    if(event.target.value === 'experiment1_export_synthetic_validation.v1' && evidence) evidence.value = 'PIPELINE_TEST_SYNTHETIC';
    renderResearchExportPolicy();
});
document.getElementById('researchExportIncludeReport')?.addEventListener('change', window.resolveResearchExportSources);
document.getElementById('researchExportMetadataFile')?.addEventListener('change', event => {
    setText('researchExportMetadataStatus', event.target.files?.length
        ? 'metadata file selected for investigator workflow; package remains not public-release-ready until validated'
        : 'investigator_required - validation-ready is not public-release-ready');
});
document.getElementById('generateResearchExport')?.addEventListener('click', window.generateResearchExport);
document.getElementById('refreshResearchExports')?.addEventListener('click', window.refreshResearchExports);

// pm224: when the server's technical-validation mode becomes known or changes, the TV analysis
// source row and the TV re-record notes follow (display only).
document.addEventListener?.('tv-mode-changed', () => {
    const switched = dataTvModeOff() && analysisSourceIsTv() && setAnalysisSourceAutomatically('main');
    renderAnalysisSourceSelector();
    applyAnalysisSourceVisibility();
    if(switched) window.refreshAnalysisResults();   // no other refresh follows this event
});
