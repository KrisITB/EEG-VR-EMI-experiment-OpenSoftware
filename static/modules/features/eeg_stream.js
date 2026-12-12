// input safety: msg is escaped as text (server error text can echo user
// input). A caller that has already escaped its own text and wants markup
// (pre_run_console.js) passes options = {html: true}.
function log(msg, level = 'info', target = logConsole, options = null) {
    if(!target) return;
    // D1: board command chatter ("sending `X to the board") is not shown to the operator.
    if(typeof window !== 'undefined' && window.ConsoleStepLogger?.isBoardChatterLine(msg)) return;
    const logEscape = value => String(value ?? '').replace(/[&<>"']/g, ch => ({'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'})[ch]);
    const ts = new Date().toLocaleTimeString('en-GB', { hour12: false });
    const el = document.createElement('div');
    el.className = `log-entry ${level}`;
    const body = options && options.html === true ? msg : logEscape(msg);
    el.innerHTML = `<span class="timestamp">[${ts}]</span> ${body}`;
    target.appendChild(el);
    target.scrollTop = target.scrollHeight;
    while (target.children.length > 200) target.removeChild(target.firstChild);
}

// D1 quiet page console: one line per step change (or WARN/FAIL); the fixed
// context goes in a once-per-Run header; ETA and counters stay in the status
// panel. See static/console_step_logger.js.
let protocolStepLogger = null;
function logProtocolStatusSnapshot(status = {}) {
    const STEP_LOGGER = (typeof window !== 'undefined') ? window.ConsoleStepLogger : null;
    if(!PROTOCOL_STATUS?.buildProtocolStatusModel || !STEP_LOGGER) return;
    const target = typeof experimentConsole === 'function' ? experimentConsole() : document.getElementById('experimentLogConsole');
    const model = PROTOCOL_STATUS.buildProtocolStatusModel(status);
    if(!model.activeRun && !model.lastCompletedRun) return;
    if(!protocolStepLogger) {
        protocolStepLogger = STEP_LOGGER.createConsoleStepLogger({
            write: entry => log(entry.text, entry.level, protocolStepLogger.target || logConsole),
        });
    }
    protocolStepLogger.target = target;
    protocolStepLogger.report(STEP_LOGGER.snapshotFromModel(model));
}
// realign D1/G3: a new attempt (same run_id in Main) gets its own Run header.
window.resetProtocolStepLogger = () => { if(protocolStepLogger && protocolStepLogger.reset) protocolStepLogger.reset(); };

function eegYRange(range, { minSpan }) {
    return FFT_HELPERS.adaptiveYRange(range, minSpan);
}

function reportEegDiagnostic(event, level, value, context = {}) {
    if(typeof window.reportClientDiagnostic === 'function') {
        window.reportClientDiagnostic(event, level, value, context);
        return;
    }
    const consoleMethod = level === 'error'
        ? 'error'
        : (level === 'warning' ? 'warn' : 'info');
    console[consoleMethod](`[${event}]`, value, context);
}

if(typeof SmoothieChart !== 'function' || typeof TimeSeries !== 'function') {
    throw new Error('Local SmoothieChart runtime did not load; EEG waveform and FFT display cannot start.');
}
if(
    !FFT_HELPERS
    || typeof FFT_HELPERS.adaptiveYRange !== 'function'
    || typeof FFT_HELPERS.visibleSeriesRange !== 'function'
    || typeof FFT_HELPERS.phaseFoldPhasor !== 'function'
    || typeof FFT_HELPERS.circularPhaseSummaryDegrees !== 'function'
    || typeof FFT_HELPERS.appendBoundedPhaseHistory !== 'function'
    || typeof FFT_HELPERS.appendBoundedDiagnosticHistory !== 'function'
    || typeof FFT_HELPERS.equivalentCyclePhaseDirections !== 'function'
    || typeof FFT_HELPERS.targetComponentPowerVisuals !== 'function'
    || typeof FFT_HELPERS.coherentComponentSamples !== 'function'
    || typeof FFT_HELPERS.spectrogramFrequencyView !== 'function'
    || typeof FFT_HELPERS.spectrogramAnalysisConfig !== 'function'
    || typeof FFT_HELPERS.spectrogramAnalysisWindowConfig !== 'function'
    || typeof FFT_HELPERS.spectrogramFocusedAnalysisConfig !== 'function'
    || typeof FFT_HELPERS.focusedPowerDensity !== 'function'
    || typeof FFT_HELPERS.spectrogramColorContextConfig !== 'function'
    || typeof FFT_HELPERS.spectrogramColorBounds !== 'function'
    || typeof FFT_HELPERS.knobDragStepDelta !== 'function'
    || typeof FFT_HELPERS.fftTimeStabilityConfig !== 'function'
    || typeof FFT_HELPERS.appendFftStabilityHistory !== 'function'
    || typeof FFT_HELPERS.fftStabilityHistoryWindow !== 'function'
    || typeof FFT_HELPERS.meanFftPowerSnapshots !== 'function'
    || typeof FFT_HELPERS.fftFocusedFrequencyGrid !== 'function'
    || typeof FFT_HELPERS.fftPowerBins !== 'function'
    || typeof FFT_HELPERS.interpolateSpectrogramPower !== 'function'
    || typeof FFT_HELPERS.spectrogramGridTimestampMs !== 'function'
    || typeof FFT_HELPERS.spectrogramCoverageColumns !== 'function'
    || typeof FFT_HELPERS.mergeSpectrogramColumns !== 'function'
    || typeof FFT_HELPERS.magnitudePowerDensityUv2PerHz !== 'function'
    || typeof FFT_HELPERS.spectrogramTickValues !== 'function'
    || typeof FFT_HELPERS.monotonicChunkSamples !== 'function'
) {
    throw new Error('EEG FFT helper generation mismatch; reload the dashboard assets together.');
}

const flightdeckRenderCounters = {
    ingress_chunks: 0,
    stream_frames: 0,
    fft_frames: 0,
    spectrogram_frames: 0,
    phase_frames: 0,
    coherent_frames: 0,
    headmap_frames: 0,
};

function flightdeckRendererActive(renderKey) {
    return typeof window.isFlightdeckRendererActive !== 'function'
        || window.isFlightdeckRendererActive(renderKey);
}

function dashboardViewActive(viewId) {
    return typeof window.isDashboardViewActive === 'function'
        ? window.isDashboardViewActive(viewId)
        : document.getElementById(viewId)?.classList.contains('active') === true;
}

function experimentRendererActive() {
    return dashboardViewActive('view-experiments') && !document.hidden;
}

// B2 (fold-aware Campaign blocks): a Campaign-page block inside a closed fold (<details>) draws
// nothing and computes nothing for itself; opening the fold redraws it once from the buffers
// (the toggle listener below). The fold test is VisiblePoll's own (core/visible_poll.js
// panelShown), not a copy. With no fold around a block this equals experimentRendererActive().
const EXPERIMENT_BLOCK_ELEMENTS = {
    spectrogram: 'experimentSpectrogramCanvas',
    headmap: 'experimentHeadHeatmapCanvas',
    polar: 'experimentPolarRow',
};
function experimentBlockActive(block) {
    if(!experimentRendererActive()) return false;
    const shown = window.VisiblePoll && typeof window.VisiblePoll.panelShown === 'function' ? window.VisiblePoll.panelShown : null;
    const id = EXPERIMENT_BLOCK_ELEMENTS[block];
    return !shown || !id || !document.getElementById(id) || shown(id);
}

function phaseRendererActive() {
    return flightdeckRendererActive('phase');
}

function coherentRendererActive() {
    return flightdeckRendererActive('coherent');
}

let lastRejectedFilterPayloadSignature = null;
let lastRejectedSourcePayloadSignature = null;
let lastEegPipelineSignature = null;
let fftReadyLogged = false;
let fftSignalSignature = null;
let liveSignalState = 'NORMAL_EEG';
const EEG_DISPLAY_STARTUP_SETTLING_SECONDS = 1.0;
let eegDisplaySettlingArmed = false;
let eegDisplaySettlingRemainingSamples = null;
let eegDisplaySettlingSampleRateHz = null;

function normalizeBoardPayloadSource(value) {
    const normalized = String(value || '').trim().toLowerCase();
    return ['hardware', 'emulator'].includes(normalized) ? normalized : 'unknown';
}

function renderEegSourceAuthority({ source = currentBoardSource, connected = boardActive, hardware_identifier = null } = {}) {
    const badge = document.getElementById('eegSourceAuthorityBadge');
    const detail = document.getElementById('eegSourceAuthorityDetail');
    if(!badge) return;
    const normalized = normalizeBoardPayloadSource(source);
    const active = connected === true && normalized !== 'unknown';
    // While an activate request is outstanding (boardConnecting) and no
    // source is active yet, show a connecting-shaped state rather than the
    // idle-sounding "NO ACTIVE EEG SOURCE" copy -- that copy reads as though
    // nothing is happening, when a connect attempt is in progress.
    const connecting = !active && boardConnecting === true;
    badge.className = `signal-authority-badge ${active ? `signal-authority-badge--${normalized}` : connecting ? 'signal-authority-badge--attention' : 'signal-authority-badge--idle'}`;
    badge.textContent = active
        ? (normalized === 'hardware' ? 'REAL CYTON + DAISY' : 'SYNTHETIC EMULATOR')
        : connecting ? 'CONNECTING…' : 'NO ACTIVE EEG SOURCE';
    if(detail) {
        detail.textContent = active
            ? `${hardware_identifier || (normalized === 'hardware' ? 'Physical board' : 'Application emulator')} · incoming payloads locked to this source`
            : connecting
                ? 'Connecting to the EEG source now - this can take a little while, especially for real hardware.'
                : 'Signal panels wait for an authoritative source before accepting samples.';
    }
}

function renderLiveSignalState(state, context = {}) {
    const normalized = ['NORMAL_EEG', 'IMPEDANCE_TEST', 'CONFIGURATION_UNSAFE'].includes(state)
        ? state
        : 'NORMAL_EEG';
    const changed = normalized !== liveSignalState;
    liveSignalState = normalized;
    const banner = document.getElementById('signalStateBanner');
    const headline = document.getElementById('signalStateHeadline');
    const detail = document.getElementById('signalStateDetail');
    if(banner) {
        banner.hidden = normalized === 'NORMAL_EEG';
        banner.classList.toggle('signal-state-banner--unsafe', normalized === 'CONFIGURATION_UNSAFE');
    }
    if(normalized === 'IMPEDANCE_TEST') {
        if(headline) headline.textContent = 'IMPEDANCE TEST SIGNAL';
        const channel = Number(context.channel);
        const index = Number(context.index);
        const total = Number(context.total);
        const progress = Number.isInteger(channel)
            ? `Measuring CH${channel}${Number.isInteger(index) && Number.isInteger(total) ? ` · ${index}/${total}` : ''}`
            : 'Lead-off measurement active';
        if(detail) detail.textContent = `31.5-Hz lead-off injection · ${progress} · Not ordinary EEG · display filter remains active`;
    } else if(normalized === 'CONFIGURATION_UNSAFE') {
        if(headline) headline.textContent = 'CONFIGURATION RECOVERY REQUIRED';
        if(detail) detail.textContent = 'Not normal EEG · Recording blocked';
    }
    if(changed) {
        resetStreamSignalDisplay();
        resetExperimentPolarSignalDisplay();
        resetPhase50Diagnostic();
    }
}

// EEG stream-loss banner. Deliberately a separate DOM element and
// function from renderLiveSignalState/signalStateBanner (impedance/QC
// messaging) above -- per D16_DESIGN_TO_CODE_PLAN_2026-09-08.md S5, an
// operator must never read a cable fault as a contact/impedance problem.
// Driven by the transport-level "eeg_stream_loss" websocket event, not by a
// polling/emulator-switch proxy.
function renderEegStreamLossState(active, context = {}) {
    const banner = document.getElementById('eegStreamLossBanner');
    if(!banner) return;
    banner.hidden = !active;
    if(!active) return;
    const detail = document.getElementById('eegStreamLossDetail');
    if(detail) {
        const thresholdS = Number(context.threshold_s);
        const gapSeconds = Number.isFinite(thresholdS) ? thresholdS.toFixed(1) : '5.0';
        // UX_CLARITY_TEST_LIST.md state 25: was two sentences, and led with
        // a negative ("nothing was stopped") before the fact that explains
        // it. One sentence: what happened, in words a first-time operator
        // already knows. The full run-stop bookkeeping (whether a Run was
        // active, whether the stop succeeded) stays on the diagnostic event
        // payload below for review -- it is not dropped, only moved off the
        // operator-facing line.
        detail.textContent = `No EEG data for over ${gapSeconds} seconds - check the board connection.`;
    }
    reportEegDiagnostic('eeg_stream_loss', 'error', 'EEG connection lost', context);
}

// fix: hide a stale red banner once real
// EEG data resumes flowing. This is purely a UI clear -- it does not touch
// BrainFlowManager.stream_loss_detected's "no auto-clear" latch
// which stays exactly as designed and only resets on a fresh stream start.
function clearEegStreamLossStateIfActive() {
    const banner = document.getElementById('eegStreamLossBanner');
    if(!banner || banner.hidden) return;
    renderEegStreamLossState(false);
}

// VR-link-loss banner render path, stubbed ready for the separate
// dispatch to drive it from its own detection event -- not wired to any
// detector here. Present so the two banners share one visual contract.
function renderVrLinkLossState(active, context = {}) {
    const banner = document.getElementById('vrLinkLossBanner');
    if(!banner) return;
    banner.hidden = !active;
}

function beginEegDisplaySettling() {
    eegDisplaySettlingArmed = true;
    eegDisplaySettlingRemainingSamples = null;
    eegDisplaySettlingSampleRateHz = null;
    const banner = document.getElementById('eegDisplaySettlingBanner');
    const detail = document.getElementById('eegDisplaySettlingDetail');
    if(banner) banner.hidden = false;
    if(detail) detail.textContent = 'Waiting for first EEG samples…';
}

function cancelEegDisplaySettling() {
    eegDisplaySettlingArmed = false;
    eegDisplaySettlingRemainingSamples = null;
    eegDisplaySettlingSampleRateHz = null;
    const banner = document.getElementById('eegDisplaySettlingBanner');
    if(banner) banner.hidden = true;
}

function applyEegDisplaySettling(data) {
    if(!eegDisplaySettlingArmed) return true;
    const sampleRateHz = Number(data?.sample_rate_hz);
    const sampleCount = Array.isArray(data?.data) ? data.data.length : 0;
    if(!Number.isFinite(sampleRateHz) || sampleRateHz <= 0 || sampleCount <= 0) return false;
    if(eegDisplaySettlingRemainingSamples === null || eegDisplaySettlingSampleRateHz !== sampleRateHz) {
        eegDisplaySettlingSampleRateHz = sampleRateHz;
        eegDisplaySettlingRemainingSamples = Math.max(1, Math.round(sampleRateHz * EEG_DISPLAY_STARTUP_SETTLING_SECONDS));
    }
    const discarded = Math.min(sampleCount, eegDisplaySettlingRemainingSamples);
    for(const field of ['data', 'fft_data', 'spectrogram_data', 'polar_data']) {
        if(Array.isArray(data[field])) data[field] = data[field].slice(discarded);
    }
    data.phase_cycle_diagnostic = null;
    eegDisplaySettlingRemainingSamples -= discarded;
    const detail = document.getElementById('eegDisplaySettlingDetail');
    if(detail) {
        detail.textContent = eegDisplaySettlingRemainingSamples > 0
            ? `Stabilizing initial signal · ${(eegDisplaySettlingRemainingSamples / sampleRateHz).toFixed(1)} s remaining`
            : 'Initial one-second display transient cleared · live display starting';
    }
    if(eegDisplaySettlingRemainingSamples <= 0) cancelEegDisplaySettling();
    return data.data.length > 0;
}

window.getEegDisplaySettlingState = () => ({
    active: eegDisplaySettlingArmed,
    remaining_samples: eegDisplaySettlingRemainingSamples,
    sample_rate_hz: eegDisplaySettlingSampleRateHz,
    duration_seconds: EEG_DISPLAY_STARTUP_SETTLING_SECONDS,
});

function acceptAuthoritativeEegPayload(data = {}) {
    const incomingSource = normalizeBoardPayloadSource(data.source);
    const authoritativeSource = normalizeBoardPayloadSource(currentBoardSource);
    const accepted = boardActive === true
        && incomingSource !== 'unknown'
        && incomingSource === authoritativeSource;
    if(accepted) {
        lastRejectedSourcePayloadSignature = null;
        return true;
    }
    const signature = `${incomingSource}:${authoritativeSource}:${boardActive}`;
    if(signature !== lastRejectedSourcePayloadSignature) {
        lastRejectedSourcePayloadSignature = signature;
        reportEegDiagnostic(
            'eeg_source_payload_rejected',
            'warning',
            `Rejected ${incomingSource} EEG samples; authoritative source is ${boardActive ? authoritativeSource : 'idle'}`,
            {
                payload_source: incomingSource,
                authoritative_source: authoritativeSource,
                board_active: boardActive,
            },
        );
    }
    return false;
}

window.renderEegSourceAuthority = renderEegSourceAuthority;
renderEegSourceAuthority();

function visibleEegRange(seriesItems, fallbackRange) {
    const endTimestampMs = Number(streamDisplayClockMs);
    const startTimestampMs = endTimestampMs - Number(streamWindowMs || STREAM_DEFAULT_WINDOW_MS);
    const series = (seriesItems || []).map(item => item?.series || item).filter(Boolean);
    return FFT_HELPERS.visibleSeriesRange(series, startTimestampMs, endTimestampMs) || fallbackRange;
}

function mainEegYRange(range) {
    return eegYRange(visibleEegRange(activeMainStreamSeries, range), {
        minSpan: window.streamUseDb ? STREAM_MAIN_MIN_SPAN_DB : STREAM_MAIN_MIN_SPAN_UV,
    });
}

function channelEegYRangeForIndex(channelIndex) {
    return range => eegYRange(visibleEegRange([gridTimeSeries[channelIndex]], range), {
        minSpan: window.streamUseDb ? STREAM_GRID_MIN_SPAN_DB : STREAM_GRID_MIN_SPAN_UV,
    });
}

function whitenedEegYRange(range) {
    return eegYRange(visibleEegRange(activeWhitenedStreamSeries, range), {
        minSpan: window.streamUseDb ? STREAM_MAIN_MIN_SPAN_DB : STREAM_MAIN_MIN_SPAN_UV,
    });
}

function resetFftState({ clearBuffer = true } = {}) {
    if (clearBuffer) {
        fftBuffer = [];
        fftReadyLogged = false;
        fftSignalMode = null;
        fftSignalModeSamples = 0;
        fftSignalSignature = null;
    }
    fftDisplayMaxMagUv = FFT_SCALE_MIN_UV;
    fftScaleLastUpdateAtMs = null;
    fftLastDrawAt = 0;
    fftStabilityHistory = [];
    fftAnalysisSignature = null;
    if(fftControlDrawFrame !== null) cancelAnimationFrame(fftControlDrawFrame);
    fftControlDrawFrame = null;
    fftRendererModel = null;
    renderFftComponentReadout();
    updateFlightdeckFftOverlay();
}

let flightdeckFftWaitingMessage = null;

function flightdeckFftWaitingText() {
    if(flightdeckFftWaitingMessage) return flightdeckFftWaitingMessage;
    if(fftBuffer.length < FFT_SIZE) return `EEG live — filling spectrum window (${fftBuffer.length}/${FFT_SIZE})`;
    return null;
}

function updateFlightdeckFftOverlay(message = flightdeckFftWaitingText()) {
    ['flightdeckFftOverlay', 'flightdeckFftWhitenedOverlay'].forEach(id => {
        const overlay = document.getElementById(id);
        if(!overlay) return;
        overlay.hidden = !message;
        if(message) overlay.textContent = message;
    });
}

window.setFlightdeckFftWaitingMessage = function(message = null) {
    flightdeckFftWaitingMessage = message || null;
    updateFlightdeckFftOverlay();
};

window.processFftPreWhitening = function(mags, sampleRate, frequenciesHz = null) {
    if (window.currentNormalizationMode === 'raw') return mags;
    
    const nyquist = sampleRate / 2;
    const binHz = sampleRate / (mags.length * 2);
    const whitened_mags = new Float32Array(mags.length);
    
    for (let i = 0; i < mags.length; i++) {
        const freq = Number(frequenciesHz?.[i]) || (i * binHz);
        const f_ratio = Math.max(freq, 1) / nyquist;
        
        if (window.currentNormalizationMode === 'strict') {
            // Power * f_ratio equates to Magnitude * sqrt(f_ratio)
            whitened_mags[i] = mags[i] * Math.pow(f_ratio, 0.5);
        } else if (window.currentNormalizationMode === 'fractional') {
            // Power * sqrt(f_ratio) equates to Magnitude * (f_ratio ^ 0.25)
            whitened_mags[i] = mags[i] * Math.pow(f_ratio, 0.25);
        }
    }
    return whitened_mags;
};

function filterModeLabel(mode) {
    return ({ raw: 'Raw', notch: 'Notch', hp: 'High-Pass', full: 'Full' })[mode] || String(mode || 'Unknown');
}

function syncFilterButtons() {
    document.querySelectorAll('#filterSegmentedControl button').forEach(btn => {
        const isActive = btn.dataset.value === eegFilterMode;
        const isPending = btn.dataset.value === eegPendingFilterMode;
        btn.classList.toggle('active', isActive);
        btn.classList.toggle('pending', isPending);
        btn.setAttribute('aria-pressed', isActive ? 'true' : 'false');
        btn.setAttribute('aria-busy', isPending ? 'true' : 'false');
    });
}

function updateFilterLabel() {
    const label = document.getElementById('filterLabel');
    if (!label) return;
    if(eegPendingFilterMode) {
        label.textContent = `Switching ${filterModeLabel(eegFilterMode)} → ${filterModeLabel(eegPendingFilterMode)}; backend processing pending`;
        return;
    }
    const mode = String(eegEnvNoiseMode || '').toLowerCase();
    const profile = String(eegFilterProfile || '').toLowerCase();
    const isOpenBciProfile = profile.includes('openbci');
    let filterText = `${eegMainsFreqHz} Hz notch`;
    if (isOpenBciProfile && (mode === '50_and_60' || mode === 'both' || mode === '50_60')) {
        filterText = '50/60 noise removal';
    } else if (isOpenBciProfile) {
        filterText = `${eegMainsFreqHz} Hz noise removal`;
    }

    if (eegFilterMode === 'raw') {
        label.textContent = 'Raw (no display filtering)';
    } else if (eegFilterMode === 'notch') {
        label.textContent = `Filtered (${filterText} only; DC and slow drift remain)`;
    } else if (eegFilterMode === 'hp') {
        label.textContent = `Filtered (5 Hz High-Pass)`;
    } else {
        label.textContent = `Filtered (OpenBCI 5-50 + ${filterText})`;
    }
    if(fftSignalMode === eegFilterMode && fftSignalModeSamples < FFT_SIZE && fftBuffer.length > 0) {
        label.textContent += `; FFT rolling live ${fftSignalModeSamples}/${FFT_SIZE} current-mode samples`;
    }
}

function syncFilterMetadata(source = {}, { streamPayload = false } = {}) {
    let acceptStreamPayload = true;
    if (Object.prototype.hasOwnProperty.call(source, 'mains_interference_enabled')) {
        eegMainsInterferenceEnabled = typeof source.mains_interference_enabled === 'boolean'
            ? source.mains_interference_enabled
            : null;
    }
    if (Number.isFinite(Number(source.mains_freq_hz)) && Number(source.mains_freq_hz) > 0) {
        const nextMainsFreqHz = normalizeMainsFrequencyHz(source.mains_freq_hz);
        eegMainsFreqHz = nextMainsFreqHz;
    }
    if (typeof source.filter_mode === 'string') {
        const nextFilterMode = source.filter_mode;
        const isUnfilteredWarmup = streamPayload
            && nextFilterMode !== 'raw'
            && source.display_mode === 'raw_warmup';
        const isReportedUnfiltered = streamPayload && source.filter_applied === false;
        if(isUnfilteredWarmup || isReportedUnfiltered) {
            acceptStreamPayload = false;
            const rejectionReason = isUnfilteredWarmup ? 'raw_warmup' : 'filter_not_applied';
            const signature = `${nextFilterMode}:${eegPendingFilterMode || ''}:${rejectionReason}`;
            if(signature !== lastRejectedFilterPayloadSignature) {
                lastRejectedFilterPayloadSignature = signature;
                reportEegDiagnostic(
                    'eeg_payload_rejected',
                    'warning',
                    `Rejected ${nextFilterMode} EEG payload (${rejectionReason})`,
                    {
                        requested_filter_mode: eegPendingFilterMode,
                        payload_filter_mode: nextFilterMode,
                        display_mode: source.display_mode,
                        pipeline: source.display_pipeline_version,
                    },
                );
            }
        } else if(streamPayload) {
            lastRejectedFilterPayloadSignature = null;
            eegFilterMode = nextFilterMode;
            if(eegPendingFilterMode === nextFilterMode) eegPendingFilterMode = null;
        } else if(!eegPendingFilterMode) {
            eegFilterMode = nextFilterMode;
        }
        syncFilterButtons();
    }
    if (typeof source.filter_profile === 'string' && source.filter_profile.length > 0) {
        eegFilterProfile = source.filter_profile;
    }
    if (typeof source.env_noise_mode === 'string' && source.env_noise_mode.length > 0) {
        eegEnvNoiseMode = source.env_noise_mode;
    }
    updateFilterLabel();
    syncMainsFrequencyControls();
    return { acceptStreamPayload };
}

window.requestEegFilterMode = function(mode) {
    const nextFilterMode = String(mode || '').toLowerCase();
    if(!['raw', 'notch', 'hp', 'full'].includes(nextFilterMode)) return false;
    if(nextFilterMode === eegFilterMode && !eegPendingFilterMode) return true;
    if(nextFilterMode === eegPendingFilterMode) return true;
    eegPendingFilterMode = nextFilterMode;
    syncFilterButtons();
    updateFilterLabel();
    reportEegDiagnostic(
        'eeg_filter_requested',
        'info',
        `EEG backend filter requested: ${filterModeLabel(eegFilterMode)} → ${filterModeLabel(nextFilterMode)}; plots reset when tagged samples arrive`,
        { active_filter_mode: eegFilterMode, requested_filter_mode: nextFilterMode },
    );
    // Filter mutation is explicit. Generic reconnect/timebase/source config
    // must never overwrite the backend filter from a stale page default.
    if(!sendWsConfig({ filter_mode: nextFilterMode })) {
        eegPendingFilterMode = null;
        syncFilterButtons();
        updateFilterLabel();
        reportEegDiagnostic(
            'eeg_filter_request_failed',
            'error',
            'EEG filter request was not sent because the WebSocket is disconnected',
            { active_filter_mode: eegFilterMode, requested_filter_mode: nextFilterMode },
        );
        return false;
    }
    return true;
};

function millisPerPixelForWindow(canvas, targetWindowMs, fallback) {
    const width = Number(canvas?.clientWidth || canvas?.width || 0);
    return FFT_HELPERS.millisPerPixelForWindow(width, targetWindowMs, fallback);
}

function applyStreamMillisPerPixel(chart, canvas, defaultMillisPerPixel) {
    if(!chart?.options) return;
    chart.options.millisPerPixel = millisPerPixelForWindow(canvas, streamWindowMs, defaultMillisPerPixel);
}

function padStreamTimePart(value, width = 2) {
    return String(value).padStart(width, '0');
}

function streamAxisMarkerConfig() {
    return STREAM_AXIS_MARKER_CONFIG_BY_WINDOW_MS[streamWindowMs]
        || STREAM_AXIS_MARKER_CONFIG_BY_WINDOW_MS[STREAM_DEFAULT_WINDOW_MS];
}

function formatStreamAxisTime(timestampMs) {
    const date = new Date(timestampMs);
    const hours = padStreamTimePart(date.getHours());
    const minutes = padStreamTimePart(date.getMinutes());
    const seconds = padStreamTimePart(date.getSeconds());
    const millis = padStreamTimePart(date.getMilliseconds(), 3);

    if(streamWindowMs <= 2000) return `${hours}:${minutes}:${seconds}.${millis}`;
    return `${hours}:${minutes}:${seconds}`;
}

function hiddenStreamTimestampFormatter() {
    return '';
}

function renderStreamMinuteMarkersForLayer(layer, canvas, fallbackMillisPerPixel, compact = false) {
    if(!layer || !canvas) return;
    const width = Number(canvas.clientWidth || canvas.width || 0);
    if(!Number.isFinite(width) || width <= 40) {
        layer.innerHTML = '';
        return;
    }
    const millisPerPixel = FFT_HELPERS.millisPerPixelForWindow(
        width,
        streamWindowMs,
        fallbackMillisPerPixel
    );
    const visibleMs = width * millisPerPixel;
    const nowMs = streamDisplayClockMs;
    const config = streamAxisMarkerConfig();
    const tickMs = Math.max(1, Number(config.tickMs) || 1000);
    const labelEveryTicks = Math.max(1, Number(config.labelEveryTicks) || 1);
    const majorEveryMs = Math.max(tickMs, Number(config.majorEveryMs) || tickMs);
    const labelEveryMs = tickMs * labelEveryTicks;
    const firstTickMs = Math.ceil((nowMs - visibleMs) / tickMs) * tickMs;
    const lastTickMs = Math.floor(nowMs / tickMs) * tickMs;
    const parts = [];
    for(let markerMs = firstTickMs; markerMs <= lastTickMs; markerMs += tickMs) {
        const x = width - ((nowMs - markerMs) / millisPerPixel);
        if(x < 0 || x > width) continue;
        const roundedX = Math.round(x * 10) / 10;
        const isMajor = Math.abs(markerMs % majorEveryMs) < tickMs / 2;
        const showLabel = !compact && Math.abs(markerMs % labelEveryMs) < tickMs / 2;
        const markerClasses = [
            'stream-axis-marker',
            isMajor ? 'stream-axis-marker--major' : '',
            compact ? 'stream-axis-marker--compact' : '',
        ].filter(Boolean).join(' ');
        const label = showLabel
            ? `<span class="stream-axis-label">${formatStreamAxisTime(markerMs)}</span>`
            : '';
        parts.push(`<span class="${markerClasses}" style="left:${roundedX}px">${label}</span>`);
    }
    layer.innerHTML = parts.join('');
}

function renderStreamMinuteMarkers() {
    if(!flightdeckRendererActive('stream')) return false;
    renderStreamMinuteMarkersForLayer(
        document.getElementById('streamMinuteMarkers'),
        document.getElementById('eegCanvas'),
        STREAM_DEFAULT_MILLIS_PER_PIXEL
    );
    gridStreamCanvases.forEach((canvas, index) => {
        const layer = document.getElementById(`chMinuteMarkers${index}`);
        const wrapper = document.getElementById(`chStreamWrapper${index}`);
        const visible = wrapper && wrapper.style.display !== 'none' && wrapper.offsetParent !== null;
        if(!visible) {
            if(layer) layer.innerHTML = '';
            return;
        }
        renderStreamMinuteMarkersForLayer(layer, canvas, STREAM_GRID_DEFAULT_MILLIS_PER_PIXEL, true);
    });
}

function renderStreamCharts() {
    if(!flightdeckRendererActive('stream')) return false;
    const mainCanvas = document.getElementById('eegCanvas');
    const whitenedCanvas = document.getElementById('eegCanvasWhitened');
    if(mainCanvas && typeof smoothie.render === 'function') {
        // Recompute millisPerPixel from the canvas's CURRENT layout width on
        // every frame, not only on a 'resize' event. Fullscreen toggles and
        // browser-zoom changes can change canvas.clientWidth without firing
        // (or without firing in time) a window 'resize' listener; the
        // axis/minute-marker layer already recomputes its own width->time
        // mapping fresh every frame (renderStreamMinuteMarkersForLayer), so a
        // stale chart.options.millisPerPixel here is what makes the plotted
        // data visibly lag behind its own time ticks
        // Re-deriving it here keeps the two in lockstep
        // regardless of what triggered the width change.
        applyStreamMillisPerPixel(smoothie, mainCanvas, STREAM_DEFAULT_MILLIS_PER_PIXEL);
        smoothie.render(mainCanvas, streamDisplayClockMs);
    }
    if(showPreWhitened && whitenedCanvas && typeof smoothieWhitened !== 'undefined' && typeof smoothieWhitened.render === 'function') {
        applyStreamMillisPerPixel(smoothieWhitened, whitenedCanvas, STREAM_DEFAULT_MILLIS_PER_PIXEL);
        smoothieWhitened.render(whitenedCanvas, streamDisplayClockMs);
    }
    gridSmoothies.forEach((chart, index) => {
        const canvas = gridStreamCanvases[index];
        const wrapper = document.getElementById(`chStreamWrapper${index}`);
        const visible = canvas && wrapper && wrapper.style.display !== 'none' && wrapper.offsetParent !== null;
        if(visible && typeof chart.render === 'function') {
            applyStreamMillisPerPixel(chart, canvas, STREAM_GRID_DEFAULT_MILLIS_PER_PIXEL);
            chart.render(canvas, streamDisplayClockMs);
        }
    });
    return true;
}

function startStreamDisplayAnimation() {
    if(!flightdeckRendererActive('stream')) return false;
    if(streamDisplayAnimationFrame !== null) return;
    const tick = (frameTimeMs) => {
        if(!flightdeckRendererActive('stream')) {
            streamDisplayAnimationFrame = null;
            streamDisplayLastFrameAt = null;
            return;
        }
        if(!streamRenderingPaused) {
            if(streamDisplayLastFrameAt === null) {
                streamDisplayLastFrameAt = frameTimeMs;
            }
            const elapsedMs = Math.max(0, frameTimeMs - streamDisplayLastFrameAt);
            streamDisplayLastFrameAt = frameTimeMs;
            streamDisplayClockMs += elapsedMs * streamDisplaySpeed;
            if(streamDisplaySpeed < 1 && streamLogicalWriteClockMs && streamDisplayClockMs > streamLogicalWriteClockMs) {
                streamDisplayClockMs = streamLogicalWriteClockMs;
            } else if(streamDisplaySpeed >= 1) {
                streamDisplayClockMs = Math.min(streamDisplayClockMs, Date.now() - 500);
            }
            consumeStreamPlaybackSamples();
        }
        
        const drift = streamLogicalWriteClockMs && streamDisplayClockMs ? streamLogicalWriteClockMs - streamDisplayClockMs : 0;
        const btnCatchUp = document.getElementById('btnStreamCatchUp');
        if (btnCatchUp) {
            btnCatchUp.disabled = drift < 500 && streamDisplaySpeed >= 1.0;
        }
        
        if (typeof updateStreamNavButtons === 'function') {
            updateStreamNavButtons();
        }

        renderStreamCharts();
        renderStreamMinuteMarkers();
        flightdeckRenderCounters.stream_frames += 1;
        streamDisplayAnimationFrame = requestAnimationFrame(tick);
    };
    streamDisplayAnimationFrame = requestAnimationFrame(tick);
    return true;
}

function stopStreamDisplayAnimation({ discardQueue = true } = {}) {
    if(streamDisplayAnimationFrame !== null) {
        cancelAnimationFrame(streamDisplayAnimationFrame);
        streamDisplayAnimationFrame = null;
    }
    streamDisplayLastFrameAt = null;
    if(discardQueue) streamPlaybackQueue = [];
}

function sendWsConfig(config = {}) {
    if(ws && ws.readyState === WebSocket.OPEN) {
        ws.send(JSON.stringify({ type: 'config', ...config }));
        return true;
    }
    return false;
}

function sendDashboardStreamConfig() {
    sendWsConfig({
        stream_window_ms: streamWindowMs,
        stream_source: streamSource,
    });
    return true;
}

function resetStreamVisualAverageBuffer() {
    streamVisualAverageBuffer = [];
    streamVisualAverageFactor = streamVisualAveragingFactorForDisplay();
}

function streamVisualAveragingFactorForDisplay() {
    // Disabled at user request to test raw data rendering in real time
    return 1;
}

function resetStreamPlaybackState(clearQueue = true) {
    // 500ms buffer latency to ensure perfectly smooth rendering at 1.0x speed
    streamDisplayClockMs = Date.now() - 500;
    streamDisplayLastFrameAt = null;
    if(clearQueue) {
        streamPlaybackQueue = [];
        resetStreamIngressClock();
        streamLogicalWriteClockMs = null;
    }
}

let streamLogicalWriteClockMs = null;
let streamIngressLastTimestampMs = null;
let streamIngressSampleRateHz = null;
let streamResumeHistoryRequestId = 0;

function resetStreamIngressClock() {
    streamIngressLastTimestampMs = null;
    streamIngressSampleRateHz = null;
}

function streamChunkTiming(sampleCount, sampleRateHz, receivedAtMs = Date.now()) {
    const count = Math.max(0, Math.floor(Number(sampleCount) || 0));
    const rate = Number(sampleRateHz);
    const received = Number(receivedAtMs);
    if(count === 0 || !Number.isFinite(rate) || rate <= 0 || !Number.isFinite(received)) {
        return null;
    }

    const stepMs = 1000 / rate;
    const receivedFirstTimestampMs = received - ((count - 1) * stepMs);
    const rateChanged = streamIngressSampleRateHz !== null
        && Math.abs(streamIngressSampleRateHz - rate) > 1e-9;
    let firstTimestampMs = receivedFirstTimestampMs;
    let reanchored = streamIngressLastTimestampMs === null || rateChanged;
    let arrivalDriftMs = 0;

    if(!reanchored) {
        firstTimestampMs = streamIngressLastTimestampMs + stepMs;
        const predictedLastTimestampMs = firstTimestampMs + ((count - 1) * stepMs);
        arrivalDriftMs = received - predictedLastTimestampMs;

        // Normal browser/network jitter must not distort nominal EEG sample
        // spacing. A long forward gap is different: it indicates a stopped or
        // disconnected source and should remain visible on the time axis.
        const reanchorThresholdMs = Math.max(1000, count * stepMs * 4);
        if(arrivalDriftMs > reanchorThresholdMs) {
            firstTimestampMs = receivedFirstTimestampMs;
            reanchored = true;
        }
    }

    const lastTimestampMs = firstTimestampMs + ((count - 1) * stepMs);
    streamIngressLastTimestampMs = lastTimestampMs;
    streamIngressSampleRateHz = rate;
    return {
        firstTimestampMs,
        lastTimestampMs,
        stepMs,
        arrivalDriftMs,
        reanchored,
    };
}

function enqueueIncomingStreamChunk(samples, sampleRateHz, receivedAtMs = Date.now()) {
    if(!Array.isArray(samples) || samples.length === 0) return null;
    const timing = streamChunkTiming(samples.length, sampleRateHz, receivedAtMs);
    if(!timing) return null;
    if(!flightdeckRendererActive('stream')) {
        streamLogicalWriteClockMs = timing.lastTimestampMs;
        streamPlaybackQueue = [];
        return timing;
    }
    for(let index = 0; index < samples.length; index++) {
        enqueueStreamPlaybackSample(
            samples[index],
            timing.firstTimestampMs + (index * timing.stepMs),
        );
    }
    return timing;
}

async function hydrateLiveStreamFromRecentHistory() {
    if(!flightdeckRendererActive('stream')) return false;
    const requestId = ++streamResumeHistoryRequestId;
    const targetClockMs = Date.now() - 500;
    const startMs = targetClockMs - streamWindowMs - 2000;
    try {
        const response = await fetch(
            `/api/stream/history?start_ts=${startMs / 1000}&end_ts=${targetClockMs / 1000}`,
        );
        if(!response.ok) return false;
        const payload = await response.json();
        if(requestId !== streamResumeHistoryRequestId || !flightdeckRendererActive('stream')) return false;
        clearLiveStreamDisplaySeries();
        let latestTimestampMs = null;
        (payload.chunks || []).forEach(chunk => {
            if(!Array.isArray(chunk.data) || !chunk.data.length) return;
            const rate = Math.max(1, Number(chunk.sample_rate_hz) || eegDisplaySampleRateHz || 125);
            const stepMs = 1000 / rate;
            let timestampMs = (Number(chunk.ts) * 1000) - (chunk.data.length * stepMs);
            chunk.data.forEach(sample => {
                timestampMs += stepMs;
                if(timestampMs >= startMs && timestampMs <= targetClockMs) {
                    appendAdaptiveLiveStreamSample(sample, timestampMs);
                    latestTimestampMs = timestampMs;
                }
            });
        });
        streamDisplayClockMs = targetClockMs;
        streamDisplayLastFrameAt = null;
        if(latestTimestampMs !== null && streamLogicalWriteClockMs === null) {
            streamLogicalWriteClockMs = latestTimestampMs;
        }
        renderStreamCharts();
        renderStreamMinuteMarkers();
        return true;
    } catch(error) {
        reportEegDiagnostic(
            'eeg_stream_resume_history_failed',
            'warning',
            error?.message || String(error),
        );
        return false;
    }
}

function capStreamPlaybackQueue() {
    if(streamPlaybackQueue.length > STREAM_PLAYBACK_QUEUE_MAX_SAMPLES) {
        streamPlaybackQueue.splice(0, streamPlaybackQueue.length - STREAM_PLAYBACK_QUEUE_MAX_SAMPLES);
        const firstQueued = streamPlaybackQueue[0];
        if(firstQueued && streamDisplayClockMs < firstQueued.timestampMs) {
            streamDisplayClockMs = firstQueued.timestampMs;
            streamLogicalWriteClockMs = firstQueued.timestampMs;
        }
    }
}

function enqueueStreamPlaybackSample(sample, timestampMs = Date.now()) {
    const sampleTimestampMs = Number(timestampMs);
    const queuedTimestampMs = Number.isFinite(sampleTimestampMs) ? sampleTimestampMs : Date.now();
    streamLogicalWriteClockMs = queuedTimestampMs;
    
    if(streamPlaybackQueue.length === 0) {
        if(!Number.isFinite(streamDisplayClockMs)) {
            streamDisplayClockMs = queuedTimestampMs;
        }
    }
    streamPlaybackQueue.push({ sample, timestampMs: queuedTimestampMs });
    capStreamPlaybackQueue();
}

function consumeStreamPlaybackSamples() {
    if(streamRenderingPaused || !streamPlaybackQueue.length) return;
    
    let consumed = 0;
    while(streamPlaybackQueue.length > 0 && streamPlaybackQueue[0].timestampMs <= streamDisplayClockMs) {
        const queued = streamPlaybackQueue.shift();
        appendAdaptiveLiveStreamSample(queued.sample, queued.timestampMs);
        consumed++;
        
        // Failsafe to prevent UI lockup in case of massive backlog
        if (consumed > 5000) break;
    }
}

function normalizeStreamWindowMs(value) {
    const parsed = Number(value);
    if(!Number.isFinite(parsed)) return STREAM_DEFAULT_WINDOW_MS;
    if(STREAM_WINDOW_MS_OPTIONS.includes(parsed)) return parsed;
    const asSeconds = parsed * 1000;
    return STREAM_WINDOW_MS_OPTIONS.includes(asSeconds) ? asSeconds : STREAM_DEFAULT_WINDOW_MS;
}

function normalizeStreamSpeed(value) {
    const parsed = Number(value);
    if(!Number.isFinite(parsed) || parsed <= 0) return STREAM_DEFAULT_SPEED;
    const matched = STREAM_SPEED_OPTIONS.find(option => Math.abs(option - parsed) < 1e-6);
    return matched ?? STREAM_DEFAULT_SPEED;
}

function normalizeStreamSource(value) {
    const normalized = String(value || STREAM_SOURCE_LIVE).trim().toLowerCase();
    return STREAM_SOURCE_OPTIONS.includes(normalized) ? normalized : STREAM_SOURCE_LIVE;
}

function normalizeMainsFrequencyHz(value) {
    return Number(value) === 60 ? 60 : 50;
}

function syncMainsFrequencyControls() {
    const sdAvailable = emulatorSdStreamSourceAvailable();
    document.querySelectorAll('[data-mains-frequency-hz]').forEach(button => {
        const hz = normalizeMainsFrequencyHz(button.dataset.mainsFrequencyHz);
        const isActive = hz === normalizeMainsFrequencyHz(eegMainsFreqHz);
        button.classList.toggle('active', isActive);
        button.setAttribute('aria-pressed', isActive ? 'true' : 'false');
        button.disabled = !sdAvailable;
    });
}

function emulatorSdStreamSourceAvailable() {
    return boardActive && currentBoardSource === 'emulator';
}

function resetStreamSourceDisplay() {
    resetStreamSignalDisplay();
    resetExperimentPolarSignalDisplay();
    resetPhase50Diagnostic();
}

function resetStreamSignalDisplay({ resetSpectrogram = true } = {}) {
    resetFftState();
    if(resetSpectrogram) resetSpectrogramSignalDisplay();
    eegBuffer = [];
    resetStreamVisualAverageBuffer();
    resetStreamPlaybackState(true);
    clearLiveStreamDisplaySeries();
    streamLastDisplayMode = null;
}

function handleStreamDisplayModeTransition(nextDisplayMode) {
    const incomingMode = String(nextDisplayMode || '').trim();
    if(!incomingMode) return;
    streamLastDisplayMode = incomingMode;
}

function syncStreamSourceControls() {
    const sdAvailable = emulatorSdStreamSourceAvailable();
    const emulatorControlsVisible = boardActive && currentBoardSource === 'emulator';
    const syntheticControls = document.getElementById('syntheticLineSourceControls');
    const dashboardControls = document.getElementById('dashboardSourceControls');
    if(syntheticControls) syntheticControls.hidden = !emulatorControlsVisible;
    if(dashboardControls) dashboardControls.hidden = !emulatorControlsVisible;
    let forcedLive = false;
    if(!sdAvailable && streamSource !== STREAM_SOURCE_LIVE) {
        streamSource = STREAM_SOURCE_LIVE;
        resetStreamSourceDisplay();
        forcedLive = true;
    }
    document.querySelectorAll('[data-stream-source]').forEach(button => {
        const source = normalizeStreamSource(button.dataset.streamSource);
        const isActive = source === streamSource;
        const disabled = !sdAvailable;
        button.classList.toggle('active', isActive);
        button.setAttribute('aria-pressed', isActive ? 'true' : 'false');
        button.disabled = disabled;
    });
    syncMainsFrequencyControls();
    return forcedLive;
}

window.setStreamSource = function(source) {
    const nextSource = normalizeStreamSource(source);
    if(nextSource === STREAM_SOURCE_EMULATOR_SD && !emulatorSdStreamSourceAvailable()) {
        syncStreamSourceControls();
        return;
    }
    if(nextSource !== streamSource) {
        streamSource = nextSource;
        resetStreamSourceDisplay();
    }
    syncStreamSourceControls();
    sendDashboardStreamConfig();
};

window.setMainsFrequency = async function(hz) {
    const nextHz = normalizeMainsFrequencyHz(hz);
    if(nextHz === normalizeMainsFrequencyHz(eegMainsFreqHz)) {
        syncMainsFrequencyControls();
        return;
    }
    const previousHz = normalizeMainsFrequencyHz(eegMainsFreqHz);
    eegMainsFreqHz = nextHz;
    syncMainsFrequencyControls();
    updateFilterLabel();
    try {
        const result = await apiPost('/api/emulator/mains_frequency', { hz: nextHz });
        syncFilterMetadata(result);
        if(result.emulator) renderEmulatorStatus(result.emulator);
        log(`Emulator line-power source set to ${nextHz} Hz; Notch/Full still remove both 50 and 60 Hz`, 'success');
    } catch (err) {
        eegMainsFreqHz = previousHz;
        syncMainsFrequencyControls();
        updateFilterLabel();
        log(`Line power update error: ${err.message}`, 'error');
    }
};

window.updateStreamTimeScale = function() {
    const mainCanvas = document.getElementById('eegCanvas');
    const whitenedCanvas = document.getElementById('eegCanvasWhitened');
    if (typeof smoothie !== 'undefined' && mainCanvas) {
        applyStreamMillisPerPixel(smoothie, mainCanvas, STREAM_DEFAULT_MILLIS_PER_PIXEL);
    }
    if (typeof smoothieWhitened !== 'undefined' && whitenedCanvas) {
        applyStreamMillisPerPixel(smoothieWhitened, whitenedCanvas, STREAM_DEFAULT_MILLIS_PER_PIXEL);
    }
    for(let i=0; i<gridSmoothies.length; i++) {
        if (gridSmoothies[i] && gridStreamCanvases[i]) {
            applyStreamMillisPerPixel(gridSmoothies[i], gridStreamCanvases[i], STREAM_GRID_DEFAULT_MILLIS_PER_PIXEL);
        }
    }
    document.querySelectorAll('[data-stream-window-ms]').forEach(button => {
        const isActive = Number(button.dataset.streamWindowMs) === streamWindowMs;
        button.classList.toggle('active', isActive);
        button.setAttribute('aria-pressed', isActive ? 'true' : 'false');
    });
    document.querySelectorAll('[data-stream-speed]').forEach(button => {
        const isActive = Math.abs(Number(button.dataset.streamSpeed) - streamDisplaySpeed) < 1e-6;
        button.classList.toggle('active', isActive);
        button.setAttribute('aria-pressed', isActive ? 'true' : 'false');
    });
    syncStreamSourceControls();
    renderStreamMinuteMarkers();
};

window.setStreamWindow = function(secondsOrMs) {
    const nextWindowMs = normalizeStreamWindowMs(secondsOrMs);
    if(nextWindowMs === streamWindowMs) return;
    streamWindowMs = nextWindowMs;
    resetStreamVisualAverageBuffer();
    updateStreamTimeScale();
    sendDashboardStreamConfig();
};

window.setStreamSpeed = function(speed) {
    const nextSpeed = normalizeStreamSpeed(speed);
    if(nextSpeed === streamDisplaySpeed) return;
    streamDisplaySpeed = nextSpeed;
    resetStreamVisualAverageBuffer();
    updateStreamTimeScale();
};

// PM pm404: while a Run records, the server serves one history request at most its
// newest span and says so; say honestly that the older signal was not loaded.
function streamHistoryTruncationNote(response) {
    const header = response && response.headers ? response.headers.get('X-Stream-History-Truncated') : null;
    if(!header) return '';
    const span = /max_span_s=([0-9.]+)/.exec(header);
    const seconds = span ? Math.round(Number(span[1])) : null;
    return `Caught up: only the last ${seconds === null ? 'part' : `${seconds} s`} of the pause was loaded `
        + '(the server limits history while a Run records); older signal was not loaded.';
}

window.catchUpStream = async function() {
    if(!streamLogicalWriteClockMs) {
        resetStreamPlaybackState();
        return;
    }
    
    // Maintain a 500ms latency buffer so that 1.0x playback remains perfectly smooth
    const targetClock = streamLogicalWriteClockMs - 500;
    if (streamDisplayClockMs >= targetClock) return; // Already caught up
    
    const previousClockMs = streamDisplayClockMs;
    streamDisplayClockMs = targetClock;
    
    // To instantly populate the chart when jumping forward...
    // We want to push the samples that are older than targetClock into the chart.
    // The samples newer than targetClock should REMAIN in the queue!
    const samplesToPush = [];
    const samplesToKeep = [];
    for(let i=0; i<streamPlaybackQueue.length; i++) {
        if(streamPlaybackQueue[i].timestampMs <= targetClock) {
            samplesToPush.push(streamPlaybackQueue[i]);
        } else {
            samplesToKeep.push(streamPlaybackQueue[i]);
        }
    }
    
    const maxSamples = Math.ceil((streamWindowMs / 1000) * (eegDisplaySampleRateHz || 250));
    const chartFillData = samplesToPush.slice(-maxSamples);
    
    if(samplesToPush.length > maxSamples) {
        clearLiveStreamDisplaySeries();
    }
    for(let i=0; i<chartFillData.length; i++) {
        appendAdaptiveLiveStreamSample(chartFillData[i].sample, chartFillData[i].timestampMs);
    }
    
    streamPlaybackQueue = samplesToKeep;
    
    // Fetch missing historical data dynamically via Hybrid Disk-Loading API
    try {
        document.body.style.cursor = 'wait';
        // Expand the fetch window by 2 seconds to ensure no boundary gaps
        const res = await fetch(`/api/stream/history?start_ts=${(previousClockMs / 1000) - 2}&end_ts=${(streamDisplayClockMs / 1000) + 2}`);
        const historyNote = document.getElementById('streamHistoryNote');
        if (historyNote) historyNote.textContent = res.ok ? streamHistoryTruncationNote(res) : '';
        if (res.ok) {
            const data = await res.json();
            if (data.chunks && data.chunks.length > 0) {
                data.chunks.forEach(chunk => {
                    if(chunk.data && Array.isArray(chunk.data)) {
                        const chunkDurMs = 1000 * chunk.data.length / (eegDisplaySampleRateHz || 250);
                        const step = chunkDurMs / chunk.data.length;
                        let t = (chunk.ts * 1000) - chunkDurMs;
                        for (let sample of chunk.data) {
                            t += step;
                            // Only append samples we haven't already consumed from the live queue
                            if (t > previousClockMs && t <= streamDisplayClockMs) {
                                appendAdaptiveLiveStreamSample(sample, t);
                            }
                        }
                    }
                });
            }
        }
    } catch (err) {
        console.error("Failed to fetch stream history:", err);
    } finally {
        document.body.style.cursor = 'default';
    }
    
    if(streamRenderingPaused) {
        toggleStreamPause(false);
    }
    window.setStreamSpeed(1.0);
    
    renderStreamCharts();
    renderStreamMinuteMarkers();
    updateStreamNavButtons();
    
    const catchUpBtn = document.getElementById('btnStreamCatchUp');
    if (catchUpBtn) catchUpBtn.disabled = true;
};

window.navigateStream = async function(direction, mode) {
    if (!streamRenderingPaused) return;
    const config = streamAxisMarkerConfig();
    const amountMs = mode === 'window' ? streamWindowMs : Math.max(1, Number(config.tickMs) || 1000);
    
    const previousClockMs = streamDisplayClockMs;
    streamDisplayClockMs += direction * amountMs;
    
    if (direction > 0) {
        consumeStreamPlaybackSamples();
        
        // Fetch missing historical data dynamically via Hybrid Disk-Loading API
        try {
            document.body.style.cursor = 'wait';
            const res = await fetch(`/api/stream/history?start_ts=${(previousClockMs / 1000) - 2}&end_ts=${(streamDisplayClockMs / 1000) + 2}`);
            if (res.ok) {
                const data = await res.json();
                if (data.chunks && data.chunks.length > 0) {
                    data.chunks.forEach(chunk => {
                        if(chunk.data && Array.isArray(chunk.data)) {
                            const chunkDurMs = 1000 * chunk.data.length / (eegDisplaySampleRateHz || 250);
                            const step = chunkDurMs / chunk.data.length;
                            let t = (chunk.ts * 1000) - chunkDurMs;
                            for (let sample of chunk.data) {
                                t += step;
                                // Only append samples we haven't already consumed from the live queue
                                if (t > previousClockMs && t <= streamDisplayClockMs) {
                                    appendAdaptiveLiveStreamSample(sample, t);
                                }
                            }
                        }
                    });
                }
            }
        } catch (err) {
            console.error("Failed to fetch stream history:", err);
        } finally {
            document.body.style.cursor = 'default';
        }
    }
    
    renderStreamCharts();
    renderStreamMinuteMarkers();
    updateStreamNavButtons();
};

function updateStreamNavButtons() {
    const btnNavFastBack = document.getElementById('btnNavFastBack');
    const btnCatchUp = document.getElementById('btnStreamCatchUp');
    if(!btnNavFastBack) return;
    
    // Catch Up should be enabled anytime we are significantly behind the live edge,
    // regardless of whether we are paused or just playing at < 1.0x speed!
    const canCatchUp = streamLogicalWriteClockMs && streamDisplayClockMs < (streamLogicalWriteClockMs - 500);
    if(btnCatchUp) btnCatchUp.disabled = !canCatchUp;
    
    if(!streamRenderingPaused) {
        btnNavFastBack.disabled = true;
        document.getElementById('btnNavBack').disabled = true;
        document.getElementById('btnNavForward').disabled = true;
        document.getElementById('btnNavFastForward').disabled = true;
        return;
    }

    const config = streamAxisMarkerConfig();
    const tickMs = Math.max(1, Number(config.tickMs) || 1000);
    
    let oldestDataTimestamp = streamDisplayClockMs;
    if (timeSeries[0] && timeSeries[0].data.length > 0) {
        oldestDataTimestamp = timeSeries[0].data[0][0];
    }
    
    // SmoothieChart renders left-edge up to streamDisplayClockMs - streamWindowMs.
    const canGoBack = (streamDisplayClockMs - tickMs - streamWindowMs) >= oldestDataTimestamp;
    const canGoFastBack = (streamDisplayClockMs - streamWindowMs - streamWindowMs) >= oldestDataTimestamp;
    
    const canGoForward = (streamDisplayClockMs + tickMs) <= streamLogicalWriteClockMs;
    const canGoFastForward = (streamDisplayClockMs + streamWindowMs) <= streamLogicalWriteClockMs;
    
    btnNavFastBack.disabled = !canGoFastBack;
    document.getElementById('btnNavBack').disabled = !canGoBack;
    document.getElementById('btnNavForward').disabled = !canGoForward;
    document.getElementById('btnNavFastForward').disabled = !canGoFastForward;
}

function normalizeStreamDisplayMode(mode) {
    const normalized = String(mode || '').trim().toLowerCase();
    return STREAM_DISPLAY_MODES.includes(normalized) ? normalized : 'full';
}

function removeMainStreamSeries() {
    activeMainStreamSeries.forEach(item => {
        try {
            if(typeof smoothie.removeTimeSeries === 'function') {
                smoothie.removeTimeSeries(item.series);
            }
            if(Array.isArray(smoothie.seriesSet)) {
                smoothie.seriesSet = smoothie.seriesSet.filter(entry =>
                    entry.timeSeries !== item.series
                    && entry.series !== item.series
                );
            }
        } catch(err) {
            reportEegDiagnostic('eeg_series_remove_error', 'warning', err);
        }
    });
    activeMainStreamSeries = [];
}

function addMainStreamSeries(seriesItems) {
    removeMainStreamSeries();
    seriesItems.forEach(item => {
        smoothie.addTimeSeries(item.series, {
            strokeStyle: item.color,
            lineWidth: item.lineWidth || STREAM_MAIN_CHANNEL_LINE_WIDTH,
        });
    });
    activeMainStreamSeries = seriesItems;
}

let streamChannelChromeReady = false;

function renderStreamLegend(items) {
    if(!legendEl) return;
    legendEl.innerHTML = '';
    items.forEach(item => {
        const el = document.createElement('span');
        el.className = 'legend-item';
        el.id = item.id || '';
        el.title = item.title || item.label;
        if(item.channelIndex) {
            const selected = window.selectedChannelIdx === item.channelIndex;
            el.style.opacity = (!window.selectedChannelIdx || selected) ? '1' : '0.72';
            el.classList.toggle('legend-item--selected', selected);
            el.setAttribute('aria-current', selected ? 'true' : 'false');
        }
        el.innerHTML = `<span class="legend-dot" style="background:${item.color}"></span>${item.label}`;
        legendEl.appendChild(el);
    });
    updateChannelRailedDecorations();
}

function channelIsRailed(channelIndex) {
    return latestRailedChannels instanceof Set && latestRailedChannels.has(Number(channelIndex));
}

function usableChannelIndices(indices) {
    return (indices || []).filter(index => !channelIsRailed(index + 1));
}

function updateChannelRailedDecorations() {
    if(!streamChannelChromeReady) return;
    for(let i = 1; i <= NUM_CHANNELS; i++) {
        const chName = chList[i - 1];
        const channelKey = `CH${String(i).padStart(2, '0')}`;
        const impedanceResult = latestImpedanceResults[channelKey] || null;
        const isRailed = channelIsRailed(i);
        const isSelected = window.selectedChannelIdx === i;
        const listItem = document.getElementById(`list-${chName}`);
        if(listItem) {
            listItem.style.background = isRailed
                ? 'rgba(239,68,68,0.14)'
                : (isSelected ? 'rgba(99,102,241,0.2)' : 'transparent');
            listItem.style.border = isRailed
                ? '3px solid #ef4444'
                : `1px solid ${isSelected ? 'rgba(99,102,241,0.5)' : 'rgba(255,255,255,0.05)'}`;
            listItem.style.fontWeight = isRailed ? '800' : '500';
            listItem.title = isRailed
                ? `${listItem.dataset.baseTitle || listItem.title} | RAILED: outside usable amplifier range; an active Main Run aborts and a new Main attempt is blocked until clear; not plotted, impedance skipped`
                : (listItem.dataset.baseTitle || listItem.title);
        }

        const value = document.getElementById(`val-${chName}`);
        if(value && isRailed) {
            value.textContent = 'RAILED';
            value.style.color = '#ef4444';
            value.style.fontWeight = '800';
        } else if(value && value.textContent === 'RAILED') {
            if(impedanceResult?.status) {
                // Same renderer as the live scan: rounded value, status label, colour.
                renderImpedanceChannelResult(i, impedanceResult);
            } else {
                value.textContent = '-';
                value.style.color = '';
            }
            value.style.fontWeight = '600';
        }

        const node = document.getElementById(`node-${chName}`);
        if(node && isRailed) {
            node.setAttribute('fill', '#64748b');
            node.setAttribute('stroke', '#94a3b8');
            node.setAttribute('stroke-width', '3');
            node.style.filter = 'drop-shadow(0 0 5px rgba(148,163,184,0.75))';
        } else if(node) {
            const recoveryRequired = String(impedanceResult?.status || '').toUpperCase() === 'RECOVERY REQUIRED'
                || impedanceResult?.layer_b?.restoration_status === 'restoration_failed';
            const color = impedanceResult ? (recoveryRequired ? '#ef4444' : '#64748b') : CHANNEL_MONTAGE[i - 1].color;
            node.setAttribute('fill', impedanceResult ? color : 'rgba(5, 8, 15, 0.28)');
            node.setAttribute('stroke', color);
            node.setAttribute('stroke-width', '2');
            node.style.filter = impedanceResult ? `drop-shadow(0 0 6px ${color})` : '';
        }

        const legend = document.getElementById(`legend-ch-${i - 1}`);
        if(legend) {
            legend.style.border = isRailed ? '3px solid #ef4444' : '';
            legend.style.borderRadius = isRailed ? '6px' : '';
            legend.style.padding = isRailed ? '2px 5px' : '';
            legend.style.fontWeight = isRailed ? '800' : '';
            legend.style.color = isRailed ? '#fecaca' : '';
            legend.title = isRailed
                ? `${legend.title || `CH${i}`} | RAILED: outside usable amplifier range; active Main Run aborts and new Main start is blocked until clear; not plotted`
                : (legend.title || '');
        }
    }
}

function setRailedChannels(channelNumbers) {
    latestRailedChannels = new Set(
        (channelNumbers || [])
            .map(value => Number(value))
            .filter(value => Number.isInteger(value) && value >= 1 && value <= NUM_CHANNELS)
    );
    for(let i = 0; i < NUM_CHANNELS; i++) {
        headHeatRailed[i] = latestRailedChannels.has(i + 1);
    }
    updateChannelRailedDecorations();
}

function streamSeriesItemsForMode(mode) {
    if(mode === 'mean') {
        const meanIndices = usableChannelIndices(STREAM_MEAN_DEF.indices);
        return [{
            series: streamMeanSeries,
            color: STREAM_MEAN_DEF.color,
            lineWidth: STREAM_MAIN_MEAN_LINE_WIDTH,
            label: STREAM_MEAN_DEF.label,
            id: 'legend-mean',
            title: meanIndices.length === STREAM_MEAN_DEF.indices.length
                ? 'Average across all 16 electrodes'
                : `Average across ${meanIndices.length} non-railed electrodes`,
        }];
    }
    if(mode === 'clusters') {
        return STREAM_CLUSTER_DEFS.map((cluster, index) => ({
            series: streamClusterSeries[index],
            color: cluster.color,
            lineWidth: STREAM_MAIN_CLUSTER_LINE_WIDTH,
            label: cluster.label,
            id: `legend-cluster-${cluster.key}`,
            title: `${cluster.label}: ${cluster.indices.map(i => CHANNEL_MONTAGE[i].electrode).join(', ')}`,
        }));
    }
    return timeSeries.map((series, index) => ({
        series,
        color: CH_COLORS[index],
        lineWidth: window.selectedChannelIdx === index + 1 ? STREAM_SELECTED_CHANNEL_LINE_WIDTH : STREAM_MAIN_CHANNEL_LINE_WIDTH,
        label: `CH${index + 1} ${CHANNEL_MONTAGE[index].electrode}`,
        id: `legend-ch-${index}`,
        title: `${CHANNEL_MONTAGE[index].wire} wire, ${CHANNEL_MONTAGE[index].board} board, ${CHANNEL_MONTAGE[index].location}`,
        channelIndex: index + 1,
    }));
}

function renderStreamDisplayMode() {
    streamDisplayMode = normalizeStreamDisplayMode(streamDisplayMode);
    document.querySelectorAll('[data-stream-display-mode]').forEach(button => {
        const isActive = button.dataset.streamDisplayMode === streamDisplayMode;
        button.classList.toggle('active', isActive);
        button.setAttribute('aria-pressed', isActive ? 'true' : 'false');
    });
    const items = streamSeriesItemsForMode(streamDisplayMode);
    addMainStreamSeries(items);
    if (typeof updateWhitenedStreamSeries === 'function') {
        updateWhitenedStreamSeries(streamDisplayMode);
    }
    renderStreamLegend(items);
}

window.setStreamDisplayMode = function(mode) {
    streamDisplayMode = normalizeStreamDisplayMode(mode);
    renderStreamDisplayMode();
};

function clearStreamSeries(series) {
    if(!series) return;
    if(typeof series.clear === 'function') {
        series.clear();
        return;
    }
    if(Array.isArray(series.data)) series.data = [];
}

function clearLiveStreamDisplaySeries() {
    const seriesToClear = [streamMeanSeries, ...streamClusterSeries, ...timeSeries, ...gridTimeSeries];
    if (typeof whitenedMeanSeries !== 'undefined') seriesToClear.push(whitenedMeanSeries);
    if (typeof whitenedClusterSeries !== 'undefined') seriesToClear.push(...whitenedClusterSeries);
    if (typeof whitenedTimeSeries !== 'undefined') seriesToClear.push(...whitenedTimeSeries);
    
    seriesToClear.filter(Boolean).forEach(clearStreamSeries);
    renderStreamMinuteMarkers();
}

function appendLiveStreamSample(sample, timestampMs) {
    const formatV = (v) => window.streamUseDb ? Math.sign(v) * 20 * Math.log10(1 + Math.abs(v)) : v;
    const formattedSample = sample.map(formatV);

    if(streamMeanSeries) {
        const meanIndices = usableChannelIndices(STREAM_MEAN_DEF.indices);
        if(meanIndices.length) {
            streamMeanSeries.append(timestampMs, FFT_HELPERS.averageChannels(formattedSample, meanIndices));
        }
    }
    streamClusterSeries.forEach((series, index) => {
        const cluster = STREAM_CLUSTER_DEFS[index];
        const clusterIndices = usableChannelIndices(cluster.indices);
        if(clusterIndices.length) {
            series.append(timestampMs, FFT_HELPERS.averageChannels(formattedSample, clusterIndices));
        }
    });
    
    const whitenedSample = new Float32Array(Math.min(CHART_CHANNELS, sample.length));
    for (let i = 0; i < Math.min(CHART_CHANNELS, sample.length); i++) {
        const isRailed = channelIsRailed(i + 1);
        if(!isRailed) {
            timeSeries[i].append(timestampMs, formattedSample[i]);
            if (gridTimeSeries[i]) gridTimeSeries[i].append(timestampMs, formattedSample[i]);
        }
        
        const rawWhitened = sample[i] - preWhitenedPrevRawV[i];
        whitenedSample[i] = rawWhitened;
        if(!isRailed) {
            whitenedTimeSeries[i].append(timestampMs, formatV(rawWhitened));
        }
        
        preWhitenedPrevRawV[i] = sample[i];
    }
    
    if(typeof whitenedMeanSeries !== 'undefined') {
        const formattedWhitenedSample = Array.from(whitenedSample).map(formatV);
        const meanIndices = usableChannelIndices(STREAM_MEAN_DEF.indices);
        if(meanIndices.length) {
            whitenedMeanSeries.append(timestampMs, FFT_HELPERS.averageChannels(formattedWhitenedSample, meanIndices));
        }
    }
    if(typeof whitenedClusterSeries !== 'undefined') {
        const formattedWhitenedSample = Array.from(whitenedSample).map(formatV);
        whitenedClusterSeries.forEach((series, index) => {
            const cluster = STREAM_CLUSTER_DEFS[index];
            const clusterIndices = usableChannelIndices(cluster.indices);
            if(clusterIndices.length) {
                series.append(timestampMs, FFT_HELPERS.averageChannels(formattedWhitenedSample, clusterIndices));
            }
        });
    }
}

function appendAdaptiveLiveStreamSample(sample, timestampMs) {
    const nextFactor = streamVisualAveragingFactorForDisplay();
    if(nextFactor !== streamVisualAverageFactor) {
        streamVisualAverageBuffer = [];
        streamVisualAverageFactor = nextFactor;
    }
    if(streamVisualAverageFactor <= 1) {
        appendLiveStreamSample(sample, timestampMs);
        return;
    }
    streamVisualAverageBuffer.push(sample);
    if(streamVisualAverageBuffer.length >= streamVisualAverageFactor) {
        const averagedSample = FFT_HELPERS.averageSampleWindow(streamVisualAverageBuffer, CHART_CHANNELS);
        streamVisualAverageBuffer = [];
        appendLiveStreamSample(averagedSample, timestampMs);
    }
}

function setLiveStreamChartsRunning(running) {
    const mainCanvas = document.getElementById('eegCanvas');
    const whitenedCanvas = document.getElementById('eegCanvasWhitened');
    if(running) {
        if(mainCanvas) {
            smoothie.streamTo(mainCanvas, 0);
            if(typeof smoothie.stop === 'function') smoothie.stop();
        }
        if(whitenedCanvas) {
            smoothieWhitened.streamTo(whitenedCanvas, 0);
            if(typeof smoothieWhitened.stop === 'function') smoothieWhitened.stop();
        }
        gridSmoothies.forEach((chart, index) => {
            const canvas = gridStreamCanvases[index];
            if(canvas) {
                chart.streamTo(canvas, 0);
                if(typeof chart.stop === 'function') chart.stop();
            }
        });
        return;
    }
    if(typeof smoothie.stop === 'function') smoothie.stop();
    if(typeof smoothieWhitened.stop === 'function') smoothieWhitened.stop();
    gridSmoothies.forEach(chart => {
        if(typeof chart.stop === 'function') chart.stop();
    });
}

function updateStreamPauseButton() {
    const button = document.getElementById('streamPauseButton');
    if(!button) return;
    button.textContent = streamRenderingPaused ? 'Resume' : 'Pause';
    button.setAttribute('aria-pressed', streamRenderingPaused ? 'true' : 'false');
}

window.toggleStreamPause = function(forcePaused = null) {
    const nextPaused = typeof forcePaused === 'boolean' ? forcePaused : !streamRenderingPaused;
    if(nextPaused === streamRenderingPaused) return;
    streamRenderingPaused = nextPaused;
    resetStreamVisualAverageBuffer();
    if(streamRenderingPaused) {
        setLiveStreamChartsRunning(false);
    } else {
        streamDisplayLastFrameAt = null;
        setLiveStreamChartsRunning(true);
    }
    
    if (typeof updateStreamNavButtons === 'function') {
        updateStreamNavButtons();
    }
};
// SmoothieChart Main
const streamYAxisFormatter = (val, precision) => {
    return parseFloat(val).toFixed(precision) + (window.streamUseDb ? ' dB' : ' µV');
};

const smoothie = new SmoothieChart({
    responsive: true, millisPerPixel: STREAM_DEFAULT_MILLIS_PER_PIXEL,
    scaleSmoothing: STREAM_Y_SCALE_SMOOTHING,
    grid: { fillStyle: 'transparent', strokeStyle: 'rgba(99,102,241,0.08)', verticalSections: 6, borderVisible: false },
    labels: { fillStyle: '#94a3b8', fontSize: 11, fontFamily: 'JetBrains Mono, monospace', precision: 0 },
    interpolation: 'linear', timestampFormatter: hiddenStreamTimestampFormatter,
    yRangeFunction: mainEegYRange,
    yAxisFormatter: streamYAxisFormatter,
    maxDataSetLength: 7500
});
const timeSeries = [];
const legendEl = document.getElementById('chartLegend');
streamMeanSeries = new TimeSeries({ maxDataSetLength: 7500 });
streamClusterSeries = STREAM_CLUSTER_DEFS.map(() => new TimeSeries({ maxDataSetLength: 7500 }));
for (let i = 0; i < CHART_CHANNELS; i++) {
    timeSeries.push(new TimeSeries({ maxDataSetLength: 7500 }));
}
// SmoothieChart Whitened
const smoothieWhitened = new SmoothieChart({
    responsive: true, millisPerPixel: STREAM_DEFAULT_MILLIS_PER_PIXEL,
    scaleSmoothing: STREAM_Y_SCALE_SMOOTHING,
    grid: { fillStyle: 'transparent', strokeStyle: 'rgba(99,102,241,0.08)', verticalSections: 6, borderVisible: false },
    labels: { fillStyle: '#94a3b8', fontSize: 11, fontFamily: 'JetBrains Mono, monospace', precision: 0 },
    interpolation: 'linear', timestampFormatter: hiddenStreamTimestampFormatter,
    yRangeFunction: whitenedEegYRange,
    yAxisFormatter: streamYAxisFormatter,
    maxDataSetLength: 7500
});
const whitenedTimeSeries = [];
for (let i = 0; i < CHART_CHANNELS; i++) {
    whitenedTimeSeries.push(new TimeSeries({ maxDataSetLength: 7500 }));
}
const whitenedMeanSeries = new TimeSeries({ maxDataSetLength: 7500 });
const whitenedClusterSeries = STREAM_CLUSTER_DEFS.map(() => new TimeSeries({ maxDataSetLength: 7500 }));
let preWhitenedPrevRawV = new Float32Array(CHART_CHANNELS);

function whitenedSeriesItemsForMode(mode) {
    if(mode === 'mean') return [{ series: whitenedMeanSeries, color: STREAM_MEAN_DEF.color, lineWidth: STREAM_MAIN_MEAN_LINE_WIDTH }];
    if(mode === 'clusters') return STREAM_CLUSTER_DEFS.map((cluster, index) => ({ series: whitenedClusterSeries[index], color: cluster.color, lineWidth: STREAM_MAIN_CLUSTER_LINE_WIDTH }));
    return whitenedTimeSeries.map((series, index) => ({ series, color: CH_COLORS[index], lineWidth: window.selectedChannelIdx === index + 1 ? STREAM_SELECTED_CHANNEL_LINE_WIDTH : STREAM_MAIN_CHANNEL_LINE_WIDTH }));
}

let activeWhitenedStreamSeries = [];
function updateWhitenedStreamSeries(mode) {
    activeWhitenedStreamSeries.forEach(item => {
        try {
            if(typeof smoothieWhitened.removeTimeSeries === 'function') {
                smoothieWhitened.removeTimeSeries(item.series);
            }
            if(Array.isArray(smoothieWhitened.seriesSet)) {
                smoothieWhitened.seriesSet = smoothieWhitened.seriesSet.filter(entry => 
                    entry.timeSeries !== item.series && entry.series !== item.series
                );
            }
        } catch(err) {}
    });
    activeWhitenedStreamSeries = [];
    
    const items = whitenedSeriesItemsForMode(mode);
    items.forEach(item => {
        smoothieWhitened.addTimeSeries(item.series, { strokeStyle: item.color, lineWidth: item.lineWidth });
    });
    activeWhitenedStreamSeries = items;
}

if(legendEl) {
    renderStreamDisplayMode();
    smoothie.streamTo(document.getElementById('eegCanvas'), 0);
    if(typeof smoothie.stop === 'function') smoothie.stop();
}

let showPreWhitened = false;
window.togglePreWhitening = function(enabled) {
    showPreWhitened = enabled;
    document.getElementById('streamWhitenedWrapper').style.display = enabled ? 'block' : 'none';
    document.getElementById('fftWhitenedWrapper').style.display = enabled ? 'block' : 'none';
    
    if(enabled) {
        if(typeof updateStreamTimeScale === 'function') updateStreamTimeScale();
        const mainCanvasW = document.getElementById('eegCanvasWhitened');
        if(mainCanvasW) {
            smoothieWhitened.streamTo(mainCanvasW, 0);
            if(typeof smoothieWhitened.stop === 'function') smoothieWhitened.stop();
        }
        resizeFFTCanvas();
    } else {
        if(typeof smoothieWhitened.stop === 'function') smoothieWhitened.stop();
    }
};

// Channel Grid Initialization
const channelGrid = document.getElementById('channelGrid');
const fftChannelGrid = document.getElementById('fftChannelGrid');
const gridSmoothies = [];
const gridStreamCanvases = [];
const gridTimeSeries = [];
const gridFFTCanvases = [];
const gridFFTCtxs = [];

if(channelGrid) {
    for(let i=0; i<16; i++) {
        const card = document.createElement('div');
        card.className = 'card';
        card.style.padding = '8px';
        card.innerHTML = `
            <div style="font-size: 11px; font-weight: bold; color: ${CH_COLORS[i]}; margin-bottom: 4px; display:flex; justify-content:space-between; gap:8px;">
                <span>CH${i+1} ${CHANNEL_MONTAGE[i].electrode}</span>
                <span style="color: var(--text-muted); font-weight: 600;">${CHANNEL_MONTAGE[i].wire}</span>
            </div>
            <div class="chart-wrapper chart-wrapper--fixed" id="chStreamWrapper${i}" data-expandable-display data-display-title="Live stream · CH${i + 1} ${CHANNEL_MONTAGE[i].electrode}" role="button" tabindex="0" aria-haspopup="dialog" aria-label="Expand CH${i + 1} ${CHANNEL_MONTAGE[i].electrode} live stream" style="height: 132px; display: none; margin-bottom: 8px; position: relative;">
                <canvas id="chStreamCanvas${i}"></canvas>
                <div class="stream-minute-marker-layer stream-minute-marker-layer--compact" id="chMinuteMarkers${i}" aria-hidden="true"></div>
                <div id="chRailedOverlay${i}" style="position: absolute; inset:0; display: none; align-items: center; justify-content: center; background: rgba(15,23,42,0.7); color: #ef4444; font-weight: bold; font-size: 14px; letter-spacing: 2px; z-index: 10;">RAILED</div>
            </div>
        `;
        channelGrid.appendChild(card);
        const sm = new SmoothieChart({
            responsive: true, millisPerPixel: STREAM_DEFAULT_MILLIS_PER_PIXEL,
            scaleSmoothing: STREAM_Y_SCALE_SMOOTHING,
            grid: { fillStyle: 'transparent', strokeStyle: 'rgba(99,102,241,0.06)', verticalSections: 4, borderVisible: false },
            labels: { fillStyle: '#94a3b8', fontSize: 9, fontFamily: 'JetBrains Mono, monospace', precision: 0 },
            interpolation: 'linear', timestampFormatter: hiddenStreamTimestampFormatter,
            yRangeFunction: channelEegYRangeForIndex(i),
            yAxisFormatter: streamYAxisFormatter,
            maxDataSetLength: 7500
        });
        const ts = new TimeSeries({ maxDataSetLength: 7500 });
        const streamCanvas = card.querySelector(`#chStreamCanvas${i}`);
        gridSmoothies.push(sm);
        gridStreamCanvases.push(streamCanvas);
        gridTimeSeries.push(ts);
        sm.addTimeSeries(ts, { strokeStyle: CH_COLORS[i], lineWidth: STREAM_GRID_CHANNEL_LINE_WIDTH });
        sm.streamTo(streamCanvas, 0);
        if(typeof sm.stop === 'function') sm.stop();
    }
}

if(fftChannelGrid) {
    for(let i = 0; i < CHART_CHANNELS; i++) {
        const card = document.createElement('article');
        card.className = 'spectral-channel-card';
        card.innerHTML = `
            <div class="spectral-channel-label" style="color:${CH_COLORS[i]}">
                <span>CH${i + 1} ${CHANNEL_MONTAGE[i].electrode}</span>
                <span style="color:var(--text-muted)">${CHANNEL_MONTAGE[i].wire}</span>
            </div>
            <div class="chart-wrapper spectral-channel-canvas-wrapper" id="chFftWrapper${i}" data-expandable-display data-display-title="FFT · CH${i + 1} ${CHANNEL_MONTAGE[i].electrode}" role="button" tabindex="0" aria-haspopup="dialog" aria-label="Expand CH${i + 1} ${CHANNEL_MONTAGE[i].electrode} FFT spectrum">
                <canvas id="chFftCanvas${i}" aria-label="CH${i + 1} ${CHANNEL_MONTAGE[i].electrode} FFT spectrum"></canvas>
            </div>
        `;
        fftChannelGrid.appendChild(card);
        const canvas = card.querySelector(`#chFftCanvas${i}`);
        gridFFTCanvases.push(canvas);
        gridFFTCtxs.push(canvas.getContext('2d'));
    }
}

function resizeStreamGridCanvases() {
    for(let i=0; i<16; i++) {
        const wrapper = document.getElementById(`chStreamWrapper${i}`);
        const canvas = gridStreamCanvases[i];
        if(wrapper && canvas && wrapper.clientWidth > 0 && wrapper.clientHeight > 0) {
            canvas.width = wrapper.clientWidth;
            canvas.height = wrapper.clientHeight;
        }
    }
}

window.updateStreamGridVisibility = function() {
    const showStream = document.getElementById('gridStreamToggle')?.checked === true;
    const streamSingleWrapper = document.getElementById('streamSingleWrapper');

    if(channelGrid) channelGrid.style.display = showStream ? 'grid' : 'none';
    for(let i = 0; i < CHART_CHANNELS; i++) {
        const wrapper = document.getElementById(`chStreamWrapper${i}`);
        if(wrapper) wrapper.style.display = showStream ? 'block' : 'none';
    }

    if (streamSingleWrapper) streamSingleWrapper.style.display = 'block';
    if (legendEl) legendEl.style.display = 'flex';

    setTimeout(() => {
        resizeStreamGridCanvases();
        resizeFFTCanvas();
        window.dispatchEvent(new Event('resize'));
    }, 0);
};

window.updateFftGridVisibility = function() {
    fftGridEnabled = document.getElementById('gridFFTToggle')?.checked === true;
    const section = document.getElementById('fftGridSection');
    if(section) section.hidden = !fftGridEnabled;
    setTimeout(() => {
        resizeFFTCanvas();
        window.drawFFT(true);
    }, 0);
};

// FFT and rolling spectrogram logic
const spectrogramCanvas = document.getElementById('spectrogramCanvas');
const spectrogramCtx = spectrogramCanvas ? spectrogramCanvas.getContext('2d') : null;
const spectrogramGrid = document.getElementById('spectrogramGrid');
const experimentSpectrogramCanvas = document.getElementById('experimentSpectrogramCanvas');
const experimentSpectrogramCtx = experimentSpectrogramCanvas ? experimentSpectrogramCanvas.getContext('2d') : null;
const experimentPolarProbes = [
    { key: '25', canvas: document.getElementById('experimentPolar25Canvas'), grid: document.getElementById('experimentPolar25Grid'), status: document.getElementById('experimentPolar25Status'), kind: 'fixed', frequencyHz: 25 },
    { key: '50', canvas: document.getElementById('experimentPolar50Canvas'), grid: document.getElementById('experimentPolar50Grid'), status: document.getElementById('experimentPolar50Status'), kind: 'fixed', frequencyHz: 50 },
    { key: 'refresh', canvas: document.getElementById('experimentPolarRefreshCanvas'), grid: document.getElementById('experimentPolarRefreshGrid'), status: document.getElementById('experimentPolarRefreshStatus'), kind: 'refresh' },
].map(spec => ({ ...spec, ctx: spec.canvas ? spec.canvas.getContext('2d') : null, gridCanvases: [] }));
experimentPolarProbes.forEach(spec => {
    if(!spec.grid) return;
    CHANNEL_MONTAGE.forEach((channel, channelIndex) => {
        const card = document.createElement('div');
        card.className = 'experiment-polar-grid-card';
        card.innerHTML = `<div class="experiment-polar-grid-label" style="color:${channel.color}"><span>CH${channelIndex + 1} ${channel.electrode}</span><span>${channel.wire}</span></div>`;
        const canvas = document.createElement('canvas');
        canvas.className = 'experiment-polar-grid-canvas';
        canvas.setAttribute('aria-label', `CH${channelIndex + 1} ${channel.electrode} signal phase-folded for ${spec.key}`);
        card.appendChild(canvas);
        spec.grid.appendChild(card);
        spec.gridCanvases.push({ canvas, ctx: canvas.getContext('2d'), channelIndex });
    });
});
const SPECTROGRAM_RASTER_COLUMNS = Math.ceil(
    SPECTROGRAM_HISTORY_SECONDS * 1000 / SPECTROGRAM_RENDER_INTERVAL_MS,
);
const SPECTROGRAM_RASTER_FULL_ROWS = 520;
const SPECTROGRAM_RASTER_ZOOM_ROWS = 520;
const SPECTROGRAM_LAYOUT = Object.freeze({
    primary: Object.freeze({ left: 54, right: 14, top: 18, bottom: 34, axisFontPx: 11 }),
    compact: Object.freeze({ left: 24, right: 6, top: 8, bottom: 22, axisFontPx: 8 }),
});
let spectrogramHistory = [];
let spectrogramLastRenderAtMs = 0;
let spectrogramSignalSignature = null;
let spectrogramLatestSampleTimestampMs = null;
let spectrogramIngressSampleRateHz = null;
let spectrogramServerClockOffsetMs = null;
let spectrogramRasterRebuildTimer = null;
let spectrogramResumeHistoryRequestId = 0;
let spectrogramResumeHistoryInFlight = false;
let spectrogramAnalysisRecomputeInFlight = false;
let spectrogramClockTimer = null;
let spectrogramRenderingPaused = false;
let spectrogramDisplayClockMs = null;
const spectrogramGridCanvases = [];
const spectrogramGridCtxs = [];

const spectrogramPauseButton = document.getElementById('spectrogramPauseButton');
const spectrogramBack10Button = document.getElementById('spectrogramBack10');
const spectrogramBack1Button = document.getElementById('spectrogramBack1');
const spectrogramForward1Button = document.getElementById('spectrogramForward1');
const spectrogramForward10Button = document.getElementById('spectrogramForward10');
const spectrogramPlaybackClock = document.getElementById('spectrogramPlaybackClock');

function channelSpectralPowerFromBuffer(buffer, channelIndex, fftSize = FFT_SIZE, options = {}) {
    if(!Array.isArray(buffer) || buffer.length < SPECTROGRAM_MIN_FFT_SIZE || channelIsRailed(channelIndex + 1)) return null;
    const boundedFftSize = Math.max(
        SPECTROGRAM_MIN_FFT_SIZE,
        Math.min(SPECTROGRAM_MAX_FFT_SIZE, Number(fftSize) || FFT_SIZE),
    );
    // An incomplete window padded with zeros has the bin spacing of the
    // requested FFT, but not its frequency resolution. Around discontinuities
    // that mismatch produces broad spectral leakage and false high-frequency
    // blocks, so wait for one complete contiguous analysis window instead.
    if(buffer.length < boundedFftSize) return null;
    const recent = buffer.slice(-boundedFftSize);
    const rawSamples = [];
    for(const sample of recent) {
        const value = Number(sample?.[channelIndex]);
        if(!Number.isFinite(value)) return null;
        rawSamples.push(value);
    }
    const mean = rawSamples.reduce((sum, value) => sum + value, 0) / rawSamples.length;
    const windowCoefficients = rawSamples.map((_value, index) =>
        0.5 * (1 - Math.cos((2 * Math.PI * index) / (rawSamples.length - 1)))
    );
    const windowEnergy = windowCoefficients.reduce(
        (sum, coefficient) => sum + (coefficient * coefficient),
        0,
    );
    const windowed = rawSamples.map((value, index) =>
        (value - mean) * windowCoefficients[index]
    );
    const magnitudes = computeFFT(windowed, rawSamples.length);
    if(options.powerDensity === true) {
        const sampleRate = Math.max(1, Number(options.sampleRate) || 125);
        return magnitudes.map(magnitude => FFT_HELPERS.magnitudePowerDensityUv2PerHz(
            magnitude,
            sampleRate,
            rawSamples.length,
            windowEnergy,
        ));
    }
    return magnitudes.map(FFT_HELPERS.magnitudePowerUv2);
}

function wholeHeadSpectralSnapshot(buffer, fftSize = FFT_SIZE, options = {}) {
    const channelPowerSpectra = Array.from(
        { length: CHART_CHANNELS },
        (_item, channelIndex) => channelSpectralPowerFromBuffer(
            buffer,
            channelIndex,
            fftSize,
            options,
        ),
    );
    const aggregate = FFT_HELPERS.meanLinearPowerSpectra(channelPowerSpectra);
    return {
        channelPowerSpectra,
        wholeHeadPower: aggregate.linearPower,
        contributingChannelCount: aggregate.contributingChannelCount,
    };
}

function focusedFftSpectralSnapshot(buffer, frequencyGrid) {
    const frequenciesHz = frequencyGrid?.frequenciesHz || [];
    const channelPowerSpectra = Array.from({ length: CHART_CHANNELS }, (_item, channelIndex) => {
        if(channelIsRailed(channelIndex + 1) || buffer.length < FFT_SIZE) return null;
        const samples = buffer.slice(-FFT_SIZE).map(sample => Number(sample?.[channelIndex]));
        if(!samples.every(Number.isFinite)) return null;
        const evaluated = FFT_HELPERS.focusedPowerDensity(
            samples,
            frequenciesHz,
            frequencyGrid.sampleRate,
        );
        if(!evaluated) return null;
        return evaluated.powerDensityUv2PerHz.map(
            density => density * evaluated.effectiveBandwidthHz,
        );
    });
    const aggregate = FFT_HELPERS.meanLinearPowerSpectra(channelPowerSpectra);
    return {
        channelPowerSpectra,
        wholeHeadPower: aggregate.linearPower,
        contributingChannelCount: aggregate.contributingChannelCount,
    };
}

function focusedChannelPowerFromBuffer(buffer, channelIndex, config) {
    if(
        !Array.isArray(buffer)
        || buffer.length < config.fftSize
        || channelIsRailed(channelIndex + 1)
        || !config.focused?.enabled
    ) return null;
    const recent = buffer.slice(-config.fftSize);
    const rawSamples = recent.map(sample => Number(sample?.[channelIndex]));
    if(!rawSamples.every(Number.isFinite)) return null;
    return FFT_HELPERS.focusedPowerDensity(
        rawSamples,
        config.focused.frequenciesHz,
        config.sampleRate,
    )?.powerDensityUv2PerHz || null;
}

function focusedWholeHeadSpectralSnapshot(buffer, config) {
    const channelPowerSpectra = Array.from(
        { length: CHART_CHANNELS },
        (_item, channelIndex) => focusedChannelPowerFromBuffer(buffer, channelIndex, config),
    );
    const aggregate = FFT_HELPERS.meanLinearPowerSpectra(channelPowerSpectra);
    return {
        channelPowerSpectra,
        wholeHeadPower: aggregate.linearPower,
        contributingChannelCount: aggregate.contributingChannelCount,
        frequenciesHz: config.focused.frequenciesHz,
    };
}

function spectrogramSnapshotForBuffer(buffer, config) {
    return config.focused?.enabled
        ? focusedWholeHeadSpectralSnapshot(buffer, config)
        : wholeHeadSpectralSnapshot(
            buffer,
            config.fftSize,
            { sampleRate: config.sampleRate, powerDensity: true },
        );
}

function createSpectrogramState(channelIndex) {
    const raster = document.createElement('canvas');
    raster.width = SPECTROGRAM_RASTER_COLUMNS;
    raster.height = currentSpectrogramFrequencyView().zoomed
        ? SPECTROGRAM_RASTER_ZOOM_ROWS
        : SPECTROGRAM_RASTER_FULL_ROWS;
    return {
        channelIndex,
        history: [],
        raster,
        rasterCtx: raster.getContext('2d'),
        lastColumnAtMs: null,
        linearMaxPowerUv2: SPECTROGRAM_SCALE_MIN_POWER_UV2,
        linearScaleUpdatedAtMs: null,
        colorBounds: FFT_HELPERS.spectrogramColorBounds([], 0, {
            fixedMinimumDb: SPECTROGRAM_DB_MIN,
            fixedMaximumDb: SPECTROGRAM_DB_MAX,
        }),
        sampleRate: 125,
        fftSize: SPECTROGRAM_MIN_FFT_SIZE,
        sourceWindowSamples: SPECTROGRAM_MIN_FFT_SIZE,
        firstBin: 0,
        contributingChannelCount: channelIndex === null ? 0 : 1,
    };
}

function spectrogramSignalSignatureForPayload(payload) {
    const railedChannels = Array.isArray(payload?.railed_channels)
        ? payload.railed_channels
            .map(value => Number(value))
            .filter(Number.isFinite)
            .sort((left, right) => left - right)
            .join(',')
        : 'unknown';
    return [
        payload?.source || 'unknown',
        payload?.stream_source || 'live',
        payload?.spectrogram_filter_mode || 'unknown',
        payload?.env_noise_mode || 'unknown',
        payload?.mains_freq_hz || 'unknown',
        payload?.spectrogram_sample_rate_hz || payload?.sample_rate_hz || 'unknown',
        payload?.signal_state || 'NORMAL_EEG',
        `railed=${railedChannels}`,
    ].join(':');
}

function currentSpectrogramDisplayClockMs() {
    if(spectrogramRenderingPaused && Number.isFinite(Number(spectrogramDisplayClockMs))) {
        return Number(spectrogramDisplayClockMs);
    }
    return Math.max(
        currentSpectrogramServerClockMs(),
        Number(spectrogramLatestSampleTimestampMs) || Number.NEGATIVE_INFINITY,
    );
}

function currentSpectrogramServerClockMs(clientNowMs = Date.now()) {
    const offsetMs = Number(spectrogramServerClockOffsetMs);
    return Number(clientNowMs) + (Number.isFinite(offsetMs) ? offsetMs : 0);
}

function observeSpectrogramServerClock(serverTimestampSeconds, receivedAtClientMs = Date.now()) {
    const serverTimestampMs = Number(serverTimestampSeconds) * 1000;
    const receivedAtMs = Number(receivedAtClientMs);
    if(!Number.isFinite(serverTimestampMs) || !Number.isFinite(receivedAtMs)) return false;

    const observedOffsetMs = serverTimestampMs - receivedAtMs;
    if(
        spectrogramServerClockOffsetMs === null
        || !Number.isFinite(Number(spectrogramServerClockOffsetMs))
    ) {
        spectrogramServerClockOffsetMs = observedOffsetMs;
        return true;
    }

    const differenceMs = observedOffsetMs - spectrogramServerClockOffsetMs;
    if(Math.abs(differenceMs) > 10000 || differenceMs >= 0) {
        // A larger observation has less network delay and is the better clock
        // estimate. A large jump represents a corrected machine clock.
        spectrogramServerClockOffsetMs = observedOffsetMs;
    } else {
        // Let the estimate move down slowly so ordinary LAN jitter cannot make
        // the live edge jump backwards from one WebSocket chunk to the next.
        spectrogramServerClockOffsetMs += differenceMs * 0.02;
    }
    return true;
}

function formatSpectrogramPlaybackClock(timestampMs) {
    const date = new Date(Number(timestampMs) || Date.now());
    return [date.getHours(), date.getMinutes(), date.getSeconds()]
        .map(value => String(value).padStart(2, '0'))
        .join(':');
}

function syncSpectrogramPlaybackControls() {
    const paused = spectrogramRenderingPaused;
    const displayClockMs = currentSpectrogramDisplayClockMs();
    const liveClockMs = currentSpectrogramServerClockMs() - 250;
    if(spectrogramPauseButton) {
        spectrogramPauseButton.textContent = paused ? 'Resume' : 'Pause';
        spectrogramPauseButton.setAttribute('aria-pressed', String(paused));
    }
    for(const button of [spectrogramBack10Button, spectrogramBack1Button]) {
        if(button) button.disabled = !paused;
    }
    const atLiveEdge = displayClockMs >= liveClockMs - 250;
    for(const button of [spectrogramForward1Button, spectrogramForward10Button]) {
        if(button) button.disabled = !paused || atLiveEdge;
    }
    if(spectrogramPlaybackClock) {
        spectrogramPlaybackClock.textContent = paused
            ? `Paused · ${formatSpectrogramPlaybackClock(displayClockMs)}`
            : `Live · ${formatSpectrogramPlaybackClock(liveClockMs)}`;
    }
}

let spectrogramStates = Array.from(
    { length: CHART_CHANNELS },
    (_item, channelIndex) => createSpectrogramState(channelIndex),
);
let wholeHeadSpectrogramState = createSpectrogramState(null);

if(spectrogramGrid) {
    for(let channelIndex = 0; channelIndex < CHART_CHANNELS; channelIndex++) {
        const card = document.createElement('div');
        card.className = 'spectrogram-grid-card';
        card.innerHTML = `
            <div class="spectrogram-grid-label" style="color:${CH_COLORS[channelIndex]}">
                <span>CH${channelIndex + 1} ${CHANNEL_MONTAGE[channelIndex].electrode}</span>
                <span style="color:var(--text-muted)">${CHANNEL_MONTAGE[channelIndex].wire}</span>
            </div>
            <div class="spectrogram-grid-wrapper" id="spectrogramGridWrapper${channelIndex}" data-expandable-display data-display-title="Spectrogram · CH${channelIndex + 1} ${CHANNEL_MONTAGE[channelIndex].electrode}" role="button" tabindex="0" aria-haspopup="dialog" aria-label="Expand CH${channelIndex + 1} ${CHANNEL_MONTAGE[channelIndex].electrode} spectrogram">
                <canvas id="spectrogramGridCanvas${channelIndex}" aria-label="CH${channelIndex + 1} ${CHANNEL_MONTAGE[channelIndex].electrode} rolling spectrogram"></canvas>
            </div>
        `;
        spectrogramGrid.appendChild(card);
        const canvas = card.querySelector(`#spectrogramGridCanvas${channelIndex}`);
        spectrogramGridCanvases.push(canvas);
        spectrogramGridCtxs.push(canvas.getContext('2d'));
    }
}

const displayExpansionOverlay = document.getElementById('displayExpansionOverlay');
const displayExpansionSlot = document.getElementById('displayExpansionSlot');
const displayExpansionTitle = document.getElementById('displayExpansionTitle');
const displayExpansionClose = document.getElementById('displayExpansionClose');
let expandedDisplaySession = null;

function refreshSignalDisplayGeometry() {
    requestAnimationFrame(() => {
        resizeStreamGridCanvases();
        resizeFFTCanvas();
        window.updateStreamTimeScale();
        window.drawFFT(true);
        drawSpectrogram(true);
        drawPhase50Diagnostic();
        drawHeadHeatmap(true);
        renderStreamCharts();
    });
}

function openExpandedDisplay(target) {
    if(
        expandedDisplaySession
        || !displayExpansionOverlay
        || !displayExpansionSlot
        || !(target instanceof HTMLElement)
        || !target.matches('[data-expandable-display]')
    ) return false;
    const sourceRect = target.getBoundingClientRect();
    if(sourceRect.width <= 0 || sourceRect.height <= 0) return false;

    const placeholder = document.createElement('div');
    placeholder.className = 'display-expansion-placeholder';
    placeholder.style.height = `${Math.round(sourceRect.height)}px`;
    placeholder.setAttribute('aria-hidden', 'true');
    placeholder.textContent = 'Expanded view active';
    target.before(placeholder);

    expandedDisplaySession = { target, placeholder };
    target.setAttribute('aria-expanded', 'true');
    if(displayExpansionTitle) {
        displayExpansionTitle.textContent = target.dataset.displayTitle || 'Expanded signal display';
    }
    displayExpansionSlot.appendChild(target);
    displayExpansionOverlay.hidden = false;
    document.body.classList.add('display-expansion-active');
    refreshSignalDisplayGeometry();
    displayExpansionClose?.focus({ preventScroll: true });
    return true;
}

function closeExpandedDisplay() {
    if(!expandedDisplaySession || !displayExpansionOverlay) return false;
    const { target, placeholder } = expandedDisplaySession;
    expandedDisplaySession = null;
    placeholder.replaceWith(target);
    target.setAttribute('aria-expanded', 'false');
    displayExpansionOverlay.hidden = true;
    document.body.classList.remove('display-expansion-active');
    refreshSignalDisplayGeometry();
    requestAnimationFrame(() => target.focus({ preventScroll: true }));
    return true;
}

document.querySelectorAll('[data-expandable-display]').forEach(target => {
    target.setAttribute('aria-expanded', 'false');
});

document.addEventListener('click', event => {
    const target = event.target.closest?.('[data-expandable-display]');
    if(!target || target.closest('#displayExpansionOverlay')) return;
    openExpandedDisplay(target);
});

document.addEventListener('keydown', event => {
    if(event.key === 'Escape' && expandedDisplaySession) {
        event.preventDefault();
        closeExpandedDisplay();
        return;
    }
    if(event.key !== 'Enter' && event.key !== ' ') return;
    const target = event.target.closest?.('[data-expandable-display]');
    if(!target || target.closest('#displayExpansionOverlay')) return;
    event.preventDefault();
    openExpandedDisplay(target);
});

displayExpansionClose?.addEventListener('click', closeExpandedDisplay);
displayExpansionOverlay?.addEventListener('click', event => {
    if(event.target === displayExpansionOverlay) closeExpandedDisplay();
});

window.openExpandedDisplay = openExpandedDisplay;
window.closeExpandedDisplay = closeExpandedDisplay;
window.getDisplayExpansionDiagnostics = function() {
    return {
        active: Boolean(expandedDisplaySession),
        target_id: expandedDisplaySession?.target?.id || null,
        title: expandedDisplaySession?.target?.dataset?.displayTitle || null,
        placeholder_connected: expandedDisplaySession?.placeholder?.isConnected === true,
    };
};

const PHASE50_CYTON_COLOR = '#ef4444';
const PHASE50_DAISY_COLOR = '#3b82f6';
const PHASE50_UNAVAILABLE_COLOR = '#64748b';
let phaseDiagnosticFreshnessTimer = null;
const phase50GroupCanvas = document.getElementById('phase50GroupCanvas');
const phase50ChannelCanvas = document.getElementById('phase50ChannelCanvas');
const phase50DiagnosticStatus = document.getElementById('phase50DiagnosticStatus');
const phase50GroupReadouts = document.getElementById('phase50GroupReadouts');
const phase50ChannelReadouts = document.getElementById('phase50ChannelReadouts');
const phase50GroupTitle = document.getElementById('phase50GroupTitle');
const phase50GroupSubtitle = document.getElementById('phase50GroupSubtitle');
const phase50ChannelTitle = document.getElementById('phase50ChannelTitle');
const phase50ChannelSubtitle = document.getElementById('phase50ChannelSubtitle');
const phase50ValuesSubtitle = document.getElementById('phase50ValuesSubtitle');
const phaseCycleSourceBadge = document.getElementById('phaseCycleSourceBadge');
const phaseCyclePeriodBadge = document.getElementById('phaseCyclePeriodBadge');
const phaseGuideBadge = document.getElementById('phaseGuideBadge');
const phaseReferenceBadge = document.getElementById('phaseReferenceBadge');
const phaseTrackingBadge = document.getElementById('phaseTrackingBadge');
const phaseCycleSpanBadge = document.getElementById('phaseCycleSpanBadge');
const phaseSnapshotDebug = document.getElementById('phaseSnapshotDebug');
const phaseTrackerDebug = document.getElementById('phaseTrackerDebug');
const phaseAliasContext = document.getElementById('phaseAliasContext');
const phase50ReferenceControl = document.getElementById('phase50ReferenceControl');
const phase50CycleSpanControl = document.getElementById('phase50CycleSpanControl');
const phase25DualAliasDiagnostic = document.getElementById('phase25DualAliasDiagnostic');
const phase50PlotGrid = document.getElementById('phase50PlotGrid');
const phase50SummaryPanel = document.getElementById('phase50SummaryPanel');
const phase50ViewButtons = Array.from(document.querySelectorAll('[data-phase50-view]'));
const phase50FocusButtons = Array.from(document.querySelectorAll('[data-phase50-focus]'));
const phase50TargetButtons = Array.from(document.querySelectorAll('[data-phase50-target]'));
const phase50CycleSpanButtons = Array.from(document.querySelectorAll('[data-phase50-span]'));
const phase50MagnitudeButtons = Array.from(document.querySelectorAll('[data-phase50-magnitude]'));
const phase50ReferenceButtons = Array.from(document.querySelectorAll('[data-phase50-reference]'));
const phase50SortButtons = Array.from(document.querySelectorAll('[data-phase50-sort]'));
const phase25AliasDisplaySlots = ['Lower', 'Higher'].map(label => ({
    side: label.toLowerCase(),
    row: document.getElementById(`phase25Alias${label}Row`),
    title: document.getElementById(`phase25Alias${label}Title`),
    meta: document.getElementById(`phase25Alias${label}Meta`),
    groupTitle: document.getElementById(`phase25Alias${label}GroupTitle`),
    groupSubtitle: document.getElementById(`phase25Alias${label}GroupSubtitle`),
    groupCanvas: document.getElementById(`phase25Alias${label}GroupCanvas`),
    channelTitle: document.getElementById(`phase25Alias${label}ChannelTitle`),
    channelSubtitle: document.getElementById(`phase25Alias${label}ChannelSubtitle`),
    channelCanvas: document.getElementById(`phase25Alias${label}ChannelCanvas`),
    valuesSubtitle: document.getElementById(`phase25Alias${label}ValuesSubtitle`),
    channelReadouts: document.getElementById(`phase25Alias${label}ChannelReadouts`),
    summary: document.getElementById(`phase25Alias${label}Summary`),
}));
const coherentWaveformCanvas = document.getElementById('coherentWaveformCanvas');
const coherentWaveformPlot = document.getElementById('coherentWaveformPlot');
const coherentWaveformDualGrid = document.getElementById('coherentWaveformDualGrid');
const coherentWaveformLeftCanvas = document.getElementById('coherentWaveformLeftCanvas');
const coherentWaveformRightCanvas = document.getElementById('coherentWaveformRightCanvas');
const coherentWaveformLeftTitle = document.getElementById('coherentWaveformLeftTitle');
const coherentWaveformRightTitle = document.getElementById('coherentWaveformRightTitle');
const coherentWaveformLeftSubtitle = document.getElementById('coherentWaveformLeftSubtitle');
const coherentWaveformRightSubtitle = document.getElementById('coherentWaveformRightSubtitle');
const coherentWaveformStatus = document.getElementById('coherentWaveformStatus');
const coherentWaveformContext = document.getElementById('coherentWaveformContext');
const coherentWaveformTitle = document.getElementById('coherentWaveformTitle');
const coherentWaveformSubtitle = document.getElementById('coherentWaveformSubtitle');
const coherentWaveformOpacityLegend = document.getElementById('coherentWaveformOpacityLegend');
const coherentWaveformFocusButtons = Array.from(document.querySelectorAll('[data-coherent-waveform-focus]'));
const coherentWaveformDisplayButtons = Array.from(document.querySelectorAll('[data-coherent-waveform-display]'));

function coherentWaveformCanvasGeometry(canvas, durationMs) {
    if(!canvas) return null;
    const width = Math.max(300, Math.round(canvas.clientWidth || canvas.parentElement?.clientWidth || 300));
    const expandedHeight = canvas.closest('#displayExpansionSlot')
        ? canvas.clientHeight || canvas.parentElement?.clientHeight
        : 0;
    const height = Math.max(220, Math.round(expandedHeight || width / 3));
    if(canvas.width !== width) canvas.width = width;
    if(canvas.height !== height) canvas.height = height;
    const ctx = canvas.getContext('2d');
    const plot = { left: 60, right: width - 18, top: 24, bottom: height - 40 };
    return {
        ctx,
        width,
        height,
        plot,
        xForTimeMs: timeMs => plot.left + (plot.right - plot.left) * Number(timeMs) / durationMs,
        yForValue: value => (plot.top + plot.bottom) / 2
            - Number(value) * (plot.bottom - plot.top) * 0.43,
    };
}

function drawCoherentWaveformBase(canvas, durationMs) {
    const geometry = coherentWaveformCanvasGeometry(canvas, durationMs);
    if(!geometry?.ctx) return null;
    const { ctx, width, height, plot } = geometry;
    ctx.clearRect(0, 0, width, height);
    ctx.fillStyle = '#070b16';
    ctx.fillRect(0, 0, width, height);
    ctx.font = "9px 'JetBrains Mono', monospace";
    for(const fraction of [0, 1 / 6, 2 / 6, 3 / 6, 4 / 6, 5 / 6, 1]) {
        const x = plot.left + (plot.right - plot.left) * fraction;
        ctx.strokeStyle = Number.isInteger(fraction * 3)
            ? 'rgba(148,163,184,0.3)'
            : 'rgba(148,163,184,0.14)';
        ctx.beginPath();
        ctx.moveTo(x, plot.top);
        ctx.lineTo(x, plot.bottom);
        ctx.stroke();
        ctx.fillStyle = '#64748b';
        ctx.textAlign = fraction === 0 ? 'left' : fraction === 1 ? 'right' : 'center';
        ctx.textBaseline = 'top';
        ctx.fillText((durationMs * fraction).toFixed(durationMs < 100 ? 1 : 0), x, plot.bottom + 7);
    }
    for(const value of [-1, -0.5, 0, 0.5, 1]) {
        const y = geometry.yForValue(value);
        ctx.strokeStyle = value === 0 ? 'rgba(226,232,240,0.48)' : 'rgba(148,163,184,0.16)';
        ctx.beginPath();
        ctx.moveTo(plot.left, y);
        ctx.lineTo(plot.right, y);
        ctx.stroke();
    }
    ctx.fillStyle = '#64748b';
    ctx.textAlign = 'center';
    ctx.textBaseline = 'top';
    ctx.fillText('time (ms)', (plot.left + plot.right) / 2, plot.bottom + 22);
    ctx.textAlign = 'right';
    ctx.textBaseline = 'middle';
    ctx.fillText('+1', plot.left - 7, geometry.yForValue(1));
    ctx.fillText('0', plot.left - 7, geometry.yForValue(0));
    ctx.fillText('−1', plot.left - 7, geometry.yForValue(-1));
    ctx.save();
    ctx.translate(13, (plot.top + plot.bottom) / 2);
    ctx.rotate(-Math.PI / 2);
    ctx.textAlign = 'center';
    ctx.fillText('Normalized coherent amplitude', 0, 0);
    ctx.restore();
    return geometry;
}

function drawCoherentWaveformTrace(geometry, projection, color, { alpha = 0.95, lineWidth = 1.6 } = {}) {
    if(!geometry || !projection?.samples?.length) return false;
    const { ctx } = geometry;
    ctx.save();
    ctx.strokeStyle = color;
    ctx.globalAlpha = alpha;
    ctx.lineWidth = lineWidth;
    ctx.lineJoin = 'round';
    ctx.beginPath();
    projection.samples.forEach((sample, index) => {
        const x = geometry.xForTimeMs(sample.timeMs);
        const y = geometry.yForValue(sample.value);
        if(index === 0) ctx.moveTo(x, y);
        else ctx.lineTo(x, y);
    });
    ctx.stroke();
    ctx.restore();
    return true;
}

function drawCoherentWaveformWaiting(message) {
    const durationMs = 3 * 1000 / phase50FocusHz;
    const geometry = drawCoherentWaveformBase(coherentWaveformCanvas, durationMs);
    if(!geometry) return;
    geometry.ctx.fillStyle = '#94a3b8';
    geometry.ctx.font = "12px 'JetBrains Mono', monospace";
    geometry.ctx.textAlign = 'center';
    geometry.ctx.textBaseline = 'middle';
    geometry.ctx.fillText(message, geometry.width / 2, geometry.height / 2);
    coherentWaveformCanvas.dataset.curveCount = '0';
    coherentWaveformCanvas.dataset.pointCount = '0';
    coherentWaveformCanvas.dataset.frequencyHz = '';
    coherentWaveformCanvas.dataset.durationMs = '';
    coherentWaveformCanvas.dataset.cycleCount = '3';
    coherentWaveformCanvas.dataset.referenceMode = phase50ReferenceMode;
    coherentWaveformCanvas.dataset.targetMode = phase50TargetMode;
    coherentWaveformCanvas.dataset.normalization = '';
    coherentWaveformCanvas.dataset.normalizedPeakAbs = '[]';
    coherentWaveformCanvas.dataset.phaseDegs = '[]';
    coherentWaveformCanvas.dataset.powerAlphas = '[]';
    coherentWaveformCanvas.dataset.relativePowers = '[]';
    coherentWaveformCanvas.dataset.componentSource = '';
    coherentWaveformRendererModel = null;
}

function formatCoherentConcentration(value) {
    if(value === null || value === undefined) return 'R = --';
    const numeric = Number(value);
    return Number.isFinite(numeric) ? `R = ${numeric.toFixed(3)}` : 'R = --';
}

function phaseDiagnosticSnapshotIsStale(maximumAgeMs = 3000) {
    const createdAtMs = Number(phaseDiagnosticSnapshot?.created_at_unix_s) * 1000;
    return Number.isFinite(createdAtMs) && Date.now() - createdAtMs > maximumAgeMs;
}

function phase25AliasEnvelope(snapshot = phaseDiagnosticSnapshot) {
    return snapshot?.target_sets?.tracked?.['25'] || null;
}

function orderedPhase25AliasTargets(snapshot = phaseDiagnosticSnapshot) {
    const envelope = phase25AliasEnvelope(snapshot);
    const targets = envelope?.predicted_alias_targets || {};
    const leftIdentity = envelope?.display_order?.left_identity;
    const rightIdentity = envelope?.display_order?.right_identity;
    if(!leftIdentity || !rightIdentity) return [];
    return [leftIdentity, rightIdentity].map((identity, index) => ({
        identity,
        side: index === 0 ? 'lower' : 'higher',
        diagnostic: targets[identity] || null,
    }));
}

function phase25DualAliasMode() {
    return phase50FocusHz === 25 && phase50TargetMode === 'tracked';
}

function drawCoherentWaveformPanel(diagnostic, canvas, identity, side) {
    const frequencyHz = phase50ActiveFrequency(diagnostic);
    const groupComponents = [
        phase50GroupComponent(diagnostic?.groups?.cyton, diagnostic),
        phase50GroupComponent(diagnostic?.groups?.daisy, diagnostic),
    ];
    const channelComponents = (diagnostic?.channels || []).map(channel =>
        channel?.phase_status === 'available' ? phase50ChannelComponent(channel, diagnostic) : null
    );
    const selectedComponents = coherentWaveformDisplayMode === 'group'
        ? groupComponents
        : channelComponents;
    const projections = selectedComponents.map(component =>
        FFT_HELPERS.coherentComponentSamples(component, frequencyHz, 3)
    );
    const durationMs = 3 * 1000 / frequencyHz;
    const geometry = drawCoherentWaveformBase(canvas, durationMs);
    const channelPowerVisuals = FFT_HELPERS.targetComponentPowerVisuals(channelComponents);
    let curveCount = 0;
    projections.forEach((projection, index) => {
        const isCyton = coherentWaveformDisplayMode === 'group'
            ? index === 0
            : diagnostic.channels?.[index]?.group === 'cyton';
        const alpha = coherentWaveformDisplayMode === 'group'
            ? 0.96
            : channelPowerVisuals[index]?.alpha ?? 0.25;
        if(drawCoherentWaveformTrace(
            geometry,
            projection,
            isCyton ? PHASE50_CYTON_COLOR : PHASE50_DAISY_COLOR,
            { alpha, lineWidth: coherentWaveformDisplayMode === 'group' ? 2.2 : 1.05 },
        )) curveCount += 1;
    });
    const model = {
        identity,
        display_side: side,
        exact_target_frequency_hz: frequencyHz,
        active_frequency_hz: frequencyHz,
        period_ms: 1000 / frequencyHz,
        displayed_cycle_count: 3,
        duration_ms: durationMs,
        reference: phase50ReferenceMode,
        display_mode: coherentWaveformDisplayMode,
        representation: 'normalized coherent-component representation',
        is_reconstructed_raw_eeg: false,
        channel_power_visuals: channelPowerVisuals.map(item => ({
            relative_target_power: item?.relativePower ?? null,
            display_alpha: item?.alpha ?? null,
        })),
        series: projections.map((projection, index) => ({
            channel: coherentWaveformDisplayMode === 'channels' ? index + 1 : null,
            label: coherentWaveformDisplayMode === 'group'
                ? (index === 0 ? 'Cyton' : 'Daisy')
                : `CH${index + 1}`,
            group: coherentWaveformDisplayMode === 'group'
                ? (index === 0 ? 'Cyton' : 'Daisy')
                : (diagnostic.channels?.[index]?.group || null),
            time_ms: projection?.samples?.map(sample => sample.timeMs) || [],
            waveform: projection?.samples?.map(sample => sample.value) || [],
            phase_deg: projection?.phaseDeg ?? null,
            opacity: coherentWaveformDisplayMode === 'channels'
                ? channelPowerVisuals[index]?.alpha ?? null
                : 0.96,
            relative_target_power: coherentWaveformDisplayMode === 'channels'
                ? channelPowerVisuals[index]?.relativePower ?? null
                : null,
            availability: projection ? 'available' : 'unavailable',
        })),
    };
    if(canvas) {
        canvas.dataset.curveCount = String(curveCount);
        canvas.dataset.pointCount = String(
            projections.reduce((sum, projection) => sum + (projection?.samples?.length || 0), 0)
        );
        canvas.dataset.displayMode = coherentWaveformDisplayMode;
        canvas.dataset.frequencyHz = String(frequencyHz);
        canvas.dataset.durationMs = String(durationMs);
        canvas.dataset.cycleCount = '3';
        canvas.dataset.referenceMode = phase50ReferenceMode;
        canvas.dataset.targetMode = phase50TargetMode;
        canvas.dataset.aliasIdentity = identity;
        canvas.dataset.normalization = 'coefficient-magnitude-analytic';
        canvas.dataset.normalizedPeakAbs = JSON.stringify(
            projections.map(projection => projection
                ? Math.max(...projection.samples.map(sample => Math.abs(sample.value)))
                : null)
        );
        canvas.dataset.phaseDegs = JSON.stringify(projections.map(item => item?.phaseDeg ?? null));
        canvas.dataset.powerAlphas = JSON.stringify(
            coherentWaveformDisplayMode === 'channels'
                ? channelPowerVisuals.map(item => item?.alpha ?? null)
                : []
        );
        canvas.dataset.relativePowers = JSON.stringify(
            coherentWaveformDisplayMode === 'channels'
                ? channelPowerVisuals.map(item => item?.relativePower ?? null)
                : []
        );
        canvas.dataset.componentSource = coherentWaveformDisplayMode === 'group'
            ? 'phase50GroupComponent'
            : 'phase50ChannelComponent';
        canvas.setAttribute('aria-label', coherentWaveformDisplayMode === 'group'
            ? 'Normalized Cyton and Daisy group coherent target-frequency waveforms over three cycles'
            : 'All sixteen normalized channel coherent target-frequency waveforms over three cycles');
        canvas.title = coherentWaveformDisplayMode === 'channels'
            ? 'Trace opacity uses relative target-component power (Pᵢ / maximum channel P); overlapping traces may appear brighter.'
            : 'Each group trace is independently coefficient-normalized; R above reports circular phase concentration.';
    }
    return model;
}

function drawDualCoherentWaveforms() {
    const envelope = phase25AliasEnvelope();
    const ordered = orderedPhase25AliasTargets();
    const available = envelope?.status === 'established' && ordered.length === 2
        && ordered.every(item => item.diagnostic?.status === 'established');
    const statusMessage = available
        ? 'Two exact projections at H2/H3 aliases predicted from locked mains frequency'
        : (envelope?.status_message || 'Predicted alias targets unavailable · mains tracker not locked');
    if(coherentWaveformStatus) coherentWaveformStatus.textContent = statusMessage;
    if(coherentWaveformContext) coherentWaveformContext.textContent = available
        ? `Locked mains ${Number(envelope.locked_mains_frequency_hz).toFixed(3)} Hz · lower ${ordered[0].identity} ${phase50ActiveFrequency(ordered[0].diagnostic).toFixed(3)} Hz · higher ${ordered[1].identity} ${phase50ActiveFrequency(ordered[1].diagnostic).toFixed(3)} Hz · predicted alias separation ${Number(envelope.alias_separation_hz).toFixed(3)} Hz`
        : statusMessage;
    if(!available) {
        [coherentWaveformLeftCanvas, coherentWaveformRightCanvas].forEach(canvas => {
            const geometry = drawCoherentWaveformBase(canvas, 3 * 1000 / 25);
            if(geometry) {
                geometry.ctx.fillStyle = '#94a3b8';
                geometry.ctx.font = "12px 'JetBrains Mono', monospace";
                geometry.ctx.textAlign = 'center';
                geometry.ctx.fillText('Mains tracker not locked', geometry.width / 2, geometry.height / 2);
            }
            if(canvas) canvas.dataset.curveCount = '0';
        });
        coherentWaveformRendererModel = {
            status: 'unavailable',
            target_mode: 'tracked',
            focus_hz: 25,
            dual_target: true,
            reason: 'mains tracker not locked',
            targets: [],
        };
        return;
    }
    const canvases = [coherentWaveformLeftCanvas, coherentWaveformRightCanvas];
    const titles = [coherentWaveformLeftTitle, coherentWaveformRightTitle];
    const subtitles = [coherentWaveformLeftSubtitle, coherentWaveformRightSubtitle];
    const targets = ordered.map((item, index) => {
        const frequency = phase50ActiveFrequency(item.diagnostic);
        if(titles[index]) titles[index].textContent = `${index === 0 ? 'Lower' : 'Higher'} predicted alias · ${item.identity} · ${frequency.toFixed(3)} Hz`;
        if(subtitles[index]) subtitles[index].textContent = `Three cycles · exact complex projection · ${phase50ReferenceMode === 'stream' ? 'Stream time' : 'Cyton mean'} · ${coherentWaveformDisplayMode === 'channels' ? '16 channels with target-specific power opacity' : 'Cyton red · Daisy blue'}`;
        return drawCoherentWaveformPanel(item.diagnostic, canvases[index], item.identity, item.side);
    });
    coherentWaveformRendererModel = {
        status: 'established',
        target_mode: 'tracked',
        focus_hz: 25,
        display_mode: coherentWaveformDisplayMode,
        dual_target: true,
        displayed_cycle_count_per_target: 3,
        targets,
    };
}

function drawCoherentWaveform() {
    if(!coherentRendererActive()) return false;
    flightdeckRenderCounters.coherent_frames += 1;
    coherentWaveformFocusButtons.forEach(button => button.setAttribute(
        'aria-pressed', String(Number(button.dataset.coherentWaveformFocus) === phase50FocusHz)
    ));
    coherentWaveformDisplayButtons.forEach(button => button.setAttribute(
        'aria-pressed', String(button.dataset.coherentWaveformDisplay === coherentWaveformDisplayMode)
    ));
    if(coherentWaveformOpacityLegend) {
        coherentWaveformOpacityLegend.hidden = coherentWaveformDisplayMode !== 'channels';
    }
    const dualAliasMode = phase25DualAliasMode();
    if(coherentWaveformPlot) coherentWaveformPlot.hidden = dualAliasMode;
    if(coherentWaveformDualGrid) coherentWaveformDualGrid.hidden = !dualAliasMode;
    if(dualAliasMode) {
        drawDualCoherentWaveforms();
        return true;
    }
    const diagnosticStale = phaseDiagnosticSnapshotIsStale();
    const candidateDiagnostic = Number(
        phase50Diagnostic?.nominal_frequency_hz ?? phase50Diagnostic?.frequency_hz
    ) === phase50FocusHz
        ? phase50Diagnostic
        : null;
    const diagnostic = diagnosticStale ? null : candidateDiagnostic;
    const frequencyHz = phase50ActiveFrequency(diagnostic);
    const referenceAvailable = phase50ReferenceMode === 'stream'
        ? (diagnostic?.channels || []).some(channel => channel?.phase_status === 'available')
        : diagnostic?.phase_reference_status === 'established';
    const statusMessage = diagnosticStale
        ? 'No fresh phase data'
        : !diagnostic
        ? 'Waiting for live phase diagnostic'
        : diagnostic.status !== 'established'
            ? diagnostic.status_message
            : !frequencyHz
                ? 'Active target frequency unavailable'
                : !referenceAvailable
                    ? 'Phase reference unavailable'
                    : diagnostic.status_message;
    if(coherentWaveformStatus) coherentWaveformStatus.textContent = statusMessage;
    const relativePhaseValue = diagnostic?.groups?.daisy?.phase_deg;
    const relativePhaseDeg = relativePhaseValue === null || relativePhaseValue === undefined
        ? Number.NaN
        : Number(relativePhaseValue);
    const equivalentDelayMs = Number.isFinite(relativePhaseDeg) && frequencyHz
        ? -relativePhaseDeg * 1000 / (360 * frequencyHz)
        : null;
    if(coherentWaveformContext) {
        coherentWaveformContext.textContent = [
            `Active frequency ${frequencyHz ? `${frequencyHz.toFixed(3)} Hz` : '--'}`,
            `Daisy relative phase ${formatSignedPhaseDegrees(
                Number.isFinite(relativePhaseDeg) ? relativePhaseDeg : null
            )}`,
            `Equivalent delay ${Number.isFinite(equivalentDelayMs)
                ? `${equivalentDelayMs >= 0 ? '+' : ''}${equivalentDelayMs.toFixed(2)} ms`
                : '--'}`,
            `Cyton ${formatCoherentConcentration(diagnostic?.groups?.cyton?.concentration)}`,
            `Daisy ${formatCoherentConcentration(diagnostic?.groups?.daisy?.concentration)}`,
        ].join(' · ');
    }
    if(!diagnostic || diagnostic.status !== 'established' || !frequencyHz || !referenceAvailable) {
        drawCoherentWaveformWaiting(statusMessage);
        return;
    }

    coherentWaveformRendererModel = {
        ...drawCoherentWaveformPanel(diagnostic, coherentWaveformCanvas, null, 'single'),
        target_mode: phase50TargetMode,
        focus_hz: phase50FocusHz,
    };

    if(coherentWaveformTitle) coherentWaveformTitle.textContent = coherentWaveformDisplayMode === 'group'
        ? 'Cyton–Daisy Group Coherent Waveform'
        : 'All-channel Coherent Waveforms';
    if(coherentWaveformSubtitle) coherentWaveformSubtitle.textContent = [
        'Three cycles',
        'normalized coherent target-frequency shape',
        phase50TargetMode === 'tracked' ? 'Track coherent' : 'Nominal',
        phase50ReferenceMode === 'stream' ? 'Stream time' : 'Cyton mean',
        coherentWaveformDisplayMode === 'channels'
            ? 'opacity reflects relative target-component power'
            : 'Cyton red · Daisy blue',
    ].join(' · ');
}

function setCoherentWaveformDisplayMode(mode) {
    if(!['group', 'channels'].includes(mode)) return false;
    coherentWaveformDisplayMode = mode;
    drawCoherentWaveform();
    return true;
}

function phaseDiagnosticTarget(snapshot, focusHz = phase50FocusHz, targetMode = phase50TargetMode) {
    const key = String(Number(focusHz));
    if(targetMode === 'tracked' && Number(focusHz) === 25) {
        return orderedPhase25AliasTargets(snapshot)[0]?.diagnostic || null;
    }
    if(targetMode === 'tracked') return snapshot?.target_sets?.tracked?.[key] || null;
    return snapshot?.target_sets?.nominal?.[key] || snapshot?.targets?.[key] || null;
}

function phase50ActiveFrequency(diagnostic = phase50Diagnostic) {
    const active = Number(diagnostic?.active_target_frequency_hz ?? diagnostic?.frequency_hz);
    return Number.isFinite(active) && active > 0 ? active : null;
}

function phase50TrackedStreamCorrectionDeg(diagnostic = phase50Diagnostic) {
    if(phase50TargetMode !== 'tracked') return 0;
    const key = diagnostic?.identity ? `25:${diagnostic.identity}` : String(phase50FocusHz);
    return Number(phase50TrackedStreamReferenceStates[key]?.correction_deg) || 0;
}

function phase50DisplayStreamPhase(phaseDeg, diagnostic = phase50Diagnostic) {
    return FFT_HELPERS.applyTrackedPhaseCorrectionDeg(
        phaseDeg,
        phase50TrackedStreamCorrectionDeg(diagnostic),
    );
}

function phase50DisplayChannelPhase(channel, diagnostic = phase50Diagnostic) {
    const phase = FFT_HELPERS.phaseReferenceValue(channel, phase50ReferenceMode);
    return phase50ReferenceMode === 'stream' ? phase50DisplayStreamPhase(phase, diagnostic) : phase;
}

function phase50DisplayStreamComponent(component, diagnostic = phase50Diagnostic) {
    if(!component || phase50TargetMode !== 'tracked') return component;
    const real = Number(component?.real_uv ?? component?.real);
    const imag = Number(component?.imag_uv ?? component?.imag);
    if(!Number.isFinite(real) || !Number.isFinite(imag)) return component;
    const angle = -phase50TrackedStreamCorrectionDeg(diagnostic) * Math.PI / 180;
    const rotatedReal = real * Math.cos(angle) - imag * Math.sin(angle);
    const rotatedImag = real * Math.sin(angle) + imag * Math.cos(angle);
    return {
        ...component,
        real_uv: rotatedReal,
        imag_uv: rotatedImag,
        phase_deg: Math.atan2(rotatedImag, rotatedReal) * 180 / Math.PI,
    };
}

function formatSignedPhaseDegrees(value) {
    if(value === null || value === undefined) return '--';
    const numeric = Number(value);
    if(!Number.isFinite(numeric)) return '--';
    const wrapped = ((numeric + 180) % 360 + 360) % 360 - 180;
    return `${wrapped >= 0 ? '+' : ''}${wrapped.toFixed(1)}°`;
}

function phase50CanvasGeometry(canvas) {
    if(!canvas) return null;
    const requestedWidth = Number(canvas.dataset.renderWidth);
    const width = Math.max(260, Math.round(
        Number.isFinite(requestedWidth) && requestedWidth > 0
            ? requestedWidth
            : canvas.clientWidth || canvas.parentElement?.clientWidth || 260
    ));
    const expandedHeight = canvas.closest('#displayExpansionSlot')
        ? canvas.clientHeight || canvas.parentElement?.clientHeight
        : 0;
    const height = Math.max(260, Math.round(expandedHeight || width));
    if(canvas.width !== width) canvas.width = width;
    if(canvas.height !== height) canvas.height = height;
    return {
        ctx: canvas.getContext('2d'),
        width,
        height,
        centerX: width / 2,
        centerY: height / 2,
        radius: Math.min(width, height) * 0.34,
    };
}

function phase50Point(geometry, phaseDeg, radius = geometry.radius) {
    const angle = Number(phaseDeg) * Math.PI / 180;
    return {
        x: geometry.centerX + radius * Math.cos(angle),
        y: geometry.centerY - radius * Math.sin(angle),
    };
}

function phase50GroupComponent(group, diagnostic = phase50Diagnostic) {
    return phase50ReferenceMode === 'stream'
        ? phase50DisplayStreamComponent(group?.stream_operator_component || group?.stream_component, diagnostic)
        : (group?.operator_component || group?.coherent_component);
}

function phase50GroupPhase(group, diagnostic = phase50Diagnostic) {
    return phase50ReferenceMode === 'stream'
        ? phase50DisplayStreamPhase(group?.stream_phase_deg ?? group?.stream_component?.phase_deg, diagnostic)
        : group?.phase_deg;
}

function phase50ChannelComponent(channel, diagnostic = phase50Diagnostic) {
    return phase50ReferenceMode === 'stream'
        ? phase50DisplayStreamComponent(channel?.coefficient_uv, diagnostic)
        : channel?.relative_coefficient_uv;
}

function phase50ReferenceLabel() {
    return phase50ReferenceMode === 'stream'
        ? (phase50TargetMode === 'tracked'
            ? 'phase-continuous arbitrary stream-time reference'
            : 'arbitrary stream-time zero')
        : 'relative to Cyton circular mean';
}

function phase50HighlightedChannelLabel(strongestCyton, strongestDaisy) {
    const describe = strongest => {
        if(!strongest) return null;
        const channel = strongest.index + 1;
        const electrode = CHANNEL_MONTAGE[strongest.index]?.electrode || '';
        return `${strongest.channel.group === 'cyton' ? 'Cyton' : 'Daisy'} CH${channel} ${electrode}`.trim();
    };
    const selected = [describe(strongestCyton), describe(strongestDaisy)].filter(Boolean);
    return `Highlighted rays: largest-amplitude available channel per board${selected.length ? ` · ${selected.join(' · ')}` : ''}`;
}

function clearPhase50TheoreticalGuideDataset(canvas) {
    canvas.dataset.theoreticalReferenceDeg = '';
    canvas.dataset.theoreticalReferenceDegs = '';
    canvas.dataset.theoreticalReferenceCount = '0';
    canvas.dataset.theoreticalReferenceLabel = '';
}

function drawPhase50TheoreticalGuide(geometry, canvas, diagnostic) {
    const oneCycleTheoreticalDeg = FFT_HELPERS.theoreticalGuidePhase(
        phase50ActiveFrequency(diagnostic),
        phase50ReferenceMode,
        phase50DisplayStreamPhase(diagnostic?.groups?.cyton?.stream_phase_deg
            ?? diagnostic?.groups?.cyton?.stream_operator_component?.phase_deg
            ?? diagnostic?.groups?.cyton?.stream_component?.phase_deg),
    );
    const theoreticalReferenceDegs = oneCycleTheoreticalDeg === null
        ? []
        : phase50ViewMode === 'component'
            ? FFT_HELPERS.equivalentCyclePhaseDirections(
                oneCycleTheoreticalDeg,
                phase50CycleSpan,
            )
            : [FFT_HELPERS.wrapPhaseDegrees(oneCycleTheoreticalDeg)];
    if(theoreticalReferenceDegs.length === 0) {
        clearPhase50TheoreticalGuideDataset(canvas);
        return;
    }
    const { ctx, centerX, centerY, radius } = geometry;
    const theoreticalReferenceLabel = '4-ms Daisy-later reference';
    theoreticalReferenceDegs.forEach(theoreticalReferenceDeg => {
        const referencePoint = phase50Point(geometry, theoreticalReferenceDeg);
        ctx.save();
        ctx.setLineDash([5, 5]);
        ctx.strokeStyle = 'rgba(251,191,36,0.82)';
        ctx.lineWidth = 1.4;
        ctx.beginPath();
        ctx.moveTo(centerX, centerY);
        ctx.lineTo(referencePoint.x, referencePoint.y);
        ctx.stroke();
        ctx.restore();
    });
    const theoreticalReferenceDeg = theoreticalReferenceDegs[0];
    ctx.fillStyle = 'rgba(251,191,36,0.94)';
    ctx.font = "8px 'JetBrains Mono', monospace";
    ctx.textAlign = 'left';
    ctx.textBaseline = 'top';
    ctx.fillText(theoreticalReferenceLabel, 8, 8);
    canvas.dataset.theoreticalReferenceDeg = String(theoreticalReferenceDeg);
    canvas.dataset.theoreticalReferenceDegs = JSON.stringify(theoreticalReferenceDegs);
    canvas.dataset.theoreticalReferenceCount = String(theoreticalReferenceDegs.length);
    canvas.dataset.theoreticalReferenceLabel = theoreticalReferenceLabel;
}

function drawPhase50PolarBase(canvas, diagnostic = phase50Diagnostic, { showTheoreticalGuide = false } = {}) {
    const geometry = phase50CanvasGeometry(canvas);
    if(!geometry?.ctx) return null;
    const { ctx, width, height, centerX, centerY, radius } = geometry;
    ctx.clearRect(0, 0, width, height);
    ctx.fillStyle = '#070b16';
    ctx.fillRect(0, 0, width, height);
    ctx.strokeStyle = 'rgba(148,163,184,0.22)';
    ctx.lineWidth = 1;
    for(const fraction of [0.33, 0.66, 1]) {
        ctx.beginPath();
        ctx.arc(centerX, centerY, radius * fraction, 0, Math.PI * 2);
        ctx.stroke();
    }
    if(phase50ViewMode === 'component' || phase50ViewMode === 'raw_fold') {
        ctx.save();
        ctx.strokeStyle = 'rgba(226,232,240,0.48)';
        ctx.lineWidth = 1.5;
        ctx.beginPath();
        ctx.arc(centerX, centerY, radius * 0.65, 0, Math.PI * 2);
        ctx.stroke();
        ctx.restore();
    }
    for(const phaseDeg of [0, 90, -180, -90]) {
        const point = phase50Point(geometry, phaseDeg);
        ctx.beginPath();
        ctx.moveTo(centerX, centerY);
        ctx.lineTo(point.x, point.y);
        ctx.stroke();
        const labelPoint = phase50Point(geometry, phaseDeg, radius + 18);
        ctx.fillStyle = '#64748b';
        ctx.font = "9px 'JetBrains Mono', monospace";
        ctx.textAlign = 'center';
        ctx.textBaseline = 'middle';
        ctx.fillText(`${phaseDeg > 0 ? '+' : ''}${phaseDeg}°`, labelPoint.x, labelPoint.y);
    }
    if(showTheoreticalGuide && phase50ViewMode !== 'raw_fold') {
        drawPhase50TheoreticalGuide(geometry, canvas, diagnostic);
    } else clearPhase50TheoreticalGuideDataset(canvas);
    return geometry;
}

function drawPhase50Vector(geometry, phaseDeg, color, label, { lineWidth = 3, labelOffset = 14, markerRadius = null, radiusFraction = 1 } = {}) {
    if(phaseDeg === null || phaseDeg === undefined) return false;
    const numericPhase = Number(phaseDeg);
    if(!Number.isFinite(numericPhase)) return false;
    const numericRadiusFraction = Math.max(0, Math.min(1, Number(radiusFraction) || 0));
    const { ctx, centerX, centerY, radius } = geometry;
    const point = phase50Point(geometry, numericPhase, radius * numericRadiusFraction);
    ctx.strokeStyle = color;
    ctx.fillStyle = color;
    ctx.lineWidth = lineWidth;
    ctx.beginPath();
    ctx.moveTo(centerX, centerY);
    ctx.lineTo(point.x, point.y);
    ctx.stroke();
    ctx.beginPath();
    ctx.arc(point.x, point.y, markerRadius ?? Math.max(2.5, lineWidth), 0, Math.PI * 2);
    ctx.fill();
    if(label) {
        const labelPoint = phase50Point(geometry, numericPhase, radius + labelOffset);
        ctx.font = `${lineWidth >= 3 ? 10 : 9}px 'JetBrains Mono', monospace`;
        ctx.textAlign = Math.cos(numericPhase * Math.PI / 180) >= 0 ? 'left' : 'right';
        ctx.textBaseline = 'middle';
        ctx.fillText(label, labelPoint.x, labelPoint.y);
    }
    return true;
}

function drawPhase50PeakRay(geometry, phaseDeg, color, label) {
    return drawPhase50Vector(geometry, phaseDeg, color, label, {
        lineWidth: 2.2,
        labelOffset: 12,
        markerRadius: 2.6,
        radiusFraction: 0.92,
    });
}

function drawPhase50PoleMarker(
    geometry,
    phaseDeg,
    color,
    { alpha = 1, radiusFraction = 0.92, markerRadius = 2.2 } = {},
) {
    const numericPhase = Number(phaseDeg);
    if(!Number.isFinite(numericPhase)) return false;
    const point = phase50Point(
        geometry,
        numericPhase,
        geometry.radius * Math.max(0, Math.min(1, Number(radiusFraction) || 0)),
    );
    geometry.ctx.save();
    geometry.ctx.globalAlpha = Math.max(0.5, Math.min(1, Number(alpha) || 0.5));
    geometry.ctx.fillStyle = color;
    geometry.ctx.beginPath();
    geometry.ctx.arc(point.x, point.y, markerRadius, 0, Math.PI * 2);
    geometry.ctx.fill();
    geometry.ctx.restore();
    return true;
}

function strongestValidPhaseChannel(channels, group) {
    let strongest = null;
    (Array.isArray(channels) ? channels : []).forEach((channel, index) => {
        if(channel?.group !== group || channel?.phase_status !== 'available') return;
        const amplitudeUv = Number(channel?.amplitude_uv);
        const component = phase50ChannelComponent(channel);
        const normalized = normalizedRelativeComponent(component);
        if(!Number.isFinite(amplitudeUv) || !normalized) return;
        if(!strongest || amplitudeUv > strongest.amplitudeUv) {
            strongest = { channel, index, amplitudeUv, phaseDeg: normalized.phaseDeg };
        }
    });
    return strongest;
}

function phaseCycleDiagnosticSourceAvailable(diagnostic) {
    const diagnosticSource = normalizeBoardPayloadSource(diagnostic?.source_mode);
    const activeSource = normalizeBoardPayloadSource(currentBoardSource);
    const measuredNodes = Array.isArray(diagnostic?.phase_nodes_deg)
        ? diagnostic.phase_nodes_deg.map(Number)
        : [];
    const supportedNodes = measuredNodes.length === 5
        && measuredNodes.every((phaseDeg, index) => Number.isFinite(phaseDeg) && Math.abs(phaseDeg - index * 72) < 1e-6);
    return diagnostic?.status === 'established'
        && diagnostic?.raw_source_status === 'established'
        && diagnostic?.signal_source === 'dashboard_data_raw_pre_notch_uv'
        && diagnostic?.signal_filter === 'raw_pre_notch'
        && boardActive === true
        && diagnosticSource !== 'unknown'
        && diagnosticSource === activeSource
        && supportedNodes
        && Number(diagnostic?.nominal_frequency_hz ?? diagnostic?.frequency_hz) === phase50FocusHz
        && Number.isFinite(phase50ActiveFrequency(diagnostic));
}

function phaseCycleSourceLabel(diagnostic) {
    if(!phaseCycleDiagnosticSourceAvailable(diagnostic)) {
        return { mode: 'unavailable', label: 'Raw pre-notch source unavailable' };
    }
    return normalizeBoardPayloadSource(currentBoardSource) === 'emulator'
        ? { mode: 'emulator', label: 'EMULATOR · raw pre-notch' }
        : { mode: 'hardware', label: 'Real Cyton+Daisy · raw pre-notch' };
}

function phase50RawSpanData(diagnostic) {
    const boundary = diagnostic?.raw_span_boundaries?.[String(phase50CycleSpan)];
    const tail = phaseDiagnosticSnapshot?.raw_tail;
    const sampleIndices = Array.isArray(tail?.sample_indices) ? tail.sample_indices.map(Number) : [];
    const channelTail = Array.isArray(tail?.channel_uv) ? tail.channel_uv : [];
    const channelWindowMeans = Array.isArray(tail?.channel_window_mean_uv)
        ? tail.channel_window_mean_uv
        : [];
    if(!boundary || sampleIndices.length === 0 || channelTail.length < 16 || channelWindowMeans.length < 16) return null;
    const selectedOffsets = sampleIndices
        .map((sampleIndex, index) => ({ sampleIndex, index }))
        .filter(item => item.sampleIndex >= Number(boundary.sample_start_index)
            && item.sampleIndex < Number(boundary.sample_end_index));
    const phases = Array.isArray(boundary.display_phase_deg)
        ? boundary.display_phase_deg.map(Number)
        : [];
    if(selectedOffsets.length !== phases.length || phases.length < 2 || !phases.every(Number.isFinite)) return null;
    const channels = Array.from({ length: 16 }, (_item, channelIndex) => {
        if(diagnostic?.channels?.[channelIndex]?.status !== 'available') return null;
        const values = selectedOffsets.map(item => Number(channelTail[channelIndex]?.[item.index]));
        const windowMeanValue = channelWindowMeans[channelIndex];
        const windowMean = windowMeanValue === null || windowMeanValue === undefined
            ? Number.NaN
            : Number(windowMeanValue);
        if(!values.every(Number.isFinite) || !Number.isFinite(windowMean)) return null;
        return values.map(value => value - windowMean);
    });
    const groupMean = indices => phases.map((_phase, sampleIndex) => {
        const values = indices
            .map(channelIndex => channels[channelIndex]?.[sampleIndex])
            .filter(Number.isFinite);
        return values.length ? values.reduce((sum, value) => sum + value, 0) / values.length : null;
    });
    return {
        boundary,
        phases,
        channels,
        cyton: groupMean([0, 1, 2, 3, 4, 5, 6, 7]),
        daisy: groupMean([8, 9, 10, 11, 12, 13, 14, 15]),
    };
}

function drawRawFoldCurve(
    geometry,
    phaseNodesDeg,
    measuredValuesUv,
    radialScaleUv,
    color,
    {
        connectorLineWidth = 0.8,
        connectorAlpha = 0.2,
        markerRadius = 3,
        markerAlpha = 0.9,
        showConnector = true,
        magnitudeMode = 'normalized',
    } = {},
) {
    const values = (Array.isArray(measuredValuesUv) ? measuredValuesUv : []).map(Number);
    const measuredPhases = (Array.isArray(phaseNodesDeg) ? phaseNodesDeg : []).map(Number);
    if(values.length < 2 || measuredPhases.length !== values.length) return false;
    if(!values.every(Number.isFinite) || !measuredPhases.every(Number.isFinite)) return false;
    const displayValues = FFT_HELPERS.polarTraceDisplayValues(values, magnitudeMode);
    if(displayValues.length !== values.length) return false;
    const radii = FFT_HELPERS.cycleWaveformRadialFractions(
        displayValues, radialScaleUv, 0.65, 0.28,
    );
    if(radii.some(radius => !Number.isFinite(radius))) return false;
    const { ctx, radius } = geometry;
    if(showConnector && measuredPhases.length > 2) {
        ctx.save();
        ctx.globalAlpha = connectorAlpha;
        ctx.strokeStyle = color;
        ctx.lineWidth = connectorLineWidth;
        ctx.lineJoin = 'round';
        ctx.beginPath();
        measuredPhases.forEach((phaseDeg, index) => {
            const position = phase50Point(geometry, phaseDeg, radius * radii[index]);
            if(index === 0) ctx.moveTo(position.x, position.y);
            else ctx.lineTo(position.x, position.y);
        });
        ctx.stroke();
        ctx.restore();
    }
    ctx.save();
    ctx.fillStyle = color;
    ctx.globalAlpha = markerAlpha;
    displayValues.forEach((_value, index) => {
        const position = phase50Point(geometry, measuredPhases[index], radius * radii[index]);
        ctx.beginPath();
        ctx.arc(position.x, position.y, markerRadius, 0, Math.PI * 2);
        ctx.fill();
    });
    ctx.restore();
    return true;
}

function drawRawFoldWaveforms(diagnostic) {
    const relativeMagnitude = phase50MagnitudeMode === 'relative';
    const rawSpan = phase50RawSpanData(diagnostic);
    const phaseNodes = rawSpan?.phases || [];
    const groupCytonValues = rawSpan?.cyton || [];
    const groupDaisyValues = rawSpan?.daisy || [];
    const channelValues = rawSpan?.channels || [];
    const measuredNodeCount = phaseNodes.length;
    const groupScaleInfo = FFT_HELPERS.relativeAmplitudeScale([
        groupCytonValues,
        groupDaisyValues,
    ]);
    const channelScaleInfo = FFT_HELPERS.relativeAmplitudeScale(channelValues);
    const groupScale = relativeMagnitude ? groupScaleInfo.denominatorUv : 1;
    const channelScale = relativeMagnitude ? channelScaleInfo.denominatorUv : 1;
    rawFoldRendererModel = rawSpan ? {
        identity: diagnostic?.identity || null,
        focus_frequency_hz: phase50ActiveFrequency(diagnostic),
        cycle_span: phase50CycleSpan,
        sample_start_index: Number(rawSpan.boundary.sample_start_index),
        sample_end_index: Number(rawSpan.boundary.sample_end_index),
        sample_indices: Array.from(
            { length: rawSpan.phases.length },
            (_item, index) => Number(rawSpan.boundary.sample_start_index) + index,
        ),
        stream_time_s: Array.from(
            { length: rawSpan.phases.length },
            (_item, index) => (Number(rawSpan.boundary.sample_start_index) + index)
                / Number(diagnostic.sample_rate_hz || phaseDiagnosticSnapshot?.sample_rate_hz || 125),
        ),
        display_phase_deg: rawSpan.phases.slice(),
        group_values_uv: {
            Cyton: rawSpan.cyton.slice(),
            Daisy: rawSpan.daisy.slice(),
        },
        channels: rawSpan.channels.map((values, index) => ({
            channel: index + 1,
            label: CHANNEL_MONTAGE[index]?.electrode || `CH${index + 1}`,
            group: CHANNEL_MONTAGE[index]?.board || null,
            values_uv: Array.isArray(values) ? values.slice() : [],
            availability: Array.isArray(values) ? 'available' : 'unavailable',
        })),
        points_are_measurements: true,
        connectors_are_display_only: true,
        interpolation: 'none',
        centering: 'full_2s_diagnostic_window_channel_mean',
    } : null;
    const connectorMode = measuredNodeCount > 2 ? 'connectors display-only' : 'points only';
    const scaleLabel = (scaleInfo, group = false) => relativeMagnitude
        ? `relative amplitude · ${group ? 'group ' : ''}max = ${scaleInfo.maximumUv.toFixed(2)} µV`
        : 'normalized geometry';
    if(phase50GroupSubtitle) {
        phase50GroupSubtitle.textContent = `Raw pre-notch · ${measuredNodeCount} acquired samples · points are measurements · ${connectorMode} · zero-signal radius · ${scaleLabel(groupScaleInfo, true)}`;
    }
    if(phase50ChannelSubtitle) {
        phase50ChannelSubtitle.textContent = `Raw pre-notch · ${measuredNodeCount} acquired samples · stream-time coordinates · points are measurements · ${connectorMode} · zero-signal radius · ${scaleLabel(channelScaleInfo)}`;
    }
    const groupGeometry = drawPhase50PolarBase(phase50GroupCanvas, diagnostic);
    let groupCurveCount = 0;
    if(groupGeometry) {
        if(drawRawFoldCurve(
            groupGeometry, phaseNodes, groupCytonValues,
            groupScale, PHASE50_CYTON_COLOR,
            { connectorLineWidth: 1, connectorAlpha: 0.22, markerRadius: 4.2, markerAlpha: 0.98, magnitudeMode: phase50MagnitudeMode },
        )) groupCurveCount += 1;
        if(drawRawFoldCurve(
            groupGeometry, phaseNodes, groupDaisyValues,
            groupScale, PHASE50_DAISY_COLOR,
            { connectorLineWidth: 1, connectorAlpha: 0.22, markerRadius: 4.2, markerAlpha: 0.98, magnitudeMode: phase50MagnitudeMode },
        )) groupCurveCount += 1;
    }
    if(phase50GroupCanvas) {
        phase50GroupCanvas.dataset.primaryVectorCount = '0';
        phase50GroupCanvas.dataset.cycleCurveCount = String(groupCurveCount);
        phase50GroupCanvas.dataset.measuredNodeCount = groupCurveCount ? String(measuredNodeCount) : '0';
        phase50GroupCanvas.dataset.radialScaleUv = relativeMagnitude ? String(groupScale) : '';
        phase50GroupCanvas.dataset.relativePhysicalMaxUv = relativeMagnitude ? String(groupScaleInfo.maximumUv) : '';
        phase50GroupCanvas.dataset.magnitudeMode = phase50MagnitudeMode;
        phase50GroupCanvas.dataset.zeroRadiusFraction = '0.65';
        phase50GroupCanvas.dataset.radialDisplacementFraction = '0.28';
        phase50GroupCanvas.dataset.interpolation = 'none';
        phase50GroupCanvas.dataset.connectorMode = measuredNodeCount > 2 ? 'display-only-linear' : 'points-only';
        phase50GroupCanvas.dataset.acquiredSampleCount = groupCurveCount ? String(measuredNodeCount) : '0';
        phase50GroupCanvas.dataset.cycleSpan = String(phase50CycleSpan);
        phase50GroupCanvas.dataset.rawSpanStartIndex = String(rawSpan?.boundary?.sample_start_index ?? '');
        phase50GroupCanvas.dataset.rawSpanEndIndex = String(rawSpan?.boundary?.sample_end_index ?? '');
        phase50GroupCanvas.dataset.rawSpanCentering = rawSpan ? 'full-2s-diagnostic-window-mean' : '';
        phase50GroupCanvas.dataset.viewMode = 'raw_fold';
        phase50GroupCanvas.dataset.rawFoldCurveCount = String(groupCurveCount);
        phase50GroupCanvas.dataset.componentCurveCount = '0';
        phase50GroupCanvas.dataset.componentOscillationCount = '0';
        phase50GroupCanvas.dataset.componentModel = '';
        phase50GroupCanvas.dataset.componentDisplayIntervals = '';
        phase50GroupCanvas.dataset.cytonComponentPeakPhaseDeg = '';
        phase50GroupCanvas.dataset.daisyComponentPeakPhaseDeg = '';
        phase50GroupCanvas.dataset.vectorRadiusFractions = '';
        phase50GroupCanvas.dataset.componentDeformationFractions = '';
        phase50GroupCanvas.dataset.componentPoleCount = '0';
        phase50GroupCanvas.dataset.componentPolesPerSeries = '0';
        phase50GroupCanvas.dataset.rawFoldPeakFractions = '';
        phase50GroupCanvas.dataset.peakRayCount = '0';
    }

    const channelGeometry = drawPhase50PolarBase(phase50ChannelCanvas, diagnostic);
    let channelCurveCount = 0;
    let unavailableChannelCount = 0;
    (diagnostic.channels || []).forEach((channel, channelIndex) => {
        const color = channel.group === 'cyton' ? PHASE50_CYTON_COLOR : PHASE50_DAISY_COLOR;
        if(channelGeometry && drawRawFoldCurve(
            channelGeometry, phaseNodes, channelValues[channelIndex], channelScale, color,
            { connectorLineWidth: 0.55, connectorAlpha: 0.1, markerRadius: 2.25, markerAlpha: 0.72, magnitudeMode: phase50MagnitudeMode },
        )) channelCurveCount += 1;
        else unavailableChannelCount += 1;
    });
    if(phase50ChannelCanvas) {
        phase50ChannelCanvas.dataset.channelVectorCount = '0';
        phase50ChannelCanvas.dataset.channelLabelCount = '0';
        phase50ChannelCanvas.dataset.cycleCurveCount = String(channelCurveCount);
        phase50ChannelCanvas.dataset.measuredNodeCount = channelCurveCount ? String(measuredNodeCount) : '0';
        phase50ChannelCanvas.dataset.radialScaleUv = relativeMagnitude ? String(channelScale) : '';
        phase50ChannelCanvas.dataset.relativePhysicalMaxUv = relativeMagnitude ? String(channelScaleInfo.maximumUv) : '';
        phase50ChannelCanvas.dataset.magnitudeMode = phase50MagnitudeMode;
        phase50ChannelCanvas.dataset.rawFoldPeakFractions = JSON.stringify(
            (diagnostic.channels || []).map((_channel, channelIndex) => {
                const display = FFT_HELPERS.polarTraceDisplayValues(channelValues[channelIndex], phase50MagnitudeMode);
                return display.length ? Math.max(...display.map(value => Math.abs(value))) / channelScale : null;
            }),
        );
        phase50ChannelCanvas.dataset.zeroRadiusFraction = '0.65';
        phase50ChannelCanvas.dataset.radialDisplacementFraction = '0.28';
        phase50ChannelCanvas.dataset.interpolation = 'none';
        phase50ChannelCanvas.dataset.connectorMode = measuredNodeCount > 2 ? 'display-only-linear' : 'points-only';
        phase50ChannelCanvas.dataset.acquiredSampleCount = channelCurveCount ? String(measuredNodeCount) : '0';
        phase50ChannelCanvas.dataset.cycleSpan = String(phase50CycleSpan);
        phase50ChannelCanvas.dataset.rawSpanStartIndex = String(rawSpan?.boundary?.sample_start_index ?? '');
        phase50ChannelCanvas.dataset.rawSpanEndIndex = String(rawSpan?.boundary?.sample_end_index ?? '');
        phase50ChannelCanvas.dataset.rawSpanCentering = rawSpan ? 'full-2s-diagnostic-window-mean' : '';
        phase50ChannelCanvas.dataset.unavailableChannelCount = String(unavailableChannelCount);
        phase50ChannelCanvas.dataset.viewMode = 'raw_fold';
        phase50ChannelCanvas.dataset.rawFoldCurveCount = String(channelCurveCount);
        phase50ChannelCanvas.dataset.componentCurveCount = '0';
        phase50ChannelCanvas.dataset.componentOscillationCount = '0';
        phase50ChannelCanvas.dataset.componentModel = '';
        phase50ChannelCanvas.dataset.componentDisplayIntervals = '';
        phase50ChannelCanvas.dataset.vectorRadiusFractions = '';
        phase50ChannelCanvas.dataset.componentDeformationFractions = '';
        phase50ChannelCanvas.dataset.componentPowerAlphas = '';
        phase50ChannelCanvas.dataset.componentPowerShares = '';
        phase50ChannelCanvas.dataset.componentPoleCount = '0';
        phase50ChannelCanvas.dataset.componentPolesPerSeries = '0';
        phase50ChannelCanvas.dataset.peakRayCount = '0';
        phase50ChannelCanvas.dataset.cytonPeakChannel = '';
        phase50ChannelCanvas.dataset.daisyPeakChannel = '';
        phase50ChannelCanvas.dataset.cytonComponentPeakPhaseDeg = '';
        phase50ChannelCanvas.dataset.daisyComponentPeakPhaseDeg = '';
    }
}

function normalizedRelativeComponent(component) {
    const real = Number(component?.real_uv ?? component?.real);
    const imag = Number(component?.imag_uv ?? component?.imag);
    if(!Number.isFinite(real) || !Number.isFinite(imag)) return null;
    const amplitudeUv = Math.hypot(real, imag);
    return {
        realUv: real,
        imagUv: imag,
        amplitudeUv,
        phaseDeg: amplitudeUv > 0 ? Math.atan2(imag, real) * 180 / Math.PI : 0,
    };
}

function drawCoherentComponentCurve(
    geometry,
    component,
    radialScaleUv,
    color,
    { lineWidth = 2, alpha = 0.85, magnitudeMode = 'normalized' } = {},
) {
    const normalized = normalizedRelativeComponent(component);
    if(!normalized) return null;
    const reconstructed = FFT_HELPERS.coherentCycleComponent(
        normalized.amplitudeUv,
        normalized.phaseDeg,
        360,
        phase50CycleSpan,
    );
    const displayValues = FFT_HELPERS.polarTraceDisplayValues(
        reconstructed.map(point => point.value),
        magnitudeMode,
    );
    const radii = FFT_HELPERS.cycleWaveformRadialFractions(
        displayValues, radialScaleUv, 0.65, 0.28,
    );
    if(reconstructed.length === 0 || radii.some(radius => !Number.isFinite(radius))) return null;
    const { ctx, radius } = geometry;
    ctx.save();
    ctx.globalAlpha = alpha;
    ctx.strokeStyle = color;
    ctx.lineWidth = lineWidth;
    ctx.lineJoin = 'round';
    ctx.beginPath();
    reconstructed.forEach((point, index) => {
        const position = phase50Point(geometry, point.phaseDeg, radius * radii[index]);
        if(index === 0) ctx.moveTo(position.x, position.y);
        else ctx.lineTo(position.x, position.y);
    });
    ctx.closePath();
    ctx.stroke();
    ctx.restore();
    return {
        amplitudeUv: normalized.amplitudeUv,
        displayDeformationFraction: Math.max(0, ...displayValues.map(Math.abs)) / radialScaleUv,
        phaseDeg: FFT_HELPERS.wrapPhaseDegrees(normalized.phaseDeg),
        equivalentPhaseDegs: FFT_HELPERS.equivalentCyclePhaseDirections(
            normalized.phaseDeg,
            phase50CycleSpan,
        ),
    };
}

function drawCoherentCycleComponents(diagnostic) {
    const relativeMagnitude = phase50MagnitudeMode === 'relative';
    const groupComponents = [
        phase50GroupComponent(diagnostic.groups?.cyton),
        phase50GroupComponent(diagnostic.groups?.daisy),
    ];
    const channelComponents = (diagnostic.channels || []).map(channel =>
        channel?.phase_status === 'available' ? phase50ChannelComponent(channel) : null
    );
    const channelPowerVisuals = FFT_HELPERS.targetComponentPowerVisuals(channelComponents);
    const groupScaleInfo = FFT_HELPERS.relativeAmplitudeScale(
        groupComponents.map(component => component?.amplitude_uv),
    );
    const channelScaleInfo = FFT_HELPERS.relativeAmplitudeScale(
        (diagnostic.channels || []).map(channel => channel?.amplitude_uv),
    );
    const groupScale = relativeMagnitude ? groupScaleInfo.denominatorUv : 1;
    const channelScale = relativeMagnitude ? channelScaleInfo.denominatorUv : 1;
    const scaleLabel = (scaleInfo, group = false) => relativeMagnitude
        ? `relative amplitude · ${group ? 'group ' : ''}max = ${scaleInfo.maximumUv.toFixed(2)} µV`
        : 'normalized geometry';
    if(phase50GroupSubtitle) {
        phase50GroupSubtitle.textContent = `Analytic phase illustration · ${phase50CycleSpan}× repeated cycles mapped around display · repeated poles are equivalent analytic phase directions · lobe/pole geometry is display-only · zero-signal radius · ${scaleLabel(groupScaleInfo, true)}`;
    }
    if(phase50ChannelSubtitle) {
        phase50ChannelSubtitle.textContent = `Analytic phase illustration · ${phase50CycleSpan}× repeated cycles mapped around display · repeated poles are equivalent analytic phase directions · lobe/pole geometry is display-only · opacity reflects relative target-component power · zero-signal radius · ${phase50ReferenceLabel()} · ${scaleLabel(channelScaleInfo)}`;
    }

    const groupGeometry = drawPhase50PolarBase(phase50GroupCanvas, diagnostic, { showTheoreticalGuide: false });
    const cytonResult = groupGeometry ? drawCoherentComponentCurve(
        groupGeometry,
        groupComponents[0],
        groupScale,
        PHASE50_CYTON_COLOR,
        { lineWidth: 3.2, alpha: 0.92, magnitudeMode: phase50MagnitudeMode },
    ) : null;
    const daisyResult = groupGeometry ? drawCoherentComponentCurve(
        groupGeometry,
        groupComponents[1],
        groupScale,
        PHASE50_DAISY_COLOR,
        { lineWidth: 3.2, alpha: 0.92, magnitudeMode: phase50MagnitudeMode },
    ) : null;
    let groupPeakRayCount = 0;
    for(const [result, color, label] of [
        [cytonResult, PHASE50_CYTON_COLOR, 'Cyton'],
        [daisyResult, PHASE50_DAISY_COLOR, 'Daisy'],
    ]) {
        if(!groupGeometry || !result) continue;
        result.equivalentPhaseDegs.forEach((phaseDeg, index) => {
            if(drawPhase50PeakRay(groupGeometry, phaseDeg, color, index === 0 ? label : '')) {
                groupPeakRayCount += 1;
            }
        });
    }
    if(groupGeometry) drawPhase50TheoreticalGuide(groupGeometry, phase50GroupCanvas, diagnostic);
    if(phase50GroupCanvas) {
        phase50GroupCanvas.dataset.primaryVectorCount = '0';
        phase50GroupCanvas.dataset.cycleCurveCount = String(Number(Boolean(cytonResult)) + Number(Boolean(daisyResult)));
        phase50GroupCanvas.dataset.componentCurveCount = phase50GroupCanvas.dataset.cycleCurveCount;
        phase50GroupCanvas.dataset.rawFoldCurveCount = '0';
        phase50GroupCanvas.dataset.measuredNodeCount = '0';
        phase50GroupCanvas.dataset.rawSpanStartIndex = '';
        phase50GroupCanvas.dataset.rawSpanEndIndex = '';
        phase50GroupCanvas.dataset.rawSpanCentering = '';
        phase50GroupCanvas.dataset.radialScaleUv = relativeMagnitude ? String(groupScale) : '';
        phase50GroupCanvas.dataset.relativePhysicalMaxUv = relativeMagnitude ? String(groupScaleInfo.maximumUv) : '';
        phase50GroupCanvas.dataset.magnitudeMode = phase50MagnitudeMode;
        phase50GroupCanvas.dataset.zeroRadiusFraction = '0.65';
        phase50GroupCanvas.dataset.radialDisplacementFraction = '0.28';
        phase50GroupCanvas.dataset.componentModel = 'amplitude*cos(cycleSpan*theta-phase)';
        phase50GroupCanvas.dataset.cycleSpan = String(phase50CycleSpan);
        phase50GroupCanvas.dataset.componentOscillationCount = String(phase50CycleSpan);
        phase50GroupCanvas.dataset.interpolation = '';
        phase50GroupCanvas.dataset.connectorMode = '';
        phase50GroupCanvas.dataset.acquiredSampleCount = '0';
        phase50GroupCanvas.dataset.componentDisplayIntervals = '360';
        phase50GroupCanvas.dataset.cytonComponentPeakPhaseDeg = String(cytonResult?.equivalentPhaseDegs?.[0] ?? '');
        phase50GroupCanvas.dataset.daisyComponentPeakPhaseDeg = String(daisyResult?.equivalentPhaseDegs?.[0] ?? '');
        phase50GroupCanvas.dataset.peakRayCount = String(groupPeakRayCount);
        phase50GroupCanvas.dataset.componentPoleCount = String(groupPeakRayCount);
        phase50GroupCanvas.dataset.componentPolesPerSeries = String(phase50CycleSpan);
        phase50GroupCanvas.dataset.viewMode = 'component';
        phase50GroupCanvas.dataset.vectorRadiusFractions = '';
        phase50GroupCanvas.dataset.rawFoldPeakFractions = '';
    }

    const channelGeometry = drawPhase50PolarBase(phase50ChannelCanvas, diagnostic, { showTheoreticalGuide: false });
    let channelCurveCount = 0;
    let channelPoleCount = 0;
    let unavailableChannelCount = 0;
    const channelDeformationFractions = [];
    const channelComponentAlphas = [];
    const channelComponentPowerShares = [];
    (diagnostic.channels || []).forEach((channel, index) => {
        const color = channel.group === 'cyton' ? PHASE50_CYTON_COLOR : PHASE50_DAISY_COLOR;
        const powerVisual = channelPowerVisuals[index];
        const alpha = powerVisual?.alpha ?? 0.5;
        const result = channelGeometry ? drawCoherentComponentCurve(
            channelGeometry,
            channelComponents[index],
            channelScale,
            color,
            { lineWidth: 1.1, alpha, magnitudeMode: phase50MagnitudeMode },
        ) : null;
        channelDeformationFractions.push(result?.displayDeformationFraction ?? null);
        channelComponentAlphas.push(result ? alpha : null);
        channelComponentPowerShares.push(result ? powerVisual?.powerShare ?? null : null);
        if(!result) {
            unavailableChannelCount += 1;
            return;
        }
        channelCurveCount += 1;
        const poleRadiusFraction = 0.65 + 0.28 * result.displayDeformationFraction;
        result.equivalentPhaseDegs.forEach(phaseDeg => {
            if(drawPhase50PoleMarker(channelGeometry, phaseDeg, color, {
                alpha,
                radiusFraction: poleRadiusFraction,
            })) channelPoleCount += 1;
        });
    });
    if(phase50ChannelCanvas) {
        phase50ChannelCanvas.dataset.channelVectorCount = '0';
        phase50ChannelCanvas.dataset.channelLabelCount = '0';
        phase50ChannelCanvas.dataset.cycleCurveCount = String(channelCurveCount);
        phase50ChannelCanvas.dataset.componentCurveCount = String(channelCurveCount);
        phase50ChannelCanvas.dataset.rawFoldCurveCount = '0';
        phase50ChannelCanvas.dataset.measuredNodeCount = '0';
        phase50ChannelCanvas.dataset.rawSpanStartIndex = '';
        phase50ChannelCanvas.dataset.rawSpanEndIndex = '';
        phase50ChannelCanvas.dataset.rawSpanCentering = '';
        phase50ChannelCanvas.dataset.radialScaleUv = relativeMagnitude ? String(channelScale) : '';
        phase50ChannelCanvas.dataset.relativePhysicalMaxUv = relativeMagnitude ? String(channelScaleInfo.maximumUv) : '';
        phase50ChannelCanvas.dataset.magnitudeMode = phase50MagnitudeMode;
        phase50ChannelCanvas.dataset.componentDeformationFractions = JSON.stringify(channelDeformationFractions);
        phase50ChannelCanvas.dataset.componentPowerAlphas = JSON.stringify(channelComponentAlphas);
        phase50ChannelCanvas.dataset.componentPowerShares = JSON.stringify(channelComponentPowerShares);
        phase50ChannelCanvas.dataset.zeroRadiusFraction = '0.65';
        phase50ChannelCanvas.dataset.radialDisplacementFraction = '0.28';
        phase50ChannelCanvas.dataset.componentModel = 'amplitude*cos(cycleSpan*theta-phase)';
        phase50ChannelCanvas.dataset.cycleSpan = String(phase50CycleSpan);
        phase50ChannelCanvas.dataset.componentOscillationCount = String(phase50CycleSpan);
        phase50ChannelCanvas.dataset.interpolation = '';
        phase50ChannelCanvas.dataset.connectorMode = '';
        phase50ChannelCanvas.dataset.acquiredSampleCount = '0';
        phase50ChannelCanvas.dataset.componentDisplayIntervals = '360';
        phase50ChannelCanvas.dataset.unavailableChannelCount = String(unavailableChannelCount);
        phase50ChannelCanvas.dataset.viewMode = 'component';
        phase50ChannelCanvas.dataset.vectorRadiusFractions = '';
        phase50ChannelCanvas.dataset.rawFoldPeakFractions = '';
        phase50ChannelCanvas.dataset.peakRayCount = '0';
        phase50ChannelCanvas.dataset.componentPoleCount = String(channelPoleCount);
        phase50ChannelCanvas.dataset.componentPolesPerSeries = String(phase50CycleSpan);
        phase50ChannelCanvas.dataset.cytonPeakChannel = '';
        phase50ChannelCanvas.dataset.daisyPeakChannel = '';
        phase50ChannelCanvas.dataset.cytonComponentPeakPhaseDeg = '';
        phase50ChannelCanvas.dataset.daisyComponentPeakPhaseDeg = '';
    }
}

function phase50RollingSummary(groupName, minimumCount = 1) {
    const key = groupName === 'cyton' ? 'cytonPhaseDeg' : 'daisyPhaseDeg';
    const targetKey = String(phase50FocusHz);
    return FFT_HELPERS.circularPhaseSummaryDegrees(
        phase50History.filter(
            item => Date.now() - Number(item?.timestampMs) <= PHASE50_HISTORY_DURATION_MS,
        ).map(item => (
            item.targetSets?.[phase50TargetMode]?.[targetKey]?.[key]
            ?? item.targets?.[targetKey]?.[key]
        )),
        minimumCount,
    );
}

function drawPhase50GroupHistoryTrail(geometry) {
    if(!geometry || phase50ReferenceMode !== 'cyton') return 0;
    const cutoff = Date.now() - 15000;
    const key = String(phase50FocusHz);
    const retained = phase50History.filter(item => Number(item?.timestampMs) >= cutoff);
    let pointCount = 0;
    retained.forEach((item, index) => {
        const target = item.targetSets?.[phase50TargetMode]?.[key] || item.targets?.[key];
        if(!target) return;
        const ageFraction = retained.length <= 1 ? 1 : (index + 1) / retained.length;
        for(const [phaseDeg, color] of [
            [target.cytonPhaseDeg, PHASE50_CYTON_COLOR],
            [target.daisyPhaseDeg, PHASE50_DAISY_COLOR],
        ]) {
            const numeric = Number(phaseDeg);
            if(!Number.isFinite(numeric)) continue;
            const point = phase50Point(geometry, numeric);
            geometry.ctx.save();
            geometry.ctx.globalAlpha = 0.06 + ageFraction * 0.34;
            geometry.ctx.fillStyle = color;
            geometry.ctx.beginPath();
            geometry.ctx.arc(point.x, point.y, 1.4 + ageFraction * 1.4, 0, Math.PI * 2);
            geometry.ctx.fill();
            geometry.ctx.restore();
            pointCount += 1;
        }
    });
    return pointCount;
}

function drawPhase50Waiting(canvas, message) {
    const geometry = drawPhase50PolarBase(canvas);
    if(!geometry) return;
    geometry.ctx.fillStyle = '#94a3b8';
    geometry.ctx.font = "12px 'JetBrains Mono', monospace";
    geometry.ctx.textAlign = 'center';
    geometry.ctx.textBaseline = 'middle';
    geometry.ctx.fillText(message, geometry.centerX, geometry.centerY);
    canvas.dataset.primaryVectorCount = '0';
    canvas.dataset.channelVectorCount = '0';
    canvas.dataset.channelLabelCount = '0';
    canvas.dataset.historyLength = String(phase50History.length);
    canvas.dataset.rollingDaisyMeanDeg = '';
    canvas.dataset.rollingDaisySpreadDeg = '';
    canvas.dataset.viewMode = phase50ViewMode;
    canvas.dataset.cycleCurveCount = '0';
    canvas.dataset.componentCurveCount = '0';
    canvas.dataset.componentOscillationCount = '0';
    canvas.dataset.rawFoldCurveCount = '0';
    canvas.dataset.measuredNodeCount = '0';
    canvas.dataset.radialScaleUv = '0';
    canvas.dataset.relativePhysicalMaxUv = '';
    canvas.dataset.interpolation = '';
    canvas.dataset.connectorMode = '';
    canvas.dataset.acquiredSampleCount = '0';
    canvas.dataset.componentModel = '';
    canvas.dataset.componentDisplayIntervals = '';
    canvas.dataset.rawSpanStartIndex = '';
    canvas.dataset.rawSpanEndIndex = '';
    canvas.dataset.rawSpanCentering = '';
    canvas.dataset.cytonComponentPeakPhaseDeg = '';
    canvas.dataset.daisyComponentPeakPhaseDeg = '';
    canvas.dataset.magnitudeMode = phase50MagnitudeMode;
    canvas.dataset.vectorRadiusFractions = '';
    canvas.dataset.componentDeformationFractions = '';
    canvas.dataset.componentPowerAlphas = '';
    canvas.dataset.componentPowerShares = '';
    canvas.dataset.componentPoleCount = '0';
    canvas.dataset.componentPolesPerSeries = '0';
    canvas.dataset.rawFoldPeakFractions = '';
    canvas.dataset.peakRayCount = '0';
}

function renderPhase50GroupReadouts(diagnostic, { includeRolling = true, targetIdentity = null } = {}) {
    if(!phase50GroupReadouts) return;
    const groups = diagnostic?.groups;
    if(!groups) {
        if(phase50GroupCanvas) {
            phase50GroupCanvas.dataset.strongestChannel = '';
            phase50GroupCanvas.dataset.strongestPowerShare = '';
        }
        phase50GroupReadouts.textContent = '';
        const statusSpan = document.createElement('span');
        statusSpan.textContent = String(diagnostic?.status_message || 'Waiting for 2.0 s of data');
        phase50GroupReadouts.appendChild(statusSpan);
        return;
    }
    const row = (label, phaseText, group, color) => {
        const amplitude = group?.mean_amplitude_uv === null || group?.mean_amplitude_uv === undefined
            ? null
            : Number(group.mean_amplitude_uv);
        const concentration = group?.concentration === null || group?.concentration === undefined
            ? null
            : Number(group.concentration);
        return `
            <div class="phase50-group-row" style="--phase-group-color:${color}">
                <strong>${label}</strong>
                <span>${phaseText}</span>
                <span><strong>R=${Number.isFinite(concentration) ? concentration.toFixed(2) : '--'}</strong> · ${Number.isFinite(amplitude) ? amplitude.toFixed(2) : '--'} µV</span>
            </div>
        `;
    };
    const rollingDaisy = phase50RollingSummary('daisy');
    const rollingDaisySpread = phase50RollingSummary('daisy', PHASE50_HISTORY_MIN_SPREAD_UPDATES);
    const spreadText = rollingDaisySpread
        ? `${rollingDaisySpread.spreadDeg.toFixed(1)}°`
        : 'collecting history';
    const strongest = FFT_HELPERS.strongestTargetPowerContributor(
        (diagnostic.channels || []).map(channel =>
            channel?.phase_status === 'available' ? channel.amplitude_uv : null
        ),
    );
    const strongestElectrode = strongest ? (CHANNEL_MONTAGE[strongest.index]?.electrode || '') : '';
    const strongestReadout = strongest
        ? `CH${strongest.index + 1} ${strongestElectrode} · ${strongest.amplitudeUv.toFixed(2)} µV · ${(strongest.powerShare * 100).toFixed(1)}% of summed channel target power`
        : 'Target-frequency channel power share unavailable';
    if(phase50GroupCanvas) {
        phase50GroupCanvas.dataset.strongestChannel = strongest ? String(strongest.index + 1) : '';
        phase50GroupCanvas.dataset.strongestPowerShare = strongest ? String(strongest.powerShare) : '';
    }
    const cytonStreamPhase = phase50DisplayStreamPhase(groups.cyton?.stream_phase_deg);
    const daisyStreamPhase = phase50DisplayStreamPhase(groups.daisy?.stream_phase_deg);
    const targetFrequency = phase50ActiveFrequency(diagnostic);
    const relativePhase = Number(groups.daisy?.phase_deg);
    const signedDelayMs = Number.isFinite(relativePhase) && targetFrequency
        ? -relativePhase * 1000 / (360 * targetFrequency)
        : null;
    const streamDifference = (
        Number.isFinite(Number(cytonStreamPhase)) && Number.isFinite(Number(daisyStreamPhase))
    ) ? FFT_HELPERS.wrapPhaseDegrees(Number(daisyStreamPhase) - Number(cytonStreamPhase)) : null;
    const currentRows = phase50ReferenceMode === 'stream'
        ? [
            row('Cyton stream-time mean', formatSignedPhaseDegrees(cytonStreamPhase), groups.cyton, PHASE50_CYTON_COLOR),
            row('Daisy stream-time mean', formatSignedPhaseDegrees(daisyStreamPhase), groups.daisy, PHASE50_DAISY_COLOR),
        ]
        : [
            row('Cyton reference mean', '0.0° by definition', groups.cyton, PHASE50_CYTON_COLOR),
            row('Daisy relative mean', formatSignedPhaseDegrees(groups.daisy?.phase_deg), groups.daisy, PHASE50_DAISY_COLOR),
        ];
    const targetContext = targetIdentity
        ? `${targetIdentity} · exact target ${targetFrequency?.toFixed(3) || '--'} Hz · Daisy signed delay ${Number.isFinite(signedDelayMs) ? `${signedDelayMs >= 0 ? '+' : ''}${signedDelayMs.toFixed(3)} ms` : '--'}`
        : 'Current · circular concentration R: 1 = aligned, 0 = dispersed; mean direction is unstable near 0';
    const rollingMarkup = includeRolling ? `
        <section class="phase50-summary-block">
            <span class="phase50-summary-label">Rolling 60 s · Cyton-relative · ${phase50History.length} updates</span>
            <div class="phase50-group-row" style="--phase-group-color:${PHASE50_DAISY_COLOR}">
                <strong>Daisy circular mean</strong>
                <span>${formatSignedPhaseDegrees(rollingDaisy?.meanDeg)}</span>
                <span>circular spread ${spreadText}</span>
            </div>
        </section>
    ` : '';
    phase50GroupReadouts.innerHTML = `
        <section class="phase50-summary-block">
            <span class="phase50-summary-label">${targetContext}</span>
            ${currentRows.join('')}
            ${phase50ReferenceMode === 'stream' ? `<div class="phase50-group-row"><strong>Cyton→Daisy difference</strong><span>${formatSignedPhaseDegrees(streamDifference)}</span></div>` : ''}
            ${targetIdentity ? '<span class="phase50-summary-note">R: 1 = aligned, 0 = dispersed; mean direction is unstable near 0</span>' : ''}
        </section>
        ${rollingMarkup}
        <section class="phase50-summary-block phase50-summary-block--dominance">
            <span class="phase50-summary-label">Strongest ${(targetFrequency ?? phase50FocusHz).toFixed(3)}-Hz channel</span>
            <div class="phase50-group-row phase50-dominance-row">
                <strong>Strongest target-frequency channel</strong>
                <span>${strongestReadout}</span>
                <span>Descriptive power proxy A² only · no QC or exclusion meaning</span>
            </div>
        </section>
    `;
}

function renderPhase50ChannelReadouts(diagnostic) {
    if(!phase50ChannelReadouts) return;
    const channels = Array.isArray(diagnostic?.channels) ? diagnostic.channels : [];
    const column = (targetChannels, targetDiagnostic, groupName, label, color) => {
        const sorted = FFT_HELPERS.sortPhaseChannels(
            targetChannels.map(channel => ({
                ...channel,
                phase_sort_deg: phase50DisplayChannelPhase(channel, targetDiagnostic),
            })),
            groupName,
            phase50ChannelSortMode,
        );
        const rows = sorted.map((channel, rankIndex) => {
                const channelNumber = Number(channel?.channel);
                const index = channelNumber - 1;
                const rawPhase = phase50DisplayChannelPhase(channel, targetDiagnostic);
                const available = channel?.status === 'available'
                    && rawPhase !== null
                    && rawPhase !== undefined
                    && Number.isFinite(Number(rawPhase));
                const rawAmplitude = channel?.amplitude_uv;
                const amplitude = rawAmplitude === null || rawAmplitude === undefined ? null : Number(rawAmplitude);
                const electrode = CHANNEL_MONTAGE[index]?.electrode || '';
                const rank = phase50ChannelSortMode === 'channel' ? '' : `${rankIndex + 1} · `;
                const detail = available
                    ? `${formatSignedPhaseDegrees(rawPhase)} · ${Number.isFinite(amplitude) ? amplitude.toFixed(2) : '--'} µV`
                    : (channel?.status === 'unavailable' ? 'unavailable' : 'reference unavailable');
                const activeFrequency = phase50ActiveFrequency(targetDiagnostic);
                return `<span class="phase50-channel-chip ${available ? '' : 'phase50-channel-chip--unavailable'}" data-channel="${channelNumber}" title="CH${channelNumber} ${electrode} · ${groupName} · phase ${formatSignedPhaseDegrees(rawPhase)} · ${activeFrequency === null ? 'unavailable' : activeFrequency.toFixed(3)}-Hz amplitude ${Number.isFinite(amplitude) ? amplitude.toFixed(2) : '--'} µV"><span>${rank}CH${channelNumber} ${electrode}</span><span>${detail}</span></span>`;
            }).join('');
        return `<section class="phase50-value-column" style="--phase-group-color:${color}"><strong>${label}</strong>${rows}</section>`;
    };
    phase50ChannelReadouts.innerHTML = [
        column(channels, diagnostic, 'cyton', 'Cyton electrodes', PHASE50_CYTON_COLOR),
        column(channels, diagnostic, 'daisy', 'Daisy electrodes', PHASE50_DAISY_COLOR),
    ].join('');
    phase50ChannelReadouts.dataset.cytonOrder = FFT_HELPERS.sortPhaseChannels(channels, 'cyton', phase50ChannelSortMode).map(channel => channel.channel).join(',');
    phase50ChannelReadouts.dataset.daisyOrder = FFT_HELPERS.sortPhaseChannels(channels, 'daisy', phase50ChannelSortMode).map(channel => channel.channel).join(',');
}

function updatePhase50ViewPresentation() {
    const component = phase50ViewMode === 'component';
    const rawFold = phase50ViewMode === 'raw_fold';
    const dualAliasMode = phase25DualAliasMode();
    const aliasEnvelope = phase25AliasEnvelope();
    const orderedAliases = orderedPhase25AliasTargets();
    const activeFrequency = phase50ActiveFrequency();
    const displayFrequency = activeFrequency ?? phase50FocusHz;
    const frequencyLabel = dualAliasMode && phase50Diagnostic?.identity
        ? `${phase50Diagnostic.identity} predicted alias · ${displayFrequency.toFixed(3)} Hz`
        : `${displayFrequency.toFixed(3)} Hz`;
    const periodMs = 1000 / displayFrequency;
    const theoreticalDeg = -360 * displayFrequency * 0.004;
    const displayedTheoreticalDeg = theoreticalDeg / (component ? phase50CycleSpan : 1);
    const displayedTheoreticalText = (
        Math.abs(displayedTheoreticalDeg - Math.round(displayedTheoreticalDeg)) < 1e-9
            ? displayedTheoreticalDeg.toFixed(0)
            : displayedTheoreticalDeg.toFixed(2)
    ).replace('-', '−');
    const theoreticalText = (
        Math.abs(theoreticalDeg - Math.round(theoreticalDeg)) < 1e-9
            ? theoreticalDeg.toFixed(0)
            : theoreticalDeg.toFixed(2)
    ).replace('-', '−');
    const cycleSpanRelevant = component || rawFold;
    const displayedSpanMs = phase50CycleSpan * periodMs;
    if(phase25DualAliasDiagnostic) phase25DualAliasDiagnostic.hidden = !dualAliasMode;
    if(phase50PlotGrid) phase50PlotGrid.hidden = dualAliasMode;
    if(phase50SummaryPanel) phase50SummaryPanel.hidden = dualAliasMode;
    phase50ViewButtons.forEach(button => {
        button.setAttribute('aria-pressed', String(button.dataset.phase50View === phase50ViewMode));
    });
    phase50FocusButtons.forEach(button => {
        button.setAttribute('aria-pressed', String(Number(button.dataset.phase50Focus) === phase50FocusHz));
    });
    phase50TargetButtons.forEach(button => {
        button.setAttribute('aria-pressed', String(button.dataset.phase50Target === phase50TargetMode));
    });
    phase50CycleSpanButtons.forEach(button => {
        button.setAttribute('aria-pressed', String(Number(button.dataset.phase50Span) === phase50CycleSpan));
        button.disabled = !cycleSpanRelevant;
    });
    if(phase50CycleSpanControl) phase50CycleSpanControl.hidden = !cycleSpanRelevant;
    if(phaseCycleSpanBadge) {
        phaseCycleSpanBadge.hidden = !cycleSpanRelevant;
        phaseCycleSpanBadge.textContent = `${phase50CycleSpan}× · ${displayedSpanMs.toFixed(displayedSpanMs < 100 ? 3 : 1)} ms displayed`;
    }
    phase50MagnitudeButtons.forEach(button => {
        button.setAttribute('aria-pressed', String(button.dataset.phase50Magnitude === phase50MagnitudeMode));
    });
    phase50ReferenceButtons.forEach(button => {
        button.setAttribute('aria-pressed', String(button.dataset.phase50Reference === phase50ReferenceMode));
        button.disabled = rawFold;
    });
    phase50SortButtons.forEach(button => {
        button.setAttribute('aria-pressed', String(button.dataset.phase50Sort === phase50ChannelSortMode));
    });
    if(phaseReferenceBadge) {
        phaseReferenceBadge.textContent = rawFold
            ? 'Raw fold · stream-time coordinates'
            : phase50ReferenceMode === 'stream'
                ? 'Arbitrary zero at current stream generation'
                : 'Relative to Cyton circular mean';
    }
    if(phase50ReferenceControl) {
        phase50ReferenceControl.dataset.plotCoordinates = rawFold ? 'stream-time' : phase50ReferenceMode;
        phase50ReferenceControl.setAttribute('aria-disabled', String(rawFold));
    }
    if(phase50GroupTitle) phase50GroupTitle.textContent = component
        ? `${frequencyLabel} Group Cycle Component · ${phase50CycleSpan}×`
        : rawFold
            ? `${frequencyLabel} Group Raw Span · ${phase50CycleSpan}×`
            : `${frequencyLabel} Group Phase`;
    if(phase50GroupSubtitle) phase50GroupSubtitle.textContent = component
        ? 'Analytic phase illustration · repeated poles are equivalent analytic phase directions · lobe/pole geometry is display-only · zero-signal radius'
        : rawFold
            ? 'Raw fold · stream-time coordinates'
            : `Raw pre-notch · exact complex projection · ${phase50ReferenceLabel()}`;
    if(phase50ChannelTitle) phase50ChannelTitle.textContent = component
        ? `${frequencyLabel} Channel Cycle Components · ${phase50CycleSpan}×`
        : rawFold
            ? `${frequencyLabel} Channel Raw Spans · ${phase50CycleSpan}×`
            : `${frequencyLabel} Channel Phase`;
    if(phase50ChannelSubtitle) phase50ChannelSubtitle.textContent = component
        ? `Analytic phase illustration · repeated poles are equivalent analytic phase directions · lobe/pole geometry is display-only · opacity reflects relative target-component power · zero-signal radius · ${phase50ReferenceLabel()}`
        : rawFold
            ? 'Raw fold · stream-time coordinates'
            : phase50ReferenceLabel();
    if(phase50ValuesSubtitle) phase50ValuesSubtitle.textContent = dualAliasMode
        ? 'Two predicted aliases · target-specific exact phase and amplitude'
        : `Phase · ${frequencyLabel} amplitude`;
    if(phaseCyclePeriodBadge) {
        const trackingLocked = phase50Diagnostic?.tracking_state === 'LOCKED';
        const prefix = dualAliasMode && phase50Diagnostic?.identity
            ? `${phase50Diagnostic.identity} predicted alias`
            : phase50TargetMode === 'tracked'
            ? trackingLocked ? 'Tracked' : 'Nominal fallback'
            : 'Nominal';
        phaseCyclePeriodBadge.textContent = dualAliasMode && orderedAliases.length === 2
            ? `Two exact predicted targets · ${phase50ActiveFrequency(orderedAliases[0].diagnostic).toFixed(3)} Hz and ${phase50ActiveFrequency(orderedAliases[1].diagnostic).toFixed(3)} Hz`
            : `${prefix} ${frequencyLabel} · ${periodMs.toFixed(3)}-ms cycle`;
    }
    if(phaseTrackingBadge) {
        const trackingState = phase50Diagnostic?.tracking_state;
        const candidateValue = phase50Diagnostic?.tracking_candidate_frequency_hz;
        const lockedValue = phase50Diagnostic?.tracking_locked_frequency_hz;
        const candidate = candidateValue === null || candidateValue === undefined ? null : Number(candidateValue);
        const locked = lockedValue === null || lockedValue === undefined ? null : Number(lockedValue);
        phaseTrackingBadge.textContent = dualAliasMode
            ? aliasEnvelope?.status === 'established'
                ? `Locked mains ${Number(aliasEnvelope.locked_mains_frequency_hz).toFixed(3)} Hz · dual predicted aliases`
                : 'Predicted alias targets unavailable · mains tracker not locked'
            : phase50TargetMode !== 'tracked'
            ? `Nominal ${phase50FocusHz.toFixed(3)} Hz`
            : trackingState === 'LOCKED' && Number.isFinite(locked)
                ? `Locked ${locked.toFixed(3)} Hz · Δ ${(locked - phase50FocusHz) >= 0 ? '+' : ''}${(locked - phase50FocusHz).toFixed(3)} Hz`
                : trackingState === 'WEAK'
                    ? `Tracking weak · nominal ${phase50FocusHz.toFixed(3)} Hz`
                    : Number.isFinite(candidate)
                        ? `Acquiring · candidate ${candidate.toFixed(3)} Hz · nominal ${phase50FocusHz.toFixed(3)} Hz`
                        : `Acquiring · nominal ${phase50FocusHz.toFixed(3)} Hz`;
        phaseTrackingBadge.dataset.targetMode = phase50TargetMode;
        phaseTrackingBadge.dataset.trackingState = trackingState || '';
    }
    if(phaseAliasContext) {
        phaseAliasContext.hidden = !dualAliasMode;
        if(dualAliasMode) {
            const observed = aliasEnvelope?.observed_25hz_tracker_context || {};
            const candidate = Number(observed.candidate_hz);
            const prominence = Number(observed.prominence_db);
            phaseAliasContext.textContent = aliasEnvelope?.status === 'established' && orderedAliases.length === 2
                ? `Lower target: ${orderedAliases[0].identity} · ${phase50ActiveFrequency(orderedAliases[0].diagnostic).toFixed(3)} Hz · Higher target: ${orderedAliases[1].identity} · ${phase50ActiveFrequency(orderedAliases[1].diagnostic).toFixed(3)} Hz · H2/H3 alias separation ${Number(aliasEnvelope.alias_separation_hz).toFixed(3)} Hz · Observed strongest local peak: ${Number.isFinite(candidate) ? `${candidate.toFixed(3)} Hz` : '--'} · ${observed.state || 'ACQUIRING'} · prominence ${Number.isFinite(prominence) ? prominence.toFixed(2) : '--'} dB`
                : `Predicted alias targets unavailable · mains tracker not locked · Observed strongest local peak: ${Number.isFinite(candidate) ? `${candidate.toFixed(3)} Hz` : '--'} · ${observed.state || 'ACQUIRING'} · prominence ${Number.isFinite(prominence) ? prominence.toFixed(2) : '--'} dB`;
        }
    }
    if(phaseGuideBadge) {
        phaseGuideBadge.textContent = rawFold
            ? '4-ms Daisy-later reference · Vector/Component only'
            : phase50TargetMode === 'tracked' && activeFrequency === null
            ? '4-ms Daisy-later reference unavailable'
            : component
                ? `4-ms Daisy-later reference · ${theoreticalText}° phase · ${phase50CycleSpan} equivalent ${phase50CycleSpan === 1 ? 'ray' : 'rays'} · first ray ${displayedTheoreticalText}°`
                : `4-ms Daisy-later reference · ${theoreticalText}°`;
    }
    const source = phaseCycleSourceLabel(phase50Diagnostic);
    if(phaseCycleSourceBadge) {
        phaseCycleSourceBadge.textContent = source.label;
        phaseCycleSourceBadge.dataset.sourceMode = source.mode;
    }
    const quarterMs = displayedSpanMs / 4;
    const timeMapping = `0° = 0 ms · 90° = ${quarterMs.toFixed(0)} ms · 180° = ${(quarterMs * 2).toFixed(0)} ms · 270° = ${(quarterMs * 3).toFixed(0)} ms`;
    phase50GroupCanvas?.setAttribute(
        'aria-label',
        component
            ? `${frequencyLabel} raw pre-notch ${phase50ReferenceLabel()} coherent group cycle components`
            : rawFold
                ? `${frequencyLabel} raw pre-notch Cyton and Daisy group raw folds`
                : `Cyton and Daisy ${frequencyLabel} group phase, ${phase50ReferenceLabel()}`,
    );
    if(phase50GroupCanvas) phase50GroupCanvas.title = component || rawFold ? timeMapping : '';
    phase50ChannelCanvas?.setAttribute(
        'aria-label',
        component
            ? `All 16 raw pre-notch ${phase50ReferenceLabel()} ${frequencyLabel} coherent channel cycle components`
            : rawFold
                ? `All 16 raw pre-notch ${frequencyLabel} channel raw folds`
                : `All 16 ${frequencyLabel} channel phases, ${phase50ReferenceLabel()}`,
    );
    if(phase50ChannelCanvas) phase50ChannelCanvas.title = component || rawFold ? timeMapping : '';
}

function setPhase50ViewMode(mode) {
    if(!['vectors', 'component', 'raw_fold'].includes(mode)) return false;
    phase50ViewMode = mode;
    updatePhase50ViewPresentation();
    drawPhase50Diagnostic();
    return true;
}

function setPhase50FocusHz(value) {
    const frequency = Number(value);
    if(frequency !== 25 && frequency !== 50) return false;
    phase50FocusHz = frequency;
    phase50PendingFocusHz = null;
    phase50Diagnostic = phaseDiagnosticTarget(phaseDiagnosticSnapshot, frequency, phase50TargetMode);
    updatePhase50ViewPresentation();
    drawPhase50Diagnostic();
    drawCoherentWaveform();
    return true;
}

function setPhase50TargetMode(mode) {
    if(!['nominal', 'tracked'].includes(mode)) return false;
    phase50TargetMode = mode;
    phase50Diagnostic = phaseDiagnosticTarget(phaseDiagnosticSnapshot, phase50FocusHz, mode);
    updatePhase50ViewPresentation();
    drawPhase50Diagnostic();
    drawCoherentWaveform();
    return true;
}

function setPhase50CycleSpan(value) {
    const cycleSpan = Number(value);
    if(![1, 2, 4].includes(cycleSpan)) return false;
    phase50CycleSpan = cycleSpan;
    updatePhase50ViewPresentation();
    drawPhase50Diagnostic();
    return true;
}

function setPhase50MagnitudeMode(mode) {
    if(!['normalized', 'relative'].includes(mode)) return false;
    phase50MagnitudeMode = mode;
    updatePhase50ViewPresentation();
    drawPhase50Diagnostic();
    return true;
}

function setPhase50ReferenceMode(mode) {
    if(!['cyton', 'stream'].includes(mode)) return false;
    phase50ReferenceMode = mode;
    updatePhase50ViewPresentation();
    drawPhase50Diagnostic();
    drawCoherentWaveform();
    return true;
}

function setPhase50ChannelSortMode(mode) {
    if(!['channel', 'amplitude', 'phase'].includes(mode)) return false;
    phase50ChannelSortMode = mode;
    updatePhase50ViewPresentation();
    drawPhase50Diagnostic();
    return true;
}

function drawPhase50VectorMode(diagnostic) {
    const relativeMagnitude = phase50MagnitudeMode === 'relative';
    const groupAmplitudes = [
        phase50GroupComponent(diagnostic.groups?.cyton)?.amplitude_uv,
        phase50GroupComponent(diagnostic.groups?.daisy)?.amplitude_uv,
    ];
    const channelAmplitudes = (diagnostic.channels || []).map(channel => channel?.amplitude_uv);
    const groupScaleInfo = FFT_HELPERS.relativeAmplitudeScale(groupAmplitudes);
    const channelScaleInfo = FFT_HELPERS.relativeAmplitudeScale(channelAmplitudes);
    const groupRadiusFractions = FFT_HELPERS.polarVectorRadiusFractions(
        groupAmplitudes, phase50MagnitudeMode, relativeMagnitude ? groupScaleInfo.denominatorUv : 1,
    );
    const channelRadiusFractions = FFT_HELPERS.polarVectorRadiusFractions(
        channelAmplitudes, phase50MagnitudeMode, relativeMagnitude ? channelScaleInfo.denominatorUv : 1,
    );
    const groupScaleLabel = relativeMagnitude
        ? `relative amplitude · group max = ${groupScaleInfo.maximumUv.toFixed(2)} µV`
        : 'normalized geometry';
    const channelScaleLabel = relativeMagnitude
        ? `relative amplitude · max = ${channelScaleInfo.maximumUv.toFixed(2)} µV`
        : 'normalized geometry';
    if(phase50GroupSubtitle) phase50GroupSubtitle.textContent = `Raw pre-notch · exact complex projection · ${groupScaleLabel}`;
    if(phase50ChannelSubtitle) phase50ChannelSubtitle.textContent = `${phase50ReferenceLabel()} · ${channelScaleLabel}`;
    const groupGeometry = drawPhase50PolarBase(phase50GroupCanvas, diagnostic, { showTheoreticalGuide: true });
    let groupVectorCount = 0;
    const historyTrailPointCount = drawPhase50GroupHistoryTrail(groupGeometry);
    if(groupGeometry) {
        if(drawPhase50Vector(groupGeometry, phase50GroupPhase(diagnostic.groups?.cyton), PHASE50_CYTON_COLOR, 'Cyton', { lineWidth: 4, labelOffset: 16, radiusFraction: groupRadiusFractions[0] })) groupVectorCount += 1;
        if(drawPhase50Vector(groupGeometry, phase50GroupPhase(diagnostic.groups?.daisy), PHASE50_DAISY_COLOR, 'Daisy', { lineWidth: 4, labelOffset: 16, radiusFraction: groupRadiusFractions[1] })) groupVectorCount += 1;
    }
    if(phase50GroupCanvas) {
        phase50GroupCanvas.dataset.primaryVectorCount = String(groupVectorCount);
        phase50GroupCanvas.dataset.cytonColor = PHASE50_CYTON_COLOR;
        phase50GroupCanvas.dataset.daisyColor = PHASE50_DAISY_COLOR;
        phase50GroupCanvas.dataset.historyLength = String(phase50History.length);
        phase50GroupCanvas.dataset.historyTrailPointCount = String(historyTrailPointCount);
        phase50GroupCanvas.dataset.historyTrailWindowSeconds = '15';
        phase50GroupCanvas.dataset.rollingDaisyMeanDeg = String(phase50RollingSummary('daisy')?.meanDeg ?? '');
        phase50GroupCanvas.dataset.rollingDaisySpreadDeg = String(phase50RollingSummary('daisy', PHASE50_HISTORY_MIN_SPREAD_UPDATES)?.spreadDeg ?? '');
        phase50GroupCanvas.dataset.viewMode = 'vectors';
        phase50GroupCanvas.dataset.cycleCurveCount = '0';
        phase50GroupCanvas.dataset.componentCurveCount = '0';
        phase50GroupCanvas.dataset.componentOscillationCount = '0';
        phase50GroupCanvas.dataset.rawFoldCurveCount = '0';
        phase50GroupCanvas.dataset.measuredNodeCount = '0';
        phase50GroupCanvas.dataset.interpolation = '';
        phase50GroupCanvas.dataset.connectorMode = '';
        phase50GroupCanvas.dataset.acquiredSampleCount = '0';
        phase50GroupCanvas.dataset.componentModel = '';
        phase50GroupCanvas.dataset.componentDisplayIntervals = '';
        phase50GroupCanvas.dataset.rawSpanStartIndex = '';
        phase50GroupCanvas.dataset.rawSpanEndIndex = '';
        phase50GroupCanvas.dataset.rawSpanCentering = '';
        phase50GroupCanvas.dataset.cytonComponentPeakPhaseDeg = '';
        phase50GroupCanvas.dataset.daisyComponentPeakPhaseDeg = '';
        phase50GroupCanvas.dataset.magnitudeMode = phase50MagnitudeMode;
        phase50GroupCanvas.dataset.vectorRadiusFractions = JSON.stringify(groupRadiusFractions);
        phase50GroupCanvas.dataset.radialScaleUv = relativeMagnitude ? String(groupScaleInfo.denominatorUv) : '';
        phase50GroupCanvas.dataset.relativePhysicalMaxUv = relativeMagnitude ? String(groupScaleInfo.maximumUv) : '';
        phase50GroupCanvas.dataset.componentDeformationFractions = '';
        phase50GroupCanvas.dataset.componentPoleCount = '0';
        phase50GroupCanvas.dataset.componentPolesPerSeries = '0';
        phase50GroupCanvas.dataset.rawFoldPeakFractions = '';
        phase50GroupCanvas.dataset.peakRayCount = '0';
    }

    const channelGeometry = drawPhase50PolarBase(phase50ChannelCanvas, diagnostic, { showTheoreticalGuide: false });
    let channelVectorCount = 0;
    let unavailableChannelCount = 0;
    let channelLabelCount = 0;
    const strongestCyton = strongestValidPhaseChannel(diagnostic.channels, 'cyton');
    const strongestDaisy = strongestValidPhaseChannel(diagnostic.channels, 'daisy');
    if(phase50ChannelSubtitle) {
        phase50ChannelSubtitle.textContent += ` · ${phase50HighlightedChannelLabel(strongestCyton, strongestDaisy)}`;
    }
    (diagnostic.channels || []).forEach((channel, index) => {
        const color = channel.group === 'cyton' ? PHASE50_CYTON_COLOR : PHASE50_DAISY_COLOR;
        const labelOffset = 12 + (index % 2) * 9;
        const labelled = index === strongestCyton?.index || index === strongestDaisy?.index;
        if(channelGeometry && drawPhase50Vector(
            channelGeometry,
            phase50DisplayChannelPhase(channel),
            color,
            labelled ? `CH${index + 1}` : '',
            { lineWidth: 2, labelOffset, markerRadius: 3.2, radiusFraction: channelRadiusFractions[index] },
        )) {
            channelVectorCount += 1;
            if(labelled) channelLabelCount += 1;
        } else {
            unavailableChannelCount += 1;
        }
    });
    if(phase50ChannelCanvas) {
        phase50ChannelCanvas.dataset.channelVectorCount = String(channelVectorCount);
        phase50ChannelCanvas.dataset.channelLabelCount = String(channelLabelCount);
        phase50ChannelCanvas.dataset.unavailableChannelCount = String(unavailableChannelCount);
        phase50ChannelCanvas.dataset.cytonColor = PHASE50_CYTON_COLOR;
        phase50ChannelCanvas.dataset.daisyColor = PHASE50_DAISY_COLOR;
        phase50ChannelCanvas.dataset.viewMode = 'vectors';
        phase50ChannelCanvas.dataset.cycleCurveCount = '0';
        phase50ChannelCanvas.dataset.componentCurveCount = '0';
        phase50ChannelCanvas.dataset.componentOscillationCount = '0';
        phase50ChannelCanvas.dataset.rawFoldCurveCount = '0';
        phase50ChannelCanvas.dataset.measuredNodeCount = '0';
        phase50ChannelCanvas.dataset.interpolation = '';
        phase50ChannelCanvas.dataset.connectorMode = '';
        phase50ChannelCanvas.dataset.acquiredSampleCount = '0';
        phase50ChannelCanvas.dataset.componentModel = '';
        phase50ChannelCanvas.dataset.componentDisplayIntervals = '';
        phase50ChannelCanvas.dataset.rawSpanStartIndex = '';
        phase50ChannelCanvas.dataset.rawSpanEndIndex = '';
        phase50ChannelCanvas.dataset.rawSpanCentering = '';
        phase50ChannelCanvas.dataset.magnitudeMode = phase50MagnitudeMode;
        phase50ChannelCanvas.dataset.vectorRadiusFractions = JSON.stringify(channelRadiusFractions);
        phase50ChannelCanvas.dataset.radialScaleUv = relativeMagnitude ? String(channelScaleInfo.denominatorUv) : '';
        phase50ChannelCanvas.dataset.relativePhysicalMaxUv = relativeMagnitude ? String(channelScaleInfo.maximumUv) : '';
        phase50ChannelCanvas.dataset.componentDeformationFractions = '';
        phase50ChannelCanvas.dataset.componentPowerAlphas = '';
        phase50ChannelCanvas.dataset.componentPowerShares = '';
        phase50ChannelCanvas.dataset.componentPoleCount = '0';
        phase50ChannelCanvas.dataset.componentPolesPerSeries = '0';
        phase50ChannelCanvas.dataset.rawFoldPeakFractions = '';
        phase50ChannelCanvas.dataset.peakRayCount = '0';
        phase50ChannelCanvas.dataset.cytonPeakChannel = '';
        phase50ChannelCanvas.dataset.daisyPeakChannel = '';
        phase50ChannelCanvas.dataset.cytonComponentPeakPhaseDeg = '';
        phase50ChannelCanvas.dataset.daisyComponentPeakPhaseDeg = '';
    }
}

function copyPhase50CanvasPresentation(source, target) {
    if(!source || !target) return;
    target.width = source.width;
    target.height = source.height;
    const context = target.getContext('2d');
    context?.clearRect(0, 0, target.width, target.height);
    context?.drawImage(source, 0, 0);
    Array.from(target.attributes)
        .filter(attribute => attribute.name.startsWith('data-'))
        .forEach(attribute => target.removeAttribute(attribute.name));
    Array.from(source.attributes).forEach(attribute => {
        if(attribute.name.startsWith('data-') && attribute.name !== 'data-render-width') {
            target.setAttribute(attribute.name, attribute.value);
        }
    });
    const ariaLabel = source.getAttribute('aria-label');
    if(ariaLabel) target.setAttribute('aria-label', ariaLabel);
    target.title = source.title;
}

function renderPhase25AliasTarget(slot, item, index, snapshotStale) {
    const diagnostic = item?.diagnostic || null;
    const identity = item?.identity || null;
    const frequency = phase50ActiveFrequency(diagnostic);
    const positionLabel = index === 0 ? 'Lower' : 'Higher';
    if(slot.row) {
        slot.row.dataset.aliasIdentity = identity || '';
        slot.row.dataset.displaySide = index === 0 ? 'lower' : 'higher';
        slot.row.dataset.frequencyHz = frequency === null ? '' : String(frequency);
    }
    if(slot.title) slot.title.textContent = identity
        ? `${positionLabel} predicted alias · ${identity}`
        : `${positionLabel} predicted alias`;
    if(slot.meta) slot.meta.textContent = frequency === null
        ? 'Predicted target unavailable · mains tracker not locked'
        : `${frequency.toFixed(3)} Hz · exact complex projection`;

    phase50Diagnostic = diagnostic;
    phase50GroupCanvas.dataset.renderWidth = String(Math.max(260, slot.groupCanvas?.clientWidth || 260));
    phase50ChannelCanvas.dataset.renderWidth = String(Math.max(260, slot.channelCanvas?.clientWidth || 260));
    updatePhase50ViewPresentation();

    const rawAvailable = phaseCycleDiagnosticSourceAvailable(diagnostic);
    const rawFoldMode = phase50ViewMode === 'raw_fold';
    const referenceAvailable = phase50ReferenceMode === 'stream'
        ? (diagnostic?.channels || []).some(channel => channel?.phase_status === 'available')
        : diagnostic?.phase_reference_status === 'established';
    const statusMessage = snapshotStale
        ? 'No fresh phase data'
        : !diagnostic
            ? 'Predicted target unavailable · mains tracker not locked'
            : diagnostic.status !== 'established'
                ? diagnostic.status_message
                : !rawAvailable
                    ? 'Raw pre-notch source unavailable'
                    : !rawFoldMode && !referenceAvailable
                        ? 'Phase reference unavailable'
                        : diagnostic.status_message;
    const available = diagnostic?.status === 'established'
        && rawAvailable
        && (rawFoldMode || referenceAvailable)
        && !snapshotStale;
    if(!available) {
        drawPhase50Waiting(phase50GroupCanvas, statusMessage);
        drawPhase50Waiting(phase50ChannelCanvas, statusMessage);
    } else if(phase50ViewMode === 'component') {
        drawCoherentCycleComponents(diagnostic);
    } else if(rawFoldMode) {
        drawRawFoldWaveforms(diagnostic);
    } else {
        drawPhase50VectorMode(diagnostic);
    }
    renderPhase50GroupReadouts(diagnostic, { includeRolling: false, targetIdentity: identity });
    renderPhase50ChannelReadouts(diagnostic);

    copyPhase50CanvasPresentation(phase50GroupCanvas, slot.groupCanvas);
    copyPhase50CanvasPresentation(phase50ChannelCanvas, slot.channelCanvas);
    if(slot.groupTitle) slot.groupTitle.textContent = phase50GroupTitle?.textContent || 'Group Phase';
    if(slot.groupSubtitle) slot.groupSubtitle.textContent = phase50GroupSubtitle?.textContent || statusMessage;
    if(slot.channelTitle) slot.channelTitle.textContent = phase50ChannelTitle?.textContent || 'Channel Phase';
    if(slot.channelSubtitle) slot.channelSubtitle.textContent = phase50ChannelSubtitle?.textContent || statusMessage;
    if(slot.valuesSubtitle) slot.valuesSubtitle.textContent = identity && frequency
        ? `${identity} · ${frequency.toFixed(3)}-Hz phase and amplitude`
        : 'Target-specific phase and amplitude unavailable';
    if(slot.channelReadouts) {
        slot.channelReadouts.innerHTML = phase50ChannelReadouts.innerHTML;
        slot.channelReadouts.dataset.cytonOrder = phase50ChannelReadouts.dataset.cytonOrder || '';
        slot.channelReadouts.dataset.daisyOrder = phase50ChannelReadouts.dataset.daisyOrder || '';
    }
    if(slot.summary) slot.summary.innerHTML = phase50GroupReadouts.innerHTML;
}

function drawPhase25DualAliasDiagnostic() {
    const ordered = orderedPhase25AliasTargets();
    const stale = phaseDiagnosticSnapshotIsStale();
    const envelope = phase25AliasEnvelope();
    const statusMessage = stale
        ? 'No fresh phase data'
        : envelope?.status_message || 'Predicted alias targets unavailable · mains tracker not locked';
    if(phase50DiagnosticStatus) phase50DiagnosticStatus.textContent = statusMessage;
    phase25AliasDisplaySlots.forEach((slot, index) => {
        renderPhase25AliasTarget(slot, ordered[index] || null, index, stale);
    });
    phase50GroupCanvas.dataset.renderWidth = '';
    phase50ChannelCanvas.dataset.renderWidth = '';
    phase50Diagnostic = ordered[0]?.diagnostic || null;
    updatePhase50ViewPresentation();
}

function drawPhase50Diagnostic() {
    if(!phaseRendererActive()) return false;
    flightdeckRenderCounters.phase_frames += 1;
    updatePhase50ViewPresentation();
    if(phase25DualAliasMode()) {
        drawPhase25DualAliasDiagnostic();
        return true;
    }
    const diagnosticStale = phaseDiagnosticSnapshotIsStale();
    const candidateDiagnostic = Number(
        phase50Diagnostic?.nominal_frequency_hz ?? phase50Diagnostic?.frequency_hz
    ) === phase50FocusHz
        ? phase50Diagnostic
        : null;
    const diagnostic = diagnosticStale ? null : candidateDiagnostic;
    const rawAvailable = phaseCycleDiagnosticSourceAvailable(diagnostic);
    const rawFoldMode = phase50ViewMode === 'raw_fold';
    const componentMode = phase50ViewMode === 'component';
    const referenceAvailable = phase50ReferenceMode === 'stream'
        ? (diagnostic?.channels || []).some(channel => channel?.phase_status === 'available')
        : diagnostic?.phase_reference_status === 'established';
    const statusMessage = diagnosticStale
        ? 'No fresh phase data'
        : !diagnostic
        ? 'Raw pre-notch source unavailable'
        : diagnostic.status === 'waiting'
            ? diagnostic.status_message
            : diagnostic.status === 'unavailable'
                ? diagnostic.status_message
            : !rawAvailable
                ? 'Raw pre-notch source unavailable'
                : !rawFoldMode && !referenceAvailable
                    ? 'Phase reference unavailable'
                    : diagnostic.status_message;
    if(phase50DiagnosticStatus) phase50DiagnosticStatus.textContent = statusMessage;
    if(!diagnostic || diagnostic.status !== 'established' || !rawAvailable || (!rawFoldMode && !referenceAvailable)) {
        drawPhase50Waiting(phase50GroupCanvas, statusMessage);
        drawPhase50Waiting(phase50ChannelCanvas, statusMessage);
        renderPhase50GroupReadouts(diagnostic);
        renderPhase50ChannelReadouts(diagnostic);
        return;
    }

    if(componentMode) {
        drawCoherentCycleComponents(diagnostic);
    } else if(rawFoldMode) {
        drawRawFoldWaveforms(diagnostic);
    } else {
        drawPhase50VectorMode(diagnostic);
    }
    renderPhase50GroupReadouts(diagnostic);
    renderPhase50ChannelReadouts(diagnostic);
}

function phaseSnapshotHistorySummary(target) {
    if(target?.status !== 'established') return null;
    const cytonPhaseDeg = Number(target.groups?.cyton?.phase_deg);
    const daisyPhaseDeg = Number(target.groups?.daisy?.phase_deg);
    const cytonR = Number(target.groups?.cyton?.concentration);
    const daisyR = Number(target.groups?.daisy?.concentration);
    if(![cytonPhaseDeg, daisyPhaseDeg, cytonR, daisyR].every(Number.isFinite)) return null;
    return {
        cytonPhaseDeg: FFT_HELPERS.wrapPhaseDegrees(cytonPhaseDeg),
        daisyPhaseDeg: FFT_HELPERS.wrapPhaseDegrees(daisyPhaseDeg),
        cytonR,
        daisyR,
        channelPhasesDeg: Array.from({ length: 16 }, (_item, index) => {
            const phase = target.channels?.[index]?.relative_phase_deg;
            return phase === null || phase === undefined
                ? null
                : FFT_HELPERS.wrapPhaseDegrees(Number(phase));
        }),
    };
}

function appendPhaseSnapshotHistory(snapshot) {
    const nowMs = Date.now();
    const timestampMs = Number.isFinite(Number(snapshot?.created_at_unix_s))
        ? Number(snapshot.created_at_unix_s) * 1000
        : nowMs;
    const cutoffMs = nowMs - PHASE50_HISTORY_DURATION_MS;
    const retained = phase50History
        .filter(item => Number(item?.timestampMs) >= cutoffMs)
        .slice(-(PHASE50_HISTORY_MAX_UPDATES - 1));
    const targets = {};
    for(const frequency of [25, 50]) {
        const summary = phaseSnapshotHistorySummary(snapshot?.targets?.[String(frequency)]);
        if(summary) targets[String(frequency)] = summary;
    }
    const targetSets = { nominal: {}, tracked: {} };
    for(const mode of ['nominal', 'tracked']) {
        for(const frequency of [25, 50]) {
            const summary = phaseSnapshotHistorySummary(
                snapshot?.target_sets?.[mode]?.[String(frequency)]
            );
            if(summary) targetSets[mode][String(frequency)] = summary;
        }
    }
    if(Object.keys(targets).length === 0) return retained;
    return [...retained, {
        timestampMs,
        diagnosticSequenceId: Number(snapshot.diagnostic_sequence_id),
        targets,
        targetSets,
    }].slice(-PHASE50_HISTORY_MAX_UPDATES);
}

function updatePhaseSnapshotDebug(snapshot) {
    if(!phaseSnapshotDebug) return;
    if(!snapshot) {
        phaseSnapshotDebug.textContent = 'seq -- · generation -- · end sample -- · age --';
        return;
    }
    const createdAtMs = Number(snapshot.created_at_unix_s) * 1000;
    const ageSeconds = Number.isFinite(createdAtMs)
        ? Math.max(0, (Date.now() - createdAtMs) / 1000)
        : null;
    phaseSnapshotDebug.textContent = [
        `seq ${snapshot.diagnostic_sequence_id ?? '--'}`,
        `generation ${snapshot.stream_generation ?? '--'}`,
        `end sample ${snapshot.sample_end_index ?? '--'}`,
        `age ${ageSeconds === null ? '--' : `${ageSeconds.toFixed(1)} s`}`,
    ].join(' · ');
}

function updatePhaseTrackerDebug(snapshot) {
    if(!phaseTrackerDebug) return;
    const tracker = snapshot?.tracker;
    const describe = nominal => {
        const estimate = tracker?.estimates?.[String(nominal)];
        const candidate = estimate?.candidate_frequency_hz === null || estimate?.candidate_frequency_hz === undefined ? null : Number(estimate.candidate_frequency_hz);
        const locked = estimate?.locked_frequency_hz === null || estimate?.locked_frequency_hz === undefined ? null : Number(estimate.locked_frequency_hz);
        const prominence = estimate?.prominence_db === null || estimate?.prominence_db === undefined ? null : Number(estimate.prominence_db);
        const state = estimate?.lifecycle_state || 'ACQUIRING';
        return `${state} · candidate ${Number.isFinite(candidate) ? candidate.toFixed(3) : '--'} · locked ${Number.isFinite(locked) ? locked.toFixed(3) : '--'} · prominence ${Number.isFinite(prominence) ? `${prominence.toFixed(1)} dB` : '--'}`;
    };
    const estimate50 = tracker?.estimates?.['50'];
    const locked50Value = estimate50?.locked_frequency_hz;
    const locked50 = estimate50?.lifecycle_state === 'LOCKED'
        && locked50Value !== null && locked50Value !== undefined
        && Number.isFinite(Number(locked50Value));
    const aliases = tracker?.alias_prediction?.targets || {};
    const h2 = Number(aliases?.H2?.frequency_hz);
    const h3 = Number(aliases?.H3?.frequency_hz);
    const sampleRateValue = tracker?.sample_rate_hz ?? snapshot?.sample_rate_hz;
    const sampleRate = sampleRateValue === null || sampleRateValue === undefined
        ? Number.NaN
        : Number(sampleRateValue);
    let aliasStatus;
    if(Number.isFinite(h2) && Number.isFinite(h3)) {
        aliasStatus = `Predicted aliases: H2 ${h2.toFixed(3)} Hz · H3 ${h3.toFixed(3)} Hz · exploratory diagnostic`;
    } else if(!locked50) {
        aliasStatus = 'Predicted alias targets unavailable · mains tracker not locked';
    } else {
        aliasStatus = `Predicted alias targets unavailable at ${Number.isFinite(sampleRate) ? sampleRate.toFixed(3) : '--'} SPS`;
    }
    phaseTrackerDebug.textContent = [
        `50-Hz phase tracker: ${describe(50)}`,
        `25-Hz observed local-peak tracker: ${describe(25)}`,
        aliasStatus,
    ].join(' · ');
}

function renderLatestPhaseDiagnostic() {
    if(!phaseRendererActive() && !coherentRendererActive()) return false;
    phase50Diagnostic = phaseDiagnosticTarget(
        phaseDiagnosticSnapshot,
        phase50FocusHz,
        phase50TargetMode,
    );
    phaseDiagnosticLastRenderAt = performance.now();
    updatePhaseSnapshotDebug(phaseDiagnosticSnapshot);
    updatePhaseTrackerDebug(phaseDiagnosticSnapshot);
    if(phaseRendererActive()) drawPhase50Diagnostic();
    if(coherentRendererActive()) drawCoherentWaveform();
    return true;
}

function scheduleLatestPhaseDiagnosticRender({ immediate = false } = {}) {
    if((!phaseRendererActive() && !coherentRendererActive()) || phaseDiagnosticRenderTimer !== null) return false;
    const elapsed = performance.now() - phaseDiagnosticLastRenderAt;
    const delayMs = immediate
        ? 0
        : Math.max(0, PHASE_DIAGNOSTIC_RENDER_INTERVAL_MS - elapsed);
    phaseDiagnosticRenderTimer = setTimeout(() => {
        phaseDiagnosticRenderTimer = null;
        renderLatestPhaseDiagnostic();
    }, delayMs);
    return true;
}

function schedulePhaseDiagnosticFreshnessCheck() {
    if(phaseDiagnosticFreshnessTimer !== null) clearTimeout(phaseDiagnosticFreshnessTimer);
    phaseDiagnosticFreshnessTimer = null;
    if(!phaseRendererActive() && !coherentRendererActive()) return false;
    const createdAtMs = Number(phaseDiagnosticSnapshot?.created_at_unix_s) * 1000;
    const delayMs = Number.isFinite(createdAtMs)
        ? Math.max(0, createdAtMs + 3000 - Date.now())
        : 3000;
    phaseDiagnosticFreshnessTimer = setTimeout(() => {
        phaseDiagnosticFreshnessTimer = null;
        if(phaseDiagnosticSnapshotIsStale()) renderLatestPhaseDiagnostic();
    }, delayMs + 20);
    return true;
}

function acceptPhaseDiagnosticSnapshot(snapshot, { immediate = false } = {}) {
    if(!snapshot || snapshot.schema_version !== 'phase_cycle_diagnostic_snapshot.v2') return false;
    const sequence = Number(snapshot.diagnostic_sequence_id);
    if(!Number.isFinite(sequence)) return false;
    const currentSequence = Number(phaseDiagnosticSnapshot?.diagnostic_sequence_id);
    if(Number.isFinite(currentSequence) && sequence <= currentSequence) return false;
    const signature = [
        snapshot.stream_generation,
        snapshot.sample_rate_hz,
        snapshot.source_kind,
        snapshot.source_identity,
        snapshot.signal_source,
        snapshot.signal_filter,
    ].join(':');
    if(phase50DiagnosticSignature !== null && signature !== phase50DiagnosticSignature) {
        phase50History = [];
        phase50TrackerHistory = [];
        phase50TrackedStreamReferenceStates = {};
    }
    phase50DiagnosticSignature = signature;
    const transitionSampleIndex = Number(
        snapshot.tracker?.sample_end_index ?? snapshot.sample_end_index
    );
    for(const focusHz of [25, 50]) {
        const activeFrequency = Number(
            snapshot.target_sets?.tracked?.[String(focusHz)]?.active_target_frequency_hz
        );
        if(!Number.isFinite(activeFrequency)) continue;
        const nextReference = FFT_HELPERS.advanceTrackedPhaseReference(
            phase50TrackedStreamReferenceStates[String(focusHz)],
            {
                frequencyHz: activeFrequency,
                transitionSampleIndex,
                sampleRateHz: snapshot.sample_rate_hz,
                streamGeneration: snapshot.stream_generation,
            },
        );
        if(nextReference) phase50TrackedStreamReferenceStates[String(focusHz)] = nextReference;
    }
    for(const identity of ['H2', 'H3']) {
        const aliasTarget = snapshot.target_sets?.tracked?.['25']
            ?.predicted_alias_targets?.[identity];
        const activeFrequency = Number(aliasTarget?.active_target_frequency_hz);
        if(!Number.isFinite(activeFrequency)) continue;
        const key = `25:${identity}`;
        const nextReference = FFT_HELPERS.advanceTrackedPhaseReference(
            phase50TrackedStreamReferenceStates[key],
            {
                frequencyHz: activeFrequency,
                transitionSampleIndex,
                sampleRateHz: snapshot.sample_rate_hz,
                streamGeneration: snapshot.stream_generation,
            },
        );
        if(nextReference) phase50TrackedStreamReferenceStates[key] = nextReference;
    }
    phaseDiagnosticSnapshot = snapshot;
    const trackerTimestampMs = Number.isFinite(Number(snapshot.created_at_unix_s))
        ? Number(snapshot.created_at_unix_s) * 1000
        : Date.now();
    const trackerEstimates = snapshot.tracker?.estimates || {};
    phase50TrackerHistory = FFT_HELPERS.appendBoundedDiagnosticHistory(
        phase50TrackerHistory,
        {
            timestamp_ms: trackerTimestampMs,
            stream_generation: snapshot.stream_generation ?? null,
            tracker_sequence_id: snapshot.tracker?.tracker_sequence_id ?? null,
            sample_end_index: snapshot.tracker?.sample_end_index ?? snapshot.sample_end_index ?? null,
            trackers: Object.fromEntries([25, 50].map(frequency => {
                const estimate = trackerEstimates[String(frequency)] || {};
                return [String(frequency), {
                    candidate_hz: estimate.tracking_candidate_frequency_hz
                        ?? estimate.candidate_frequency_hz ?? null,
                    locked_hz: estimate.locked_frequency_hz ?? null,
                    state: estimate.lifecycle_state ?? estimate.status ?? 'unavailable',
                    prominence_db: estimate.prominence_db ?? null,
                }];
            })),
        },
        {
            nowMs: trackerTimestampMs,
            timestampMs: trackerTimestampMs,
            durationMs: PHASE50_HISTORY_DURATION_MS,
            maximumLength: PHASE50_HISTORY_MAX_UPDATES,
        },
    );
    phase50DiagnosticRevision = sequence;
    phase50PendingFocusHz = null;
    phase50History = appendPhaseSnapshotHistory(snapshot);
    scheduleLatestPhaseDiagnosticRender({ immediate });
    schedulePhaseDiagnosticFreshnessCheck();
    return true;
}

function acceptPhase50Diagnostic(diagnostic) {
    if(diagnostic?.schema_version === 'phase_cycle_diagnostic_snapshot.v2') {
        return acceptPhaseDiagnosticSnapshot(diagnostic, { immediate: true });
    }
    if(!diagnostic || diagnostic.schema_version !== 'phase_cycle_live_diagnostic.v1') return false;
    // Compatibility adapter for deterministic UI fixtures. Production uses
    // the batched v2 snapshot exclusively.
    const sequence = Math.max(
        Number(phaseDiagnosticSnapshot?.diagnostic_sequence_id || 0) + 1,
        Number(diagnostic.revision || 0),
    );
    return acceptPhaseDiagnosticSnapshot({
        schema_version: 'phase_cycle_diagnostic_snapshot.v2',
        status: diagnostic.status,
        stream_generation: diagnostic.stream_generation ?? 'legacy-fixture',
        diagnostic_sequence_id: sequence,
        sample_start_index: diagnostic.sample_start_index ?? diagnostic.window_start_sample_index ?? 0,
        sample_end_index: diagnostic.sample_end_index ?? null,
        sample_rate_hz: diagnostic.sample_rate_hz,
        source_kind: diagnostic.source_mode,
        signal_source: diagnostic.signal_source,
        signal_filter: diagnostic.signal_filter,
        created_at_unix_s: Date.now() / 1000,
        raw_tail: diagnostic.raw_tail,
        targets: {
            ...(phaseDiagnosticSnapshot?.targets || {}),
            [String(Number(diagnostic.frequency_hz))]: diagnostic,
        },
    }, { immediate: true });
}

function resetPhase50Diagnostic() {
    if(phaseDiagnosticRenderTimer !== null) {
        clearTimeout(phaseDiagnosticRenderTimer);
        phaseDiagnosticRenderTimer = null;
    }
    phase50Diagnostic = null;
    phaseDiagnosticSnapshot = null;
    phase50DiagnosticRevision = null;
    phase50DiagnosticSignature = null;
    phase50TrackedStreamReferenceStates = {};
    phase50History = [];
    phase50TrackerHistory = [];
    rawFoldRendererModel = null;
    coherentWaveformRendererModel = null;
    phaseDiagnosticLastRenderAt = 0;
    phaseDiagnosticLatestRequestInFlight = false;
    phaseDiagnosticLatestRequestId = null;
    updatePhaseSnapshotDebug(null);
    updatePhaseTrackerDebug(null);
    drawPhase50Diagnostic();
    drawCoherentWaveform();
}

function requestLatestPhaseDiagnosticSnapshot() {
    if((!phaseRendererActive() && !coherentRendererActive()) || phaseDiagnosticLatestRequestInFlight) return false;
    if(!ws || ws.readyState !== WebSocket.OPEN) return false;
    phaseDiagnosticLatestRequestId = `phase-latest-${Date.now()}-${Math.random()}`;
    phaseDiagnosticLatestRequestInFlight = true;
    ws.send(JSON.stringify({
        type: 'phase_diagnostic_latest_request.v1',
        request_id: phaseDiagnosticLatestRequestId,
    }));
    return true;
}

function acceptLatestPhaseDiagnosticResponse(data) {
    if(data?.request_id !== phaseDiagnosticLatestRequestId) return false;
    phaseDiagnosticLatestRequestInFlight = false;
    phaseDiagnosticLatestRequestId = null;
    if(data.snapshot) acceptPhaseDiagnosticSnapshot(data.snapshot, { immediate: true });
    else scheduleLatestPhaseDiagnosticRender({ immediate: true });
    return true;
}

document.addEventListener('visibilitychange', () => {
    if(document.hidden) {
        if(phaseDiagnosticRenderTimer !== null) {
            clearTimeout(phaseDiagnosticRenderTimer);
            phaseDiagnosticRenderTimer = null;
        }
        return;
    }
    phaseDiagnosticLastRenderAt = 0;
    requestLatestPhaseDiagnosticSnapshot();
    scheduleLatestPhaseDiagnosticRender({ immediate: true });
});

let lastFlightdeckRenderEligibility = {
    stream: false,
    fft: false,
    spectrogram: false,
    phase: false,
    coherent: false,
    headmap: false,
};
let lastExperimentRenderEligibility = false;

function currentFlightdeckRenderEligibility() {
    return Object.fromEntries(
        Object.keys(lastFlightdeckRenderEligibility).map(key => [key, flightdeckRendererActive(key)]),
    );
}

function stopSpectrogramClock() {
    if(spectrogramClockTimer !== null) clearTimeout(spectrogramClockTimer);
    spectrogramClockTimer = null;
}

function startSpectrogramClock() {
    if(spectrogramClockTimer !== null) return;
    const tick = () => {
        spectrogramClockTimer = null;
        if(!flightdeckRendererActive('spectrogram') && !experimentBlockActive('spectrogram')) return;
        if(spectrogramRenderingPaused && flightdeckRendererActive('spectrogram')) {
            syncSpectrogramPlaybackControls();
            spectrogramClockTimer = setTimeout(tick, 1000);
            return;
        }
        const latestTimestampMs = Number(spectrogramLatestSampleTimestampMs);
        if(
            !Number.isFinite(latestTimestampMs)
            || currentSpectrogramServerClockMs() - latestTimestampMs > SPECTROGRAM_RENDER_INTERVAL_MS * 2
        ) {
            rebuildAllSpectrogramRasters();
            drawSpectrogram(true);
        }
        spectrogramClockTimer = setTimeout(tick, 1000);
    };
    spectrogramClockTimer = setTimeout(tick, 1000);
}

function handleFlightdeckRenderLifecycleChange() {
    const next = currentFlightdeckRenderEligibility();
    const nextExperiment = experimentRendererActive();

    if(next.stream && !lastFlightdeckRenderEligibility.stream) {
        resetStreamIngressClock();
        streamDisplayLastFrameAt = null;
        startStreamDisplayAnimation();
        hydrateLiveStreamFromRecentHistory();
    } else if(!next.stream && lastFlightdeckRenderEligibility.stream) {
        streamResumeHistoryRequestId += 1;
        stopStreamDisplayAnimation({ discardQueue: true });
    }

    if(next.fft && !lastFlightdeckRenderEligibility.fft) {
        fftLastDrawAt = 0;
        requestAnimationFrame(() => {
            if(!flightdeckRendererActive('fft')) return;
            resizeFFTCanvas();
            window.drawFFT(true);
        });
    }

    if(next.spectrogram && !lastFlightdeckRenderEligibility.spectrogram) {
        spectrogramLastRenderAtMs = 0;
        requestAnimationFrame(() => {
            if(!flightdeckRendererActive('spectrogram')) return;
            rebuildAllSpectrogramRasters();
            updateSpectrogramFromBuffer(true);
            hydrateSpectrogramFromRecentHistory();
        });
    } else if(!next.spectrogram && lastFlightdeckRenderEligibility.spectrogram) {
        spectrogramResumeHistoryRequestId += 1;
        spectrogramResumeHistoryInFlight = false;
        if(spectrogramRasterRebuildTimer !== null) {
            clearTimeout(spectrogramRasterRebuildTimer);
            spectrogramRasterRebuildTimer = null;
        }
    }

    const phaseFamilyActivated = (
        (next.phase && !lastFlightdeckRenderEligibility.phase)
        || (next.coherent && !lastFlightdeckRenderEligibility.coherent)
    );
    if(!next.phase && !next.coherent) {
        if(phaseDiagnosticRenderTimer !== null) clearTimeout(phaseDiagnosticRenderTimer);
        phaseDiagnosticRenderTimer = null;
        if(phaseDiagnosticFreshnessTimer !== null) clearTimeout(phaseDiagnosticFreshnessTimer);
        phaseDiagnosticFreshnessTimer = null;
    } else if(phaseFamilyActivated) {
        phaseDiagnosticLastRenderAt = 0;
        requestLatestPhaseDiagnosticSnapshot();
        scheduleLatestPhaseDiagnosticRender({ immediate: true });
        schedulePhaseDiagnosticFreshnessCheck();
    }

    if(next.headmap && !lastFlightdeckRenderEligibility.headmap) {
        requestAnimationFrame(() => drawHeadHeatmap(true));
    }

    if(nextExperiment && !lastExperimentRenderEligibility) {
        if(spectrogramRenderingPaused) {
            spectrogramRenderingPaused = false;
            spectrogramDisplayClockMs = null;
            syncSpectrogramPlaybackControls();
        }
        fftLastDrawAt = 0;
        spectrogramLastRenderAtMs = 0;
        requestAnimationFrame(() => {
            if(!experimentRendererActive()) return;
            updateSpectrogramFromBuffer(true);
            window.drawFFT(true);
            drawHeadHeatmap(true);
            updateExperimentHeadMap();
            drawExperimentPolarProbes(true); // G7: a release while hidden leaves no old polar frame
        });
    }

    if(next.spectrogram || nextExperiment) startSpectrogramClock();
    else stopSpectrogramClock();

    lastFlightdeckRenderEligibility = next;
    lastExperimentRenderEligibility = nextExperiment;
}

window.addEventListener('flightdeck-render-lifecycle-change', handleFlightdeckRenderLifecycleChange);
// B2: opening a fold that holds a Campaign-page block redraws it once from the buffers
// (the same redraw as entering the page) and restarts the spectrogram clock.
document.addEventListener('toggle', event => {
    const fold = event.target;
    if(!fold || fold.tagName !== 'DETAILS' || !fold.open || !experimentRendererActive()) return;
    if(!Object.values(EXPERIMENT_BLOCK_ELEMENTS).some(id => fold.querySelector(`#${id}`))) return;
    fftLastDrawAt = 0;
    spectrogramLastRenderAtMs = 0;
    requestAnimationFrame(() => {
        updateSpectrogramFromBuffer(true);
        window.drawFFT(true);
        drawHeadHeatmap(true);
        if(experimentBlockActive('headmap')) updateExperimentHeadMap();
        startSpectrogramClock();
    });
}, true);

phase50ViewButtons.forEach(button => {
    button.addEventListener('click', () => setPhase50ViewMode(button.dataset.phase50View));
});
phase50FocusButtons.forEach(button => {
    button.addEventListener('click', () => setPhase50FocusHz(button.dataset.phase50Focus));
});
phase50TargetButtons.forEach(button => {
    button.addEventListener('click', () => setPhase50TargetMode(button.dataset.phase50Target));
});
phase50CycleSpanButtons.forEach(button => {
    button.addEventListener('click', () => setPhase50CycleSpan(button.dataset.phase50Span));
});
phase50MagnitudeButtons.forEach(button => {
    button.addEventListener('click', () => setPhase50MagnitudeMode(button.dataset.phase50Magnitude));
});
phase50ReferenceButtons.forEach(button => {
    button.addEventListener('click', () => setPhase50ReferenceMode(button.dataset.phase50Reference));
});
phase50SortButtons.forEach(button => {
    button.addEventListener('click', () => setPhase50ChannelSortMode(button.dataset.phase50Sort));
});
coherentWaveformFocusButtons.forEach(button => {
    button.addEventListener('click', () => setPhase50FocusHz(
        button.dataset.coherentWaveformFocus
    ));
});
coherentWaveformDisplayButtons.forEach(button => {
    button.addEventListener('click', () => setCoherentWaveformDisplayMode(
        button.dataset.coherentWaveformDisplay
    ));
});
drawCoherentWaveform();

window.acceptPhase50Diagnostic = acceptPhase50Diagnostic;
window.acceptPhaseDiagnosticSnapshot = acceptPhaseDiagnosticSnapshot;
window.requestLatestPhaseDiagnosticSnapshot = requestLatestPhaseDiagnosticSnapshot;
window.drawPhase50Diagnostic = drawPhase50Diagnostic;
window.resetPhase50Diagnostic = resetPhase50Diagnostic;
window.setPhase50ViewMode = setPhase50ViewMode;
window.setPhase50FocusHz = setPhase50FocusHz;
window.setPhase50TargetMode = setPhase50TargetMode;
window.setPhase50CycleSpan = setPhase50CycleSpan;
window.setPhase50MagnitudeMode = setPhase50MagnitudeMode;
window.setPhase50ReferenceMode = setPhase50ReferenceMode;
window.setPhase50ChannelSortMode = setPhase50ChannelSortMode;
window.drawCoherentWaveform = drawCoherentWaveform;
window.setCoherentWaveformDisplayMode = setCoherentWaveformDisplayMode;
window.getCoherentWaveformState = function() {
    if(phase25DualAliasMode()) return {
        ...coherentWaveformRendererModel,
        reference_mode: phase50ReferenceMode,
        target_mode: phase50TargetMode,
        display_mode: coherentWaveformDisplayMode,
    };
    const curveCount = Number(coherentWaveformCanvas?.dataset.curveCount || 0);
    const pointCount = Number(coherentWaveformCanvas?.dataset.pointCount || 0);
    return {
        display_mode: coherentWaveformDisplayMode,
        curve_count: curveCount,
        point_count: pointCount,
        frequency_hz: Number(coherentWaveformCanvas?.dataset.frequencyHz || Number.NaN),
        duration_ms: Number(coherentWaveformCanvas?.dataset.durationMs || Number.NaN),
        cycle_count: Number(coherentWaveformCanvas?.dataset.cycleCount || 0),
        reference_mode: coherentWaveformCanvas?.dataset.referenceMode || '',
        target_mode: coherentWaveformCanvas?.dataset.targetMode || '',
        normalization: coherentWaveformCanvas?.dataset.normalization || '',
        normalized_peak_abs: phase50CanvasDatasetArray(coherentWaveformCanvas, 'normalizedPeakAbs'),
        phase_degs: phase50CanvasDatasetArray(coherentWaveformCanvas, 'phaseDegs'),
        power_alphas: phase50CanvasDatasetArray(coherentWaveformCanvas, 'powerAlphas'),
        relative_powers: phase50CanvasDatasetArray(coherentWaveformCanvas, 'relativePowers'),
        component_source: coherentWaveformCanvas?.dataset.componentSource || '',
    };
};
function phase50CanvasDatasetArray(canvas, key) {
    try {
        const value = JSON.parse(canvas?.dataset?.[key] || '[]');
        return Array.isArray(value) ? value : [];
    } catch(_error) {
        return [];
    }
}
window.getPhase50DiagnosticState = function() {
    return {
        diagnostic: phase50Diagnostic,
        snapshot: phaseDiagnosticSnapshot,
        diagnostic_sequence_id: Number(phaseDiagnosticSnapshot?.diagnostic_sequence_id || 0),
        stream_generation: phaseDiagnosticSnapshot?.stream_generation ?? null,
        sample_end_index: phaseDiagnosticSnapshot?.sample_end_index ?? null,
        revision: phase50DiagnosticRevision,
        signature: phase50DiagnosticSignature,
        view_mode: phase50ViewMode,
        magnitude_mode: phase50MagnitudeMode,
        reference_mode: phase50ReferenceMode,
        channel_sort_mode: phase50ChannelSortMode,
        focus_hz: phase50FocusHz,
        target_mode: phase50TargetMode,
        cycle_span: phase50CycleSpan,
        active_target_frequency_hz: phase50ActiveFrequency(),
        tracked_stream_reference: phase50TrackedStreamReferenceStates[String(phase50FocusHz)] || null,
        tracked_stream_correction_deg: phase50TrackedStreamCorrectionDeg(),
        cyton_group_display_phase_deg: phase50GroupPhase(phase50Diagnostic?.groups?.cyton),
        daisy_group_display_phase_deg: phase50GroupPhase(phase50Diagnostic?.groups?.daisy),
        tracker: phaseDiagnosticSnapshot?.tracker || null,
        pending_focus_hz: phase50PendingFocusHz,
        history: phase50History.map(item => ({ ...item })),
        history_length: phase50History.length,
        tracker_history: phase50TrackerHistory.map(item => ({ ...item })),
        tracker_history_length: phase50TrackerHistory.length,
        group_history_trail_point_count: Number(phase50GroupCanvas?.dataset.historyTrailPointCount || 0),
        group_history_trail_window_s: Number(phase50GroupCanvas?.dataset.historyTrailWindowSeconds || 0),
        group_vector_count: Number(phase50GroupCanvas?.dataset.primaryVectorCount || 0),
        rolling_daisy_mean_deg: Number(phase50GroupCanvas?.dataset.rollingDaisyMeanDeg || Number.NaN),
        rolling_daisy_spread_deg: Number(phase50GroupCanvas?.dataset.rollingDaisySpreadDeg || Number.NaN),
        channel_vector_count: Number(phase50ChannelCanvas?.dataset.channelVectorCount || 0),
        channel_label_count: Number(phase50ChannelCanvas?.dataset.channelLabelCount || 0),
        unavailable_channel_count: Number(phase50ChannelCanvas?.dataset.unavailableChannelCount || 0),
        group_cycle_curve_count: Number(phase50GroupCanvas?.dataset.cycleCurveCount || 0),
        channel_cycle_curve_count: Number(phase50ChannelCanvas?.dataset.cycleCurveCount || 0),
        group_component_curve_count: Number(phase50GroupCanvas?.dataset.componentCurveCount || 0),
        channel_component_curve_count: Number(phase50ChannelCanvas?.dataset.componentCurveCount || 0),
        group_raw_fold_curve_count: Number(phase50GroupCanvas?.dataset.rawFoldCurveCount || 0),
        channel_raw_fold_curve_count: Number(phase50ChannelCanvas?.dataset.rawFoldCurveCount || 0),
        cyton_component_peak_phase_deg: Number(phase50GroupCanvas?.dataset.cytonComponentPeakPhaseDeg || Number.NaN),
        daisy_component_peak_phase_deg: Number(phase50GroupCanvas?.dataset.daisyComponentPeakPhaseDeg || Number.NaN),
        group_peak_ray_count: Number(phase50GroupCanvas?.dataset.peakRayCount || 0),
        channel_peak_ray_count: Number(phase50ChannelCanvas?.dataset.peakRayCount || 0),
        group_component_pole_count: Number(phase50GroupCanvas?.dataset.componentPoleCount || 0),
        channel_component_pole_count: Number(phase50ChannelCanvas?.dataset.componentPoleCount || 0),
        component_poles_per_series: Number(phase50GroupCanvas?.dataset.componentPolesPerSeries || 0),
        group_theoretical_guide_count: Number(phase50GroupCanvas?.dataset.theoreticalReferenceCount || 0),
        channel_theoretical_guide_count: Number(phase50ChannelCanvas?.dataset.theoreticalReferenceCount || 0),
        group_theoretical_guide_degrees: phase50CanvasDatasetArray(phase50GroupCanvas, 'theoreticalReferenceDegs'),
        channel_component_power_alphas: phase50CanvasDatasetArray(phase50ChannelCanvas, 'componentPowerAlphas'),
        channel_component_power_shares: phase50CanvasDatasetArray(phase50ChannelCanvas, 'componentPowerShares'),
        cyton_peak_channel: Number(phase50ChannelCanvas?.dataset.cytonPeakChannel || 0),
        daisy_peak_channel: Number(phase50ChannelCanvas?.dataset.daisyPeakChannel || 0),
        cyton_channel_peak_phase_deg: Number(phase50ChannelCanvas?.dataset.cytonComponentPeakPhaseDeg || Number.NaN),
        daisy_channel_peak_phase_deg: Number(phase50ChannelCanvas?.dataset.daisyComponentPeakPhaseDeg || Number.NaN),
        measured_node_count: Number(phase50GroupCanvas?.dataset.measuredNodeCount || 0),
        component_oscillation_count: Number(phase50GroupCanvas?.dataset.componentOscillationCount || 0),
        raw_span_start_index: Number(phase50GroupCanvas?.dataset.rawSpanStartIndex || 0),
        raw_span_end_index: Number(phase50GroupCanvas?.dataset.rawSpanEndIndex || 0),
        group_radial_scale_uv: Number(phase50GroupCanvas?.dataset.radialScaleUv || 0),
        channel_radial_scale_uv: Number(phase50ChannelCanvas?.dataset.radialScaleUv || 0),
        group_relative_physical_max_uv: Number(phase50GroupCanvas?.dataset.relativePhysicalMaxUv || 0),
        channel_relative_physical_max_uv: Number(phase50ChannelCanvas?.dataset.relativePhysicalMaxUv || 0),
        cyton_channel_order: (phase50ChannelReadouts?.dataset.cytonOrder || '').split(',').filter(Boolean).map(Number),
        daisy_channel_order: (phase50ChannelReadouts?.dataset.daisyOrder || '').split(',').filter(Boolean).map(Number),
        channel_vector_radius_fractions: phase50CanvasDatasetArray(phase50ChannelCanvas, 'vectorRadiusFractions'),
        channel_component_deformation_fractions: phase50CanvasDatasetArray(phase50ChannelCanvas, 'componentDeformationFractions'),
        channel_raw_fold_peak_fractions: phase50CanvasDatasetArray(phase50ChannelCanvas, 'rawFoldPeakFractions'),
        strongest_channel: Number(phase50GroupCanvas?.dataset.strongestChannel || 0),
        strongest_power_share: Number(phase50GroupCanvas?.dataset.strongestPowerShare || 0),
        source_label: phaseCycleSourceBadge?.textContent || null,
        render_timer_count: phaseDiagnosticRenderTimer === null ? 0 : 1,
        latest_request_in_flight: phaseDiagnosticLatestRequestInFlight,
    };
};
window.getFlightdeckLiveResourceState = function() {
    const spectrogramLengths = [
        wholeHeadSpectrogramState?.history?.length || 0,
        ...spectrogramStates.map(state => state?.history?.length || 0),
    ];
    const canvases = Array.from(document.querySelectorAll('canvas'));
    return {
        raw_eeg_buffer_length: eegBuffer.length,
        raw_eeg_buffer_maximum: 256,
        fft_buffer_length: fftBuffer.length,
        fft_buffer_maximum: FFT_SIZE,
        spectrogram_buffer_length: spectrogramBuffer.length,
        spectrogram_buffer_maximum: SPECTROGRAM_MAX_FFT_SIZE,
        polar_buffer_length: experimentPolarBuffer.length,
        polar_buffer_maximum: POLAR_BUFFER_SIZE,
        spectrogram_history_lengths: spectrogramLengths,
        spectrogram_history_maximum: SPECTROGRAM_HISTORY_MAX_COLUMNS,
        phase_history_length: phase50History.length,
        phase_history_maximum: PHASE50_HISTORY_MAX_UPDATES,
        canvas_count: canvases.length,
        unique_canvas_count: new Set(canvases).size,
        phase_render_timer_count: phaseDiagnosticRenderTimer === null ? 0 : 1,
        phase_latest_request_count: phaseDiagnosticLatestRequestInFlight ? 1 : 0,
        websocket_owner_count: ws && [WebSocket.CONNECTING, WebSocket.OPEN].includes(ws.readyState) ? 1 : 0,
        phase_visibility_listener_count: 1,
    };
};
drawPhase50Diagnostic();

function resetSpectrogramState() {
    spectrogramStates = Array.from(
        { length: CHART_CHANNELS },
        (_item, channelIndex) => createSpectrogramState(channelIndex),
    );
    wholeHeadSpectrogramState = createSpectrogramState(null);
    spectrogramHistory = [];
    spectrogramLastRenderAtMs = 0;
    drawSpectrogram(true);
}

function resetSpectrogramAnalysisBuffer() {
    spectrogramBuffer = [];
    spectrogramLatestSampleTimestampMs = null;
    spectrogramIngressSampleRateHz = null;
    spectrogramLastRenderAtMs = 0;
}

function resetSpectrogramSignalDisplay() {
    resetSpectrogramAnalysisBuffer();
    spectrogramSignalSignature = null;
    spectrogramResumeHistoryRequestId += 1;
    spectrogramResumeHistoryInFlight = false;
    spectrogramAnalysisRecomputeInFlight = false;
    resetSpectrogramState();
}

function appendSpectrogramIngressSamples(payload = {}) {
    const samples = Array.isArray(payload.spectrogram_data)
        ? payload.spectrogram_data
        : [];
    if(!samples.length) return 0;

    observeSpectrogramServerClock(payload.ts);

    const sampleRate = Math.max(
        1,
        Number(payload.spectrogram_sample_rate_hz)
            || Number(payload.sample_rate_hz)
            || Number(spectrogramSampleRateHz)
            || 125,
    );
    const stepMs = 1000 / sampleRate;
    const observedEndMs = Number(payload.ts) * 1000;
    const previousEndMs = spectrogramLatestSampleTimestampMs === null
        ? Number.NaN
        : Number(spectrogramLatestSampleTimestampMs);
    const sameRate = spectrogramIngressSampleRateHz !== null
        && Number(spectrogramIngressSampleRateHz) === sampleRate;
    const observedStartMs = Number.isFinite(observedEndMs)
        ? observedEndMs - ((samples.length - 1) * stepMs)
        : null;
    const expectedStartMs = Number.isFinite(previousEndMs) && sameRate
        ? previousEndMs + stepMs
        : null;
    const forwardGapMs = Number.isFinite(observedStartMs) && Number.isFinite(expectedStartMs)
        ? observedStartMs - expectedStartMs
        : 0;

    // Host timestamps can overlap when a catch-up chunk is emitted. Keep those
    // samples on the acquisition clock, but never bridge a real outage into one
    // FFT window: that creates a false full-band spectrogram column.
    if(!sameRate || forwardGapMs > 1000) resetSpectrogramAnalysisBuffer();

    const continuousEndMs = spectrogramLatestSampleTimestampMs === null
        ? Number.NaN
        : Number(spectrogramLatestSampleTimestampMs);
    const chunkStartMs = Number.isFinite(continuousEndMs)
        ? continuousEndMs + stepMs
        : (Number.isFinite(observedStartMs)
            ? observedStartMs
            : currentSpectrogramServerClockMs() - ((samples.length - 1) * stepMs));
    spectrogramBuffer.push(...samples);
    const maximumBufferSamples = SPECTROGRAM_MAX_FFT_SIZE + Math.ceil(
        sampleRate * SPECTROGRAM_LIVE_BACKFILL_SECONDS,
    );
    if(spectrogramBuffer.length > maximumBufferSamples) {
        spectrogramBuffer = spectrogramBuffer.slice(-maximumBufferSamples);
    }
    spectrogramLatestSampleTimestampMs = chunkStartMs + ((samples.length - 1) * stepMs);
    spectrogramIngressSampleRateHz = sampleRate;
    return samples.length;
}

function spectrogramRgb(normalizedValue) {
    const normalized = Math.max(0, Math.min(1, Number(normalizedValue) || 0));
    const stops = [
        [8, 14, 44],
        [28, 65, 150],
        [0, 180, 205],
        [92, 205, 91],
        [250, 204, 21],
        [239, 68, 68],
    ];
    const scaled = normalized * (stops.length - 1);
    const lower = Math.min(stops.length - 2, Math.floor(scaled));
    const fraction = scaled - lower;
    const rgb = stops[lower].map((value, index) =>
        Math.round(value + ((stops[lower + 1][index] - value) * fraction))
    );
    return rgb;
}

function spectrogramNormalizedPower(powerUv2, state) {
    const colorBounds = state?.colorBounds || {
        minimumDb: SPECTROGRAM_DB_MIN,
        maximumDb: SPECTROGRAM_DB_MAX,
    };
    if(spectrogramScaleMode === 'db') {
        const dbValue = FFT_HELPERS.powerDbUv2(Math.max(0, Number(powerUv2) || 0));
        return (dbValue - colorBounds.minimumDb) / Math.max(
            1,
            colorBounds.maximumDb - colorBounds.minimumDb,
        );
    }
    if(spectrogramColorContextLevel > 0) {
        const minimumPower = 10 ** (colorBounds.minimumDb / 10);
        const maximumPower = 10 ** (colorBounds.maximumDb / 10);
        return ((Number(powerUv2) || 0) - minimumPower) / Math.max(
            1e-12,
            maximumPower - minimumPower,
        );
    }
    return (Number(powerUv2) || 0) / Math.max(
        SPECTROGRAM_SCALE_MIN_POWER_UV2,
        state.linearMaxPowerUv2,
    );
}

function spectrogramVisiblePowerSample(state, maximumSamples = 4096) {
    const history = Array.isArray(state?.history) ? state.history : [];
    if(!history.length) return [];
    const view = currentSpectrogramFrequencyView();
    const firstColumn = history.find(column => column?.linearPower?.length);
    if(!firstColumn) return [];
    const sampleRate = Math.max(1, Number(firstColumn.sampleRate) || state.sampleRate || 125);
    const fftSize = Math.max(SPECTROGRAM_MIN_FFT_SIZE, Number(firstColumn.fftSize) || SPECTROGRAM_MIN_FFT_SIZE);
    const explicitFrequencies = firstColumn.frequenciesHz;
    const firstBin = explicitFrequencies?.length
        ? explicitFrequencies.findIndex(hz => hz >= view.minimumHz - 1e-9)
        : Math.max(0, Math.floor(view.minimumHz * fftSize / sampleRate));
    const lastBin = Math.max(
        firstBin,
        Math.min(
            firstColumn.linearPower.length - 1,
            explicitFrequencies?.length
                ? explicitFrequencies.findLastIndex(hz => hz <= view.maximumHz + 1e-9)
                : Math.ceil(view.maximumHz * fftSize / sampleRate),
        ),
    );
    const binsPerColumn = Math.max(1, lastBin - firstBin + 1);
    const stride = Math.max(
        1,
        Math.ceil((history.length * binsPerColumn) / Math.max(1, Number(maximumSamples) || 4096)),
    );
    const sampled = [];
    let cursor = 0;
    history.forEach(column => {
        const values = column?.linearPower;
        if(!(Array.isArray(values) || ArrayBuffer.isView(values))) return;
        const columnFrequencies = column.frequenciesHz;
        const columnFirstBin = columnFrequencies?.length
            ? Math.max(0, columnFrequencies.findIndex(hz => hz >= view.minimumHz - 1e-9))
            : Math.max(0, Math.floor(view.minimumHz * column.fftSize / column.sampleRate));
        const columnLastBin = Math.min(
            values.length - 1,
            columnFrequencies?.length
                ? columnFrequencies.findLastIndex(hz => hz <= view.maximumHz + 1e-9)
                : Math.ceil(view.maximumHz * column.fftSize / column.sampleRate),
        );
        for(let bin = columnFirstBin; bin <= columnLastBin; bin++) {
            const value = Number(values[
                columnFrequencies?.length ? bin : bin - (Number(column.firstBin) || 0)
            ]);
            if(cursor % stride === 0 && Number.isFinite(value) && value > 0) sampled.push(value);
            cursor += 1;
        }
    });
    return sampled;
}

function refreshSpectrogramColorBounds(state) {
    if(!state) return null;
    state.colorBounds = FFT_HELPERS.spectrogramColorBounds(
        spectrogramVisiblePowerSample(state),
        spectrogramColorContextLevel,
        {
            fixedMinimumDb: SPECTROGRAM_DB_MIN,
            fixedMaximumDb: SPECTROGRAM_DB_MAX,
            lowerPercentile: 0.05,
            upperPercentile: 0.98,
            minimumDynamicRangeDb: 12,
        },
    );
    return state.colorBounds;
}

function interpolatedSpectrogramPower(values, position) {
    const isNumericArray = Array.isArray(values) || ArrayBuffer.isView(values);
    if(!isNumericArray || !values.length || position < 0 || position > values.length - 1) return null;
    const lower = Math.max(0, Math.min(values.length - 1, Math.floor(position)));
    const upper = Math.max(0, Math.min(values.length - 1, Math.ceil(position)));
    const fraction = Math.max(0, Math.min(1, position - lower));
    return Number(values[lower]) + ((Number(values[upper]) - Number(values[lower])) * fraction);
}

function spectrogramPowerAtHz(linearPower, metadata, hz) {
    const explicitFrequencies = metadata?.frequenciesHz;
    if((Array.isArray(explicitFrequencies) || ArrayBuffer.isView(explicitFrequencies)) && explicitFrequencies.length) {
        if(hz < explicitFrequencies[0] || hz > explicitFrequencies[explicitFrequencies.length - 1]) return null;
        const spacing = explicitFrequencies.length > 1
            ? explicitFrequencies[1] - explicitFrequencies[0]
            : 0;
        if(!(spacing > 0)) return Number(linearPower[0]);
        return interpolatedSpectrogramPower(
            linearPower,
            (hz - explicitFrequencies[0]) / spacing,
        );
    }
    const sampleRate = Math.max(1, Number(metadata?.sampleRate) || 125);
    const fftSize = Math.max(
        SPECTROGRAM_MIN_FFT_SIZE,
        Number(metadata?.fftSize) || SPECTROGRAM_MIN_FFT_SIZE,
    );
    const firstBin = Math.max(0, Number(metadata?.firstBin) || 0);
    return interpolatedSpectrogramPower(
        linearPower,
        (hz * fftSize / sampleRate) - firstBin,
    );
}

function drawSpectrogramRasterColumn(state, linearPower, x, metadata = {}) {
    const isNumericArray = Array.isArray(linearPower) || ArrayBuffer.isView(linearPower);
    if(!state?.rasterCtx || !isNumericArray || !linearPower.length) return;
    const rasterRows = state.raster.height;
    const image = state.rasterCtx.createImageData(1, rasterRows);
    const sampleRate = Math.max(1, Number(metadata.sampleRate) || state.sampleRate || 125);
    const nyquistHz = sampleRate / 2;
    const frequencyView = currentSpectrogramFrequencyView();
    const frequencySpan = frequencyView.maximumHz - frequencyView.minimumHz;
    for(let y = 0; y < rasterRows; y++) {
        const hz = frequencyView.maximumHz - (
            frequencySpan * y / Math.max(1, rasterRows - 1)
        );
        const offset = y * 4;
        const power = spectrogramPowerAtHz(linearPower, metadata, hz);
        if(hz > nyquistHz + 1e-6 || power === null) {
            image.data[offset] = 7;
            image.data[offset + 1] = 11;
            image.data[offset + 2] = 22;
            image.data[offset + 3] = 255;
            continue;
        }
        const rgb = spectrogramRgb(spectrogramNormalizedPower(power, state));
        image.data[offset] = rgb[0];
        image.data[offset + 1] = rgb[1];
        image.data[offset + 2] = rgb[2];
        image.data[offset + 3] = 255;
    }
    state.rasterCtx.putImageData(image, x, 0);
}

function rebuildSpectrogramRaster(state, nowMs = currentSpectrogramDisplayClockMs()) {
    if(!state?.rasterCtx) return;
    refreshSpectrogramColorBounds(state);
    state.rasterCtx.clearRect(0, 0, state.raster.width, state.raster.height);
    state.history.forEach((column, index) => {
        const ageColumns = Math.round((nowMs - column.timestampMs) / SPECTROGRAM_RENDER_INTERVAL_MS);
        const x = SPECTROGRAM_RASTER_COLUMNS - 1 - ageColumns;
        if(x >= 0 && x < SPECTROGRAM_RASTER_COLUMNS) {
            const previous = state.history[index - 1];
            const elapsedMs = Number(column.timestampMs) - Number(previous?.timestampMs);
            const expectedIntervalMs = Number(column.updateIntervalMs)
                || Number(previous?.updateIntervalMs)
                || SPECTROGRAM_RENDER_INTERVAL_MS;
            const contiguous = previous
                && elapsedMs > SPECTROGRAM_RENDER_INTERVAL_MS
                && elapsedMs <= expectedIntervalMs + (SPECTROGRAM_RENDER_INTERVAL_MS / 2);
            if(contiguous) {
                const intervalCells = Math.max(1, Math.round(elapsedMs / SPECTROGRAM_RENDER_INTERVAL_MS));
                for(let offset = intervalCells - 1; offset >= 1; offset--) {
                    const interpolated = FFT_HELPERS.interpolateSpectrogramPower(
                        previous.linearPower,
                        column.linearPower,
                        (intervalCells - offset) / intervalCells,
                    );
                    if(interpolated && x - offset >= 0) {
                        drawSpectrogramRasterColumn(state, interpolated, x - offset, column);
                    }
                }
            }
            drawSpectrogramRasterColumn(state, column.linearPower, x, column);
        }
    });
}

function appendSpectrogramColumn(
    linearPower,
    state,
    nowMs = currentSpectrogramServerClockMs(),
    metadata = {},
) {
    const isNumericArray = Array.isArray(linearPower) || ArrayBuffer.isView(linearPower);
    if(!state || !isNumericArray || !linearPower.length) return;
    const sampleRate = Math.max(
        1,
        Number(metadata.sampleRate) || Number(spectrogramSampleRateHz) || eegDisplaySampleRateHz || 125,
    );
    const fftSize = Math.max(
        SPECTROGRAM_MIN_FFT_SIZE,
        Number(metadata.fftSize) || SPECTROGRAM_MIN_FFT_SIZE,
    );
    state.sampleRate = sampleRate;
    state.fftSize = fftSize;
    state.sourceWindowSamples = Math.max(
        SPECTROGRAM_MIN_FFT_SIZE,
        Math.min(fftSize, Number(metadata.sourceWindowSamples) || fftSize),
    );
    const frequencyView = currentSpectrogramFrequencyView();
    const explicitFrequencies = Array.isArray(metadata.frequenciesHz)
        || ArrayBuffer.isView(metadata.frequenciesHz)
        ? Float64Array.from(metadata.frequenciesHz, Number)
        : null;
    const availableMaxBin = Math.min(
        linearPower.length - 1,
        Math.floor((Math.min(SPECTROGRAM_MAX_HZ, sampleRate / 2) * fftSize) / sampleRate),
    );
    const firstBin = explicitFrequencies?.length
        ? Math.round(explicitFrequencies[0] * fftSize / sampleRate)
        : 0;
    state.firstBin = firstBin;
    const retainedPower = Float32Array.from(
        explicitFrequencies?.length
            ? Array.from(linearPower)
            : Array.from(linearPower).slice(0, availableMaxBin + 1),
        value => Number.isFinite(Number(value)) ? Math.max(0, Number(value)) : 0,
    );
    const visibleFirstBin = explicitFrequencies?.length
        ? Math.max(0, Array.from(explicitFrequencies).findIndex(hz => hz >= frequencyView.minimumHz - 1e-9))
        : Math.max(0, Math.floor(frequencyView.minimumHz * fftSize / sampleRate));
    const visibleLastBin = Math.min(
        retainedPower.length - 1,
        explicitFrequencies?.length
            ? Array.from(explicitFrequencies).findLastIndex(hz => hz <= frequencyView.maximumHz + 1e-9)
            : Math.ceil(frequencyView.maximumHz * fftSize / sampleRate),
    );
    const visiblePower = retainedPower.slice(visibleFirstBin, visibleLastBin + 1);
    const peak = Math.max(...visiblePower, SPECTROGRAM_SCALE_MIN_POWER_UV2);
    const elapsedScaleMs = state.linearScaleUpdatedAtMs === null
        ? 0
        : Math.max(0, nowMs - state.linearScaleUpdatedAtMs);
    state.linearMaxPowerUv2 = FFT_HELPERS.adaptivePeakScale(
        state.linearMaxPowerUv2,
        peak,
        elapsedScaleMs,
        SPECTROGRAM_SCALE_MIN_POWER_UV2,
        SPECTROGRAM_SCALE_RELEASE_HALF_LIFE_MS,
    );
    state.linearScaleUpdatedAtMs = nowMs;
    const elapsedMs = state.lastColumnAtMs === null
        ? SPECTROGRAM_RENDER_INTERVAL_MS
        : Math.max(SPECTROGRAM_RENDER_INTERVAL_MS, nowMs - state.lastColumnAtMs);
    const shiftColumns = Math.min(
        SPECTROGRAM_RASTER_COLUMNS,
        Math.max(1, Math.round(elapsedMs / SPECTROGRAM_RENDER_INTERVAL_MS)),
    );
    if(shiftColumns < SPECTROGRAM_RASTER_COLUMNS) {
        state.rasterCtx.drawImage(state.raster, -shiftColumns, 0);
    }
    state.rasterCtx.clearRect(
        SPECTROGRAM_RASTER_COLUMNS - shiftColumns,
        0,
        shiftColumns,
        state.raster.height,
    );
    const coverageIntervalMs = Number(metadata.coverageIntervalMs)
        || Number(metadata.updateIntervalMs)
        || SPECTROGRAM_RENDER_INTERVAL_MS;
    const coverageColumns = Math.min(
        SPECTROGRAM_RASTER_COLUMNS,
        Math.max(1, Math.ceil(
            Number(metadata.coverageColumns)
                || FFT_HELPERS.spectrogramCoverageColumns(
                    coverageIntervalMs,
                    SPECTROGRAM_RENDER_INTERVAL_MS,
                ),
        )),
    );
    const previousColumn = state.history.at(-1);
    const contiguousCoverage = previousColumn
        && nowMs - Number(previousColumn.timestampMs) > SPECTROGRAM_RENDER_INTERVAL_MS
        && nowMs - Number(previousColumn.timestampMs)
            <= coverageIntervalMs + (SPECTROGRAM_RENDER_INTERVAL_MS / 2);
    if(contiguousCoverage && coverageColumns > 1) {
        for(let offset = coverageColumns - 1; offset >= 1; offset--) {
            const interpolated = FFT_HELPERS.interpolateSpectrogramPower(
                previousColumn.linearPower,
                retainedPower,
                (coverageColumns - offset) / coverageColumns,
            );
            if(interpolated) {
                drawSpectrogramRasterColumn(
                    state,
                    interpolated,
                    SPECTROGRAM_RASTER_COLUMNS - 1 - offset,
                    { sampleRate, fftSize, firstBin, frequenciesHz: explicitFrequencies },
                );
            }
        }
    }
    drawSpectrogramRasterColumn(
        state,
        retainedPower,
        SPECTROGRAM_RASTER_COLUMNS - 1,
        { sampleRate, fftSize, firstBin, frequenciesHz: explicitFrequencies },
    );
    state.lastColumnAtMs = nowMs;
    state.history.push({
        linearPower: retainedPower,
        timestampMs: nowMs,
        sampleRate,
        fftSize,
        firstBin,
        frequenciesHz: explicitFrequencies,
        widthColumns: 1,
        updateIntervalMs: coverageIntervalMs,
        sourceWindowSamples: state.sourceWindowSamples,
    });
    const oldestAllowed = nowMs - (SPECTROGRAM_HISTORY_SECONDS * 1000);
    while(state.history.length && state.history[0].timestampMs < oldestAllowed) state.history.shift();
    while(state.history.length > SPECTROGRAM_HISTORY_MAX_COLUMNS) state.history.shift();
}

function updateSpectrogramFromBuffer(force = false, nowPerformanceMs = performance.now()) {
    if(!flightdeckRendererActive('spectrogram') && !experimentBlockActive('spectrogram')) return false;
    if(spectrogramAnalysisRecomputeInFlight) {
        drawSpectrogram(force);
        return false;
    }
    if(spectrogramRenderingPaused && flightdeckRendererActive('spectrogram') && !experimentBlockActive('spectrogram')) {
        drawSpectrogram(force);
        return false;
    }
    const analysisConfig = currentSpectrogramAnalysisConfig();
    const columnTimestampMs = Number(spectrogramLatestSampleTimestampMs);
    if(!Number.isFinite(columnTimestampMs)) {
        rebuildAllSpectrogramRasters();
        drawSpectrogram(force);
        return false;
    }
    if(spectrogramBuffer.length < analysisConfig.fftSize) {
        drawSpectrogram(force);
        return false;
    }
    if(
        !force
        && nowPerformanceMs - spectrogramLastRenderAtMs < analysisConfig.updateIntervalMs
    ) return false;
    spectrogramLastRenderAtMs = nowPerformanceMs;
    const sampleStepMs = 1000 / analysisConfig.sampleRate;
    const earliestWindowEndMs = columnTimestampMs
        - (Math.max(0, spectrogramBuffer.length - analysisConfig.fftSize) * sampleStepMs);
    const previousColumnTimestampMs = wholeHeadSpectrogramState.lastColumnAtMs === null
        ? Number.NaN
        : Number(wholeHeadSpectrogramState.lastColumnAtMs);
    let nextColumnTimestampMs = Number.isFinite(previousColumnTimestampMs)
        ? previousColumnTimestampMs + analysisConfig.updateIntervalMs
        : FFT_HELPERS.spectrogramGridTimestampMs(
            columnTimestampMs,
            analysisConfig.updateIntervalMs,
        );
    if(nextColumnTimestampMs < earliestWindowEndMs) {
        nextColumnTimestampMs += Math.ceil(
            (earliestWindowEndMs - nextColumnTimestampMs) / analysisConfig.updateIntervalMs,
        ) * analysisConfig.updateIntervalMs;
    }

    const pendingColumnTimestamps = [];
    while(nextColumnTimestampMs <= columnTimestampMs + (sampleStepMs / 2)) {
        pendingColumnTimestamps.push(nextColumnTimestampMs);
        nextColumnTimestampMs += analysisConfig.updateIntervalMs;
    }
    const maximumBackfillColumns = SPECTROGRAM_RASTER_COLUMNS;
    if(pendingColumnTimestamps.length > maximumBackfillColumns) {
        pendingColumnTimestamps.splice(
            0,
            pendingColumnTimestamps.length - maximumBackfillColumns,
        );
        setTimeout(() => {
            if(flightdeckRendererActive('spectrogram') && !spectrogramResumeHistoryInFlight) {
                hydrateSpectrogramFromRecentHistory();
            }
        }, 0);
    }
    if(!pendingColumnTimestamps.length) {
        drawSpectrogram(force);
        return false;
    }

    let appendedColumns = 0;
    for(const targetTimestampMs of pendingColumnTimestamps) {
        const samplesAfterTarget = Math.max(
            0,
            Math.round((columnTimestampMs - targetTimestampMs) / sampleStepMs),
        );
        const targetEnd = spectrogramBuffer.length - samplesAfterTarget;
        if(targetEnd < analysisConfig.fftSize) continue;
        const targetBuffer = spectrogramBuffer.slice(
            Math.max(0, targetEnd - analysisConfig.fftSize),
            targetEnd,
        );
        const snapshot = spectrogramSnapshotForBuffer(targetBuffer, analysisConfig);
        if(snapshot.contributingChannelCount === 0) continue;
        const metadata = {
            ...analysisConfig,
            sourceWindowSamples: targetBuffer.length,
        };
        if(spectrogramGridEnabled) {
            snapshot.channelPowerSpectra.forEach((linearPower, index) => {
                if(linearPower) {
                    appendSpectrogramColumn(
                        linearPower,
                        spectrogramStates[index],
                        targetTimestampMs,
                        metadata,
                    );
                }
            });
        }
        wholeHeadSpectrogramState.contributingChannelCount = snapshot.contributingChannelCount;
        appendSpectrogramColumn(
            snapshot.wholeHeadPower,
            wholeHeadSpectrogramState,
            targetTimestampMs,
            metadata,
        );
        flightdeckRenderCounters.spectrogram_frames += 1;
        appendedColumns += 1;
    }
    spectrogramHistory = wholeHeadSpectrogramState.history;
    if(
        spectrogramColorContextLevel > 0
        && columnTimestampMs - spectrogramColorContextLastRefreshAtMs
            >= SPECTROGRAM_COLOR_CONTEXT_REFRESH_INTERVAL_MS * (spectrogramGridEnabled ? 2 : 1)
    ) {
        spectrogramColorContextLastRefreshAtMs = columnTimestampMs;
        rebuildAllSpectrogramRasters(currentSpectrogramDisplayClockMs());
    }
    drawSpectrogram(force);
    return appendedColumns > 0;
}

function mergeSpectrogramHistoryState(replayedState, liveState, replayEndMs) {
    const mergedColumns = FFT_HELPERS.mergeSpectrogramColumns(
        replayedState?.history,
        liveState?.history,
        replayEndMs,
        SPECTROGRAM_HISTORY_MAX_COLUMNS,
    );
    const newest = mergedColumns.at(-1);
    replayedState.history = mergedColumns;
    if(newest) {
        replayedState.sampleRate = newest.sampleRate || replayedState.sampleRate;
        replayedState.fftSize = newest.fftSize || replayedState.fftSize;
        replayedState.sourceWindowSamples = newest.sourceWindowSamples || replayedState.sourceWindowSamples;
        replayedState.firstBin = newest.firstBin || 0;
    }
    replayedState.lastColumnAtMs = Number(replayedState.history.at(-1)?.timestampMs) || null;
    return replayedState;
}

async function hydrateSpectrogramFromRecentHistory(targetClockMs = currentSpectrogramDisplayClockMs()) {
    if(!flightdeckRendererActive('spectrogram')) return false;
    const requestId = ++spectrogramResumeHistoryRequestId;
    const atomicReanalysis = spectrogramAnalysisRecomputeInFlight;
    spectrogramResumeHistoryInFlight = true;
    const serverNowMs = currentSpectrogramServerClockMs();
    const replayEndMs = Math.min(Number(targetClockMs) || serverNowMs, serverNowMs - 250);
    const replayRequestedAtLiveEdge = (
        !spectrogramRenderingPaused
        && replayEndMs >= serverNowMs - 2000
    );
    const analysisConfig = currentSpectrogramAnalysisConfig();
    const analysisWindowMs = Math.ceil(analysisConfig.fftSize * 1000 / analysisConfig.sampleRate);
    const visibleStartMs = replayEndMs - (SPECTROGRAM_HISTORY_SECONDS * 1000);
    const fetchStartMs = visibleStartMs - analysisWindowMs - 1000;
    try {
        const response = await fetch(
            `/api/stream/history?start_ts=${fetchStartMs / 1000}&end_ts=${replayEndMs / 1000}`,
        );
        if(!response.ok) return false;
        const payload = await response.json();
        if(requestId !== spectrogramResumeHistoryRequestId || !flightdeckRendererActive('spectrogram')) return false;

        const timedSamples = FFT_HELPERS.monotonicChunkSamples(payload.chunks, {
            sampleField: 'spectrogram_data',
            sampleRateFields: ['spectrogram_sample_rate_hz', 'sample_rate_hz'],
            defaultSampleRate: analysisConfig.sampleRate,
            startTimestampMs: fetchStartMs,
            endTimestampMs: replayEndMs,
            forwardGapThresholdMs: 1000,
            includeChunk: chunk => (
                spectrogramSignalSignatureForPayload(chunk) === spectrogramSignalSignature
            ),
        });
        if(timedSamples.length < analysisConfig.fftSize) return false;

        const replayIntervalMs = analysisConfig.updateIntervalMs;
        const coverageColumns = FFT_HELPERS.spectrogramCoverageColumns(
            replayIntervalMs,
            SPECTROGRAM_RENDER_INTERVAL_MS,
        );
        const replayWholeHeadState = createSpectrogramState(null);
        const replayChannelStates = spectrogramGridEnabled
            ? Array.from({ length: CHART_CHANNELS }, (_item, index) => createSpectrogramState(index))
            : null;
        const rollingBuffer = [];
        let sampleIndex = 0;
        let previousSampleTimestampMs = null;
        let replayedColumns = 0;

        const firstReplayTargetMs = FFT_HELPERS.spectrogramGridTimestampMs(
            visibleStartMs,
            replayIntervalMs,
        ) + replayIntervalMs;
        const lastReplayTargetMs = FFT_HELPERS.spectrogramGridTimestampMs(
            replayEndMs,
            replayIntervalMs,
        );
        for(
            let targetMs = firstReplayTargetMs;
            targetMs <= lastReplayTargetMs;
            targetMs += replayIntervalMs
        ) {
            while(sampleIndex < timedSamples.length && timedSamples[sampleIndex].timestampMs <= targetMs) {
                const timed = timedSamples[sampleIndex++];
                if(
                    previousSampleTimestampMs !== null
                    && timed.timestampMs - previousSampleTimestampMs > 1000
                ) rollingBuffer.length = 0;
                rollingBuffer.push(timed.sample);
                if(rollingBuffer.length > analysisConfig.fftSize) rollingBuffer.shift();
                previousSampleTimestampMs = timed.timestampMs;
            }
            const newestTimedSample = timedSamples[Math.max(0, sampleIndex - 1)];
            const freshAtTarget = newestTimedSample
                && targetMs - newestTimedSample.timestampMs <= Math.max(500, newestTimedSample.stepMs * 4);
            if(freshAtTarget && rollingBuffer.length >= analysisConfig.fftSize) {
                const snapshot = spectrogramSnapshotForBuffer(rollingBuffer, analysisConfig);
                const metadata = {
                    ...analysisConfig,
                    sourceWindowSamples: rollingBuffer.length,
                    coverageColumns,
                };
                replayWholeHeadState.contributingChannelCount = snapshot.contributingChannelCount;
                appendSpectrogramColumn(snapshot.wholeHeadPower, replayWholeHeadState, targetMs, metadata);
                if(replayChannelStates) {
                    snapshot.channelPowerSpectra.forEach((power, index) => {
                        if(power) appendSpectrogramColumn(power, replayChannelStates[index], targetMs, metadata);
                    });
                }
                replayedColumns += 1;
                flightdeckRenderCounters.spectrogram_frames += 1;
                if(replayedColumns % 4 === 0) {
                    await new Promise(resolve => requestAnimationFrame(resolve));
                    if(requestId !== spectrogramResumeHistoryRequestId || !flightdeckRendererActive('spectrogram')) return false;
                }
            }
        }
        if(!replayedColumns) return false;

        const mergeLiveHistory = replayRequestedAtLiveEdge;
        const liveWholeHeadState = wholeHeadSpectrogramState;
        const liveChannelStates = spectrogramStates;
        wholeHeadSpectrogramState = replayWholeHeadState;
        if(replayChannelStates) {
            spectrogramStates = replayChannelStates;
        }
        spectrogramHistory = wholeHeadSpectrogramState.history;
        if(mergeLiveHistory) {
            // Rebuild the live tail from the retained raw samples. This places
            // every 97.6%-overlapping window on the same 100 ms grid as replay,
            // instead of trusting chunk-paced live columns at the seam.
            spectrogramAnalysisRecomputeInFlight = false;
            updateSpectrogramFromBuffer(true);
            if(!atomicReanalysis) {
                wholeHeadSpectrogramState = mergeSpectrogramHistoryState(
                    wholeHeadSpectrogramState,
                    liveWholeHeadState,
                    wholeHeadSpectrogramState.lastColumnAtMs,
                );
                if(replayChannelStates) {
                    spectrogramStates = spectrogramStates.map((state, index) => (
                        mergeSpectrogramHistoryState(
                            state,
                            liveChannelStates[index],
                            state.lastColumnAtMs,
                        )
                    ));
                }
            }
            spectrogramHistory = wholeHeadSpectrogramState.history;
        }
        spectrogramAnalysisRecomputeInFlight = false;
        rebuildAllSpectrogramRasters(
            mergeLiveHistory ? currentSpectrogramDisplayClockMs() : replayEndMs,
        );
        drawSpectrogram(true);
        syncSpectrogramPlaybackControls();
        return true;
    } catch(error) {
        reportEegDiagnostic(
            'eeg_spectrogram_resume_history_failed',
            'warning',
            error?.message || String(error),
        );
        return false;
    } finally {
        if(requestId === spectrogramResumeHistoryRequestId) {
            spectrogramResumeHistoryInFlight = false;
            if(spectrogramAnalysisRecomputeInFlight) {
                spectrogramAnalysisRecomputeInFlight = false;
                resetSpectrogramState();
            }
        }
    }
}

window.toggleSpectrogramPause = function() {
    spectrogramResumeHistoryRequestId += 1;
    spectrogramResumeHistoryInFlight = false;
    if(!spectrogramRenderingPaused) {
        spectrogramRenderingPaused = true;
        spectrogramDisplayClockMs = currentSpectrogramServerClockMs() - 250;
        rebuildAllSpectrogramRasters(spectrogramDisplayClockMs);
        drawSpectrogram(true);
        syncSpectrogramPlaybackControls();
        if(spectrogramAnalysisRecomputeInFlight) {
            hydrateSpectrogramFromRecentHistory(spectrogramDisplayClockMs);
        }
        return true;
    }

    spectrogramRenderingPaused = false;
    spectrogramDisplayClockMs = null;
    spectrogramLastRenderAtMs = 0;
    rebuildAllSpectrogramRasters(currentSpectrogramDisplayClockMs());
    updateSpectrogramFromBuffer(true);
    hydrateSpectrogramFromRecentHistory(currentSpectrogramServerClockMs() - 250);
    syncSpectrogramPlaybackControls();
    return false;
};

window.navigateSpectrogram = function(deltaSeconds) {
    if(!spectrogramRenderingPaused) return false;
    const deltaMs = Number(deltaSeconds) * 1000;
    if(!Number.isFinite(deltaMs) || deltaMs === 0) return false;
    const liveEdgeMs = currentSpectrogramServerClockMs() - 250;
    const currentClockMs = currentSpectrogramDisplayClockMs();
    spectrogramDisplayClockMs = Math.min(liveEdgeMs, currentClockMs + deltaMs);
    spectrogramResumeHistoryRequestId += 1;
    spectrogramResumeHistoryInFlight = false;
    rebuildAllSpectrogramRasters(spectrogramDisplayClockMs);
    drawSpectrogram(true);
    syncSpectrogramPlaybackControls();
    hydrateSpectrogramFromRecentHistory(spectrogramDisplayClockMs);
    return spectrogramDisplayClockMs;
};

syncSpectrogramPlaybackControls();

function currentSpectrogramFrequencyView(focusHz = spectrogramFocusHz, spanHz = spectrogramSpanHz) {
    return FFT_HELPERS.spectrogramFrequencyView(focusHz, spanHz, {
        maximumHz: SPECTROGRAM_MAX_HZ,
        focusMaximumHz: SPECTROGRAM_FOCUS_MAX_HZ,
    });
}

function currentSpectrogramAnalysisConfig(frequencyView = currentSpectrogramFrequencyView()) {
    const sampleRate = Math.max(1, Number(spectrogramSampleRateHz) || eegDisplaySampleRateHz || 125);
    const windowConfig = FFT_HELPERS.spectrogramAnalysisWindowConfig(
        spectrogramAnalysisWindowIndex,
        sampleRate,
        { fftSizes: SPECTROGRAM_ANALYSIS_FFT_SIZES, defaultIndex: 1 },
    );
    const config = FFT_HELPERS.spectrogramAnalysisConfig(
        frequencyView,
        sampleRate,
        {
            fftSize: windowConfig.fftSize,
            // A 32.768 s Hann window changes very slowly. Two evaluations per
            // second still overlap it by more than 98%, while avoiding 5x
            // redundant narrow-band work on LAN clients.
            updateIntervalMs: windowConfig.fftSize >= 4096
                ? 500
                : SPECTROGRAM_RENDER_INTERVAL_MS,
        },
    );
    const focused = FFT_HELPERS.spectrogramFocusedAnalysisConfig(
        spectrogramFocusedAnalysisIndex,
        frequencyView,
        sampleRate,
        windowConfig.fftSize,
    );
    return {
        ...config,
        focused,
        frequenciesHz: focused.enabled ? focused.frequenciesHz : null,
        effectiveBandwidthHz: focused.effectiveBandwidthHz,
        analysisWindowIndex: windowConfig.index,
        analysisWindowLabel: windowConfig.label,
        sourceWindowSamples: Math.min(config.fftSize, spectrogramBuffer.length),
    };
}

function syncSpectrogramResolutionLabel() {
    const config = currentSpectrogramAnalysisConfig();
    const label = document.getElementById('spectrogramResolutionLabel');
    const cadenceLabel = document.getElementById('spectrogramCadenceLabel');
    const collected = Math.max(0, config.sourceWindowSamples);
    const windowLabel = collected >= config.fftSize
        ? `${config.fftSize}-sample window`
        : `${collected}/${config.fftSize}-sample window filling`;
    if(label) {
        const detail = config.focused.enabled
            ? `evaluated spacing: ${config.focused.evaluationSpacingHz.toFixed(4)} Hz · effective bandwidth: ${config.focused.effectiveBandwidthHz.toFixed(3)} Hz · zoom recalculates PSD`
            : `native spacing: ${config.binSpacingHz.toFixed(3)} Hz · effective bandwidth: ${config.effectiveBandwidthHz.toFixed(3)} Hz · zoom is view-only`;
        label.textContent = `Analysis window: ${(config.windowDurationMs / 1000).toFixed(3)} s · ${detail} · ${windowLabel}`;
    }
    if(cadenceLabel) {
        const updatesPerSecond = 1000 / config.updateIntervalMs;
        cadenceLabel.textContent = `${Number(updatesPerSecond.toFixed(1))} updates/s`;
    }
}

function formatSpectrogramHz(value) {
    const numeric = Number(value);
    if(!Number.isFinite(numeric)) return '0';
    return Number.isInteger(numeric) ? String(numeric) : numeric.toFixed(1);
}

function drawSpectrogramCanvas(ctx, canvas, state, { compact = false } = {}) {
    if(!ctx || !canvas || !state) return;
    const wrapper = canvas.parentElement;
    const width = Math.max(1, Math.floor(wrapper?.clientWidth || canvas.width || 1));
    const height = Math.max(1, Math.floor(wrapper?.clientHeight || canvas.height || 1));
    if(canvas.width !== width) canvas.width = width;
    if(canvas.height !== height) canvas.height = height;
    const layout = compact ? SPECTROGRAM_LAYOUT.compact : SPECTROGRAM_LAYOUT.primary;
    const { left, right, top, bottom } = layout;
    const plotWidth = Math.max(1, width - left - right);
    const plotHeight = Math.max(1, height - top - bottom);
    ctx.clearRect(0, 0, width, height);
    ctx.fillStyle = '#070b16';
    ctx.fillRect(0, 0, width, height);
    const frequencyView = currentSpectrogramFrequencyView();
    const frequencySpan = frequencyView.maximumHz - frequencyView.minimumHz;

    if(state.history.length) {
        ctx.imageSmoothingEnabled = false;
        ctx.drawImage(state.raster, left, top, plotWidth, plotHeight);
    } else {
        ctx.fillStyle = '#94a3b8';
        ctx.font = `${compact ? 10 : 12}px 'JetBrains Mono', monospace`;
        ctx.textAlign = 'center';
        ctx.textBaseline = 'middle';
        ctx.fillText(
            `Waiting for ${currentSpectrogramAnalysisConfig().fftSize} spectrogram samples`,
            left + plotWidth / 2,
            top + plotHeight / 2,
        );
    }

    ctx.fillStyle = '#94a3b8';
    ctx.font = `${layout.axisFontPx}px 'JetBrains Mono', monospace`;
    ctx.lineWidth = 1;
    const drawTickGridLine = (x1, y1, x2, y2) => {
        if(!spectrogramGridLinesEnabled) return;
        ctx.save();
        ctx.strokeStyle = 'rgba(0,0,0,0.78)';
        ctx.lineWidth = 0.75;
        ctx.lineCap = 'round';
        ctx.setLineDash([1, 3]);
        ctx.beginPath();
        ctx.moveTo(x1, y1);
        ctx.lineTo(x2, y2);
        ctx.stroke();
        ctx.restore();
    };
    const frequencyTicks = FFT_HELPERS.spectrogramTickValues(
        frequencyView.minimumHz,
        frequencyView.maximumHz,
        compact,
    );
    frequencyTicks.forEach(hz => {
        const y = top + plotHeight - (
            ((hz - frequencyView.minimumHz) / frequencySpan) * plotHeight
        );
        drawTickGridLine(left, y, left + plotWidth, y);
        ctx.textAlign = 'right';
        ctx.textBaseline = 'middle';
        const label = formatSpectrogramHz(hz);
        ctx.fillText(compact ? label : `${label} Hz`, left - 6, y);
    });
    [60, 45, 30, 15, 0].forEach(secondsAgo => {
        const x = left + plotWidth - ((secondsAgo / SPECTROGRAM_HISTORY_SECONDS) * plotWidth);
        drawTickGridLine(x, top, x, top + plotHeight);
        ctx.fillStyle = '#94a3b8';
        ctx.textAlign = secondsAgo === 60 ? 'left' : secondsAgo === 0 ? 'right' : 'center';
        ctx.textBaseline = 'top';
        ctx.fillText(secondsAgo === 0 ? 'now' : `-${secondsAgo}s`, x, top + plotHeight + 7);
    });
    const nyquistHz = state.sampleRate / 2;
    if(nyquistHz >= frequencyView.minimumHz && nyquistHz < frequencyView.maximumHz) {
        const nyquistY = top + plotHeight - (
            ((nyquistHz - frequencyView.minimumHz) / frequencySpan) * plotHeight
        );
        ctx.strokeStyle = 'rgba(251,191,36,0.72)';
        ctx.beginPath();
        ctx.moveTo(left, nyquistY);
        ctx.lineTo(left + plotWidth, nyquistY);
        ctx.stroke();
        if(!compact) {
            ctx.fillStyle = 'rgba(251,191,36,0.96)';
            ctx.textAlign = 'right';
            ctx.textBaseline = 'bottom';
            ctx.fillText(`Nyquist ${formatFftHz(nyquistHz)} Hz`, left + plotWidth - 4, nyquistY - 3);
        }
    }
    if(spectrogramAnalysisRecomputeInFlight) {
        ctx.fillStyle = 'rgba(7,11,22,0.94)';
        ctx.fillRect(left, top, plotWidth, plotHeight);
        ctx.fillStyle = '#c4b5fd';
        ctx.font = `${compact ? 10 : 13}px 'JetBrains Mono', monospace`;
        ctx.textAlign = 'center';
        ctx.textBaseline = 'middle';
        ctx.fillText(
            compact ? 'Recomputing' : 'Recomputing focused spectrum from unchanged EEG…',
            left + plotWidth / 2,
            top + plotHeight / 2,
        );
    }
}

function drawExperimentSpectrogram(state) {
    if(!experimentBlockActive('spectrogram')) return false;
    if(!experimentSpectrogramCtx || !experimentSpectrogramCanvas || !state) return;
    drawSpectrogramCanvas(experimentSpectrogramCtx, experimentSpectrogramCanvas, state);
    const status = document.getElementById('experimentSpectrogramStatus');
    if(status) {
        const frequencyView = currentSpectrogramFrequencyView();
        const rangeLabel = `${formatSpectrogramHz(frequencyView.minimumHz)}-${formatSpectrogramHz(frequencyView.maximumHz)} Hz`;
        status.textContent = state.history.length
            ? `Whole-head mean · ${state.contributingChannelCount} ch · ${filterModeLabel(spectrogramFilterMode)} · ${rangeLabel} · newest at right`
            : `Waiting for ${currentSpectrogramAnalysisConfig().fftSize} source-locked spectrogram samples`;
    }
    return true;
}

function drawSpectrogram(_force = false) {
    const flightdeckActive = flightdeckRendererActive('spectrogram');
    const experimentActive = experimentBlockActive('spectrogram');
    if(!flightdeckActive && !experimentActive) return false;
    if(flightdeckActive) syncSpectrogramPlaybackControls();
    if(!spectrogramCtx || !spectrogramCanvas) return;
    if(flightdeckActive) drawSpectrogramCanvas(spectrogramCtx, spectrogramCanvas, wholeHeadSpectrogramState);
    if(experimentActive) drawExperimentSpectrogram(wholeHeadSpectrogramState);
    if(flightdeckActive && spectrogramGridEnabled) {
        for(let channelIndex = 0; channelIndex < CHART_CHANNELS; channelIndex++) {
            if(channelIsRailed(channelIndex + 1)) {
                drawRailedFftNotice(spectrogramGridCtxs[channelIndex], spectrogramGridCanvases[channelIndex]);
            } else {
                drawSpectrogramCanvas(
                    spectrogramGridCtxs[channelIndex],
                    spectrogramGridCanvases[channelIndex],
                    spectrogramStates[channelIndex],
                    { compact: true },
                );
            }
        }
    }

    const channelLabel = flightdeckActive ? document.getElementById('spectrogramChannelLabel') : null;
    if(channelLabel) {
        channelLabel.textContent = wholeHeadSpectrogramState.history.length
            ? `Whole-head average · ${wholeHeadSpectrogramState.contributingChannelCount} contributing channels · ${filterModeLabel(spectrogramFilterMode)} · ${currentBoardSource}`
            : 'Whole-head average · waiting for 16-channel EEG';
    }
    if(flightdeckActive) syncSpectrogramResolutionLabel();
    return true;
}

function syncSpectrogramFilterControls() {
    document.querySelectorAll('#spectrogramFilterSegmentedControl button').forEach(button => {
        const active = button.dataset.value === spectrogramFilterMode;
        const pending = button.dataset.value === spectrogramPendingFilterMode;
        button.classList.toggle('active', active);
        button.classList.toggle('pending', pending);
        button.setAttribute('aria-pressed', active ? 'true' : 'false');
        button.setAttribute('aria-busy', pending ? 'true' : 'false');
    });
    const label = document.getElementById('spectrogramFilterLabel');
    if(label) {
        label.textContent = spectrogramPendingFilterMode
            ? `Switching ${filterModeLabel(spectrogramFilterMode)} → ${filterModeLabel(spectrogramPendingFilterMode)}; FFT unchanged`
            : `${filterModeLabel(spectrogramFilterMode)} · independent display filter`;
    }
    syncExperimentSpectrogramFilterView();
}

// The Campaign page spectrogram's "Filters off" switch (display only). It drives
// the same display-only spectrogram filter setting as the EEG flight deck's
// Raw / Notch / HP / Full buttons; turning it back on restores the filter
// that was showing before. The view line says which view is on screen.
let experimentSpectrogramFilterModeBeforeOff = 'full';
// the view line names a filter only once a stream message has confirmed it.
let experimentSpectrogramLiveSignalSeen = false;

function setTextIfChanged(el, text) {
    if(el && el.textContent !== text) el.textContent = text;
}

function syncExperimentSpectrogramFilterView() {
    if(!FFT_HELPERS?.spectrogramFilterViewText) return;
    const view = FFT_HELPERS.spectrogramFilterViewText(
        spectrogramFilterMode,
        spectrogramPendingFilterMode,
        { liveSignalSeen: experimentSpectrogramLiveSignalSeen },
    );
    const toggle = document.getElementById('experimentSpectrogramFiltersOffToggle');
    const wantOff = spectrogramPendingFilterMode ? spectrogramPendingFilterMode === 'raw' : view.filtersOff;
    if(toggle && toggle.checked !== wantOff) toggle.checked = wantOff;
    const label = document.getElementById('experimentSpectrogramViewLabel');
    setTextIfChanged(label, view.text);
    if(label) label.classList.toggle('is-unfiltered', view.filtersOff);
}

window.setExperimentSpectrogramFiltersOff = function(off) {
    if(off) {
        if(spectrogramFilterMode !== 'raw') experimentSpectrogramFilterModeBeforeOff = spectrogramFilterMode;
        const sent = window.setSpectrogramFilterMode('raw');
        if(!sent) syncExperimentSpectrogramFilterView();
        return sent;
    }
    const restore = experimentSpectrogramFilterModeBeforeOff && experimentSpectrogramFilterModeBeforeOff !== 'raw'
        ? experimentSpectrogramFilterModeBeforeOff
        : 'full';
    const sent = window.setSpectrogramFilterMode(restore);
    if(!sent) syncExperimentSpectrogramFilterView();
    return sent;
};

function syncSpectrogramMetadata(source = {}) {
    if(typeof source.spectrogram_filter_mode === 'string') {
        const nextMode = source.spectrogram_filter_mode;
        if(['raw', 'notch', 'hp', 'full'].includes(nextMode)) {
            if(nextMode !== spectrogramFilterMode) resetSpectrogramSignalDisplay();
            spectrogramFilterMode = nextMode;
            experimentSpectrogramLiveSignalSeen = true;
            if(spectrogramPendingFilterMode === nextMode) spectrogramPendingFilterMode = null;
        }
    }
    const nextRate = Number(source.spectrogram_sample_rate_hz);
    if(Number.isFinite(nextRate) && nextRate > 0 && nextRate !== spectrogramSampleRateHz) {
        spectrogramSampleRateHz = nextRate;
        resetSpectrogramSignalDisplay();
    } else if(Number.isFinite(nextRate) && nextRate > 0) {
        spectrogramSampleRateHz = nextRate;
    }
    syncSpectrogramFilterControls();
}

window.setSpectrogramFilterMode = function(mode) {
    const requested = String(mode || '').trim().toLowerCase();
    if(!['raw', 'notch', 'hp', 'full'].includes(requested)) return false;
    if(requested === spectrogramFilterMode && !spectrogramPendingFilterMode) return true;
    if(requested === spectrogramPendingFilterMode) return true;
    spectrogramPendingFilterMode = requested;
    syncSpectrogramFilterControls();
    if(!sendWsConfig({ spectrogram_filter_mode: requested })) {
        spectrogramPendingFilterMode = null;
        syncSpectrogramFilterControls();
        return false;
    }
    return true;
};

function syncSpectrogramKnob(knob, value, maximum, valueText) {
    if(!knob) return;
    const boundedMaximum = Math.max(1, Number(maximum) || 1);
    const boundedValue = Math.max(0, Math.min(boundedMaximum, Number(value) || 0));
    knob.setAttribute('aria-valuenow', String(boundedValue));
    knob.setAttribute('aria-valuetext', valueText);
    knob.style.setProperty('--knob-angle', `${-135 + ((boundedValue / boundedMaximum) * 270)}deg`);
}

function installSpectrogramKnob(knobId, updateValue) {
    const knob = document.getElementById(knobId);
    if(!knob || typeof updateValue !== 'function' || knob.dataset.dragInstalled === 'true') return false;
    knob.dataset.dragInstalled = 'true';
    let drag = null;
    knob.addEventListener('pointerdown', event => {
        if(event.button !== 0) return;
        event.preventDefault();
        drag = {
            pointerId: event.pointerId,
            startX: event.clientX,
            startY: event.clientY,
            startValue: Number(knob.getAttribute('aria-valuenow')) || 0,
            lastValue: Number(knob.getAttribute('aria-valuenow')) || 0,
        };
        knob.setPointerCapture(event.pointerId);
        knob.classList.add('is-dragging');
    });
    knob.addEventListener('pointermove', event => {
        if(!drag || event.pointerId !== drag.pointerId) return;
        const stepDelta = FFT_HELPERS.knobDragStepDelta(
            event.clientX - drag.startX,
            event.clientY - drag.startY,
            18,
        );
        const minimum = Number(knob.getAttribute('aria-valuemin')) || 0;
        const maximum = Number(knob.getAttribute('aria-valuemax')) || minimum;
        const nextValue = Math.max(minimum, Math.min(maximum, drag.startValue + stepDelta));
        if(nextValue !== drag.lastValue) {
            drag.lastValue = nextValue;
            updateValue(nextValue);
        }
    });
    const endDrag = event => {
        if(!drag || event.pointerId !== drag.pointerId) return;
        if(knob.hasPointerCapture(event.pointerId)) knob.releasePointerCapture(event.pointerId);
        drag = null;
        knob.classList.remove('is-dragging');
    };
    knob.addEventListener('pointerup', endDrag);
    knob.addEventListener('pointercancel', endDrag);
    knob.addEventListener('keydown', event => {
        const minimum = Number(knob.getAttribute('aria-valuemin')) || 0;
        const maximum = Number(knob.getAttribute('aria-valuemax')) || minimum;
        const current = Number(knob.getAttribute('aria-valuenow')) || minimum;
        let next = null;
        if(['ArrowUp', 'ArrowRight'].includes(event.key)) next = current + 1;
        if(['ArrowDown', 'ArrowLeft'].includes(event.key)) next = current - 1;
        if(event.key === 'Home') next = minimum;
        if(event.key === 'End') next = maximum;
        if(next === null) return;
        event.preventDefault();
        updateValue(Math.max(minimum, Math.min(maximum, next)));
    });
    return true;
}

function syncSpectrogramFrequencyControls() {
    const view = currentSpectrogramFrequencyView();
    const analysisConfig = currentSpectrogramAnalysisConfig(view);
    spectrogramAnalysisWindowIndex = analysisConfig.analysisWindowIndex;
    spectrogramFocusHz = view.focusHz;
    spectrogramSpanHz = view.spanHz;
    const focusSlider = document.getElementById('spectrogramFocusSlider');
    const zoomSlider = document.getElementById('spectrogramZoomSlider');
    const focusDown = document.getElementById('spectrogramFocusDown');
    const focusUp = document.getElementById('spectrogramFocusUp');
    const zoomOut = document.getElementById('spectrogramZoomOut');
    const zoomIn = document.getElementById('spectrogramZoomIn');
    const focusValue = document.getElementById('spectrogramFocusValue');
    const zoomValue = document.getElementById('spectrogramZoomValue');
    const analysisWindowKnob = document.getElementById('spectrogramAnalysisWindowKnob');
    const analysisWindowDown = document.getElementById('spectrogramAnalysisWindowDown');
    const analysisWindowUp = document.getElementById('spectrogramAnalysisWindowUp');
    const analysisWindowValue = document.getElementById('spectrogramAnalysisWindowValue');
    const colorContextKnob = document.getElementById('spectrogramColorContextKnob');
    const colorContextDown = document.getElementById('spectrogramColorContextDown');
    const colorContextUp = document.getElementById('spectrogramColorContextUp');
    const colorContextValue = document.getElementById('spectrogramColorContextValue');
    const focusedAnalysisKnob = document.getElementById('spectrogramFocusedAnalysisKnob');
    const focusedAnalysisDown = document.getElementById('spectrogramFocusedAnalysisDown');
    const focusedAnalysisUp = document.getElementById('spectrogramFocusedAnalysisUp');
    const focusedAnalysisValue = document.getElementById('spectrogramFocusedAnalysisValue');
    const rangeLabel = document.getElementById('spectrogramRangeLabel');
    const minimumLabel = formatSpectrogramHz(view.minimumHz);
    const maximumLabel = formatSpectrogramHz(view.maximumHz);
    if(focusSlider) {
        focusSlider.value = String(view.focusHz);
        focusSlider.setAttribute(
            'aria-valuetext',
            view.spanDisabled ? 'Full scope' : `${view.focusHz} Hz`,
        );
    }
    if(zoomSlider) {
        zoomSlider.max = String(Math.max(1, view.maximumSpanHz));
        zoomSlider.value = String(view.spanDisabled ? 1 : view.spanHz);
        zoomSlider.disabled = view.spanDisabled;
        zoomSlider.setAttribute(
            'aria-valuetext',
            view.zoomed ? `Zoomed to a ${view.spanHz} Hz view, ${minimumLabel} to ${maximumLabel} Hz` : 'Full scope',
        );
    }
    if(zoomOut) zoomOut.disabled = view.spanDisabled || view.spanHz >= view.maximumSpanHz;
    if(zoomIn) zoomIn.disabled = view.spanDisabled || view.spanHz <= 1;
    if(focusDown) focusDown.disabled = view.focusHz <= 0;
    if(focusUp) focusUp.disabled = view.focusHz >= SPECTROGRAM_FOCUS_MAX_HZ;
    if(focusValue) {
        focusValue.textContent = view.spanDisabled ? 'Full scope' : `${view.focusHz} Hz`;
    }
    if(zoomValue) {
        zoomValue.textContent = view.zoomed
            ? `${view.spanHz} Hz view (${minimumLabel}–${maximumLabel})`
            : `Full 0–${SPECTROGRAM_MAX_HZ} Hz`;
    }
    if(rangeLabel) rangeLabel.textContent = `${minimumLabel}–${maximumLabel} Hz`;
    syncSpectrogramKnob(
        analysisWindowKnob,
        analysisConfig.analysisWindowIndex,
        SPECTROGRAM_ANALYSIS_FFT_SIZES.length - 1,
        `${analysisConfig.analysisWindowLabel}, ${(analysisConfig.windowDurationMs / 1000).toFixed(3)} seconds, ${analysisConfig.binSpacingHz.toFixed(3)} hertz resolution`,
    );
    if(analysisWindowDown) analysisWindowDown.disabled = analysisConfig.analysisWindowIndex <= 0;
    if(analysisWindowUp) {
        analysisWindowUp.disabled = analysisConfig.analysisWindowIndex >= SPECTROGRAM_ANALYSIS_FFT_SIZES.length - 1;
    }
    if(analysisWindowValue) {
        analysisWindowValue.textContent = `${analysisConfig.analysisWindowLabel} · ${(analysisConfig.windowDurationMs / 1000).toFixed(3)} s`;
    }
    const colorContext = FFT_HELPERS.spectrogramColorContextConfig(spectrogramColorContextLevel);
    spectrogramColorContextLevel = colorContext.index;
    const colorContextDetail = colorContext.index === 0
        ? 'full reference'
        : (colorContext.index === 4 ? 'visible band' : `${Math.round(colorContext.localBlend * 100)}% visible`);
    syncSpectrogramKnob(
        colorContextKnob,
        colorContext.index,
        4,
        `${colorContext.label}, ${colorContextDetail}`,
    );
    if(colorContextDown) colorContextDown.disabled = colorContext.index <= 0;
    if(colorContextUp) colorContextUp.disabled = colorContext.index >= 4;
    if(colorContextValue) colorContextValue.textContent = `${colorContext.label} · ${colorContextDetail}`;
    const focusedAnalysis = analysisConfig.focused;
    spectrogramFocusedAnalysisIndex = focusedAnalysis.index;
    const focusedDetail = focusedAnalysis.enabled
        ? `${focusedAnalysis.oversamplingFactor}× grid · ${focusedAnalysis.evaluationSpacingHz.toFixed(4)} Hz`
        : (
            focusedAnalysis.index === 0
                ? 'full FFT'
                : (focusedAnalysis.reason === 'point_limit' ? 'band too wide' : 'zoom required')
        );
    syncSpectrogramKnob(
        focusedAnalysisKnob,
        focusedAnalysis.index,
        3,
        `${focusedAnalysis.label}, ${focusedDetail}`,
    );
    if(focusedAnalysisDown) focusedAnalysisDown.disabled = focusedAnalysis.index <= 0;
    if(focusedAnalysisUp) focusedAnalysisUp.disabled = focusedAnalysis.index >= 3;
    if(focusedAnalysisValue) {
        focusedAnalysisValue.textContent = `${focusedAnalysis.label} · ${focusedDetail}`;
    }
    syncSpectrogramResolutionLabel();
}

function rebuildAllSpectrogramRasters(nowMs = currentSpectrogramDisplayClockMs()) {
    if(!flightdeckRendererActive('spectrogram') && !experimentBlockActive('spectrogram')) return false;
    const targetRows = currentSpectrogramFrequencyView().zoomed
        ? SPECTROGRAM_RASTER_ZOOM_ROWS
        : SPECTROGRAM_RASTER_FULL_ROWS;
    const visibleStates = spectrogramGridEnabled
        ? [wholeHeadSpectrogramState, ...spectrogramStates]
        : [wholeHeadSpectrogramState];
    visibleStates.forEach(state => {
        if(state.raster.height !== targetRows) state.raster.height = targetRows;
        rebuildSpectrogramRaster(state, nowMs);
    });
    return true;
}

function scheduleSpectrogramRasterRebuild() {
    if(spectrogramRasterRebuildTimer !== null) clearTimeout(spectrogramRasterRebuildTimer);
    spectrogramRasterRebuildTimer = setTimeout(() => {
        spectrogramRasterRebuildTimer = null;
        if(!flightdeckRendererActive('spectrogram') && !experimentBlockActive('spectrogram')) return;
        rebuildAllSpectrogramRasters();
        drawSpectrogram(true);
    }, 60);
}

function recomputeFocusedSpectrogramIfNeeded() {
    if(spectrogramFocusedAnalysisIndex <= 0) return false;
    beginSpectrogramReanalysis();
    return true;
}

function beginSpectrogramReanalysis() {
    spectrogramResumeHistoryRequestId += 1;
    spectrogramResumeHistoryInFlight = false;
    if(flightdeckRendererActive('spectrogram')) {
        spectrogramAnalysisRecomputeInFlight = true;
        drawSpectrogram(true);
        hydrateSpectrogramFromRecentHistory(currentSpectrogramDisplayClockMs());
        return;
    }
    spectrogramAnalysisRecomputeInFlight = false;
    resetSpectrogramState();
    updateSpectrogramFromBuffer(true);
}

window.updateSpectrogramFocus = function(value) {
    const sliderValue = value ?? document.getElementById('spectrogramFocusSlider')?.value;
    const previousView = currentSpectrogramFrequencyView();
    const preliminaryView = currentSpectrogramFrequencyView(sliderValue, spectrogramSpanHz);
    const requestedSpan = previousView.spanDisabled && !preliminaryView.spanDisabled
        ? preliminaryView.maximumSpanHz
        : spectrogramSpanHz;
    const view = currentSpectrogramFrequencyView(sliderValue, requestedSpan);
    spectrogramFocusHz = view.focusHz;
    spectrogramSpanHz = view.spanHz;
    const recomputing = recomputeFocusedSpectrogramIfNeeded();
    syncSpectrogramFrequencyControls();
    if(!recomputing) scheduleSpectrogramRasterRebuild();
    spectrogramLastRenderAtMs = 0;
    drawSpectrogram(true);
    return view;
};

window.updateSpectrogramZoom = function(value) {
    const sliderValue = value ?? document.getElementById('spectrogramZoomSlider')?.value;
    const view = currentSpectrogramFrequencyView(spectrogramFocusHz, sliderValue);
    spectrogramSpanHz = view.spanHz;
    const recomputing = recomputeFocusedSpectrogramIfNeeded();
    syncSpectrogramFrequencyControls();
    if(!recomputing) scheduleSpectrogramRasterRebuild();
    spectrogramLastRenderAtMs = 0;
    drawSpectrogram(true);
    return view;
};

window.updateSpectrogramAnalysisWindow = function(value) {
    const sliderValue = value ?? document.getElementById('spectrogramAnalysisWindowKnob')?.getAttribute('aria-valuenow');
    const sampleRate = Math.max(1, Number(spectrogramSampleRateHz) || eegDisplaySampleRateHz || 125);
    const selection = FFT_HELPERS.spectrogramAnalysisWindowConfig(
        sliderValue,
        sampleRate,
        { fftSizes: SPECTROGRAM_ANALYSIS_FFT_SIZES, defaultIndex: 1 },
    );
    if(selection.index === spectrogramAnalysisWindowIndex) {
        syncSpectrogramFrequencyControls();
        return { ...currentSpectrogramAnalysisConfig() };
    }
    spectrogramAnalysisWindowIndex = selection.index;
    syncSpectrogramFrequencyControls();
    if(flightdeckRendererActive('spectrogram') || experimentBlockActive('spectrogram')) {
        beginSpectrogramReanalysis();
    } else {
        resetSpectrogramState();
    }
    drawSpectrogram(true);
    return { ...currentSpectrogramAnalysisConfig() };
};

window.updateSpectrogramColorContext = function(value) {
    const requested = value ?? document.getElementById('spectrogramColorContextKnob')?.getAttribute('aria-valuenow');
    const context = FFT_HELPERS.spectrogramColorContextConfig(requested);
    spectrogramColorContextLevel = context.index;
    spectrogramColorContextLastRefreshAtMs = currentSpectrogramServerClockMs();
    syncSpectrogramFrequencyControls();
    rebuildAllSpectrogramRasters();
    drawSpectrogram(true);
    return { ...context };
};

window.updateSpectrogramFocusedAnalysis = function(value) {
    const requested = value
        ?? document.getElementById('spectrogramFocusedAnalysisKnob')?.getAttribute('aria-valuenow');
    const requestedIndex = Math.max(0, Math.min(3, Math.round(Number(requested) || 0)));
    if(requestedIndex === spectrogramFocusedAnalysisIndex) {
        syncSpectrogramFrequencyControls();
        return { ...currentSpectrogramAnalysisConfig().focused };
    }
    spectrogramFocusedAnalysisIndex = requestedIndex;
    syncSpectrogramFrequencyControls();
    if(flightdeckRendererActive('spectrogram') || experimentBlockActive('spectrogram')) {
        beginSpectrogramReanalysis();
    } else {
        resetSpectrogramState();
    }
    drawSpectrogram(true);
    return { ...currentSpectrogramAnalysisConfig().focused };
};

window.adjustSpectrogramFocusedAnalysis = function(delta) {
    const adjustment = Math.sign(Number(delta) || 0);
    if(adjustment === 0) return { ...currentSpectrogramAnalysisConfig().focused };
    return window.updateSpectrogramFocusedAnalysis(
        spectrogramFocusedAnalysisIndex + adjustment,
    );
};

window.adjustSpectrogramColorContext = function(delta) {
    const adjustment = Math.sign(Number(delta) || 0);
    if(adjustment === 0) return FFT_HELPERS.spectrogramColorContextConfig(spectrogramColorContextLevel);
    return window.updateSpectrogramColorContext(spectrogramColorContextLevel + adjustment);
};

window.adjustSpectrogramAnalysisWindow = function(delta) {
    const adjustment = Math.sign(Number(delta) || 0);
    if(adjustment === 0) return { ...currentSpectrogramAnalysisConfig() };
    return window.updateSpectrogramAnalysisWindow(
        spectrogramAnalysisWindowIndex + adjustment,
    );
};

window.adjustSpectrogramZoom = function(delta) {
    const view = currentSpectrogramFrequencyView();
    if(view.spanDisabled) return view;
    const adjustment = Math.sign(Number(delta) || 0);
    if(adjustment === 0) return view;
    const nextSpan = Math.max(1, Math.min(view.maximumSpanHz, view.spanHz - adjustment));
    return window.updateSpectrogramZoom(nextSpan);
};

window.adjustSpectrogramFocus = function(delta) {
    const view = currentSpectrogramFrequencyView();
    const adjustment = Math.sign(Number(delta) || 0);
    if(adjustment === 0) return view;
    const nextFocus = Math.max(0, Math.min(
        SPECTROGRAM_FOCUS_MAX_HZ,
        view.focusHz + adjustment,
    ));
    return window.updateSpectrogramFocus(nextFocus);
};

function currentFftFrequencyView(sampleRate = eegFftSampleRateHz) {
    const maximumHz = fftAxisMaxHz(sampleRate);
    const focusMaximumHz = Math.min(maximumHz, fftNyquistHz(sampleRate));
    const focus = fftFocusHz === null ? focusMaximumHz : fftFocusHz;
    return FFT_HELPERS.fftFrequencyView(focus, fftScopeHz, maximumHz, { focusMaximumHz });
}

function scheduleFftControlDraw() {
    if(fftControlDrawFrame !== null) return;
    fftControlDrawFrame = requestAnimationFrame(() => {
        fftControlDrawFrame = null;
        window.drawFFT(true);
    });
}

function syncFftFrequencyControls() {
    const sampleRate = Math.max(1, Number(eegFftSampleRateHz) || eegDisplaySampleRateHz || 125);
    const view = currentFftFrequencyView(sampleRate);
    const focusMaximumHz = Math.min(fftAxisMaxHz(sampleRate), fftNyquistHz(sampleRate));
    fftFocusHz = view.spanDisabled ? null : view.focusHz;
    fftScopeHz = view.spanHz;
    const focusSlider = document.getElementById('fftFocusSlider');
    const scopeSlider = document.getElementById('fftScopeSlider');
    const focusValue = document.getElementById('fftFocusValue');
    const scopeValue = document.getElementById('fftScopeValue');
    if(focusSlider) {
        focusSlider.max = String(focusMaximumHz);
        focusSlider.value = String(view.focusHz);
    }
    if(scopeSlider) {
        scopeSlider.max = String(Math.max(1, view.maximumSpanHz));
        scopeSlider.value = String(view.spanDisabled ? 1 : view.spanHz);
        scopeSlider.disabled = view.spanDisabled;
    }
    const fmt = value => Number.isInteger(value) ? String(value) : value.toFixed(1);
    if(focusValue) focusValue.textContent = view.zoomed
        ? `${fmt(view.focusHz)} Hz`
        : `Full scope · ${fmt(view.focusHz)} Hz endpoint`;
    if(scopeValue) scopeValue.textContent = view.zoomed
        ? `${fmt(view.spanHz)} Hz view (${fmt(view.minimumHz)}–${fmt(view.maximumHz)})`
        : `Full 0–${fmt(view.maximumHz)} Hz`;
    const down = document.getElementById('fftFocusDown');
    const up = document.getElementById('fftFocusUp');
    const out = document.getElementById('fftScopeOut');
    const inside = document.getElementById('fftScopeIn');
    if(down) down.disabled = view.focusHz <= 0;
    if(up) up.disabled = view.focusHz >= focusMaximumHz;
    if(out) out.disabled = view.spanDisabled || view.spanHz <= 1;
    if(inside) inside.disabled = view.spanDisabled || view.spanHz >= view.maximumSpanHz;
    const stability = FFT_HELPERS.fftTimeStabilityConfig(fftTimeStabilityIndex);
    const stabilityDetail = stability.durationSeconds > 0
        ? `${stability.label} stability (${stability.durationSeconds} s linear-power mean)`
        : `${stability.label} stability (latest window)`;
    const focusedGrid = FFT_HELPERS.fftFocusedFrequencyGrid(
        view,
        sampleRate,
        FFT_SIZE,
        (FFT_SIZE / 2) - 1,
    );
    const frequencyDetail = focusedGrid.enabled
        ? `${focusedGrid.pointCount} focused points · ${focusedGrid.evaluationSpacingHz.toFixed(4)} Hz evaluation spacing · ${focusedGrid.effectiveBandwidthHz.toFixed(3)} Hz effective bandwidth`
        : `${(FFT_SIZE / 2) - 1} native points · ${(sampleRate / FFT_SIZE).toFixed(3)} Hz native spacing`;
    const resolution = document.getElementById('fftResolutionLabel');
    if(resolution) resolution.textContent = `${FFT_SIZE}-sample Hann FFT · ${frequencyDetail} · ${stabilityDetail}`;
    return view;
}

function currentFftTimeStability() {
    return FFT_HELPERS.fftTimeStabilityConfig(fftTimeStabilityIndex);
}

function syncFftTimeStabilityControls() {
    const config = currentFftTimeStability();
    fftTimeStabilityIndex = config.index;
    const detail = config.durationSeconds > 0 ? `${config.durationSeconds} s mean` : 'latest';
    const knob = document.getElementById('fftTimeStabilityKnob');
    const value = document.getElementById('fftTimeStabilityValue');
    const down = document.getElementById('fftTimeStabilityDown');
    const up = document.getElementById('fftTimeStabilityUp');
    syncSpectrogramKnob(
        knob,
        config.index,
        2,
        `${config.label}, ${config.durationSeconds > 0 ? `${config.durationSeconds} second linear-power mean` : 'latest FFT window'}`,
    );
    if(value) value.textContent = `${config.label} · ${detail}`;
    if(down) down.disabled = config.index <= 0;
    if(up) up.disabled = config.index >= 2;
    syncFftFrequencyControls();
    return config;
}

window.updateFftFocus = function(value) {
    const sampleRate = Math.max(1, Number(eegFftSampleRateHz) || eegDisplaySampleRateHz || 125);
    const maximumHz = fftAxisMaxHz(sampleRate);
    const focusMaximumHz = Math.min(maximumHz, fftNyquistHz(sampleRate));
    const requested = value ?? document.getElementById('fftFocusSlider')?.value;
    const previous = currentFftFrequencyView(sampleRate);
    const preliminary = FFT_HELPERS.fftFrequencyView(
        requested,
        fftScopeHz,
        maximumHz,
        { focusMaximumHz },
    );
    fftScopeHz = previous.spanDisabled && !preliminary.spanDisabled
        ? preliminary.maximumSpanHz
        : fftScopeHz;
    fftFocusHz = Number(requested);
    const view = syncFftFrequencyControls();
    scheduleFftControlDraw();
    return view;
};

window.updateFftScope = function(value) {
    fftScopeHz = Number(value ?? document.getElementById('fftScopeSlider')?.value);
    const view = syncFftFrequencyControls();
    scheduleFftControlDraw();
    return view;
};

window.adjustFftFocus = function(delta) {
    const view = currentFftFrequencyView();
    return window.updateFftFocus(view.focusHz + Math.sign(Number(delta) || 0));
};

window.adjustFftScope = function(delta) {
    const view = currentFftFrequencyView();
    if(view.spanDisabled) return view;
    return window.updateFftScope(
        Math.max(1, Math.min(view.maximumSpanHz, view.spanHz + Math.sign(Number(delta) || 0))),
    );
};

window.getFftFrequencyView = () => ({ ...currentFftFrequencyView() });
window.getFftTimeStability = () => ({ ...currentFftTimeStability() });

window.updateFftTimeStability = function(value) {
    const requested = value ?? document.getElementById('fftTimeStabilityKnob')?.getAttribute('aria-valuenow');
    fftTimeStabilityIndex = FFT_HELPERS.fftTimeStabilityConfig(requested).index;
    const config = syncFftTimeStabilityControls();
    window.drawFFT(true);
    return { ...config };
};

window.adjustFftTimeStability = function(delta) {
    return window.updateFftTimeStability(
        fftTimeStabilityIndex + Math.sign(Number(delta) || 0),
    );
};

syncFftTimeStabilityControls();

window.getSpectrogramFrequencyView = () => ({ ...currentSpectrogramFrequencyView() });
window.getSpectrogramAnalysisWindow = () => ({ ...currentSpectrogramAnalysisConfig() });
window.getSpectrogramFocusedAnalysis = () => ({ ...currentSpectrogramAnalysisConfig().focused });
window.getSpectrogramColorContext = () => ({
    ...FFT_HELPERS.spectrogramColorContextConfig(spectrogramColorContextLevel),
    bounds: { ...(wholeHeadSpectrogramState?.colorBounds || {}) },
});

window.updateSpectrogramScaleMode = function() {
    spectrogramScaleMode = document.getElementById('spectrogramScaleToggle')?.checked === true
        ? 'db'
        : 'linear';
    const label = document.getElementById('spectrogramScaleLabel');
    if(label) label.textContent = spectrogramScaleMode === 'db' ? 'dB' : 'Linear';
    const unit = document.getElementById('spectrogramUnitLabel');
    if(unit) unit.textContent = spectrogramScaleMode === 'db'
        ? 'PSD · dB re 1 µV²/Hz'
        : 'PSD · µV²/Hz';
    rebuildAllSpectrogramRasters();
    drawSpectrogram(true);
};

window.updateSpectrogramGridVisibility = function() {
    spectrogramGridEnabled = document.getElementById('gridSpectrogramToggle')?.checked === true;
    const section = document.getElementById('spectrogramGridSection');
    if(section) section.hidden = !spectrogramGridEnabled;
    setTimeout(() => {
        if(spectrogramGridEnabled) rebuildAllSpectrogramRasters();
        resizeFFTCanvas();
        drawSpectrogram(true);
    }, 0);
};

window.updateSpectrogramGridLinesVisibility = function() {
    spectrogramGridLinesEnabled = document.getElementById('spectrogramGridLinesToggle')?.checked === true;
    drawSpectrogram(true);
    return spectrogramGridLinesEnabled;
};

installSpectrogramKnob('spectrogramAnalysisWindowKnob', value => {
    window.updateSpectrogramAnalysisWindow(value);
});
installSpectrogramKnob('spectrogramColorContextKnob', value => {
    window.updateSpectrogramColorContext(value);
});
installSpectrogramKnob('spectrogramFocusedAnalysisKnob', value => {
    window.updateSpectrogramFocusedAnalysis(value);
});
installSpectrogramKnob('fftTimeStabilityKnob', value => {
    window.updateFftTimeStability(value);
});
syncSpectrogramFilterControls();
syncSpectrogramFrequencyControls();

function computeFFT(re, normalizationSize = re.length) {
    const N = re.length;
    const im = new Array(N).fill(0);
    let j = 0;
    for (let i = 1; i < N; i++) {
        let bit = N >> 1;
        for (; j & bit; bit >>= 1) j ^= bit;
        j ^= bit;
        if (i < j) {
            const tr = re[i];
            re[i] = re[j];
            re[j] = tr;
        }
    }
    for (let len = 2; len <= N; len <<= 1) {
        const angle = -2 * Math.PI / len;
        const wLenR = Math.cos(angle);
        const wLenI = Math.sin(angle);
        for (let i = 0; i < N; i += len) {
            let wr = 1;
            let wi = 0;
            for (let j = 0; j < len / 2; j++) {
                const uR = re[i + j];
                const uI = im[i + j];
                const vR = re[i + j + len / 2] * wr - im[i + j + len / 2] * wi;
                const vI = re[i + j + len / 2] * wi + im[i + j + len / 2] * wr;
                re[i + j] = uR + vR;
                im[i + j] = uI + vI;
                re[i + j + len / 2] = uR - vR;
                im[i + j + len / 2] = uI - vI;
                const nextWr = wr * wLenR - wi * wLenI;
                wi = wr * wLenI + wi * wLenR;
                wr = nextWr;
            }
        }
    }
    const amplitudeNormalization = 4 / Math.max(1, Number(normalizationSize) || N);
    let mags = new Array(N/2);
    for(let i=0; i<N/2; i++) mags[i] = amplitudeNormalization * Math.sqrt(re[i]*re[i] + im[i]*im[i]);
    return mags;
}

function resizeFFTCanvas() {
    if(fftCanvas) {
        const wrap = fftCanvas.parentElement;
        fftCanvas.width = wrap.clientWidth;
        fftCanvas.height = wrap.clientHeight;
    }
    const fftCanvasWhitened = document.getElementById('fftCanvasWhitened');
    if (fftCanvasWhitened) {
        const wrap = fftCanvasWhitened.parentElement;
        fftCanvasWhitened.width = wrap.clientWidth;
        fftCanvasWhitened.height = wrap.clientHeight;
    }
    const primarySpectrogramWrapper = document.getElementById('spectrogramWrapper');
    let primarySpectrogramPlotAspectRatio = null;
    if(primarySpectrogramWrapper?.clientWidth > 0 && primarySpectrogramWrapper?.clientHeight > 0) {
        const primaryLayout = SPECTROGRAM_LAYOUT.primary;
        const primaryPlotWidth = primarySpectrogramWrapper.clientWidth
            - primaryLayout.left
            - primaryLayout.right;
        const primaryPlotHeight = primarySpectrogramWrapper.clientHeight
            - primaryLayout.top
            - primaryLayout.bottom;
        primarySpectrogramPlotAspectRatio = primaryPlotWidth / primaryPlotHeight;
    }
    if(spectrogramGrid && Number.isFinite(primarySpectrogramPlotAspectRatio)) {
        spectrogramGrid.style.setProperty(
            '--spectrogram-primary-aspect-ratio',
            String(primarySpectrogramPlotAspectRatio),
        );
    }
    for(let i=0; i<16; i++) {
        const w = document.getElementById(`chFftWrapper${i}`);
        if(w && w.clientWidth > 0) {
            gridFFTCanvases[i].width = w.clientWidth;
            gridFFTCanvases[i].height = w.clientHeight;
        }
        const spectrogramWrapper = document.getElementById(`spectrogramGridWrapper${i}`);
        if(spectrogramWrapper && spectrogramWrapper.clientWidth > 0) {
            if(Number.isFinite(primarySpectrogramPlotAspectRatio)) {
                const compactLayout = SPECTROGRAM_LAYOUT.compact;
                const compactPlotWidth = Math.max(
                    1,
                    spectrogramWrapper.clientWidth - compactLayout.left - compactLayout.right,
                );
                const proportionalPlotHeight = compactPlotWidth / primarySpectrogramPlotAspectRatio;
                spectrogramWrapper.style.height = `${Math.round(
                    proportionalPlotHeight + compactLayout.top + compactLayout.bottom,
                )}px`;
            }
            spectrogramGridCanvases[i].width = spectrogramWrapper.clientWidth;
            spectrogramGridCanvases[i].height = spectrogramWrapper.clientHeight;
        }
    }
    drawSpectrogram();
    drawPhase50Diagnostic();
    drawCoherentWaveform();
}

function drawRailedFftNotice(ctx, canvas, label = 'RAILED') {
    if(!ctx || !canvas) return;
    const W = canvas.width;
    const H = canvas.height;
    ctx.clearRect(0, 0, W, H);
    ctx.fillStyle = 'rgba(15,23,42,0.92)';
    ctx.fillRect(0, 0, W, H);
    ctx.fillStyle = '#ef4444';
    ctx.font = `${Math.max(12, Math.min(18, Math.round(H * 0.13)))}px 'JetBrains Mono', monospace`;
    ctx.textAlign = 'center';
    ctx.textBaseline = 'middle';
    ctx.fillText(label, W / 2, H / 2);
}

// The running condition's folded frequency, from the served registry only.
function experimentRefreshFold(sampleRate) {
    const refreshRate = Number(window.experimentActiveRefreshRateHz);
    if(!Number.isFinite(refreshRate) || refreshRate <= 0) return { status: 'waiting' };
    loadExperimentRefreshH1Controls();
    return FFT_HELPERS.servedRefreshFold({
        controls: experimentRefreshH1Controls,
        rateHz: refreshRate,
        sampleRateHz: sampleRate,
    });
}

function resetExperimentPolarSignalDisplay() {
    experimentPolarBuffer = [];
    experimentPolarSampleClock = 0;
    experimentPolarLastDrawAt = 0;
    if(experimentBlockActive('polar')) {
        experimentPolarProbes.forEach(spec => drawExperimentPolarWaiting(spec, `Waiting for ${POLAR_BUFFER_SIZE} samples`, 'waiting_samples'));
    }
}

function syncExperimentPolarFilterControls() {
    document.querySelectorAll('#experimentPolarFilterSegmentedControl button').forEach(button => {
        const active = button.dataset.value === experimentPolarFilterMode;
        const pending = button.dataset.value === experimentPolarPendingFilterMode;
        button.classList.toggle('active', active);
        button.classList.toggle('pending', pending);
        button.setAttribute('aria-pressed', active ? 'true' : 'false');
        button.setAttribute('aria-busy', pending ? 'true' : 'false');
    });
    const filterLabel = document.getElementById('experimentPolarFilterLabel');
    if(filterLabel) filterLabel.textContent = experimentPolarPendingFilterMode
        ? `Switching ${filterModeLabel(experimentPolarFilterMode)} -> ${filterModeLabel(experimentPolarPendingFilterMode)}; FFT/spectrogram unchanged`
        : `${filterModeLabel(experimentPolarFilterMode)} · independent display filter`;
    const status = document.getElementById('experimentPolarModeStatus');
    if(status) status.textContent = `${document.getElementById('gridExperimentPolarToggle')?.checked ? '16 electrode grid' : 'Mean of usable channels'} · ${filterModeLabel(experimentPolarFilterMode)} filter · display only`;
}

function syncExperimentPolarMetadata(source = {}) {
    if(typeof source.polar_filter_mode === 'string') {
        const nextMode = source.polar_filter_mode;
        if(['raw', 'notch', 'hp', 'full'].includes(nextMode)) {
            if(nextMode !== experimentPolarFilterMode) resetExperimentPolarSignalDisplay();
            experimentPolarFilterMode = nextMode;
            if(experimentPolarPendingFilterMode === nextMode) experimentPolarPendingFilterMode = null;
        }
    }
    const nextRate = Number(source.polar_sample_rate_hz);
    if(Number.isFinite(nextRate) && nextRate > 0 && nextRate !== experimentPolarSampleRateHz) {
        experimentPolarSampleRateHz = nextRate;
        resetExperimentPolarSignalDisplay();
    } else if(Number.isFinite(nextRate) && nextRate > 0) {
        experimentPolarSampleRateHz = nextRate;
    }
    syncExperimentPolarFilterControls();
}

window.setExperimentPolarFilterMode = function(mode) {
    const requested = String(mode || '').trim().toLowerCase();
    if(!['raw', 'notch', 'hp', 'full'].includes(requested)) return false;
    if(requested === experimentPolarFilterMode && !experimentPolarPendingFilterMode) return true;
    if(requested === experimentPolarPendingFilterMode) return true;
    experimentPolarPendingFilterMode = requested;
    syncExperimentPolarFilterControls();
    if(!sendWsConfig({ polar_filter_mode: requested })) {
        experimentPolarPendingFilterMode = null;
        syncExperimentPolarFilterControls();
        return false;
    }
    return true;
};

window.updateExperimentPolarGridVisibility = function() {
    const gridMode = document.getElementById('gridExperimentPolarToggle')?.checked === true;
    document.getElementById('experimentPolarRow')?.classList.toggle('experiment-polar-row--grid', gridMode);
    experimentPolarProbes.forEach(spec => {
        if(spec.canvas) spec.canvas.hidden = gridMode;
        if(spec.grid) spec.grid.hidden = !gridMode;
    });
    syncExperimentPolarFilterControls();
    drawExperimentPolarProbes(true);
};

function experimentPolarPhasor(channelIndices, frequency, sampleRate) {
    const samples = experimentPolarBuffer;
    if(samples.length < POLAR_BUFFER_SIZE || !channelIndices.length) return null;
    const absoluteStart = experimentPolarSampleClock - samples.length;
    const values = samples.map(sample => {
        const finite = channelIndices
            .filter(channelIndex => !channelIsRailed(channelIndex + 1))
            .map(channelIndex => Number(sample?.[channelIndex]))
            .filter(Number.isFinite);
        return finite.length
            ? finite.reduce((sum, item) => sum + item, 0) / finite.length
            : Number.NaN;
    });
    return FFT_HELPERS.phaseFoldPhasor(
        values,
        frequency,
        sampleRate,
        absoluteStart,
        POLAR_PHASE_BIN_COUNT,
    );
}

function sizeExperimentPolarCanvas(canvas, compact = false) {
    const wrapper = canvas.parentElement;
    const width = Math.max(1, Math.floor(wrapper?.clientWidth || canvas.width || 1));
    const height = Math.max(compact ? 150 : 220, Math.floor(canvas.clientHeight || (compact ? 170 : 280)));
    if(canvas.width !== width) canvas.width = width;
    if(canvas.height !== height) canvas.height = height;
    return { width, height };
}

function drawExperimentPolarWaiting(spec, message, legendStatus = 'waiting') {
    if(spec.kind === 'refresh') setExperimentRefreshCompareNote(FFT_HELPERS.refreshContrastLegendText({ status: legendStatus }));
    const gridMode = document.getElementById('gridExperimentPolarToggle')?.checked === true;
    if(spec.ctx && spec.canvas) {
        const { width, height } = sizeExperimentPolarCanvas(spec.canvas);
        spec.ctx.clearRect(0, 0, width, height);
        spec.ctx.fillStyle = '#070b16';
        spec.ctx.fillRect(0, 0, width, height);
        spec.ctx.fillStyle = '#94a3b8';
        spec.ctx.font = "12px 'JetBrains Mono', monospace";
        spec.ctx.textAlign = 'center';
        spec.ctx.textBaseline = 'middle';
        spec.ctx.fillText(message, width / 2, height / 2);
    }
    if(gridMode) spec.gridCanvases.forEach(item => {
        const { width, height } = sizeExperimentPolarCanvas(item.canvas, true);
        item.ctx.clearRect(0, 0, width, height);
        item.ctx.fillStyle = '#070b16';
        item.ctx.fillRect(0, 0, width, height);
        item.ctx.fillStyle = '#64748b';
        item.ctx.font = "9px 'JetBrains Mono', monospace";
        item.ctx.textAlign = 'center';
        item.ctx.fillText(message, width / 2, height / 2);
    });
    if(spec.status) spec.status.textContent = message;
}

function drawExperimentPolarTrace(ctx, canvas, result, scaleUv, color, { compact = false, comparison = null } = {}) {
    const { width, height } = sizeExperimentPolarCanvas(canvas, compact);
    const centerX = width / 2;
    const centerY = height / 2;
    const radius = Math.max(34, Math.min(width, height) * (compact ? 0.37 : 0.36));
    const baseline = radius * 0.63;
    const excursion = radius * 0.30;
    ctx.clearRect(0, 0, width, height);
    ctx.fillStyle = '#070b16';
    ctx.fillRect(0, 0, width, height);
    ctx.strokeStyle = 'rgba(148,163,184,0.22)';
    ctx.lineWidth = 1;
    for(const fraction of [0.33, 0.63, 0.93]) {
        ctx.beginPath();
        ctx.arc(centerX, centerY, radius * fraction, 0, Math.PI * 2);
        ctx.stroke();
    }
    for(let quadrant = 0; quadrant < 4; quadrant++) {
        const theta = -Math.PI / 2 + quadrant * Math.PI / 2;
        ctx.beginPath();
        ctx.moveTo(centerX, centerY);
        ctx.lineTo(centerX + radius * Math.cos(theta), centerY + radius * Math.sin(theta));
        ctx.stroke();
        if(!compact) {
            ctx.fillStyle = '#64748b';
            ctx.font = "9px 'JetBrains Mono', monospace";
            ctx.textAlign = 'center';
            ctx.fillText(`${quadrant * 90}°`, centerX + (radius + 13) * Math.cos(theta), centerY + (radius + 13) * Math.sin(theta) + 3);
        }
    }
    if(comparison?.result) {
        // The contrast condition's fold of the same live window, dashed, under
        // the running condition's.
        ctx.save();
        ctx.setLineDash(compact ? [3, 3] : [6, 4]);
        ctx.beginPath();
        comparison.result.waveform.forEach((value, index) => {
            const theta = -Math.PI / 2 + (index / POLAR_PHASE_BIN_COUNT) * Math.PI * 2;
            const radial = baseline + excursion * value / Math.max(scaleUv, 1e-9);
            const x = centerX + radial * Math.cos(theta);
            const y = centerY + radial * Math.sin(theta);
            if(index) ctx.lineTo(x, y); else ctx.moveTo(x, y);
        });
        ctx.closePath();
        ctx.strokeStyle = comparison.color || '#fbbf24';
        ctx.lineWidth = compact ? 1.1 : 1.6;
        ctx.stroke();
        ctx.restore();
    }
    ctx.beginPath();
    result.waveform.forEach((value, index) => {
        const theta = -Math.PI / 2 + (index / POLAR_PHASE_BIN_COUNT) * Math.PI * 2;
        const radial = baseline + excursion * value / Math.max(scaleUv, 1e-9);
        const x = centerX + radial * Math.cos(theta);
        const y = centerY + radial * Math.sin(theta);
        if(index) ctx.lineTo(x, y); else ctx.moveTo(x, y);
    });
    ctx.closePath();
    ctx.strokeStyle = color;
    ctx.lineWidth = compact ? 1.4 : 2;
    ctx.stroke();
    const peakTheta = -Math.PI / 2 + result.phaseRad;
    const peakRadius = baseline + excursion * result.amplitudeUv / Math.max(scaleUv, 1e-9);
    ctx.beginPath();
    ctx.arc(centerX + peakRadius * Math.cos(peakTheta), centerY + peakRadius * Math.sin(peakTheta), compact ? 2.2 : 3.2, 0, Math.PI * 2);
    ctx.fillStyle = color;
    ctx.fill();
    ctx.fillStyle = '#cbd5e1';
    ctx.font = `${compact ? 8 : 10}px 'JetBrains Mono', monospace`;
    ctx.textAlign = 'center';
    const phaseDegrees = ((result.phaseRad * 180 / Math.PI) + 360) % 360;
    ctx.fillText(`${result.amplitudeUv.toFixed(2)} µVpk · ${phaseDegrees.toFixed(0)}°`, centerX, height - (compact ? 5 : 8));
}

// (redefined by the operator) the Refresh H1 card
// draws the running condition in red and ONE contrast condition in green
// (dashed). The contrast is a collision-safe control for the running
// condition from the frozen control registry, served read-only by
// GET /api/run-page/refresh-h1-controls (eeg.analysis.components
// build_component_registry); the choice among the safe controls is made by
// FFT_HELPERS.refreshContrastCondition from the running Run's own planned
// sequence. Both traces are the same live window, folded at each
// condition's served wireless (125 Hz) folded frequency at the declared
// display rate (not necessarily a whole number); the status line and the
// captions show those same values. Display only.
const EXPERIMENT_POLAR_CURRENT_COLOR = '#ef4444';
const EXPERIMENT_POLAR_CONTRAST_COLOR = '#22c55e';
const EXPERIMENT_REFRESH_CONTROLS_RETRY_MS = 10_000;
let experimentRefreshH1Controls = null;
let experimentRefreshH1ControlsRequest = null;
let experimentRefreshH1ControlsLastAttemptMs = 0;

function loadExperimentRefreshH1Controls() {
    if(experimentRefreshH1Controls || experimentRefreshH1ControlsRequest || typeof fetch !== 'function') return;
    const nowMs = Date.now();
    if(experimentRefreshH1ControlsLastAttemptMs && nowMs - experimentRefreshH1ControlsLastAttemptMs < EXPERIMENT_REFRESH_CONTROLS_RETRY_MS) return;
    experimentRefreshH1ControlsLastAttemptMs = nowMs;
    experimentRefreshH1ControlsRequest = fetch('/api/run-page/refresh-h1-controls', { cache: 'no-store' })
        .then(response => (response.ok ? response.json() : null))
        .then(body => {
            if(body && Array.isArray(body.conditions)) experimentRefreshH1Controls = body;
        })
        .catch(() => {})
        .finally(() => { experimentRefreshH1ControlsRequest = null; });
}

function experimentRefreshContrast() {
    const status = (typeof latestProtocolStatus !== 'undefined' && latestProtocolStatus) ? latestProtocolStatus : null;
    const conductor = status ? (status.conductor || status) : null;
    const block = conductor?.current_block || null;
    const mainSequence = typeof latestAliasingSequence !== 'undefined' ? latestAliasingSequence : [];
    const planned = FFT_HELPERS.runRefreshSequence(status?.active_run || null, mainSequence);
    loadExperimentRefreshH1Controls();
    const contrast = FFT_HELPERS.refreshContrastCondition({
        sequence: planned.sequence,
        currentIndex: block?.index,
        currentRateHz: Number(window.experimentActiveRefreshRateHz),
        controls: experimentRefreshH1Controls,
    });
    return { contrast, sequenceSource: planned.source };
}

// P9 (j): the short caption, and the full explanation behind the (i) and in
// the caption's tooltip. A waiting / not-shown line is short already: both
// get the same text.
function setExperimentRefreshCompareNote(text, detail = text) {
    const caption = document.getElementById('experimentPolarRefreshCompare');
    setTextIfChanged(caption, text);
    if(caption && caption.title !== detail) caption.title = detail;
    setTextIfChanged(document.getElementById('experimentPolarRefreshCompareDetail'), detail);
}

function drawExperimentPolarProbe(spec, sampleRate) {
    const isRefresh = spec.kind === 'refresh';
    const refreshFold = isRefresh ? experimentRefreshFold(sampleRate) : null;
    if(refreshFold && refreshFold.status !== 'ok') {
        const message = refreshFold.status === 'waiting'
            ? 'Waiting for active refresh condition'
            : `${formatFftHz(window.experimentActiveRefreshRateHz)} Hz H1: no folded value`;
        drawExperimentPolarWaiting(spec, message, refreshFold.status);
        return;
    }
    const frequency = refreshFold ? refreshFold.foldHz : Number(spec.frequencyHz);
    if(frequency > sampleRate / 2 + 1e-6) {
        drawExperimentPolarWaiting(spec, `${formatFftHz(frequency)} Hz is above Nyquist`, 'above_nyquist');
        return;
    }
    const allUsable = STREAM_ALL_CHANNEL_INDICES.filter(index => !channelIsRailed(index + 1));
    const meanResult = experimentPolarPhasor(allUsable, frequency, sampleRate);
    if(!meanResult) {
        drawExperimentPolarWaiting(spec, 'No evaluable live channels', 'no_channels');
        return;
    }
    const refreshRate = Number(window.experimentActiveRefreshRateHz);
    const contrastInfo = isRefresh ? experimentRefreshContrast() : null;
    const contrast = contrastInfo?.contrast || null;
    const contrastFrequency = contrast?.status === 'ok' && Number.isFinite(contrast.contrastFoldHz)
        ? contrast.contrastFoldHz
        : null;
    const contrastResult = contrastFrequency !== null ? experimentPolarPhasor(allUsable, contrastFrequency, sampleRate) : null;
    const traceColor = isRefresh ? EXPERIMENT_POLAR_CURRENT_COLOR : '#7dd3fc';
    if(spec.ctx && spec.canvas) {
        drawExperimentPolarTrace(
            spec.ctx,
            spec.canvas,
            meanResult,
            Math.max(0.1, meanResult.amplitudeUv, contrastResult?.amplitudeUv || 0),
            traceColor,
            { comparison: contrastResult ? { result: contrastResult, color: EXPERIMENT_POLAR_CONTRAST_COLOR } : null },
        );
    }
    const gridMode = document.getElementById('gridExperimentPolarToggle')?.checked === true;
    if(gridMode) {
        const channelResults = STREAM_ALL_CHANNEL_INDICES.map(index =>
            experimentPolarPhasor([index], frequency, sampleRate)
        );
        const contrastChannelResults = contrastResult
            ? STREAM_ALL_CHANNEL_INDICES.map(index => experimentPolarPhasor([index], contrastFrequency, sampleRate))
            : [];
        const finiteResults = [...channelResults, ...contrastChannelResults].filter(Boolean);
        const sharedScale = Math.max(0.1, ...finiteResults.map(result => result.amplitudeUv));
        spec.gridCanvases.forEach((item, index) => {
            const result = channelResults[index];
            if(result) {
                const contrastChannel = contrastChannelResults[index];
                drawExperimentPolarTrace(
                    item.ctx,
                    item.canvas,
                    result,
                    sharedScale,
                    isRefresh ? EXPERIMENT_POLAR_CURRENT_COLOR : CHANNEL_MONTAGE[index].color,
                    {
                        compact: true,
                        comparison: contrastChannel ? { result: contrastChannel, color: EXPERIMENT_POLAR_CONTRAST_COLOR } : null,
                    },
                );
            }
        });
    }
    const phaseDegrees = ((meanResult.phaseRad * 180 / Math.PI) + 360) % 360;
    if(spec.status) spec.status.textContent = isRefresh
        ? `${formatFftHz(refreshRate)} Hz H1 -> ${formatFftHz(frequency)} Hz folded · mean ${meanResult.powerUv2.toFixed(3)} µV² · ${phaseDegrees.toFixed(0)}°`
        : `${formatFftHz(frequency)} Hz period · mean ${meanResult.powerUv2.toFixed(3)} µV² · ${phaseDegrees.toFixed(0)}°`;
    if(isRefresh) {
        let note = FFT_HELPERS.refreshContrastLegendText(contrast, { sequenceSource: contrastInfo?.sequenceSource });
        let caption = FFT_HELPERS.refreshContrastCaptionText(contrast, { sequenceSource: contrastInfo?.sequenceSource });
        if(contrastFrequency !== null && !contrastResult) {
            note += ' No evaluable live channels for the contrast.';
            caption += ' No evaluable live channels for the contrast.';
        }
        setExperimentRefreshCompareNote(caption, note);
    }
}

function drawExperimentPolarProbes(force = false) {
    if(!experimentBlockActive('polar')) return false;
    if(!experimentPolarProbes.some(spec => spec.canvas)) return;
    const nowMs = performance.now();
    if(!force && nowMs - experimentPolarLastDrawAt < POLAR_RENDER_INTERVAL_MS) return;
    experimentPolarLastDrawAt = nowMs;
    const sampleRate = Math.max(1, Number(experimentPolarSampleRateHz) || 125);
    if(experimentPolarBuffer.length < POLAR_BUFFER_SIZE) {
        experimentPolarProbes.forEach(spec => drawExperimentPolarWaiting(spec, `Waiting for ${POLAR_BUFFER_SIZE} samples`, 'waiting_samples'));
        return;
    }
    experimentPolarProbes.forEach(spec => drawExperimentPolarProbe(spec, sampleRate));
}

window.drawFFT = function(force = false) {
    const flightdeckActive = flightdeckRendererActive('fft');
    const experimentActive = experimentBlockActive('polar'); // the Campaign page draws only the polar plots
    if(!flightdeckActive && !experimentActive) return false;
    if (fftBuffer.length < FFT_SIZE) {
        if(flightdeckActive) updateFlightdeckFftOverlay();
        if(experimentActive) {
            drawExperimentPolarProbes(force);
        }
        return false;
    }
    if (!fftCtx) return;
    if(flightdeckActive) updateFlightdeckFftOverlay();
    if(!fftReadyLogged) {
        fftReadyLogged = true;
        reportEegDiagnostic(
            'eeg_fft_window_ready',
            'info',
            `FFT rolling window ready (${FFT_SIZE} arriving signal samples at ${eegFftSampleRateHz} Hz)`,
            { fft_size: FFT_SIZE, sample_rate_hz: eegFftSampleRateHz, input: 'eeg_chunk.data' },
        );
    }
    // B2: on the Campaign page alone only the polar plots are drawn (they have their own
    // buffer and throttle), so the flight deck's whole-head spectrum and its stability
    // history are not computed. Entering the flight deck redraws from fftBuffer (lifecycle).
    if(!flightdeckActive) {
        drawExperimentPolarProbes(force);
        return true;
    }
    const nowMs = performance.now();
    if (!force && nowMs - fftLastDrawAt < FFT_RENDER_INTERVAL_MS) return;
    fftLastDrawAt = nowMs;
    flightdeckRenderCounters.fft_frames += 1;
    const scaleMode = fftScaleMode;
    const isLogScale = scaleMode === 'db';
    const rendererSampleRate = Math.max(1, Number(eegFftSampleRateHz) || eegDisplaySampleRateHz || 125);
    const rendererVisibleHz = fftAxisMaxHz(rendererSampleRate);
    const rendererFrequencyView = syncFftFrequencyControls();
    const focusedFrequencyGrid = FFT_HELPERS.fftFocusedFrequencyGrid(
        rendererFrequencyView,
        rendererSampleRate,
        FFT_SIZE,
        (FFT_SIZE / 2) - 1,
    );
    const analysisSignature = focusedFrequencyGrid.enabled
        ? `focused:${focusedFrequencyGrid.minimumHz}:${focusedFrequencyGrid.maximumHz}:${focusedFrequencyGrid.pointCount}`
        : 'native';
    if(fftAnalysisSignature !== analysisSignature) {
        fftAnalysisSignature = analysisSignature;
        fftStabilityHistory = [];
        fftDisplayMaxMagUv = FFT_SCALE_MIN_UV;
        fftScaleLastUpdateAtMs = null;
    }
    const rawSpectralSnapshot = focusedFrequencyGrid.enabled
        ? focusedFftSpectralSnapshot(fftBuffer, focusedFrequencyGrid)
        : wholeHeadSpectralSnapshot(fftBuffer);
    const stabilityConfig = currentFftTimeStability();
    fftStabilityHistory = FFT_HELPERS.appendFftStabilityHistory(
        fftStabilityHistory,
        { sampleClock: sampleCount, snapshot: rawSpectralSnapshot },
        rendererSampleRate,
        FFT_HELPERS.fftTimeStabilityConfig(2).durationSeconds,
    );
    const stabilityEntries = FFT_HELPERS.fftStabilityHistoryWindow(
        fftStabilityHistory,
        sampleCount,
        rendererSampleRate,
        stabilityConfig.durationSeconds,
    );
    const spectralSnapshot = FFT_HELPERS.meanFftPowerSnapshots(
        stabilityEntries.map(entry => entry.snapshot),
    );
    const stabilityCoveredSeconds = stabilityEntries.length > 1
        ? Math.max(0, (
            Number(stabilityEntries.at(-1).sampleClock)
            - Number(stabilityEntries[0].sampleClock)
        ) / rendererSampleRate)
        : 0;
    const binsForPower = power => focusedFrequencyGrid.enabled
        ? FFT_HELPERS.fftPowerBins(
            power,
            focusedFrequencyGrid.frequenciesHz,
            rendererFrequencyView.minimumHz,
            rendererFrequencyView.maximumHz,
        )
        : FFT_HELPERS.fftMagnitudeBins(
            power.map(FFT_HELPERS.amplitudeFromPowerUv2),
            rendererSampleRate,
            FFT_SIZE,
            rendererFrequencyView.maximumHz,
            FFT_BIN_GROUP_SIZE,
        ).filter(bin => bin.hz >= rendererFrequencyView.minimumHz);
    const rendererBins = binsForPower(spectralSnapshot.wholeHeadPower);
    const displayValue = bin => scaleMode === 'db'
        ? FFT_HELPERS.powerDbUv2(FFT_HELPERS.magnitudePowerUv2(bin.mag))
        : bin.mag;
    fftRendererModel = {
        frequency_hz: rendererBins.map(bin => bin.hz),
        whole_head_values: rendererBins.map(displayValue),
        unit: scaleMode === 'db' ? 'dB re 1 microvolt^2' : 'microvolts amplitude from mean power',
        scale: scaleMode,
        filter_display_mode: eegFilterMode,
        contributing_channel_count: spectralSnapshot.contributingChannelCount,
        sample_rate_hz: rendererSampleRate,
        nyquist_hz: rendererSampleRate / 2,
        visible_axis_max_hz: rendererVisibleHz,
        display_frequency_view: { ...rendererFrequencyView },
        focused_evaluation: {
            enabled: focusedFrequencyGrid.enabled,
            point_count: focusedFrequencyGrid.enabled ? focusedFrequencyGrid.pointCount : rendererBins.length,
            evaluation_spacing_hz: focusedFrequencyGrid.evaluationSpacingHz,
            native_spacing_hz: focusedFrequencyGrid.nativeSpacingHz,
            effective_bandwidth_hz: focusedFrequencyGrid.effectiveBandwidthHz,
            method: focusedFrequencyGrid.enabled ? focusedFrequencyGrid.method : 'native_fft_bins',
        },
        target_marker: {
            visible: rendererFrequencyView.zoomed,
            frequency_hz: rendererFrequencyView.focusHz,
            color: '#ef4444',
            line_width_px: 1.25,
        },
        time_stability: {
            ...stabilityConfig,
            snapshot_count: stabilityEntries.length,
            covered_seconds: stabilityCoveredSeconds,
            averaging_domain: 'linear_power',
            native_fft_samples: FFT_SIZE,
        },
        per_channel: spectralSnapshot.channelPowerSpectra.map((power, index) => {
            if(!power) return {
                channel: index + 1,
                label: CHANNEL_MONTAGE[index]?.electrode || `CH${index + 1}`,
                availability: 'unavailable',
                frequency_hz: [],
                values: [],
            };
            const bins = binsForPower(power);
            return {
                channel: index + 1,
                label: CHANNEL_MONTAGE[index]?.electrode || `CH${index + 1}`,
                group: CHANNEL_MONTAGE[index]?.board || null,
                availability: 'available',
                frequency_hz: bins.map(bin => bin.hz),
                values: bins.map(displayValue),
            };
        }),
        component_readouts: fftComponentReadoutGroups(
            rendererBins,
            rendererSampleRate,
            rendererFrequencyView,
            null,
            spectralSnapshot.contributingChannelCount,
        ),
        predicted_alias_coordinates: {
            vr_refresh_alias_hz: FFT_HELPERS.servedEmulatorFolds(eegDisplayArtifactComponents, rendererSampleRate)
                .find(row => row.harmonic === 1)?.foldHz ?? null,
            tracker_alias_hz: phaseDiagnosticSnapshot?.tracker?.alias_prediction?.predicted_alias_hz ?? null,
        },
    };

    window.drawSingleFFT = (ctx, mags, W, H, color, options = {}) => {
        ctx.clearRect(0, 0, W, H);
        if (W <= 0 || H <= 0) return;

        const labelFontPx = H < 130 ? 10 : 13;
        const axisHeight = H < 130 ? 28 : 38;
        const plotLeft = labelFontPx * 5.2;
        const plotRight = labelFontPx * 1.4;
        const plotTop = 6;
        const plotBottom = Math.max(plotTop + 20, H - axisHeight);
        const plotW = Math.max(10, W - plotLeft - plotRight);
        const plotH = Math.max(10, plotBottom - plotTop);
        const sampleRate = Math.max(1, Number(eegFftSampleRateHz) || eegDisplaySampleRateHz || 125);
        const frequencyView = options.frequencyView || currentFftFrequencyView(sampleRate);
        const minimumHz = frequencyView.minimumHz;
        const maximumHz = frequencyView.maximumHz;
        const visibleSpanHz = Math.max(1e-9, maximumHz - minimumHz);
        const nyquistHz = fftNyquistHz(sampleRate);
        const binVisibleHz = Math.min(maximumHz, nyquistHz);
        const explicitFrequencies = options.frequenciesHz
            || (focusedFrequencyGrid.enabled ? focusedFrequencyGrid.frequenciesHz : null);
        const bins = explicitFrequencies
            ? FFT_HELPERS.fftPowerBins(
                mags.map(FFT_HELPERS.magnitudePowerUv2),
                explicitFrequencies,
                minimumHz,
                maximumHz,
            )
            : FFT_HELPERS.fftMagnitudeBins(
                mags,
                sampleRate,
                FFT_SIZE,
                binVisibleHz,
                FFT_BIN_GROUP_SIZE,
            ).filter(bin => bin.hz >= minimumHz);

        const currentMaxMag = Math.max(...bins.map(bin => bin.mag), 0.1);
        if(options.captureHover === true) {
            const elapsedScaleMs = fftScaleLastUpdateAtMs === null
                ? 0
                : Math.max(0, nowMs - fftScaleLastUpdateAtMs);
            fftDisplayMaxMagUv = FFT_HELPERS.adaptivePeakScale(
                fftDisplayMaxMagUv,
                currentMaxMag,
                elapsedScaleMs,
                FFT_SCALE_MIN_UV,
                FFT_SCALE_RELEASE_HALF_LIFE_MS,
            );
            fftScaleLastUpdateAtMs = nowMs;
        }
        const maxMag = options.captureHover === true ? fftDisplayMaxMagUv : currentMaxMag;
        const peakBin = bins.reduce((best, bin) => bin.mag > best.mag ? bin : best, { hz: 0, mag: 0 });
        const maxDb = FFT_HELPERS.powerDbUv2(FFT_HELPERS.magnitudePowerUv2(maxMag));
        const minDb = maxDb - FFT_LOG_DYNAMIC_RANGE_DB;
        const yTicks = [0, 0.5, 1];

        const grad = ctx.createLinearGradient(0, plotBottom, 0, plotTop);
        grad.addColorStop(0, 'rgba(167, 139, 250, 0.2)');
        grad.addColorStop(1, color || 'rgba(99, 102, 241, 0.9)');

        const ticks = FFT_HELPERS.fftRangeTickValues(minimumHz, maximumHz, W);
        const targetFrequencyHz = Number(frequencyView.focusHz);
        const targetVisible = frequencyView.zoomed === true
            && Number.isFinite(targetFrequencyHz)
            && targetFrequencyHz >= minimumHz
            && targetFrequencyHz <= maximumHz;
        const targetX = targetVisible
            ? plotLeft + ((targetFrequencyHz - minimumHz) / visibleSpanHz) * plotW
            : null;
        const drawNyquistMarker = () => {
            if(nyquistHz <= minimumHz || nyquistHz >= maximumHz) return;
            const nyquistX = plotLeft + ((nyquistHz - minimumHz) / visibleSpanHz) * plotW;
            ctx.strokeStyle = 'rgba(251,191,36,0.78)';
            ctx.lineWidth = 1.5;
            ctx.beginPath();
            ctx.moveTo(nyquistX, plotTop);
            ctx.lineTo(nyquistX, plotBottom);
            ctx.stroke();
            ctx.fillStyle = 'rgba(251,191,36,0.96)';
            ctx.font = `${Math.max(10, labelFontPx - 2)}px 'JetBrains Mono', monospace`;
            ctx.textAlign = nyquistX > plotLeft + plotW * 0.72 ? 'right' : 'left';
            ctx.textBaseline = 'bottom';
            ctx.fillText(
                `Nyquist ${formatFftHz(nyquistHz)} Hz`,
                nyquistX + (nyquistX > plotLeft + plotW * 0.72 ? -5 : 5),
                plotBottom - 6
            );
            ctx.lineWidth = 1;
        };
        ctx.lineWidth = 1;
        yTicks.forEach(normalized => {
            const y = plotBottom - normalized * plotH;
            ctx.strokeStyle = normalized === 0 ? 'rgba(148,163,184,0.34)' : 'rgba(99,102,241,0.12)';
            ctx.beginPath();
            ctx.moveTo(plotLeft, y);
            ctx.lineTo(plotLeft + plotW, y);
            ctx.stroke();
        });
        ticks.forEach(hz => {
            const x = plotLeft + ((hz - minimumHz) / visibleSpanHz) * plotW;
            ctx.strokeStyle = Math.abs(hz - minimumHz) < 1e-9 ? 'rgba(148,163,184,0.34)' : 'rgba(99,102,241,0.12)';
            ctx.beginPath();
            ctx.moveTo(x, plotTop);
            ctx.lineTo(x, plotBottom);
            ctx.stroke();
        });

        ctx.fillStyle = grad;
        const renderedBars = [];
        for (const bin of bins) {
            const mag = bin.mag;
            let normalized = mag / maxMag;
            const db = FFT_HELPERS.powerDbUv2(FFT_HELPERS.magnitudePowerUv2(mag));
            if (isLogScale) {
                normalized = Math.max(0, Math.min(1, (db - minDb) / FFT_LOG_DYNAMIC_RANGE_DB));
            }
            const x = plotLeft + ((Math.max(minimumHz, bin.startHz) - minimumHz) / visibleSpanHz) * plotW;
            const nextX = plotLeft + ((Math.min(maximumHz, bin.endHz) - minimumHz) / visibleSpanHz) * plotW;
            const barWidth = Math.max(1, nextX - x - 1);
            const barHeight = normalized * plotH * 0.94;
            const top = plotBottom - barHeight;
            ctx.fillRect(x, top, barWidth, barHeight);
            renderedBars.push({
                ...bin,
                x,
                barWidth,
                top,
                bottom: plotBottom,
                db,
            });
        }
        drawNyquistMarker();
        if(targetVisible) {
            ctx.save();
            ctx.strokeStyle = '#ef4444';
            ctx.lineWidth = 1.25;
            ctx.beginPath();
            ctx.moveTo(targetX, plotTop);
            ctx.lineTo(targetX, plotBottom);
            ctx.stroke();
            ctx.restore();
        }

        ctx.strokeStyle = 'rgba(148,163,184,0.4)';
        ctx.beginPath();
        ctx.moveTo(plotLeft, plotBottom + 0.5);
        ctx.lineTo(plotLeft + plotW, plotBottom + 0.5);
        ctx.stroke();

        ctx.fillStyle = '#cbd5e1';
        ctx.font = `${labelFontPx}px 'JetBrains Mono', monospace`;
        ctx.textAlign = 'right';
        ctx.textBaseline = 'middle';
        yTicks.forEach(normalized => {
            const y = plotBottom - normalized * plotH;
            let labelMagnitude = normalized * maxMag;
            let labelDb = FFT_HELPERS.powerDbUv2(FFT_HELPERS.magnitudePowerUv2(labelMagnitude));
            if (isLogScale) {
                labelDb = minDb + normalized * FFT_LOG_DYNAMIC_RANGE_DB;
                labelMagnitude = FFT_HELPERS.amplitudeFromPowerUv2(Math.pow(10, labelDb / 10));
            }
            const label = isLogScale ? `${Math.round(labelDb)} dB` : `${formatUvLabel(labelMagnitude)} uV`;
            ctx.fillText(label, plotLeft - 8, y);
        });

        ctx.textAlign = 'left';
        ctx.textBaseline = 'top';
        ctx.fillStyle = '#94a3b8';
        ctx.font = `${Math.max(10, labelFontPx - 1)}px 'JetBrains Mono', monospace`;
        ctx.fillText(
            isLogScale ? 'power dB re 1 µV²' : 'amplitude from mean power (µV)',
            plotLeft,
            plotTop + 2,
        );

        ctx.fillStyle = '#cbd5e1';
        ctx.font = `${labelFontPx}px 'JetBrains Mono', monospace`;
        ctx.textAlign = 'center';
        ctx.textBaseline = 'top';
        ticks.forEach(hz => {
            const x = plotLeft + ((hz - minimumHz) / visibleSpanHz) * plotW;
            ctx.fillText(`${formatFftHz(hz)} Hz`, x, plotBottom + 8);
        });

        ctx.textAlign = 'right';
        ctx.textBaseline = 'top';
        ctx.fillStyle = '#94a3b8';
        ctx.font = `${Math.max(10, labelFontPx - 1)}px 'JetBrains Mono', monospace`;
        const peakLabel = isLogScale
            ? `${FFT_HELPERS.powerDbUv2(FFT_HELPERS.magnitudePowerUv2(peakBin.mag)).toFixed(1)} dB`
            : `${formatUvLabel(peakBin.mag)} uV`;
        ctx.fillText(`peak ${peakBin.hz.toFixed(1)} Hz ${peakLabel}`, plotLeft + plotW, plotTop + 2);

        if(options.captureHover === true) {
            renderFftComponentReadout(fftComponentReadoutGroups(
                bins,
                sampleRate,
                frequencyView,
                options.channelNumber,
                options.contributingChannelCount,
            ));
        }

        if(options.captureHover === true) {
            fftHoverModel = {
                bars: renderedBars,
                plotLeft,
                plotTop,
                plotBottom,
                plotW,
                plotH,
                frequencyView,
                scaleMode,
                ticks: [...ticks],
                targetMarker: {
                    visible: targetVisible,
                    frequencyHz: targetFrequencyHz,
                    x: targetX,
                    plotLeft,
                    plotWidth: plotW,
                    color: '#ef4444',
                    lineWidthPx: 1.25,
                },
            };
            if(fftHoverPoint) {
                updateFftHoverTooltip({
                    clientX: (fftHoverPoint.x / Math.max(1, fftCanvas.width)) * fftCanvas.getBoundingClientRect().width + fftCanvas.getBoundingClientRect().left,
                    clientY: (fftHoverPoint.y / Math.max(1, fftCanvas.height)) * fftCanvas.getBoundingClientRect().height + fftCanvas.getBoundingClientRect().top,
                });
            }
        }
    };

    const aggregateLabel = document.getElementById('fftAggregateLabel');
    if(aggregateLabel) {
        aggregateLabel.textContent = spectralSnapshot.contributingChannelCount > 0
            ? `Whole-head average · ${spectralSnapshot.contributingChannelCount} contributing channels`
            : 'Whole-head average · no valid channels';
    }

    if(spectralSnapshot.contributingChannelCount === 0) {
        fftHoverModel = null;
        hideFftTooltip();
        drawRailedFftNotice(fftCtx, fftCanvas, 'NO VALID CHANNEL SPECTRA');
        const fftCanvasWhitened = document.getElementById('fftCanvasWhitened');
        if(showPreWhitened && fftCanvasWhitened) {
            drawRailedFftNotice(fftCanvasWhitened.getContext('2d'), fftCanvasWhitened, 'NO VALID CHANNEL SPECTRA');
        }
    } else {
        const aggregateMagnitudes = spectralSnapshot.wholeHeadPower.map(FFT_HELPERS.amplitudeFromPowerUv2);
        window.drawSingleFFT(
            fftCtx,
            aggregateMagnitudes,
            fftCanvas.width,
            fftCanvas.height,
            null,
            {
                captureHover: true,
                contributingChannelCount: spectralSnapshot.contributingChannelCount,
                frequenciesHz: focusedFrequencyGrid.enabled ? focusedFrequencyGrid.frequenciesHz : null,
            },
        );

        if(showPreWhitened) {
            const fftCanvasWhitened = document.getElementById('fftCanvasWhitened');
            if(fftCanvasWhitened) {
                const fftCtxWhitened = fftCanvasWhitened.getContext('2d');
                const sampleRate = Math.max(1, Number(eegFftSampleRateHz) || eegDisplaySampleRateHz || 125);
                const explicitFrequencies = focusedFrequencyGrid.enabled ? focusedFrequencyGrid.frequenciesHz : null;
                const whitenedMagnitudes = window.processFftPreWhitening(aggregateMagnitudes, sampleRate, explicitFrequencies);
                window.drawSingleFFT(fftCtxWhitened, whitenedMagnitudes, fftCanvasWhitened.width, fftCanvasWhitened.height, null, {
                    captureHover: false,
                    frequenciesHz: explicitFrequencies,
                });
            }
        }
    }

    if(fftGridEnabled) {
        for(let ch = 0; ch < CHART_CHANNELS; ch++) {
            const channelPower = spectralSnapshot.channelPowerSpectra[ch];
            if(!channelPower) {
                drawRailedFftNotice(gridFFTCtxs[ch], gridFFTCanvases[ch]);
                continue;
            }
            const channelMagnitudes = channelPower.map(FFT_HELPERS.amplitudeFromPowerUv2);
            window.drawSingleFFT(
                gridFFTCtxs[ch],
                channelMagnitudes,
                gridFFTCanvases[ch].width,
                gridFFTCanvases[ch].height,
                CH_COLORS[ch],
                { frequenciesHz: focusedFrequencyGrid.enabled ? focusedFrequencyGrid.frequenciesHz : null },
            );
        }
    }
    if(experimentActive) {
        drawExperimentPolarProbes(force);
    }
    return true;
}

// Head Map setup
const headNodes = {
    'Fp1': [35, 18], 'Fp2': [65, 18], 'F7': [15, 32], 'F3': [35, 32], 'Fz': [50, 32], 'F4': [65, 32], 'F8': [85, 32],
    'T3': [10, 50], 'C3': [30, 50], 'Cz': [50, 50], 'C4': [70, 50], 'T4': [90, 50],
    'P3': [35, 68], 'P4': [65, 68],
    'O1': [35, 84], 'O2': [65, 84]
};
const svg = document.getElementById('headMapSvg');
const headHeatmapCanvas = document.getElementById('headHeatmapCanvas');
const headHeatmapCtx = headHeatmapCanvas ? headHeatmapCanvas.getContext('2d') : null;
const experimentHeadHeatmapCanvas = document.getElementById('experimentHeadHeatmapCanvas');
const experimentHeadHeatmapCtx = experimentHeadHeatmapCanvas ? experimentHeadHeatmapCanvas.getContext('2d') : null;
window.selectedChannelIdx = null;
const btnImpedanceSingle = document.getElementById('btnImpedanceSingle');
const btnImpedanceSingleText = document.getElementById('btnImpedanceSingleText');
const impedanceCytonList = document.getElementById('impedanceCytonList');
const impedanceDaisyList = document.getElementById('impedanceDaisyList');
let impedanceExpectedCount = 16;
let impedanceCompletedCount = 0;
// realign D1/C4: the automatic scan count (protocol_status.js impedanceScanCount); null = no scan seen.
let impedanceScanState = null;

function renderImpedanceChannelResult(channel, result = {}) {
    const channelName = chList[Number(channel) - 1];
    const evaluable = result.evaluable === true;
    const recoveryRequired = String(result.status || '').toUpperCase() === 'RECOVERY REQUIRED'
        || result.layer_b?.restoration_status === 'restoration_failed';
    const color = recoveryRequired ? '#ef4444' : '#64748b';
    const node = document.getElementById(`node-${channelName}`);
    if(node) {
        node.style.fill = color;
        node.style.stroke = color;
        node.style.filter = `drop-shadow(0 0 6px ${color})`;
    }
    const value = document.getElementById(`val-${channelName}`);
    if(value) {
        const estimate = result.compatibility_estimate_kohm ?? result.z_kohm;
        const notMeasured = String(result.status || '').toUpperCase() === 'NOT MEASURED';
        const stoppedForRecovery = Array.isArray(result.blocking_reasons)
            && result.blocking_reasons.includes('scan_aborted_configuration_recovery_required');
        const blocker = String(result.evaluability_status || result.status || 'not evaluable').replaceAll('_', ' ');
        const activeSamples = result.layer_a?.active_sample_count
            ?? result.transaction?.active_sample_count
            ?? result.active_sample_count;
        const requiredSamples = result.required_active_sample_count ?? 625;
        const sampleShortage = String(result.evaluability_status || '') === 'not_evaluable_sample_count';
        value.textContent = notMeasured
            ? stoppedForRecovery
                ? 'Not measured - scan stopped for board recovery'
                : 'Not measured - scan ended before this channel'
            : estimate == null
            ? sampleShortage
                ? `Measurement unavailable - sample inventory ${activeSamples ?? '--'}/${requiredSamples}`
                : `Measurement unavailable - ${blocker}`
            : evaluable
                // No contact band is configured: show the measured value only.
                ? `${Number(estimate).toFixed(2)} kOhm`
                : `${Number(estimate).toFixed(2)} kOhm - ${sampleShortage
                    ? `Unavailable · sample inventory ${activeSamples ?? '--'}/${requiredSamples}`
                    : `Unavailable · ${blocker}`}`;
        value.style.color = color;
        value.className = recoveryRequired
            ? 'impedance-result--recovery'
            : evaluable ? 'impedance-result--measured' : 'impedance-result--not-evaluable';
        value.title = estimate == null || !evaluable
            ? `CH${channel} ${channelName} · Unavailable · ${blocker}`
            : `CH${channel} ${channelName} · ${Number(estimate).toFixed(2)} kOhm`;
    }
    return {evaluable, recoveryRequired, channelName};
}

window.renderImpedanceChannelResult = renderImpedanceChannelResult;

function setImpedanceProgressText(message) {
    const status = document.getElementById('impedanceProgressStatus');
    if(status) status.textContent = message;
}

// (shared state) the impedance table and head map must not be empty
// after a reload or on a second computer when a contact check is already
// saved. Reads the saved record (GET /api/pre-run/contact-check, read-only,
// never measures) and shows detail.channels with the same renderer a live
// scan uses. A scan made in this browser session always wins.
async function loadSavedContactResult() {
    try {
        const response = await fetch('/api/pre-run/contact-check');
        if(!response.ok) return null;
        const result = await response.json();
        const detail = (result && result.detail) || {};
        const channels = detail.channels;
        if(!channels || typeof channels !== 'object' || !Object.keys(channels).length) return null;
        if(Object.keys(latestImpedanceResults || {}).length) return null;
        Object.entries(channels).forEach(([key, raw]) => {
            const channelNumber = Number(String(key).replace(/^CH/i, ''));
            if(!Number.isInteger(channelNumber) || channelNumber < 1 || channelNumber > NUM_CHANNELS) return;
            const kohm = raw && typeof raw === 'object' ? (raw.kohm ?? raw.z_kohm ?? raw.compatibility_estimate_kohm) : raw;
            if(!Number.isFinite(Number(kohm))) return;
            const entry = {evaluable: true, compatibility_estimate_kohm: Number(kohm), z_kohm: Number(kohm), status: 'SAVED RESULT'};
            latestImpedanceResults[`CH${String(channelNumber).padStart(2, '0')}`] = entry;
            renderImpedanceChannelResult(channelNumber, entry);
        });
        setImpedanceProgressText(`Showing the saved contact check from ${detail.record_measured_at || 'an earlier time'} (not measured now).`);
        return detail;
    } catch(_err) {
        return null;
    }
}
window.loadSavedContactResult = loadSavedContactResult;

window.beginImpedanceDisplay = function(channel = null) {
    const selected = Number(channel);
    const single = Number.isInteger(selected) && selected >= 1 && selected <= NUM_CHANNELS;
    impedanceExpectedCount = single ? 1 : NUM_CHANNELS;
    impedanceCompletedCount = 0;
    impedanceScanState = { completed: 0, expected: impedanceExpectedCount };
    if(!single) latestImpedanceResults = {};
    for(let index = 1; index <= NUM_CHANNELS; index++) {
        if(single && index !== selected) continue;
        const value = document.getElementById(`val-${chList[index - 1]}`);
        if(value) {
            value.textContent = index === (single ? selected : 1) ? 'Starting...' : 'Waiting';
            value.style.color = '';
        }
    }
    setImpedanceProgressText(single
        ? `Measuring CH${selected}; live diagnostics show the marked 31.5-Hz lead-off signal.`
        : `Measuring 0/${NUM_CHANNELS} channels sequentially; live diagnostics remain active and explicitly marked.`);
};
const HEAD_HEAT_RENDER_INTERVAL_MS = 180;
const HEAD_HEAT_DECIMATION = 10;
const HEAD_HEAT_SMOOTH_FAC = 0.75;
const HEAD_HEAT_MAX_UV = 200.0;
const HEAD_HEAT_MIN_UV = HEAD_HEAT_MAX_UV / 200.0 * 5.0;
const HEAD_HEAT_LOG_MIN = Math.log10(HEAD_HEAT_MIN_UV);
const HEAD_HEAT_LOG_MAX = Math.log10(HEAD_HEAT_MAX_UV);
const HEAD_HEAT_CHANGE_FAC = 0.2;
const HEAD_HEAT_DELTA_THRESHOLD = 0.00001;
const HEAD_HEAT_MAX_ITERATIONS = 2000;
const HEAD_HEAT_ELECTRODE_RADIUS_VB = 5;
let headHeatBuffers = Array.from({ length: NUM_CHANNELS }, () => []);
let headHeatIntensities = Array(NUM_CHANNELS).fill(0);
let headHeatRailed = Array(NUM_CHANNELS).fill(false);
let headHeatLastDrawAt = 0;
let headHeatWeights = null;
let headHeatVoltages = null;
let headHeatWeightWidth = 0;
let headHeatWeightHeight = 0;
let headHeatEmpty = false; // G7: set by the one reset; nothing is painted until new samples arrive
// realign C4: when the last displayed chunk came, its signal state and its scan channel
// (aliasing.js headMapState). Cleared by the one reset below.
let headMapLastChunkAt = null;
let headMapLastSignalState = null;
let headMapLastImpedanceContext = null;

function clampValue(value, min, max) {
    return Math.max(min, Math.min(max, value));
}

// The head-map heat buffer window: 1 s of samples at the display rate (at least 16). One copy,
// used by updateHeadHeatmap and by the Campaign head map's quiet rule (aliasing.js, pm406 F3).
function headHeatWindowSamples() {
    return Math.max(16, Math.round(Number(eegDisplaySampleRateHz) || 125));
}

function sampleStdDev(values) {
    if (!values || values.length < 2) return 0;
    const mean = values.reduce((sum, value) => sum + value, 0) / values.length;
    const variance = values.reduce((sum, value) => {
        const delta = value - mean;
        return sum + delta * delta;
    }, 0) / values.length;
    return Math.sqrt(variance);
}

function headHeatGeometry(width, height) {
    const scale = Math.min(width, height) / 100;
    return {
        centerX: width * 0.5,
        centerY: height * 0.5,
        radius: 42 * scale,
        electrodeRadius: HEAD_HEAT_ELECTRODE_RADIUS_VB * scale,
        electrodes: chList.map(ch => [
            (headNodes[ch][0] / 100) * width,
            (headNodes[ch][1] / 100) * height,
        ]),
    };
}

function isHeadHeatInsideHead(px, py, geometry) {
    const dx = px - geometry.centerX;
    const dy = py - geometry.centerY;
    return Math.sqrt(dx * dx + dy * dy) <= geometry.radius;
}

function headHeatRegions(gridW, gridH, pixelX, pixelY, geometry) {
    const size = gridW * gridH;
    const withinHead = new Uint8Array(size);
    const withinElectrode = new Int16Array(size);
    withinElectrode.fill(-1);

    for (let y = 0; y < gridH; y++) {
        for (let x = 0; x < gridW; x++) {
            const index = y * gridW + x;
            const px = pixelX(x);
            const py = pixelY(y);
            withinHead[index] = isHeadHeatInsideHead(px, py, geometry) ? 1 : 0;
            for (let electrode = 0; electrode < NUM_CHANNELS; electrode++) {
                const [ex, ey] = geometry.electrodes[electrode];
                const dist = Math.hypot(px - ex, py - ey);
                if (dist < geometry.electrodeRadius) withinElectrode[index] = electrode;
            }
        }
    }

    for (let electrode = 0; electrode < NUM_CHANNELS; electrode++) {
        let bestIndex = 0;
        let bestDistance = Number.POSITIVE_INFINITY;
        const [ex, ey] = geometry.electrodes[electrode];
        for (let y = 0; y < gridH; y++) {
            for (let x = 0; x < gridW; x++) {
                const dist = Math.hypot(pixelX(x) - ex, pixelY(y) - ey);
                if (dist < bestDistance) {
                    bestDistance = dist;
                    bestIndex = y * gridW + x;
                }
            }
        }
        withinElectrode[bestIndex] = electrode;
    }

    return { withinHead, withinElectrode };
}

function makeHeadHeatConnections(gridW, gridH, withinHead, withinElectrode) {
    const size = gridW * gridH;
    const toPixels = new Int32Array(size * 4);
    const toElectrodes = new Int16Array(size * 4);
    toPixels.fill(-1);
    toElectrodes.fill(-1);

    const directions = [[-1, 0], [1, 0], [0, -1], [0, 1]];
    for (let y = 0; y < gridH; y++) {
        for (let x = 0; x < gridW; x++) {
            const index = y * gridW + x;
            for (let direction = 0; direction < directions.length; direction++) {
                const nx = x + directions[direction][0];
                const ny = y + directions[direction][1];
                if (nx < 0 || nx >= gridW || ny < 0 || ny >= gridH) continue;

                const neighbor = ny * gridW + nx;
                const connection = index * 4 + direction;
                if (withinElectrode[neighbor] >= 0) {
                    toElectrodes[connection] = withinElectrode[neighbor];
                } else if (withinHead[neighbor]) {
                    toPixels[connection] = neighbor;
                }
            }
        }
    }

    return { toPixels, toElectrodes };
}

function computeHeadHeatSmallWeights(gridW, gridH, toPixels, toElectrodes) {
    const size = gridW * gridH;
    const weights = Array.from({ length: NUM_CHANNELS }, () => new Float32Array(size));

    for (let electrode = 0; electrode < NUM_CHANNELS; electrode++) {
        const values = weights[electrode];
        const previous = new Float32Array(size);

        for (let iteration = 0; iteration < HEAD_HEAT_MAX_ITERATIONS; iteration++) {
            previous.set(values);
            let maxDelta = 0;

            for (let index = 0; index < size; index++) {
                const previousValue = previous[index];
                let total = 0;
                let anyConnections = false;

                for (let direction = 0; direction < 4; direction++) {
                    const connection = index * 4 + direction;
                    const pixelTarget = toPixels[connection];
                    if (pixelTarget > -1) {
                        total += previous[pixelTarget] - previousValue;
                        anyConnections = true;
                    }

                    const electrodeTarget = toElectrodes[connection];
                    if (electrodeTarget > -1) {
                        total += (electrodeTarget === electrode ? 1 : 0) - previousValue;
                        anyConnections = true;
                    }
                }

                if (anyConnections) {
                    const delta = HEAD_HEAT_CHANGE_FAC * total;
                    values[index] = previousValue + delta;
                    maxDelta = Math.max(maxDelta, Math.abs(delta));
                } else {
                    values[index] = -1;
                }
            }

            if (maxDelta <= HEAD_HEAT_DELTA_THRESHOLD) break;
        }
    }

    return weights;
}

function interpolateHeadHeatWeight(grid, gridW, x1, y1, x2, y2, dx, dy) {
    const topLeft = grid[y1 * gridW + x1];
    const topRight = grid[y1 * gridW + x2];
    const bottomLeft = grid[y2 * gridW + x1];
    const bottomRight = grid[y2 * gridW + x2];
    const top = (topRight - topLeft) * dx + topLeft;
    const bottom = (bottomRight - bottomLeft) * dx + bottomLeft;
    return (bottom - top) * dy + top;
}

function setFallbackHeadHeatWeights(weights, base, px, py, geometry) {
    let total = 0;
    const fallback = [];
    for (let electrode = 0; electrode < NUM_CHANNELS; electrode++) {
        const [ex, ey] = geometry.electrodes[electrode];
        const dist = Math.max(1, Math.hypot(px - ex, py - ey));
        const edgeDistance = Math.max(1, Math.abs(dist - geometry.electrodeRadius));
        const weight = Math.pow(1 / edgeDistance, 3);
        fallback[electrode] = weight;
        total += weight;
    }
    for (let electrode = 0; electrode < NUM_CHANNELS; electrode++) {
        weights[base + electrode] = fallback[electrode] / total;
    }
}

function cleanHeadHeatBoundaries(weights, width, height, geometry) {
    const regions = headHeatRegions(width, height, x => x, y => y, geometry);

    for (let y = 0; y < height; y++) {
        for (let x = 0; x < width; x++) {
            const pixel = y * width + x;
            const base = pixel * NUM_CHANNELS;
            if (!regions.withinHead[pixel]) {
                for (let electrode = 0; electrode < NUM_CHANNELS; electrode++) {
                    weights[base + electrode] = -1;
                }
                continue;
            }

            const withinElectrode = regions.withinElectrode[pixel];
            if (withinElectrode > -1) {
                for (let electrode = 0; electrode < NUM_CHANNELS; electrode++) {
                    weights[base + electrode] = electrode === withinElectrode ? 1 : 0;
                }
                continue;
            }

            let total = 0;
            for (let electrode = 0; electrode < NUM_CHANNELS; electrode++) {
                const value = weights[base + electrode];
                if (!Number.isFinite(value) || value < 0) {
                    weights[base + electrode] = 0;
                }
                total += weights[base + electrode];
            }

            if (total <= 0) {
                setFallbackHeadHeatWeights(weights, base, x, y, geometry);
            } else {
                for (let electrode = 0; electrode < NUM_CHANNELS; electrode++) {
                    weights[base + electrode] = weights[base + electrode] / total;
                }
            }
        }
    }
}

function buildHeadHeatWeights(width, height) {
    const geometry = headHeatGeometry(width, height);
    const smallW = Math.floor(width / HEAD_HEAT_DECIMATION) + 1;
    const smallH = Math.floor(height / HEAD_HEAT_DECIMATION) + 1;
    const pixelX = x => x * HEAD_HEAT_DECIMATION;
    const pixelY = y => y * HEAD_HEAT_DECIMATION;
    const regions = headHeatRegions(smallW, smallH, pixelX, pixelY, geometry);
    const connections = makeHeadHeatConnections(smallW, smallH, regions.withinHead, regions.withinElectrode);
    const smallWeights = computeHeadHeatSmallWeights(smallW, smallH, connections.toPixels, connections.toElectrodes);
    const weights = new Float32Array(width * height * NUM_CHANNELS);

    for (let y = 0; y < height; y++) {
        const sy = Math.floor(y / HEAD_HEAT_DECIMATION);
        const sy2 = Math.min(sy + 1, smallH - 1);
        const dy = sy === sy2 ? 0 : (y - sy * HEAD_HEAT_DECIMATION) / HEAD_HEAT_DECIMATION;
        for (let x = 0; x < width; x++) {
            const sx = Math.floor(x / HEAD_HEAT_DECIMATION);
            const sx2 = Math.min(sx + 1, smallW - 1);
            const dx = sx === sx2 ? 0 : (x - sx * HEAD_HEAT_DECIMATION) / HEAD_HEAT_DECIMATION;
            const base = (y * width + x) * NUM_CHANNELS;
            for (let electrode = 0; electrode < NUM_CHANNELS; electrode++) {
                weights[base + electrode] = interpolateHeadHeatWeight(smallWeights[electrode], smallW, sx, sy, sx2, sy2, dx, dy);
            }
        }
    }

    cleanHeadHeatBoundaries(weights, width, height, geometry);
    return weights;
}

function ensureHeadHeatWeights() {
    if (!headHeatmapCanvas) return false;
    const width = headHeatmapCanvas.width;
    const height = headHeatmapCanvas.height;
    if (headHeatWeights && headHeatWeightWidth === width && headHeatWeightHeight === height) return true;
    headHeatWeights = buildHeadHeatWeights(width, height);
    headHeatVoltages = new Float32Array(width * height);
    headHeatWeightWidth = width;
    headHeatWeightHeight = height;
    return true;
}

function openBciHeadHeatColor(pixelUv) {
    const source = pixelUv < 0 ? [54, 87, 158] : [224, 56, 45];
    const intensityUv = clampValue(Math.abs(pixelUv), HEAD_HEAT_MIN_UV, HEAD_HEAT_MAX_UV);
    const intensity = clampValue(
        (Math.log10(intensityUv) - HEAD_HEAT_LOG_MIN) / (HEAD_HEAT_LOG_MAX - HEAD_HEAT_LOG_MIN),
        0,
        1
    );
    const color = source.map(component => {
        const value = component / 255;
        const faded = (value + (1 - value) * (1 - intensity)) * 255;
        return Math.min(255, Math.floor(clampValue(faded, 0, 255) / 19) * 19);
    });
    return color;
}

function updateHeadHeatmap(samples) {
    if (!headHeatmapCtx || !Array.isArray(samples) || samples.length === 0) return;
    const maxSamples = headHeatWindowSamples();

    for (const sample of samples) {
        for (let channel = 0; channel < NUM_CHANNELS; channel++) {
            const value = Number(sample[channel]);
            if (!Number.isFinite(value)) continue;
            const buffer = headHeatBuffers[channel];
            buffer.push(value);
            if (buffer.length > maxSamples) {
                buffer.splice(0, buffer.length - maxSamples);
            }
        }
    }

    headHeatEmpty = false;
    const latest = samples[samples.length - 1] || [];
    for (let channel = 0; channel < NUM_CHANNELS; channel++) {
        headHeatIntensities[channel] = sampleStdDev(headHeatBuffers[channel]);
        headHeatRailed[channel] = channelIsRailed(channel + 1)
            || Math.abs(Number(latest[channel]) || 0) > RAILED_UV_THRESHOLD;
    }
}

// realign SH5 (D1/G3, G7): the one head-map reset. Clears the live heat buffers, both head-map
// canvases, the polar display, the impedance results and their count, and the campaign bar's
// "channel x of 16", so a new attempt never shows an old picture or an old count.
function resetRunHeadMapState() {
    headHeatBuffers = Array.from({ length: NUM_CHANNELS }, () => []);
    headHeatIntensities = Array(NUM_CHANNELS).fill(0);
    headHeatRailed = Array(NUM_CHANNELS).fill(false);
    if(headHeatVoltages) headHeatVoltages.fill(0);
    headHeatLastDrawAt = 0;
    headHeatEmpty = true;
    [[headHeatmapCtx, headHeatmapCanvas], [experimentHeadHeatmapCtx, experimentHeadHeatmapCanvas]].forEach(([ctx, canvas]) => {
        if(ctx && canvas) ctx.clearRect(0, 0, canvas.width, canvas.height);
    });
    latestImpedanceResults = {};
    impedanceExpectedCount = NUM_CHANNELS;
    impedanceCompletedCount = 0;
    impedanceScanState = null;
    experimentImpedanceRunning = false;
    window.__impedanceProgress = null;
    headMapLastChunkAt = null;
    headMapLastSignalState = null;
    headMapLastImpedanceContext = null;
    if(typeof resetExperimentPolarSignalDisplay === 'function') resetExperimentPolarSignalDisplay();
    if(typeof updateExperimentHeadMap === 'function') updateExperimentHeadMap();
}
window.resetRunHeadMapState = resetRunHeadMapState;

function drawHeadHeatmap(force = false) {
    const flightdeckActive = flightdeckRendererActive('headmap');
    const experimentActive = experimentBlockActive('headmap');
    if(!flightdeckActive && !experimentActive) return false;
    if (!headHeatmapCtx || !headHeatmapCanvas || headHeatEmpty) return;
    const nowMs = performance.now();
    if (!force && nowMs - headHeatLastDrawAt < HEAD_HEAT_RENDER_INTERVAL_MS) return;
    headHeatLastDrawAt = nowMs;
    flightdeckRenderCounters.headmap_frames += 1;
    if (!ensureHeadHeatWeights()) return;

    const width = headHeatmapCanvas.width;
    const height = headHeatmapCanvas.height;
    const image = headHeatmapCtx.createImageData(width, height);

    for (let pixel = 0; pixel < width * height; pixel++) {
        const weightBase = pixel * NUM_CHANNELS;
        const imageBase = pixel * 4;
        if (headHeatWeights[weightBase] < 0) {
            image.data[imageBase + 3] = 0;
            continue;
        }

        let voltage = 0;
        for (let channel = 0; channel < NUM_CHANNELS; channel++) {
            const channelUv = headHeatRailed[channel]
                ? HEAD_HEAT_MIN_UV
                : clampValue(Math.abs(headHeatIntensities[channel] || 0), HEAD_HEAT_MIN_UV, HEAD_HEAT_MAX_UV);
            voltage += headHeatWeights[weightBase + channel] * channelUv;
        }

        const previous = headHeatVoltages[pixel];
        const smoothed = previous > 0
            ? HEAD_HEAT_SMOOTH_FAC * previous + (1 - HEAD_HEAT_SMOOTH_FAC) * voltage
            : voltage;
        headHeatVoltages[pixel] = smoothed;

        const [red, green, blue] = openBciHeadHeatColor(smoothed);
        image.data[imageBase] = red;
        image.data[imageBase + 1] = green;
        image.data[imageBase + 2] = blue;
        image.data[imageBase + 3] = 255;
    }

    headHeatmapCtx.putImageData(image, 0, 0);
    if(experimentActive) drawExperimentHeadHeatmapFromFlightdeck();
    return true;
}

window.getEegDisplayDiagnostics = function() {
    let fftProbeUv = null;
    let fftContributingChannelCount = 0;
    if(fftBuffer.length >= FFT_SIZE) {
        const snapshot = wholeHeadSpectralSnapshot(fftBuffer);
        fftContributingChannelCount = snapshot.contributingChannelCount;
        if(snapshot.contributingChannelCount > 0) {
            const magnitudes = snapshot.wholeHeadPower.map(FFT_HELPERS.amplitudeFromPowerUv2);
            const binHz = eegFftSampleRateHz / FFT_SIZE;
            const magnitudeAt = frequencyHz => magnitudes[Math.round(frequencyHz / binHz)] || 0;
            fftProbeUv = {
                scope: 'whole_head_mean_power',
                contributing_channel_count: snapshot.contributingChannelCount,
                hz_1: magnitudeAt(1),
                hz_5: magnitudeAt(5),
                hz_10: magnitudeAt(10),
                hz_50: magnitudeAt(50),
                hz_60: magnitudeAt(60),
            };
        }
    }
    const spectrogramTimestamps = (wholeHeadSpectrogramState?.history || [])
        .map(column => Number(column?.timestampMs))
        .filter(Number.isFinite);
    const spectrogramGapsMs = spectrogramTimestamps.slice(1).map(
        (timestampMs, index) => timestampMs - spectrogramTimestamps[index],
    );
    return {
        render_lifecycle: window.getFlightdeckRenderLifecycle?.() || null,
        render_counters: { ...flightdeckRenderCounters },
        stream_animation_active: streamDisplayAnimationFrame !== null,
        stream_playback_queue_samples: streamPlaybackQueue.length,
        websocket_state: ws?.readyState ?? null,
        active_filter_mode: eegFilterMode,
        requested_filter_mode: eegPendingFilterMode || eegFilterMode,
        pending_filter_mode: eegPendingFilterMode,
        fft_input: 'eeg_chunk.data',
        fft_buffer_samples: fftBuffer.length,
        fft_window_samples: FFT_SIZE,
        display_sample_rate_hz: eegDisplaySampleRateHz,
        fft_sample_rate_hz: eegFftSampleRateHz,
        stream_window_ms: streamWindowMs,
        stream_display_mode: streamDisplayMode,
        visible_signal_range: visibleEegRange(activeMainStreamSeries, null),
        chart_target_range: smoothie?.valueRange || null,
        chart_rendered_min: smoothie?.currentVisMinValue ?? null,
        chart_rendered_span: smoothie?.currentValueRange ?? null,
        pipeline_signature: lastEegPipelineSignature,
        fft_probe_uv: fftProbeUv,
        fft_contributing_channel_count: fftContributingChannelCount,
        fft_grid_enabled: fftGridEnabled,
        fft_scale_mode: fftScaleMode,
        fft_time_stability: {
            ...currentFftTimeStability(),
            retained_snapshot_count: fftStabilityHistory.length,
        },
        spectrogram_grid_enabled: spectrogramGridEnabled,
        spectrogram_grid_lines_enabled: spectrogramGridLinesEnabled,
        spectrogram_scale_mode: spectrogramScaleMode,
        spectrogram_frequency_view: currentSpectrogramFrequencyView(),
        spectrogram_analysis: currentSpectrogramAnalysisConfig(),
        spectrogram_focused_analysis: currentSpectrogramAnalysisConfig().focused,
        spectrogram_color_context: window.getSpectrogramColorContext(),
        spectrogram_history_columns: spectrogramTimestamps.length,
        spectrogram_history_oldest_timestamp_ms: spectrogramTimestamps[0] ?? null,
        spectrogram_history_newest_timestamp_ms: spectrogramTimestamps.at(-1) ?? null,
        spectrogram_history_max_gap_ms: spectrogramGapsMs.length ? Math.max(...spectrogramGapsMs) : null,
        spectrogram_raster_time_model: {
            raster_cell_ms: SPECTROGRAM_RENDER_INTERVAL_MS,
            stored_column_width_cells: 1,
            contiguous_sparse_interpolation: 'linear_power',
            acquisition_gaps_interpolated: false,
        },
        spectrogram_latest_sample_timestamp_ms: spectrogramLatestSampleTimestampMs,
        spectrogram_server_clock_offset_ms: spectrogramServerClockOffsetMs,
        spectrogram_server_clock_ms: currentSpectrogramServerClockMs(),
        spectrogram_resume_history_in_flight: spectrogramResumeHistoryInFlight,
        spectrogram_analysis_recompute_in_flight: spectrogramAnalysisRecomputeInFlight,
        spectrogram_paused: spectrogramRenderingPaused,
        spectrogram_display_clock_ms: currentSpectrogramDisplayClockMs(),
        active_series_points: activeMainStreamSeries.map(item => item.series?.data?.length || 0),
    };
};

function finiteOrNull(value) {
    if(value === null || value === undefined) return null;
    const numeric = Number(value);
    return Number.isFinite(numeric) ? numeric : null;
}

function flightdeckSpectrogramExport() {
    const history = wholeHeadSpectrogramState?.history || [];
    const newestTimestampMs = finiteOrNull(history.at(-1)?.timestampMs);
    const sampleRate = Number(wholeHeadSpectrogramState?.sampleRate || spectrogramSampleRateHz || 125);
    const frequencyView = currentSpectrogramFrequencyView();
    const analysisConfig = currentSpectrogramAnalysisConfig(frequencyView);
    const exportFftSize = analysisConfig.fftSize;
    const firstExportBin = Math.max(0, Math.floor(frequencyView.minimumHz * exportFftSize / sampleRate));
    const lastExportBin = Math.min(
        (exportFftSize / 2) - 1,
        Math.ceil(frequencyView.maximumHz * exportFftSize / sampleRate),
    );
    const explicitFrequencies = history.find(column => column?.frequenciesHz?.length)?.frequenciesHz;
    const frequencies = explicitFrequencies?.length
        ? Array.from(explicitFrequencies).filter(
            hz => hz >= frequencyView.minimumHz - 1e-9 && hz <= frequencyView.maximumHz + 1e-9,
        )
        : Array.from(
            { length: Math.max(0, lastExportBin - firstExportBin + 1) },
            (_item, index) => (firstExportBin + index) * sampleRate / exportFftSize,
        );
    const converted = value => spectrogramScaleMode === 'db'
        ? FFT_HELPERS.powerDbUv2(Math.max(0, Number(value) || 0))
        : Number(value);
    const resampledColumn = column => {
        const values = column.linearPower || [];
        return frequencies.map(hz => converted(spectrogramPowerAtHz(values, column, hz) ?? 0));
    };
    return {
        time_coordinate_s: history.map(column => newestTimestampMs === null
            ? null
            : (Number(column.timestampMs) - newestTimestampMs) / 1000),
        timestamp_ms: history.map(column => Number(column.timestampMs)),
        frequency_hz: frequencies,
        value_matrix: history.map(resampledColumn),
        scale: spectrogramScaleMode,
        units: spectrogramScaleMode === 'db'
            ? 'dB re 1 microvolt^2/Hz'
            : 'microvolt^2/Hz',
        filter_display_state: spectrogramFilterMode,
        display_frequency_view: currentSpectrogramFrequencyView(),
        display_analysis: currentSpectrogramAnalysisConfig(),
        focused_analysis: currentSpectrogramAnalysisConfig().focused,
        display_color_context: window.getSpectrogramColorContext(),
        contributing_channel_count: wholeHeadSpectrogramState?.contributingChannelCount || 0,
        update_cadence_ms: currentSpectrogramAnalysisConfig().updateIntervalMs,
        raster_time_model: {
            raster_cell_ms: SPECTROGRAM_RENDER_INTERVAL_MS,
            stored_column_width_cells: 1,
            contiguous_sparse_interpolation: 'linear_power',
            acquisition_gaps_interpolated: false,
        },
        history_window_s: SPECTROGRAM_HISTORY_SECONDS,
        newest_at_right: true,
        analysis_window_options_samples: [...SPECTROGRAM_ANALYSIS_FFT_SIZES],
        downsampling: analysisConfig.focused.enabled
            ? 'none; zoomed FFT evaluated directly on an immutable window with a globally anchored dense frequency grid'
            : 'none; one selected authoritative STFT window retained at every frequency zoom',
        column_count: history.length,
    };
}

function flightdeckPhaseHistoryExport() {
    const key = String(phase50FocusHz);
    const entries = phase50History.map(item => {
        const target = item.targetSets?.[phase50TargetMode]?.[key] || item.targets?.[key];
        if(!target) return null;
        const activeFrequency = phase50TargetMode === 'tracked'
            ? phaseDiagnosticSnapshot?.target_sets?.tracked?.[key]?.active_target_frequency_hz
            : phase50FocusHz;
        const relativePhase = finiteOrNull(target.daisyPhaseDeg);
        const frequency = finiteOrNull(activeFrequency);
        return {
            timestamp_ms: Number(item.timestampMs),
            diagnostic_sequence_id: item.diagnosticSequenceId,
            focus_hz: phase50FocusHz,
            active_frequency_hz: frequency,
            target_mode: phase50TargetMode,
            reference_mode: phase50ReferenceMode,
            cyton_phase_deg: finiteOrNull(target.cytonPhaseDeg),
            daisy_phase_deg: relativePhase,
            daisy_relative_phase_deg: relativePhase,
            equivalent_delay_ms: relativePhase !== null && frequency
                ? -relativePhase * 1000 / (360 * frequency)
                : null,
            cyton_spatial_channel_concentration_R: finiteOrNull(target.cytonR),
            daisy_spatial_channel_concentration_R: finiteOrNull(target.daisyR),
            channel_relative_phase_deg: Array.isArray(target.channelPhasesDeg)
                ? target.channelPhasesDeg.slice()
                : [],
        };
    }).filter(Boolean);
    const temporal = phase50RollingSummary('daisy', PHASE50_HISTORY_MIN_SPREAD_UPDATES);
    return {
        history_window_s: PHASE50_HISTORY_DURATION_MS / 1000,
        update_count: entries.length,
        entries,
        temporal_relative_phase_spread: {
            temporal_relative_phase_R: temporal?.concentration ?? null,
            temporal_relative_phase_circular_sd_deg: temporal?.spreadDeg ?? null,
            temporal_relative_phase_mean_deg: temporal?.meanDeg ?? null,
            sample_count: temporal?.count ?? 0,
            history_window_s: PHASE50_HISTORY_DURATION_MS / 1000,
            descriptive_only: true,
        },
        vector_trail: {
            enabled: phase50ReferenceMode === 'cyton',
            visible_history_s: 15,
            group_endpoint_priority: true,
            point_count: Number(phase50GroupCanvas?.dataset.historyTrailPointCount || 0),
        },
    };
}

function flightdeckPhaseExport() {
    const diagnostic = phase50Diagnostic;
    const frequency = phase50ActiveFrequency(diagnostic);
    const relativePhase = finiteOrNull(diagnostic?.groups?.daisy?.phase_deg);
    const temporalHistory = flightdeckPhaseHistoryExport();
    const channelPowerVisuals = FFT_HELPERS.targetComponentPowerVisuals(
        (diagnostic?.channels || []).map(item => item?.phase_status === 'available'
            ? phase50ChannelComponent(item)
            : null),
    );
    return {
        status: diagnostic?.status || 'unavailable',
        identity: diagnostic?.identity || null,
        display_side: diagnostic?.identity
            ? orderedPhase25AliasTargets().find(item => item.identity === diagnostic.identity)?.side || null
            : null,
        focus_hz: phase50FocusHz,
        active_frequency_hz: frequency,
        target_mode: phase50TargetMode,
        reference_mode: phase50ReferenceMode,
        display_view: phase50ViewMode,
        magnitude_mode: phase50MagnitudeMode,
        channels: Array.from({ length: 16 }, (_item, index) => {
            const channel = diagnostic?.channels?.[index] || {};
            const component = phase50ChannelComponent(channel);
            return {
                channel: index + 1,
                label: CHANNEL_MONTAGE[index]?.electrode || `CH${index + 1}`,
                board_group: CHANNEL_MONTAGE[index]?.board || channel.group || null,
                phase_deg: finiteOrNull(phase50DisplayChannelPhase(channel)),
                amplitude_uv: finiteOrNull(channel.amplitude_uv ?? component?.amplitude_uv),
                coefficient_magnitude_uv: finiteOrNull(component?.amplitude_uv),
                relative_target_power: finiteOrNull(channelPowerVisuals[index]?.relativePower),
                display_alpha: finiteOrNull(channelPowerVisuals[index]?.alpha),
                availability: channel.phase_status || channel.status || 'unavailable',
            };
        }),
        groups: {
            Cyton: {
                phase_deg: finiteOrNull(phase50GroupPhase(diagnostic?.groups?.cyton)),
                spatial_channel_concentration_R: finiteOrNull(diagnostic?.groups?.cyton?.concentration),
                amplitude_uv: finiteOrNull(diagnostic?.groups?.cyton?.mean_amplitude_uv),
            },
            Daisy: {
                phase_deg: finiteOrNull(phase50GroupPhase(diagnostic?.groups?.daisy)),
                daisy_relative_phase_deg: relativePhase,
                equivalent_signed_delay_ms: relativePhase !== null && frequency
                    ? -relativePhase * 1000 / (360 * frequency)
                    : null,
                spatial_channel_concentration_R: finiteOrNull(diagnostic?.groups?.daisy?.concentration),
                amplitude_uv: finiteOrNull(diagnostic?.groups?.daisy?.mean_amplitude_uv),
            },
        },
        recent_group_phase_history: temporalHistory,
    };
}

function flightdeckDualAliasExport() {
    const envelope = phase25AliasEnvelope();
    const cartesianTargets = Object.fromEntries(
        (coherentWaveformRendererModel?.targets || []).map(target => [target.identity, target])
    );
    const exportTarget = identity => {
        const diagnostic = envelope?.predicted_alias_targets?.[identity];
        const frequency = phase50ActiveFrequency(diagnostic);
        if(diagnostic?.status !== 'established' || !frequency) return {
            identity,
            frequency_hz: null,
            exact_target_frequency_hz: null,
            availability: 'unavailable',
            groups: {},
            channels: [],
            cartesian: cartesianTargets[identity] || { series: [] },
        };
        const channelComponents = (diagnostic.channels || []).map(channel =>
            channel?.phase_status === 'available' ? phase50ChannelComponent(channel, diagnostic) : null
        );
        const powerVisuals = cartesianTargets[identity]?.channel_power_visuals || [];
        const compactComponent = component => {
            if(!component) return null;
            const real = finiteOrNull(component.real_uv ?? component.real);
            const imag = finiteOrNull(component.imag_uv ?? component.imag);
            return {
                real_uv: real,
                imag_uv: imag,
                amplitude_uv: finiteOrNull(component.amplitude_uv)
                    ?? (real !== null && imag !== null ? Math.hypot(real, imag) : null),
                phase_deg: finiteOrNull(component.phase_deg)
                    ?? (real !== null && imag !== null ? Math.atan2(imag, real) * 180 / Math.PI : null),
            };
        };
        return {
            identity,
            display_side: envelope?.display_order?.left_identity === identity
                ? 'lower'
                : envelope?.display_order?.right_identity === identity ? 'higher' : null,
            harmonic: diagnostic.harmonic,
            frequency_hz: frequency,
            exact_target_frequency_hz: frequency,
            availability: 'available',
            prediction_source: diagnostic.prediction_source,
            folding_authority: diagnostic.folding_authority,
            reference_mode: phase50ReferenceMode,
            groups: {
                Cyton: {
                    phase_deg: finiteOrNull(phase50GroupPhase(diagnostic.groups?.cyton, diagnostic)),
                    coefficient: compactComponent(phase50GroupComponent(diagnostic.groups?.cyton, diagnostic)),
                    concentration_R: finiteOrNull(diagnostic.groups?.cyton?.concentration),
                },
                Daisy: {
                    phase_deg: finiteOrNull(phase50GroupPhase(diagnostic.groups?.daisy, diagnostic)),
                    coefficient: compactComponent(phase50GroupComponent(diagnostic.groups?.daisy, diagnostic)),
                    concentration_R: finiteOrNull(diagnostic.groups?.daisy?.concentration),
                },
            },
            channels: Array.from({ length: 16 }, (_item, index) => {
                const channel = diagnostic.channels?.[index] || {};
                const component = channelComponents[index];
                return {
                    channel: index + 1,
                    label: CHANNEL_MONTAGE[index]?.electrode || `CH${index + 1}`,
                    board_group: CHANNEL_MONTAGE[index]?.board || channel.group || null,
                    phase_deg: finiteOrNull(phase50DisplayChannelPhase(channel, diagnostic)),
                    amplitude_uv: finiteOrNull(channel.amplitude_uv),
                    coefficient: compactComponent(component),
                    stream_coefficient_uv: channel.coefficient_uv || null,
                    cyton_relative_coefficient_uv: channel.relative_coefficient_uv || null,
                    relative_target_power: finiteOrNull(powerVisuals[index]?.relative_target_power),
                    display_alpha: finiteOrNull(powerVisuals[index]?.display_alpha),
                    availability: channel.phase_status || channel.status || 'unavailable',
                };
            }),
            cartesian: cartesianTargets[identity] || { series: [] },
        };
    };
    return {
        locked_mains_frequency_hz: finiteOrNull(envelope?.locked_mains_frequency_hz),
        predicted_alias_targets: {
            H2: exportTarget('H2'),
            H3: exportTarget('H3'),
        },
        display_order: { ...(envelope?.display_order || {}) },
        alias_separation_hz: finiteOrNull(envelope?.alias_separation_hz),
        observed_25hz_tracker_context: { ...(envelope?.observed_25hz_tracker_context || {}) },
    };
}

function flightdeckCycleComponentExport() {
    const diagnostic = phase50Diagnostic;
    const compactComponent = (component, span = phase50CycleSpan) => ({
        real_uv: finiteOrNull(component?.real_uv ?? component?.real),
        imag_uv: finiteOrNull(component?.imag_uv ?? component?.imag),
        amplitude_uv: finiteOrNull(component?.amplitude_uv),
        phase_deg: finiteOrNull(component?.phase_deg),
        equivalent_phase_poles_deg: FFT_HELPERS.equivalentCyclePhaseDirections(
            component?.phase_deg,
            span,
        ),
    });
    return {
        identity: diagnostic?.identity || null,
        display_side: diagnostic?.identity
            ? orderedPhase25AliasTargets().find(item => item.identity === diagnostic.identity)?.side || null
            : null,
        active_frequency_hz: phase50ActiveFrequency(diagnostic),
        cycle_span: phase50CycleSpan,
        amplitude_normalization_mode: phase50MagnitudeMode,
        reference: phase50ReferenceMode,
        target_mode: phase50TargetMode,
        zero_signal_radius_fraction: 0.65,
        radial_displacement_fraction: 0.28,
        model: 'amplitude*cos(cycleSpan*theta-phase)',
        groups: {
            Cyton: compactComponent(phase50GroupComponent(diagnostic?.groups?.cyton)),
            Daisy: compactComponent(phase50GroupComponent(diagnostic?.groups?.daisy)),
        },
        channels: (diagnostic?.channels || []).map((channel, index) => ({
            channel: index + 1,
            group: CHANNEL_MONTAGE[index]?.board || channel.group || null,
            availability: channel.phase_status || 'unavailable',
            coefficient: compactComponent(phase50ChannelComponent(channel)),
        })),
        sampled_canvas_points_exported: false,
    };
}

function buildFlightdeckRendererSnapshot() {
    const rendererCapturedAt = new Date().toISOString();
    const rendererEndSampleIndex = phaseDiagnosticSnapshot?.sample_end_index ?? sampleCount;
    const rendererCapture = {
        captured_at: rendererCapturedAt,
        end_sample_index: rendererEndSampleIndex,
        diagnostic_sequence_id: phaseDiagnosticSnapshot?.diagnostic_sequence_id ?? null,
        stream_generation: phaseDiagnosticSnapshot?.stream_generation ?? null,
        sample_index_interval: 'start_inclusive_end_exclusive',
    };
    const phaseCapturedAtUnixS = Number(phaseDiagnosticSnapshot?.created_at_unix_s);
    const phaseCapture = {
        captured_at: Number.isFinite(phaseCapturedAtUnixS)
            ? new Date(phaseCapturedAtUnixS * 1000).toISOString()
            : null,
        end_sample_index: phaseDiagnosticSnapshot?.sample_end_index ?? null,
        diagnostic_sequence_id: phaseDiagnosticSnapshot?.diagnostic_sequence_id ?? null,
        stream_generation: phaseDiagnosticSnapshot?.stream_generation ?? null,
        sample_index_interval: 'start_inclusive_end_exclusive',
    };
    const phaseHistory = flightdeckPhaseHistoryExport();
    const historyTimestamps = [
        ...phase50History.map(item => Number(item.timestampMs)),
        ...(wholeHeadSpectrogramState?.history || []).map(item => Number(item.timestampMs)),
    ].filter(Number.isFinite);
    const latestValues = Array.isArray(eegBuffer.at(-1)) ? eegBuffer.at(-1) : [];
    const currentRefresh = finiteOrNull(window.experimentActiveRefreshRateHz)
        ?? finiteOrNull(String(document.getElementById('vrRefresh')?.textContent || '').match(/[0-9.]+/)?.[0]);
    const newestSpectrogramTimestampMs = finiteOrNull(
        wholeHeadSpectrogramState?.history?.at(-1)?.timestampMs
    );
    const warnings = [];
    const dualAliasExport = flightdeckDualAliasExport();
    for(const frequency of [25, 50]) {
        const estimate = phaseDiagnosticSnapshot?.tracker?.estimates?.[String(frequency)];
        if(estimate && estimate.lifecycle_state !== 'LOCKED') warnings.push(`${frequency}-Hz tracker not locked`);
    }
    if(!phaseDiagnosticSnapshot?.tracker?.alias_prediction) warnings.push('alias prediction unavailable');
    if(authoritativeDeviceState?.vr?.active_source === 'none') warnings.push('VR EMI inactive');
    if(!(wholeHeadSpectrogramState?.history || []).length) warnings.push('spectrogram not ready');

    return {
        identity: {
            sample_rate_hz: eegDisplaySampleRateHz,
            channel_labels: CHANNEL_MONTAGE.map((channel, index) => `CH${index + 1} ${channel.electrode}`),
            stream_generation: phaseDiagnosticSnapshot?.stream_generation ?? null,
            current_end_sample_index: rendererEndSampleIndex,
            capture_scope: 'browser_renderer_state',
            captured_at: rendererCapturedAt,
            snapshot_history_start: historyTimestamps.length ? new Date(Math.min(...historyTimestamps)).toISOString() : null,
            snapshot_history_end: historyTimestamps.length ? new Date(Math.max(...historyTimestamps)).toISOString() : null,
        },
        current_flightdeck_state: {
            fft_scale: fftScaleMode,
            fft_filter_display_state: eegFilterMode,
            fft_normalization: window.currentNormalizationMode,
            spectrogram_power_scale: spectrogramScaleMode,
            spectrogram_filter_state: spectrogramFilterMode,
            phase_focus_hz: phase50FocusHz,
            phase_target_mode: phase50TargetMode,
            phase_reference_mode: phase50ReferenceMode,
            phase_view: phase50ViewMode,
            phase_magnitude_mode: phase50MagnitudeMode,
            cartesian_display_mode: coherentWaveformDisplayMode,
            mains_configured_frequency_hz: eegMainsFreqHz,
            vr_emi_active: authoritativeDeviceState?.vr?.active_source !== 'none',
            current_headset_refresh_rate_hz: currentRefresh,
        },
        live_stream: {
            display_mode: streamDisplayMode,
            display_window_ms: streamWindowMs,
            units: window.streamUseDb ? 'signed dB display transform' : 'microvolts',
            renderer_series: activeMainStreamSeries.map(item => ({
                label: item.label,
                channel: item.channelIndex || null,
                values: (item.series?.data || [])
                    .filter(point => Number(point[0]) >= Number(streamDisplayClockMs) - Number(streamWindowMs))
                    .map(point => ({ timestamp_ms: point[0], value: point[1] })),
            })),
        },
        diagnostic_histories: {
            duration_s: 60,
            tracker_25_50: phase50TrackerHistory.map(item => ({ ...item })),
            active_phase: phaseHistory.entries,
            bounded: true,
            persisted_to_disk_continuously: false,
        },
        fft_spectrum: fftRendererModel || {
            status: 'not ready',
            frequency_hz: [],
            whole_head_values: [],
        },
        whole_head_spectrogram: flightdeckSpectrogramExport(),
        phase_vector: flightdeckPhaseExport(),
        cartesian_coherent_waveform: coherentWaveformRendererModel || { status: 'not ready' },
        raw_fold: rawFoldRendererModel || { status: 'not rendered in current diagnostic session' },
        cycle_component: flightdeckCycleComponentExport(),
        channel_values: phase25DualAliasMode() ? {
            mode: 'dual_predicted_alias_targets',
            shared_sort: phase50ChannelSortMode,
            display_order: dualAliasExport.display_order,
            values_source: 'predicted_alias_targets.H2/H3.channels',
        } : {
            units: 'microvolts in current waveform/FFT display pipeline',
            values: CHANNEL_MONTAGE.map((channel, index) => ({
                channel: index + 1,
                label: channel.electrode,
                group: channel.board,
                value: finiteOrNull(latestValues[index]),
                railed: channelIsRailed(index + 1),
            })),
        },
        locked_mains_frequency_hz: dualAliasExport.locked_mains_frequency_hz,
        predicted_alias_targets: dualAliasExport.predicted_alias_targets,
        display_order: dualAliasExport.display_order,
        alias_separation_hz: dualAliasExport.alias_separation_hz,
        observed_25hz_tracker_context: dualAliasExport.observed_25hz_tracker_context,
        vr_headset: {
            connected: authoritativeDeviceState?.vr?.connected === true,
            status: authoritativeDeviceState?.vr?.lifecycle_status || 'idle',
            active_source: authoritativeDeviceState?.vr?.active_source || 'none',
            current_refresh_rate_hz: currentRefresh,
            model: document.getElementById('vrModel')?.textContent || adbHeadsetModel || null,
            refresh_rate_changes_events: [],
        },
        section_capture_metadata: {
            identity_environment: rendererCapture,
            current_flightdeck_state: rendererCapture,
            live_stream: rendererCapture,
            diagnostic_histories: rendererCapture,
            fft_spectrum: rendererCapture,
            whole_head_spectrogram: {
                captured_at: newestSpectrogramTimestampMs === null
                    ? null
                    : new Date(newestSpectrogramTimestampMs).toISOString(),
                latest_column_timestamp_ms: newestSpectrogramTimestampMs,
            },
            phase_vector: phaseCapture,
            cartesian_coherent_waveform: phaseCapture,
            raw_fold: phaseCapture,
            cycle_component: phaseCapture,
            channel_values: rendererCapture,
            vr_headset: rendererCapture,
        },
        warnings,
    };
}

async function exportFlightdeckDiagnosticSnapshot() {
    const button = document.getElementById('exportFlightdeckSnapshot');
    if(button?.disabled) return false;
    if(button) {
        button.disabled = true;
        button.setAttribute('aria-busy', 'true');
        button.textContent = 'Preparing snapshot...';
    }
    try {
        const response = await fetch('/api/diagnostics/eeg-flightdeck-snapshot', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(buildFlightdeckRendererSnapshot()),
        });
        if(!response.ok) throw new Error(`Snapshot export failed (${response.status})`);
        const blob = await response.blob();
        const disposition = response.headers.get('Content-Disposition') || '';
        const filename = disposition.match(/filename="?([^";]+)"?/i)?.[1]
            || `eeg_flightdeck_snapshot_${new Date().toISOString().replace(/[-:]/g, '').slice(0, 15)}.json`;
        const url = URL.createObjectURL(blob);
        const anchor = document.createElement('a');
        anchor.href = url;
        anchor.download = filename;
        document.body.appendChild(anchor);
        anchor.click();
        anchor.remove();
        setTimeout(() => URL.revokeObjectURL(url), 0);
        log(`Exported diagnostic-only EEG Flightdeck snapshot: ${filename}`, 'success');
        return true;
    } catch(error) {
        reportEegDiagnostic('eeg_flightdeck_snapshot_export_failed', 'error', error?.message || String(error));
        return false;
    } finally {
        if(button) {
            button.disabled = false;
            button.removeAttribute('aria-busy');
            button.textContent = 'Export 60-s diagnostic snapshot';
        }
    }
}

document.getElementById('exportFlightdeckSnapshot')?.addEventListener('click', exportFlightdeckDiagnosticSnapshot);
window.buildFlightdeckRendererSnapshot = buildFlightdeckRendererSnapshot;
window.exportFlightdeckDiagnosticSnapshot = exportFlightdeckDiagnosticSnapshot;

function drawExperimentHeadHeatmapFromFlightdeck() {
    if (!experimentHeadHeatmapCtx || !experimentHeadHeatmapCanvas || !headHeatmapCanvas) return;
    const width = Math.max(1, experimentHeadHeatmapCanvas.width);
    const height = Math.max(1, experimentHeadHeatmapCanvas.height);
    experimentHeadHeatmapCtx.clearRect(0, 0, width, height);
    experimentHeadHeatmapCtx.drawImage(headHeatmapCanvas, 0, 0, width, height);
}

function selectNode(chIdx) {
    chIdx = window.selectedChannelIdx === chIdx ? null : chIdx;
    window.selectedChannelIdx = chIdx;
    resetFftState({ clearBuffer: false });
    resetSpectrogramState();
    const chName = chIdx ? chList[chIdx - 1] : null;

    for(let i=1; i<=16; i++) {
        const el = document.getElementById(`list-${chList[i-1]}`);
        if(el) {
            if(!channelIsRailed(i)) {
                el.style.background = i === chIdx ? 'rgba(99,102,241,0.2)' : 'transparent';
                el.style.border = `1px solid ${i === chIdx ? 'rgba(99,102,241,0.5)' : 'rgba(255,255,255,0.05)'}`;
            }
        }

        // Highlight in smoothie chart legend
        const leg = document.getElementById(`legend-ch-${i-1}`);
        if(leg) {
            leg.style.opacity = (chIdx === null || i === chIdx) ? '1' : '0.72';
            leg.classList.toggle('legend-item--selected', i === chIdx);
            leg.setAttribute('aria-current', i === chIdx ? 'true' : 'false');
            // Emphasize the line
            if(streamDisplayMode === 'full' && timeSeries[i-1]) {
                const entry = (smoothie.seriesSet || []).find(item => item.timeSeries === timeSeries[i-1]);
                if(entry?.options) {
                    entry.options.lineWidth = (i === chIdx) ? STREAM_SELECTED_CHANNEL_LINE_WIDTH : STREAM_MAIN_CHANNEL_LINE_WIDTH;
                }
            }
        }
    }

    if(btnImpedanceSingle) {
        btnImpedanceSingle.style.display = chIdx ? 'inline-flex' : 'none';
        if(chIdx) btnImpedanceSingleText.textContent = `Check ${chName}`;
    }
    updateChannelRailedDecorations();
}

if(svg) {
    chList.forEach((ch, idx) => {
        const pos = headNodes[ch];
        const chIdx = idx + 1;
        const montage = CHANNEL_MONTAGE[idx];
        if (pos) {
            const g = document.createElementNS("http://www.w3.org/2000/svg", "g");
            g.style.cursor = "pointer";
            g.onclick = event => {
                event.stopPropagation();
                selectNode(chIdx);
            };

            const circle = document.createElementNS("http://www.w3.org/2000/svg", "circle");
            circle.setAttribute("cx", pos[0]); circle.setAttribute("cy", pos[1]); circle.setAttribute("r", "5");
            circle.setAttribute("fill", "rgba(5, 8, 15, 0.28)"); circle.setAttribute("stroke", montage.color);
            circle.setAttribute("stroke-width", "2"); circle.setAttribute("id", `node-${ch}`);
            circle.setAttribute("data-cable-color", montage.color);
            circle.setAttribute("data-wire", montage.wire);
            circle.style.transition = "all 0.3s ease";

            const text = document.createElementNS("http://www.w3.org/2000/svg", "text");
            text.setAttribute("x", pos[0]); text.setAttribute("y", pos[1] - 8);
            text.setAttribute("fill", "var(--text-primary)"); text.setAttribute("font-size", "5");
            text.setAttribute("text-anchor", "middle"); text.setAttribute("font-family", "var(--font-mono)");
            text.setAttribute("paint-order", "stroke");
            text.setAttribute("stroke", "rgba(5,8,15,0.8)");
            text.setAttribute("stroke-width", "0.8");
            text.textContent = ch;

            g.appendChild(circle); g.appendChild(text); svg.appendChild(g);

            const listItem = document.createElement('div');
            listItem.id = `list-${ch}`;
            listItem.className = 'impedance-channel-result';
            listItem.onclick = () => selectNode(chIdx);
            listItem.title = `${montage.wire} wire, ${montage.board} board, ${montage.location}`;
            listItem.dataset.baseTitle = listItem.title;
            listItem.innerHTML = `
                <span class="impedance-channel-label">
                    <span class="channel-cable-dot" style="background:${montage.color}"></span>
                    <span>CH${chIdx} ${ch} <span class="impedance-channel-meta">${montage.wire}/${montage.board}</span></span>
                </span>
                <span id="val-${ch}" style="font-weight:600">-</span>
            `;
            const boardList = montage.board === 'Cyton' ? impedanceCytonList : impedanceDaisyList;
            if(boardList) boardList.appendChild(listItem);
        }
    });
    streamChannelChromeReady = true;
    updateChannelRailedDecorations();
    setTimeout(() => drawHeadHeatmap(true), 0);
}

// WebSocket
let wsReconnectTimer = null;
let wsReconnectEnabled = true;
let wsConnectedOnce = false;
let wsOutageDiagnosticLastAt = 0;
const WS_OUTAGE_DIAGNOSTIC_STORAGE_KEY = 'eeg-vr-emi.ws-outage-last-at';

function claimWebSocketOutageDiagnostic(nowMs = Date.now()) {
    const now = Number(nowMs);
    if(!Number.isFinite(now)) return false;
    if(now - wsOutageDiagnosticLastAt < WS_OUTAGE_DIAGNOSTIC_THROTTLE_MS) return false;
    try {
        const sharedLastAt = Number(localStorage.getItem(WS_OUTAGE_DIAGNOSTIC_STORAGE_KEY) || 0);
        if(now - sharedLastAt < WS_OUTAGE_DIAGNOSTIC_THROTTLE_MS) return false;
        localStorage.setItem(WS_OUTAGE_DIAGNOSTIC_STORAGE_KEY, String(now));
    } catch(_error) {
        // Storage can be disabled; per-page throttling still applies.
    }
    wsOutageDiagnosticLastAt = now;
    return true;
}

function scheduleWebSocketReconnect() {
    if(!wsReconnectEnabled || wsReconnectTimer !== null) return;
    wsReconnectTimer = setTimeout(() => {
        wsReconnectTimer = null;
        connectWS();
    }, WS_RECONNECT_MS);
}

function connectWS() {
    if(!wsReconnectEnabled) return;
    if(ws && (ws.readyState === WebSocket.CONNECTING || ws.readyState === WebSocket.OPEN)) return;
    if(wsReconnectTimer !== null) {
        clearTimeout(wsReconnectTimer);
        wsReconnectTimer = null;
    }
    const url = `${location.protocol === 'https:' ? 'wss' : 'ws'}://${location.host}/ws/eeg`;
    const socket = new WebSocket(url);
    ws = socket;
    let opened = false;
    socket.onopen = () => {
        if(ws !== socket) return;
        opened = true;
        wsConnectedOnce = true;
        setWsUi('Connected', { connected: true });
        log('WebSocket connected to backend', 'success');
        socket.send(JSON.stringify({ type: 'register', role: 'dashboard' }));
        sendDashboardStreamConfig();
        phaseDiagnosticLatestRequestInFlight = false;
        phaseDiagnosticLatestRequestId = null;
        requestLatestPhaseDiagnosticSnapshot();
        reportEegDiagnostic('eeg_websocket_connected', 'info', 'EEG WebSocket connected');
        // every (re)connect re-reads what the server holds -- purpose
        // Pre-run complete?, arm, campaign, morning-after, saved contact check --
        // so a reload or a dropped connection never leaves a stale picture.
        if(window.PreRunSharedState) window.PreRunSharedState.reReadAll();
        else loadSavedContactResult();
    };
    socket.onmessage = (evt) => {
        if(ws !== socket) return;
        try {
            const data = JSON.parse(evt.data);
            if (data.type === 'device_state.v1') {
                applyAuthoritativeDeviceState(data);
            } else if (data.type === 'eeg_filter_state.v1') {
                if(data.accepted === true && typeof data.filter_mode === 'string') {
                    syncFilterMetadata(data);
                    reportEegDiagnostic(
                        'eeg_filter_acknowledged',
                        'info',
                        `EEG backend accepted ${filterModeLabel(data.filter_mode)}; waiting for the first arriving samples tagged with that mode`,
                        { accepted_filter_mode: data.filter_mode, filter_profile: eegFilterProfile },
                    );
                } else {
                    eegPendingFilterMode = null;
                    syncFilterButtons();
                    updateFilterLabel();
                    reportEegDiagnostic(
                        'eeg_filter_rejected',
                        'error',
                        `EEG backend rejected filter mode ${data.requested_filter_mode || 'unknown'}`,
                    );
                }
            } else if (data.type === 'spectrogram_filter_state.v1') {
                if(data.accepted === true) {
                    reportEegDiagnostic(
                        'eeg_spectrogram_filter_acknowledged',
                        'info',
                        `Spectrogram backend accepted ${filterModeLabel(data.filter_mode)}; FFT/waveform filter unchanged`,
                        { accepted_filter_mode: data.filter_mode, filter_profile: data.filter_profile },
                    );
                } else {
                    spectrogramPendingFilterMode = null;
                    syncSpectrogramFilterControls();
                    reportEegDiagnostic(
                        'eeg_spectrogram_filter_rejected',
                        'error',
                        `Spectrogram backend rejected filter mode ${data.requested_filter_mode || 'unknown'}`,
                    );
                }
            } else if (data.type === 'polar_filter_state.v1') {
                if(data.accepted === true) {
                    syncExperimentPolarMetadata({ polar_filter_mode: data.filter_mode });
                    reportEegDiagnostic(
                        'eeg_polar_filter_acknowledged',
                        'info',
                        `Phase-polar backend accepted ${filterModeLabel(data.filter_mode)}; FFT/spectrogram filters unchanged`,
                        { accepted_filter_mode: data.filter_mode, filter_profile: data.filter_profile },
                    );
                } else {
                    experimentPolarPendingFilterMode = null;
                    syncExperimentPolarFilterControls();
                    reportEegDiagnostic(
                        'eeg_polar_filter_rejected',
                        'error',
                        `Phase-polar backend rejected filter mode ${data.requested_filter_mode || 'unknown'}`,
                    );
                }
            } else if (data.type === 'eeg_stream_loss') {
                renderEegStreamLossState(data.detected === true, data);
            } else if (data.type === 'phase_diagnostic_latest_response.v1') {
                acceptLatestPhaseDiagnosticResponse(data);
            } else if (data.type === 'phase_focus_state.v1') {
                if(data.accepted === true && [25, 50].includes(Number(data.frequency_hz))) {
                    setPhase50FocusHz(Number(data.frequency_hz), { send: false });
                } else {
                    phase50PendingFocusHz = null;
                    setPhase50FocusHz(Number(data.frequency_hz) === 25 ? 25 : 50, { send: false });
                }
            } else if (data.type === 'eeg_chunk' && data.data) {
                if(!acceptAuthoritativeEegPayload(data)) return;
                if(!applyEegDisplaySettling(data)) return;
                clearEegStreamLossStateIfActive();
                flightdeckRenderCounters.ingress_chunks += 1;
                renderLiveSignalState(data.signal_state || 'NORMAL_EEG', data.impedance_context || {});
                const filterSync = syncFilterMetadata(data, { streamPayload: true });
                if(!filterSync.acceptStreamPayload) return;
                headMapLastChunkAt = Date.now();
                headMapLastSignalState = data.signal_state || 'NORMAL_EEG';
                headMapLastImpedanceContext = data.impedance_context || null;
                syncSpectrogramMetadata(data);
                syncExperimentPolarMetadata(data);
                if(data.phase_cycle_diagnostic && typeof data.phase_cycle_diagnostic === 'object') {
                    acceptPhaseDiagnosticSnapshot(data.phase_cycle_diagnostic);
                }
                const pipelineSignature = [
                    data.display_pipeline_version || 'legacy_or_unknown',
                    data.filter_mode || 'unknown',
                    data.fft_source || 'legacy_or_unknown',
                ].join(':');
                if(pipelineSignature !== lastEegPipelineSignature) {
                    lastEegPipelineSignature = pipelineSignature;
                    const legacyPipeline = data.display_pipeline_version !== 'eeg_processed_signal_v3'
                        || data.fft_source !== 'data';
                    reportEegDiagnostic(
                        'eeg_pipeline_active',
                        legacyPipeline ? 'warning' : 'info',
                        `EEG pipeline ${data.display_pipeline_version || 'unknown'}: waveform/FFT/head-map=data; spectrogram=${data.spectrogram_source || 'unavailable'} filter=${data.spectrogram_filter_mode || 'unknown'}; phase-polar=${data.polar_source || 'unavailable'} filter=${data.polar_filter_mode || 'unknown'}`,
                        {
                            pipeline: data.display_pipeline_version,
                            filter_mode: data.filter_mode,
                            fft_source: data.fft_source,
                            filter_applied: data.filter_applied,
                            spectrogram_pipeline: data.spectrogram_pipeline_version,
                            spectrogram_filter_mode: data.spectrogram_filter_mode,
                            polar_pipeline: data.polar_pipeline_version,
                            polar_filter_mode: data.polar_filter_mode,
                        },
                    );
                }
                handleStreamDisplayModeTransition(data.display_mode);
                if(Object.prototype.hasOwnProperty.call(data, 'stream_source')) {
                    const incomingSource = normalizeStreamSource(data.stream_source);
                    if(incomingSource !== streamSource) {
                        streamSource = incomingSource;
                        resetStreamSourceDisplay();
                    }
                    syncStreamSourceControls();
                }
                if (Number.isFinite(Number(data.sample_rate_hz)) && Number(data.sample_rate_hz) > 0) {
                    const nextDisplaySampleRateHz = Number(data.sample_rate_hz);
                    if(nextDisplaySampleRateHz !== eegDisplaySampleRateHz) {
                        eegDisplaySampleRateHz = nextDisplaySampleRateHz;
                        resetStreamVisualAverageBuffer();
                        resetStreamPlaybackState(true);
                    } else {
                        eegDisplaySampleRateHz = nextDisplaySampleRateHz;
                    }
                }
                const fftSampleRate = Number(data.sample_rate_hz);
                if (Number.isFinite(fftSampleRate) && fftSampleRate > 0) {
                    const nextFftSampleRate = fftSampleRate;
                    if (nextFftSampleRate !== eegFftSampleRateHz) {
                        eegFftSampleRateHz = nextFftSampleRate;
                        resetFftState();
                    } else {
                        eegFftSampleRateHz = nextFftSampleRate;
                    }
                }
                // A filter, source, or mains configuration change starts a new
                // signal domain. Mixing the old ring into the new FFT delayed
                // visible notch action by a complete 512-sample window and left
                // stale waveform history on screen.
                const incomingSignalSignature = [
                    data.source || 'unknown',
                    data.stream_source || 'live',
                    data.filter_mode || 'unknown',
                    data.env_noise_mode || 'unknown',
                    data.mains_freq_hz || 'unknown',
                    data.sample_rate_hz || 'unknown',
                    data.signal_state || 'NORMAL_EEG',
                ].join(':');
                if(fftSignalSignature !== null && fftSignalSignature !== incomingSignalSignature) {
                    resetStreamSignalDisplay({ resetSpectrogram: false });
                }
                fftSignalSignature = incomingSignalSignature;
                if(fftSignalMode !== data.filter_mode) fftSignalModeSamples = 0;
                fftSignalMode = data.filter_mode;
                fftSignalModeSamples = Math.min(FFT_SIZE, fftSignalModeSamples + data.data.length);
                fftBuffer.push(...data.data);
                if (typeof markExperimentFftSamplesReceived === 'function') markExperimentFftSamplesReceived(data.data.length);
                if (fftBuffer.length > FFT_SIZE) fftBuffer = fftBuffer.slice(-FFT_SIZE);
                updateFilterLabel();

                const incomingSpectrogramSignature = spectrogramSignalSignatureForPayload(data);
                if(
                    spectrogramSignalSignature !== null
                    && spectrogramSignalSignature !== incomingSpectrogramSignature
                ) {
                    resetSpectrogramSignalDisplay();
                }
                spectrogramSignalSignature = incomingSpectrogramSignature;
                appendSpectrogramIngressSamples(data);

                const incomingPolarData = Array.isArray(data.polar_data)
                    ? data.polar_data
                    : [];
                experimentPolarBuffer.push(...incomingPolarData);
                experimentPolarSampleClock += incomingPolarData.length;
                if(experimentPolarBuffer.length > POLAR_BUFFER_SIZE) {
                    experimentPolarBuffer = experimentPolarBuffer.slice(-POLAR_BUFFER_SIZE);
                }

                const now = Date.now();
                const lastSample = data.data[data.data.length - 1];
                let railedChannelNumbers = Array.isArray(data.railed_channels)
                    ? data.railed_channels.map(value => Number(value))
                    : [];
                if(!railedChannelNumbers.length && Array.isArray(lastSample)) {
                    for (let i = 0; i < NUM_CHANNELS; i++) {
                        if(Math.abs(Number(lastSample[i]) || 0) > RAILED_UV_THRESHOLD) {
                            railedChannelNumbers.push(i + 1);
                        }
                    }
                }
                setRailedChannels(railedChannelNumbers);
                for (let i = 0; i < 16; i++) {
                    let isRailed = channelIsRailed(i + 1);
                    const rOverlay = document.getElementById(`chRailedOverlay${i}`);
                    if (rOverlay) rOverlay.style.display = isRailed ? 'flex' : 'none';
                }

                for (let sample of data.data) {
                    eegBuffer.push(sample);
                    if (eegBuffer.length > 256) eegBuffer.shift();
                    sampleCount++;
                }
                const chunkTiming = enqueueIncomingStreamChunk(
                    data.data,
                    eegDisplaySampleRateHz,
                    now,
                );
                if(chunkTiming?.reanchored && chunkTiming.arrivalDriftMs > 0) {
                    reportEegDiagnostic(
                        'eeg_stream_clock_reanchored',
                        'warning',
                        `EEG display clock preserved a ${chunkTiming.arrivalDriftMs.toFixed(1)} ms source gap`,
                        {
                            sample_count: data.data.length,
                            sample_rate_hz: eegDisplaySampleRateHz,
                            arrival_drift_ms: chunkTiming.arrivalDriftMs,
                        },
                    );
                }
                updateHeadHeatmap(data.data);
                const renderFft = flightdeckRendererActive('fft') || experimentBlockActive('polar');
                const renderSpectrogram = flightdeckRendererActive('spectrogram') || experimentBlockActive('spectrogram');
                const renderHeadmap = flightdeckRendererActive('headmap') || experimentBlockActive('headmap');
                if(renderFft || renderSpectrogram || renderHeadmap) {
                    requestAnimationFrame(() => {
                        if(renderSpectrogram) updateSpectrogramFromBuffer();
                        if(renderFft) window.drawFFT();
                        if(renderHeadmap) drawHeadHeatmap();
                        if(experimentBlockActive('headmap')) updateExperimentHeadMap();
                    });
                }
            } else if (data.type === 'impedance_progress') {
                experimentImpedanceRunning = true;
                // realign D1/C4: the post-scan counts from 1 of 16 again (see impedanceScanCount).
                impedanceScanState = PROTOCOL_STATUS?.impedanceScanCount
                    ? PROTOCOL_STATUS.impedanceScanCount(impedanceScanState, data.channel, data.phase)
                    : { completed: Math.min(impedanceExpectedCount, impedanceCompletedCount + 1), expected: impedanceExpectedCount, restarted: false };
                if(impedanceScanState.restarted) latestImpedanceResults = {};
                impedanceExpectedCount = impedanceScanState.expected;
                impedanceCompletedCount = impedanceScanState.completed;
                const {evaluable, recoveryRequired, channelName: chName} = renderImpedanceChannelResult(data.channel, data.result);
                latestImpedanceResults[`CH${String(data.channel).padStart(2, '0')}`] = data.result || {};
                if(data.result && data.result.method_id) window.setImpedanceMethodLabel?.(data.result.method_id);
                // realign G1: the campaign bar's "channel x of 16" (pre_run_campaign.js runStepText).
                window.__impedanceProgress = { channel: Number(data.channel), total: NUM_CHANNELS, at: Date.now() };
                const nextChannel = Number(data.channel) + 1;
                if(impedanceExpectedCount > 1 && nextChannel <= NUM_CHANNELS) {
                    const nextValue = document.getElementById(`val-${chList[nextChannel - 1]}`);
                    if(nextValue && nextValue.textContent === 'Waiting') nextValue.textContent = 'Measuring...';
                }
                setImpedanceProgressText(
                    impedanceExpectedCount > 1
                        ? `Measured ${impedanceCompletedCount}/${impedanceExpectedCount} channels; last: CH${data.channel} ${data.result.status || ''}.`
                        : `CH${data.channel} measured: ${data.result.status || ''}.`,
                );
                updateChannelRailedDecorations();
                updateExperimentHeadMap();
                if(recoveryRequired) {
                    log(`CH${data.channel} (${chName}): restoration failed; board configuration recovery is required`, 'error');
                } else if(data.result.status === 'SKIPPED_RAILED') {
                    log(`CH${data.channel} (${chName}): skipped impedance because channel is RAILED`, 'warning');
                } else {
                    const reason = String(data.result.evaluability_status || data.result.status || 'unknown').replaceAll('_', ' ');
                    const observed = data.result.layer_a?.active_sample_count
                        ?? data.result.transaction?.active_sample_count
                        ?? data.result.active_sample_count;
                    const inventory = reason === 'not evaluable sample count'
                        ? `; sample inventory ${observed ?? '--'}/${data.result.required_active_sample_count ?? 625}`
                        : '';
                    log(`CH${data.channel} (${chName}): ${evaluable ? 'measurement captured' : `measurement unavailable - ${reason}${inventory}`}`, evaluable ? 'info' : 'warning');
                }
            } else if (data.type === 'impedance_complete') {
                window.ContactValueTable?.handleScanComplete();
                experimentImpedanceRunning = false;
                headMapLastSignalState = null; // C4: the scan words end with the scan
                setLoading(btnImpedance, false);
                setLoading(btnImpedanceHardware, false);
                setLoading(btnImpedanceLegacy, false);
                // label the results by the method that produced them.
                window.setImpedanceMethodLabel?.(data.summary?.method_id || data.baseline?.summary?.method_id, data.summary);
                document.querySelectorAll('[data-protocol-impedance]').forEach(button => setLoading(button, false));
                if(btnImpedanceSingle) setLoading(btnImpedanceSingle, false);
                const suffix = data.emulated ? ' (synthetic emulator; stream/SD resumed)' : '';
                const phaseLabel = data.phase ? `${data.phase}-flight ` : '';
                const autoLabel = data.automatic ? 'automatic ' : '';
                log(`${autoLabel}${phaseLabel}impedance check complete${suffix}.`, data.error ? 'error' : 'success');
                const warnings = data.baseline?.quality_warnings || [];
                if(Array.isArray(warnings) && warnings.length) {
                    const cutoff = data.baseline?.warning_cutoff_kohm ?? '--';
                    log(`Impedance QC warning > ${cutoff} kOhm: ${warnings.map(item => `${item.channel} ${item.electrode}`).join(', ')}`, 'warning');
                }
                const summaryChannels = data.summary?.channels || data.baseline?.summary?.channels || {};
                Object.entries(summaryChannels).forEach(([channel, result]) => {
                    latestImpedanceResults[channel] = result || {};
                    const channelNumber = Number(String(channel).replace(/^CH/i, ''));
                    if(Number.isInteger(channelNumber) && channelNumber >= 1 && channelNumber <= NUM_CHANNELS) {
                        renderImpedanceChannelResult(channelNumber, result || {});
                    }
                });
                updateChannelRailedDecorations();
                updateExperimentHeadMap();
                const results = Object.values(summaryChannels);
                const captured = Number(data.summary?.candidate_estimate_channel_count
                    ?? results.filter(result => Number.isFinite(result?.compatibility_estimate_kohm)).length);
                const finishedAt = new Date().toLocaleTimeString('en-GB', { hour12: false });
                setImpedanceProgressText(data.error
                    ? `Impedance check failed at ${finishedAt}: ${data.error}`
                    : `Impedance check completed at ${finishedAt}: ${captured}/${results.length || impedanceCompletedCount} channels measured. Contact-quality bands are not configured in the active authority.`);
                if(data.error) {
                    log(`Impedance action required: ${data.error}. Configuration is unsafe; ordinary recording remains blocked until recovery or disconnect.`, 'error');
                }
                if(data.summary?.recovery_required === true || data.recovery_required === true) {
                    renderLiveSignalState('CONFIGURATION_UNSAFE');
                }
                window.refreshBoardConfigurationAuthority?.();
                if(data.auto_continue?.status === 'continued') {
                    log('Clean pre-flight impedance passed; timed protocol epochs auto-started.', 'success');
                } else if(data.auto_continue?.error) {
                    log(`Clean pre-flight auto-start failed: ${data.auto_continue.error}`, 'error');
                }
                if(data.operator_gate) renderOperatorGatePanel(data.operator_gate);
                if(data.postflight_stop) {
                    refreshProtocolStatus();
                    scheduleDataLibraryRefresh(); // refreshes Run library + analysis only when visible; deferred otherwise
                    refreshAliasingHistoryViews();
                }
            } else if (data.type === 'protocol_status') {
                const statusPayload = {
                    ...(data.protocol || {}),
                    conductor: data.conductor,
                    operator_gate: data.operator_gate,
                    last_completed_run: data.last_completed_run || data.conductor?.last_completed_run,
                };
                renderProtocolStatus(statusPayload);
                logProtocolStatusSnapshot(statusPayload);
                scheduleDataLibraryRefresh();
            } else if (data.type === 'protocol_run_aborted') {
                // Surface an aborted run immediately and prominently. Without
                // this the experiment page sat on "starting" while the run had
                // already died (e.g. no ADB headset), looking hung.
                if (typeof window.logRunAbortOnce === 'function') window.logRunAbortOnce(data.abort_reason || 'unknown reason');
                scheduleDataLibraryRefresh();
            } else if (data.type === 'campaign_stop_progress') {
                window.PreRunCampaign?.noteStopBroadcast?.(data.stop_progress);
            } else if (data.type === 'run_screenshot') {
                if (typeof handleRunScreenshotPreview === 'function') {
                    handleRunScreenshotPreview(data);
                }
            } else if (data.type === 'morning_after_progress') {
                // E1: card import progress, per Run and per step.
                if (window.PreRunMorningAfter && window.PreRunMorningAfter.handleProgress) window.PreRunMorningAfter.handleProgress(data.progress || {});
            } else if (data.type === 'morning_after') {
                if (window.PreRunMorningAfter) window.PreRunMorningAfter.handleBroadcast(data.morning_after || {});
            } else if (data.type === 'sd_dropzone') {
                renderDropzoneReview(data.sd_dropzone || {});
                scheduleDataLibraryRefresh();
            } else if (data.type === 'analysis_progress') {
                if (typeof window.handleAnalysisProgress === 'function') window.handleAnalysisProgress(data);
            } else if (data.type === 'report_progress') {
                if (typeof window.handleReportProgress === 'function') window.handleReportProgress(data);
            } else if (data.type === 'tv_dataset_progress') {
                if (typeof window.handleTvDatasetProgress === 'function') window.handleTvDatasetProgress(data);
            } else if (data.type === 'research_export_progress') {
                if (typeof window.handleResearchExportProgress === 'function') window.handleResearchExportProgress(data);
            } else if (data.type === 'diagnostics_campaign_state.v1') {
                window.dispatchEvent(new CustomEvent('eeg-diagnostics-campaign-state', {
                    detail: data.campaign,
                }));
            } else if (['data_library_updated', 'sd_upload', 'data_run_analysis_active'].includes(data.type)) {
                scheduleDataLibraryRefresh();
            } else if (data.type === 'quest_refresh_state.v1' || data.type === 'quest_refresh_adherence.v1') {
                if(typeof renderQuestRefreshVerification === 'function') renderQuestRefreshVerification(data);
                const requested = Number(data.requested_target_rate_hz);
                if(Number.isFinite(requested)) sourcePreviewRate = requested;
                updateQuestPreviewOverlay();
                if(data.verification_status && !['verified', 'collecting', 'requesting'].includes(data.verification_status)) {
                    log(`Quest refresh ${data.verification_status}: ${(data.invalidation_reasons || []).join(', ') || 'no verified conclusion'}`,
                        data.verification_status === 'invalid' ? 'error' : 'warning', vrLogConsole || logConsole);
                }
            } else if (data.type === 'vr_telemetry') {
                lastVrTelemetryAt = Date.now();
                // The Connected Headset card (serial/model/refresh/ADB state) is
                // driven from the HEADSET over ADB (renderConnectedHeadsetFromAdb),
                // NOT from this WebXR-page telemetry. Frame drops are the one metric
                // with no ADB equivalent, so the page still feeds that field.
                setText('vrDrops', data.frame_drops || 0);
                if (data.activeColor) {
                    sourcePreviewVrAck = normalizeVisualLabel(data.activeColor);
                    sourcePreviewVrAckAt = Date.now();
                }
                updateQuestPreviewOverlay();
                if(data.log) {
                    log(data.log, 'info', vrLogConsole);
                }
            } else if (data.type === 'immersive_entry_attempt') {
                const expLog = document.getElementById('experimentLogConsole');
                const steps = Array.isArray(data.steps) ? data.steps : [];
                const stepNames = steps.map(s => s.step).join(', ');
                const level = data.adb_status === 'ok' ? 'info' : 'error';
                log(`Immersive entry: attempt ${data.attempt}/${data.max_attempts} — ADB ${data.adb_status} [${stepNames}]`,
                    level, expLog || logConsole);
            } else if (data.type === 'immersive_entry_probe') {
                const expLog = document.getElementById('experimentLogConsole');
                const confirmed = data.confirmed;
                const reason = data.reason || '';
                const mean = Array.isArray(data.mean_rgb) ? data.mean_rgb.map(v => v.toFixed(0)).join(',') : '--';
                const std = Array.isArray(data.std_rgb) ? data.std_rgb.map(v => v.toFixed(1)).join(',') : '--';
                const level = confirmed ? 'info' : 'warning';
                const tag = confirmed ? 'CONFIRMED' : 'NOT confirmed';
                log(`Immersive entry: probe ${data.attempt} — ${tag} (${reason}) mean=[${mean}] std=[${std}]`,
                    level, expLog || logConsole);
            } else if (data.type === 'immersive_entry_result') {
                const expLog = document.getElementById('experimentLogConsole');
                if (data.confirmed) {
                    log(`Immersive entry: CONFIRMED on attempt ${data.confirmed_on_attempt}/${data.attempts}`,
                        'info', expLog || logConsole);
                } else {
                    log(`Immersive entry: UNCONFIRMED after ${data.attempts} attempts — run continuing, verify headset is in VR`,
                        'error', expLog || logConsole);
                }
            } else if (data.type === 'sandbox_session') {
                setActiveSession(data.session || null);
            }
        } catch (e) {
            let payloadType = 'unparsed';
            try { payloadType = JSON.parse(evt.data)?.type || 'unknown'; } catch (_error) {}
            if(payloadType === 'sd_dropzone' && typeof dataPageLog === 'function') {
                dataPageLog(`SD dropzone update failed: ${e?.message || String(e)}`, 'error');
            }
            reportEegDiagnostic(
                'eeg_websocket_message_error',
                'error',
                e,
                { payload_type: payloadType, payload_bytes: String(evt.data || '').length },
            );
        }
    };
    socket.onclose = () => {
        if(ws !== socket) return;
        ws = null;
        phaseDiagnosticLatestRequestInFlight = false;
        phaseDiagnosticLatestRequestId = null;
        resetStreamIngressClock();
        resetSpectrogramAnalysisBuffer();
        setWsUi('Disconnected', { error: true });
        scheduleWebSocketReconnect();
    };
    socket.onerror = () => {
        if(ws !== socket || !wsReconnectEnabled) return;
        if(claimWebSocketOutageDiagnostic()) {
            const previouslyConnected = opened || wsConnectedOnce;
            reportEegDiagnostic(
                'eeg_websocket_error',
                previouslyConnected ? 'error' : 'warning',
                previouslyConnected
                    ? 'EEG WebSocket connection was interrupted; retrying'
                    : 'EEG WebSocket is not ready yet; retrying',
            );
        }
        socket.close();
    };
}

window.addEventListener('pagehide', () => {
    wsReconnectEnabled = false;
    if(wsReconnectTimer !== null) {
        clearTimeout(wsReconnectTimer);
        wsReconnectTimer = null;
    }
    const socket = ws;
    ws = null;
    phaseDiagnosticLatestRequestInFlight = false;
    phaseDiagnosticLatestRequestId = null;
    if(socket) {
        socket.onclose = null;
        socket.onerror = null;
        if(socket.readyState === WebSocket.CONNECTING || socket.readyState === WebSocket.OPEN) {
            socket.close(1000, 'Dashboard page hidden');
        }
    }
});

window.addEventListener('pageshow', () => {
    wsReconnectEnabled = true;
    connectWS();
});

// P20: the operator reads the plain sentence first; the machine reason code
// (kept for the Pre-run console, logs and tests) trails it as "(reason code: X)", the
// same format the campaign and Arm refusals use. Without a reason code the HTTP status trails instead.
function apiErrorText(body, status) {
    const safe = body && typeof body === 'object' ? body : {};
    const plain = safe.message || safe.error || 'request failed';
    return safe.reason_code ? `${plain} (reason code: ${safe.reason_code})` : `${plain} (HTTP status ${status})`;
}
// API Helpers
async function apiPost(endpoint, payload=null, options = {}) {
    const opts = { method: 'POST' };
    if (payload) { opts.headers = { 'Content-Type': 'application/json' }; opts.body = JSON.stringify(payload); }
    const timeoutMs = Math.max(0, Number(options.timeoutMs) || 0);
    const controller = timeoutMs > 0 ? new AbortController() : null;
    if(controller) opts.signal = controller.signal;
    const timeout = controller
        ? setTimeout(() => controller.abort(), timeoutMs)
        : null;
    try {
        const resp = await fetch(endpoint, opts);
        const body = await resp.json();
        if(!resp.ok) {
            throw new Error(apiErrorText(body, resp.status));
        }
        return body;
    } catch(err) {
        if(controller?.signal.aborted) {
            throw new Error(`Request timed out after ${timeoutMs} ms: ${endpoint}`);
        }
        throw err;
    } finally {
        if(timeout !== null) clearTimeout(timeout);
    }
}
async function apiPatch(endpoint, payload=null) {
    const opts = { method: 'PATCH' };
    if (payload) { opts.headers = { 'Content-Type': 'application/json' }; opts.body = JSON.stringify(payload); }
    const resp = await fetch(endpoint, opts);
    const body = await resp.json();
    if(!resp.ok) {
        throw new Error(apiErrorText(body, resp.status));
    }
    return body;
}

window.__eegStreamModuleReady = true;
