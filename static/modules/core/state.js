// static/modules/core/state.js

const NUM_CHANNELS = 16;
const CHART_CHANNELS = 16;
const WS_RECONNECT_MS = 3000;
const WS_OUTAGE_DIAGNOSTIC_THROTTLE_MS = 10000;
const EEG_STOP_REQUEST_TIMEOUT_MS = 15000;
const FFT_SIZE = 512;
const FFT_LIVE_AXIS_MAX_HZ = 65;
const FFT_SD_AXIS_MAX_HZ = 130;
const FFT_BIN_GROUP_SIZE = 1;
const FFT_LOG_DYNAMIC_RANGE_DB = 40;
const FFT_RENDER_INTERVAL_MS = 180;
const POLAR_RENDER_INTERVAL_MS = 250;
const FFT_SCALE_MIN_UV = 0.1;
const FFT_SCALE_RELEASE_HALF_LIFE_MS = 900;
const SPECTROGRAM_MAX_HZ = 65;
const SPECTROGRAM_FOCUS_MAX_HZ = 63;
// Native frequency zoom only changes the raster crop. Focused analysis may
// instead evaluate an explicitly bounded dense frequency grid from the same
// immutable source window. The analysis-window control independently trades
// temporal locality for effective spectral bandwidth.
const SPECTROGRAM_ANALYSIS_FFT_SIZES = Object.freeze([256, 512, 1024, 2048, 4096]);
const SPECTROGRAM_MIN_FFT_SIZE = SPECTROGRAM_ANALYSIS_FFT_SIZES[0];
const SPECTROGRAM_MAX_FFT_SIZE = SPECTROGRAM_ANALYSIS_FFT_SIZES.at(-1);
// Retain the analysis window plus enough live tail to regenerate every column
// received while an asynchronous 60-second history replay is being analysed.
const SPECTROGRAM_LIVE_BACKFILL_SECONDS = 15;
const SPECTROGRAM_HISTORY_SECONDS = 60;
// A 100 ms hop gives 97.6% overlap for the 512-sample full-scope Hann window.
const SPECTROGRAM_RENDER_INTERVAL_MS = 100;
const SPECTROGRAM_COLOR_CONTEXT_REFRESH_INTERVAL_MS = 5000;
const SPECTROGRAM_HISTORY_MAX_COLUMNS = Math.ceil(
    (SPECTROGRAM_HISTORY_SECONDS * 1000) / SPECTROGRAM_RENDER_INTERVAL_MS,
);
const SPECTROGRAM_DB_MIN = -30;
const SPECTROGRAM_DB_MAX = 40;
const SPECTROGRAM_SCALE_MIN_POWER_UV2 = 0.01;
const SPECTROGRAM_SCALE_RELEASE_HALF_LIFE_MS = 900;
const POLAR_PHASE_BIN_COUNT = 72;
const POLAR_BUFFER_SIZE = 512;
const PHASE50_HISTORY_DURATION_MS = 60000;
const PHASE50_HISTORY_MAX_UPDATES = 300;
const PHASE50_HISTORY_MIN_SPREAD_UPDATES = 5;
const PHASE_DIAGNOSTIC_RENDER_INTERVAL_MS = 200;
const STREAM_DEFAULT_MILLIS_PER_PIXEL = 8;
const STREAM_GRID_DEFAULT_MILLIS_PER_PIXEL = 10;
const STREAM_MAIN_MIN_SPAN_UV = 10;
const STREAM_GRID_MIN_SPAN_UV = 8;
const STREAM_MAIN_MIN_SPAN_DB = 12;
const STREAM_GRID_MIN_SPAN_DB = 10;
const STREAM_Y_SCALE_SMOOTHING = 0.35;
const STREAM_WINDOW_MS_OPTIONS = [10000, 5000, 2000, 1000, 500, 100];
const STREAM_DEFAULT_WINDOW_MS = 10000;
const STREAM_SPEED_OPTIONS = [1, 0.5, 0.1, 0.05, 0.01];
const STREAM_DEFAULT_SPEED = 1;
let fftGridEnabled = false;
let fftScaleMode = 'linear';
let fftFocusHz = null;
let fftScopeHz = 0;
let fftTimeStabilityIndex = 0;
let fftStabilityHistory = [];
let fftAnalysisSignature = null;
let fftControlDrawFrame = null;
let spectrogramGridEnabled = false;
let spectrogramGridLinesEnabled = false;
let spectrogramScaleMode = 'db';
let spectrogramFocusHz = 63;
let spectrogramSpanHz = 0;
let spectrogramAnalysisWindowIndex = 1;
let spectrogramFocusedAnalysisIndex = 0;
let spectrogramColorContextLevel = 0;
let spectrogramColorContextLastRefreshAtMs = 0;
const STREAM_SOURCE_LIVE = 'live';
const STREAM_SOURCE_EMULATOR_SD = 'emulator_sd';
const STREAM_SOURCE_OPTIONS = [STREAM_SOURCE_LIVE, STREAM_SOURCE_EMULATOR_SD];
const RAILED_UV_THRESHOLD = 187000;
const MAINS_FREQUENCY_OPTIONS = [50, 60];
const STREAM_PLAYBACK_QUEUE_MAX_SAMPLES = 150000;
const STREAM_AXIS_MARKER_CONFIG_BY_WINDOW_MS = {
    10000: { tickMs: 1000, labelEveryTicks: 1, majorEveryMs: 5000 },
    5000: { tickMs: 500, labelEveryTicks: 2, majorEveryMs: 1000 },
    2000: { tickMs: 250, labelEveryTicks: 1, majorEveryMs: 1000 },
    1000: { tickMs: 100, labelEveryTicks: 2, majorEveryMs: 500 },
    500: { tickMs: 50, labelEveryTicks: 2, majorEveryMs: 100 },
    100: { tickMs: 10, labelEveryTicks: 5, majorEveryMs: 50 },
};
const STREAM_MAIN_MEAN_LINE_WIDTH = 0.7;
const STREAM_MAIN_CLUSTER_LINE_WIDTH = 0.65;
const STREAM_MAIN_CHANNEL_LINE_WIDTH = 0.5;
const STREAM_SELECTED_CHANNEL_LINE_WIDTH = 0.85;
const STREAM_GRID_CHANNEL_LINE_WIDTH = 0.45;
const H1_REFRESH_RATES = [72, 80, 90, 120];
const FFT_HELPERS = (typeof window !== 'undefined' && window.EegFft) ? window.EegFft : null;
const PROTOCOL_STATUS = (typeof window !== 'undefined' && window.ProtocolStatus) ? window.ProtocolStatus : null;
const CHANNEL_MONTAGE = [
    { electrode: 'Fp1', location: 'Left pre-frontal', wire: 'Gray', board: 'Cyton', color: '#9ca3af' },
    { electrode: 'Fp2', location: 'Right pre-frontal', wire: 'Purple', board: 'Cyton', color: '#a855f7' },
    { electrode: 'F7', location: 'Left inferior frontal', wire: 'Blue', board: 'Cyton', color: '#3b82f6' },
    { electrode: 'F3', location: 'Left mid-frontal', wire: 'Green', board: 'Cyton', color: '#22c55e' },
    { electrode: 'Fz', location: 'Midline frontal', wire: 'Yellow', board: 'Cyton', color: '#facc15' },
    { electrode: 'F4', location: 'Right mid-frontal', wire: 'Orange', board: 'Cyton', color: '#fb923c' },
    { electrode: 'F8', location: 'Right inferior frontal', wire: 'Red', board: 'Cyton', color: '#ef4444' },
    { electrode: 'T3', location: 'Left temporal', wire: 'Brown', board: 'Cyton', color: '#a16207' },
    { electrode: 'C3', location: 'Left central', wire: 'Gray', board: 'Daisy', color: '#9ca3af' },
    { electrode: 'Cz', location: 'Midline central', wire: 'Purple', board: 'Daisy', color: '#a855f7' },
    { electrode: 'C4', location: 'Right central', wire: 'Blue', board: 'Daisy', color: '#3b82f6' },
    { electrode: 'T4', location: 'Right temporal', wire: 'Green', board: 'Daisy', color: '#22c55e' },
    { electrode: 'P3', location: 'Left parietal', wire: 'Yellow', board: 'Daisy', color: '#facc15' },
    { electrode: 'P4', location: 'Right parietal', wire: 'Orange', board: 'Daisy', color: '#fb923c' },
    { electrode: 'O1', location: 'Left occipital', wire: 'Red', board: 'Daisy', color: '#ef4444' },
    { electrode: 'O2', location: 'Right occipital', wire: 'Brown', board: 'Daisy', color: '#a16207' },
];
const CH_COLORS = CHANNEL_MONTAGE.map(channel => channel.color);
// Declared here, before any feature script runs, so no function in eeg_stream.js
// can reach it in its temporal dead zone.
const chList = CHANNEL_MONTAGE.map(channel => channel.electrode);
const STREAM_DISPLAY_MODES = ['mean', 'clusters', 'full'];
const STREAM_ALL_CHANNEL_INDICES = Array.from({ length: CHART_CHANNELS }, (_item, index) => index);
const STREAM_MEAN_DEF = {
    key: 'mean',
    label: 'Mean',
    color: '#f8fafc',
    indices: STREAM_ALL_CHANNEL_INDICES,
};
const STREAM_CLUSTER_DEFS = [
    { key: 'frontal', label: 'Frontal', color: '#38bdf8', indices: [0, 1, 2, 3, 4, 5, 6] },
    { key: 'temporal', label: 'Temporal', color: '#f59e0b', indices: [7, 11] },
    { key: 'parietal', label: 'Parietal', color: '#22c55e', indices: [8, 9, 10, 12, 13] },
    { key: 'occipital', label: 'Occipital', color: '#ef4444', indices: [14, 15] },
];

let ws = null;
let sampleCount = 0;
let boardActive = false;
let eegBuffer = [];
let eegDisplaySampleRateHz = 125;
let fftBuffer = [];
let spectrogramBuffer = [];
let experimentPolarBuffer = [];
let experimentPolarSampleClock = 0;
let experimentPolarSampleRateHz = 125;
let experimentPolarLastDrawAt = 0;
let spectrogramSampleRateHz = 125;
let fftDisplayMaxMagUv = FFT_SCALE_MIN_UV;
let fftScaleLastUpdateAtMs = null;
let fftSignalMode = null;
let fftSignalModeSamples = 0;
let fftLastDrawAt = 0;
let fftHoverModel = null;
let fftHoverPoint = null;
let fftRendererModel = null;
let eegFftSampleRateHz = 125;
let eegMainsFreqHz = 50;
let eegMainsInterferenceEnabled = null;
let eegFilterMode = 'full';
let eegPendingFilterMode = null;
let spectrogramFilterMode = 'full';
let spectrogramPendingFilterMode = null;
let experimentPolarFilterMode = 'full';
let experimentPolarPendingFilterMode = null;
let phase50Diagnostic = null;
let phase50DiagnosticRevision = null;
let phase50DiagnosticSignature = null;
let phase50TrackedStreamReferenceStates = {};
let phase50History = [];
let phase50TrackerHistory = [];
let rawFoldRendererModel = null;
let coherentWaveformRendererModel = null;
let phaseDiagnosticSnapshot = null;
let phaseDiagnosticRenderTimer = null;
let phaseDiagnosticLastRenderAt = 0;
let phaseDiagnosticLatestRequestInFlight = false;
let phaseDiagnosticLatestRequestId = null;
let phase50ViewMode = 'vectors';
let phase50MagnitudeMode = 'normalized';
let phase50ReferenceMode = 'cyton';
let phase50ChannelSortMode = 'channel';
let phase50FocusHz = 50;
let phase50TargetMode = 'nominal';
let phase50CycleSpan = 1;
let coherentWaveformDisplayMode = 'group';
let phase50PendingFocusHz = null;
let eegFilterProfile = 'openbci_gui_streaming_5_50hz_order4_env_48_52_58_62_v2';
let eegEnvNoiseMode = '50_and_60';
let eegDisplayArtifactActive = false;
let eegDisplayArtifactRateHz = null;
// the emulator status reply's display components (declared-rate folds)
let eegDisplayArtifactComponents = [];
let streamWindowMs = STREAM_DEFAULT_WINDOW_MS;
let streamDisplaySpeed = STREAM_DEFAULT_SPEED;
let streamSource = STREAM_SOURCE_LIVE;
let streamDisplayMode = 'full';
let activeMainStreamSeries = [];
let streamMeanSeries = null;
let streamClusterSeries = [];
let streamRenderingPaused = false;
let streamVisualAverageBuffer = [];
let streamVisualAverageFactor = 1;
let streamDisplayAnimationFrame = null;
let streamDisplayClockMs = Date.now();
let streamDisplayLastFrameAt = null;
let streamPlaybackQueue = [];
let streamLastDisplayMode = null;
let currentBoardSource = 'idle';
let protocolDefinitions = [];
let selectedExperimentKey = null;
let activeProtocolRun = null;
let latestProtocolStatus = null;
let selectedAliasingRunIndexOverride = null;
let aliasingFullCycleCache = null;
let aliasingFullCycleLoading = false;
let aliasingSequencePreviewRequestId = 0;
let latestAliasingSequence = [];
const H1_ALIASING_HYPOTHESIS = 'aliasing_nyquist_proof';
const ALIASING_RATE_COLORS = {
    72: '#38bdf8',
    80: '#22c55e',
    90: '#f59e0b',
    120: '#ef4444',
};
const SD_DURATION_LABELS = {
    '5min': '5 Minutes',
    '15min': '15 Minutes',
    '30min': '30 Minutes',
    '1hr': '1 Hour',
    '2hr': '2 Hours',
    '4hr': '4 Hours',
    '12hr': '12 Hours',
    '24hr': '24 Hours',
};
const APP_SETTINGS_KEY = 'eegVrEmiUiSettings';
const APP_THEMES = ['dark', 'light'];
const APP_FONT_MIN_PX = 16;
const APP_FONT_MAX_PX = 22;
const APP_FONT_DEFAULT_PX = 18;
let analysisDataCache = { runs: [], experiments: [] };
let analysisReportInFlight = false;
let analysisInFlight = false;
let analysisReportSteps = [];
let analysisReportStepStatus = {};
let analysisResultsCache = [];
let selectedAnalysisResultId = null;
let analysisReportsCache = [];
let selectedReportId = null;
let uiContent = {};
let dashboardHelpBundleCache = null;
let dashboardHelpReturnFocus = null;
let settingsReturnFocus = null;
let appSettings = null;

let dataLibraryRefreshTimer = null;
let activeSession = null;
let sessionTimer = null;
let questPreviewObjectUrl = null;
let questPreviewInFlight = false;
let questPreviewLastFrameAt = null;
let questEmulatorActive = false;
let wsConnected = false;
let wsStatusText = '--';
let wsStatusError = false;
let boardStatusError = false;
// Set while an EEG activate (/api/devices/eeg/activate) request is
// outstanding, so the operator screen can show a "connecting" state instead
// of reading as either fully offline or already streaming during that
// window. Cleared in startBoard's finally path regardless of outcome.
let boardConnecting = false;
let questPreviewClockTimer = null;
let questPreviewConditionState = null;
let questPreviewConditionStartedAt = null;
let questPreviewRefreshHz = null;
let questPreviewBrightness = '--';
let experimentQuestPreviewObjectUrl = null;
let experimentQuestPreviewInFlight = false;
let experimentQuestPreviewEventKey = null;
let experimentQuestPreviewLastFrameAt = null;
let experimentQuestPreviewConditionStartedAt = null;
let experimentQuestPreviewConditionState = '--';
let experimentQuestPreviewCaptureLabel = '--';
const experimentPreviewOverlayState = (window.PreviewOverlay
    ? window.PreviewOverlay.createPreviewOverlayState()
    : { noteFrame() {}, view: ({ commandedHz } = {}) => ({ refresh: commandedHz ? `${Math.round(commandedHz)} Hz` : '-- Hz', capture: '--', frame: '--' }) });
let latestImpedanceResults = {};
let latestRailedChannels = new Set();
let experimentImpedanceRunning = false;
let sourcePreviewState = '--';
let sourcePreviewRate = null;
let sourcePreviewLastSendAt = null;
let sourcePreviewCommandCount = 0;
let sourcePreviewVrAck = '--';
let sourcePreviewVrAckAt = null;
let sourcePreviewSessionId = null;
let lastVrTelemetryAt = null;
let adbHeadsetModel = null;
let adbHeadsetModelAt = 0; // when a connected headset was last confirmed via ADB
let connectedHeadsetAdbDetailsLastAt = 0;

// The backend is the sole owner of device selection and lifecycle state.
// Legacy display booleans above are derived by applyAuthoritativeDeviceState.
let authoritativeDeviceState = {
    schema_version: 'device_state.v1',
    global_revision: 0,
    eeg: {
        device: 'eeg', selected_mode: 'off', selection_revision: 0,
        transition_revision: 0, active_source: 'none', lifecycle_status: 'idle',
        available: null, connected: false, emulated: false, hardware_identifier: null,
    },
    vr: {
        device: 'vr', selected_mode: 'off', selection_revision: 0,
        transition_revision: 0, active_source: 'none', lifecycle_status: 'idle',
        available: null, connected: false, emulated: false, hardware_identifier: null,
    },
};

function selectedDeviceMode(device) {
    return authoritativeDeviceState?.[device]?.selected_mode || 'off';
}

// DOM Refs
const btnStart = document.getElementById('btnStart');
const btnStop = document.getElementById('btnStop');
const btnImpedance = document.getElementById('btnImpedance');
const btnImpedanceHardware = document.getElementById('btnImpedanceHardware');
const btnImpedanceLegacy = document.getElementById('btnImpedanceLegacy');
const btnAdbStatus = document.getElementById('btnAdbStatus');
const btnAdbRestart = document.getElementById('btnAdbRestart');
const logConsole = document.getElementById('logConsole');
const vrLogConsole = document.getElementById('vrLogConsole');
const dataLogConsole = document.getElementById('dataLogConsole');
const fftCanvas = document.getElementById('fftCanvas');
const fftCtx = fftCanvas ? fftCanvas.getContext('2d') : null;

function fftTooltip() {
    const wrapper = document.getElementById('fftSingleWrapper');
    if(!wrapper) return null;
    let tooltip = document.getElementById('fftHoverTooltip');
    if(!tooltip) {
        tooltip = document.createElement('div');
        tooltip.id = 'fftHoverTooltip';
        tooltip.className = 'fft-hover-tooltip';
        wrapper.appendChild(tooltip);
    }
    return tooltip;
}

function hideFftTooltip() {
    const tooltip = document.getElementById('fftHoverTooltip');
    if(tooltip) tooltip.hidden = true;
    fftHoverPoint = null;
}

function formatUvLabel(value) {
    const numeric = Number(value) || 0;
    if (numeric >= 100) return numeric.toFixed(0);
    if (numeric >= 10) return numeric.toFixed(1);
    return numeric.toFixed(2);
}

function formatFftHz(value) {
    const numeric = Number(value);
    if(!Number.isFinite(numeric)) return '--';
    return Math.abs(numeric - Math.round(numeric)) < 0.05
        ? String(Math.round(numeric))
        : numeric.toFixed(1);
}

function fftAxisMaxHz(sampleRateHz) {
    return Number(sampleRateHz) >= 200 ? FFT_SD_AXIS_MAX_HZ : FFT_LIVE_AXIS_MAX_HZ;
}

function fftNyquistHz(sampleRateHz) {
    return Math.max(0.5, Number(sampleRateHz) / 2);
}

function fftComponentReadoutGroups(
    bins = [],
    sampleRate,
    frequencyView,
    channelNumber = null,
    contributingChannelCount = null,
) {
    const view = typeof frequencyView === 'number'
        ? { minimumHz: 0, maximumHz: frequencyView }
        : frequencyView;
    const mainsHz = normalizeMainsFrequencyHz(eegMainsFreqHz);
    const hasChannelNumber = channelNumber !== null
        && channelNumber !== undefined
        && Number.isInteger(Number(channelNumber))
        && Number(channelNumber) > 0;
    const channelLabel = hasChannelNumber
        ? `; CH${String(Number(channelNumber)).padStart(2, '0')}`
        : `; whole-head mean, ${Number(contributingChannelCount) || 0} ch`;
    const mainsSourceStatus = eegMainsInterferenceEnabled === false
        ? 'emulator source disabled'
        : (eegMainsInterferenceEnabled === true ? 'nonformal emulator source active' : 'source not asserted');
    const groups = {
        mains: {
            title: `Line-frequency probes (${mainsHz} Hz configured; ${mainsSourceStatus}${channelLabel})`,
            color: '#38bdf8',
            rows: [],
        },
        vr: {
            title: eegDisplayArtifactActive && Number.isFinite(Number(eegDisplayArtifactRateHz))
                ? `VR Headset (${formatFftHz(eegDisplayArtifactRateHz)} Hz refresh)`
                : 'VR Headset',
            color: '#fbbf24',
            rows: [],
        },
    };
    const measuredValueAt = (aliasHz, groupKey) => {
        const visible = aliasHz >= Number(view?.minimumHz || 0) - 1e-6
            && aliasHz <= Number(view?.maximumHz || 0) + 1e-6;
        const bin = visible ? FFT_HELPERS.nearestFftBin(bins, aliasHz) : null;
        if(!bin) return 'out of view';
        const magnitude = `${formatUvLabel(bin.mag)} uV`;
        return groupKey === 'mains' && eegMainsInterferenceEnabled === false
            ? `background bin ${magnitude}`
            : magnitude;
    };
    const mainsAliases = new Map();
    [1, 2, 3].forEach(multiplier => {
        const physicalHz = mainsHz * multiplier;
        const aliasHz = FFT_HELPERS.aliasFrequencyHz(physicalHz, sampleRate);
        if(!Number.isFinite(aliasHz)) return;
        const key = aliasHz.toFixed(6);
        if(!mainsAliases.has(key)) mainsAliases.set(key, { aliasHz, components: [] });
        mainsAliases.get(key).components.push({ multiplier, physicalHz });
    });
    mainsAliases.forEach(({ aliasHz, components }) => {
        const sources = components
            .map(({ multiplier, physicalHz }) => `H${multiplier} ${formatFftHz(physicalHz)} Hz`)
            .join(' / ');
        groups.mains.rows.push({
            label: `${sources} → ${formatFftHz(aliasHz)} Hz bin`,
            value: measuredValueAt(aliasHz, 'mains'),
        });
    });

    // Where the display tones are: the served folds only, never the nominal
    // condition label times the harmonic.
    if(eegDisplayArtifactActive && Number.isFinite(Number(eegDisplayArtifactRateHz))) {
        const folds = FFT_HELPERS.servedEmulatorFolds(eegDisplayArtifactComponents, sampleRate);
        folds.forEach(({ harmonic, physicalHz, foldHz }) => groups.vr.rows.push({
            label: `H${harmonic} ${formatFftHz(physicalHz)} Hz → ${formatFftHz(foldHz)} Hz bin`,
            value: measuredValueAt(foldHz, 'vr'),
        }));
        if(!folds.length) groups.vr.title += ' · folded frequencies not available';
    }

    return groups;
}

function renderFftComponentReadout(groups = null) {
    const el = document.getElementById('fftEmiReadouts');
    if(!el) return;
    if(!groups) {
        el.innerHTML = `
            <div class="fft-emi-column fft-emi-column--mains">
                <div class="fft-emi-heading">Line Power</div>
                <div class="fft-emi-empty">Waiting for FFT data</div>
            </div>
            <div class="fft-emi-column fft-emi-column--vr">
                <div class="fft-emi-heading">VR Headset</div>
                <div class="fft-emi-empty">Waiting for FFT data</div>
            </div>
        `;
        return;
    }
    const renderColumn = (group, fallback) => {
        const rows = group.rows.length
            ? group.rows
            : [{ label: fallback, value: '--' }];
        return `
            <div class="fft-emi-column" style="--fft-emi-accent:${group.color}">
                <div class="fft-emi-heading">${escapeHtml(group.title)}</div>
                ${rows.map(row => `
                    <div class="fft-emi-row">
                        <span>${escapeHtml(row.label)}</span>
                        <strong>${escapeHtml(row.value)}</strong>
                    </div>
                `).join('')}
            </div>
        `;
    };
    el.innerHTML = [
        renderColumn(groups.mains, 'No line-power measurement'),
        renderColumn(groups.vr, 'VR EMI inactive'),
    ].join('');
}

window.streamUseDb = false;
window.currentNormalizationMode = 'raw';

window.setNormalizationMode = function(mode) {
    window.currentNormalizationMode = mode;
    
    document.querySelectorAll('#fftNormalizationControl button').forEach(btn => {
        if(btn.dataset.value === mode) {
            btn.classList.add('active');
        } else {
            btn.classList.remove('active');
        }
    });

    const showSecondary = mode !== 'raw';
    
    if (typeof window.togglePreWhitening === 'function') {
        window.togglePreWhitening(showSecondary);
    }
    
    const streamLegend = document.getElementById('streamWhitenedLegend');
    if(streamLegend) {
        streamLegend.textContent = mode === 'fractional' 
            ? 'Time Domain: Fractional Pre-Whitened (0.5 Order)' 
            : 'Time Domain: Strict Pre-Whitened (First Derivative)';
    }

    const fftLegend = document.getElementById('fftWhitenedLegend');
    if(fftLegend) {
        fftLegend.textContent = mode === 'fractional' 
            ? 'Frequency Domain: Fractional Pre-Whitened' 
            : 'Frequency Domain: Strict Pre-Whitened';
    }
    
    if(typeof drawFFT === 'function') {
        window.drawFFT(true);
    }
};

window.updateStreamScaleMode = function() {
    const label = document.getElementById('streamScaleLabel');
    const isDb = document.getElementById('streamScaleToggle')?.checked === true;
    if(label) label.textContent = isDb ? 'dB' : 'µV';
    window.streamUseDb = isDb;
    if(typeof clearLiveStreamDisplaySeries === 'function') {
        clearLiveStreamDisplaySeries();
    }
};

window.updateFftScaleMode = function() {
    const label = document.getElementById('fftScaleLabel');
    fftScaleMode = document.getElementById('fftScaleToggle')?.checked === true ? 'db' : 'linear';
    if(label) label.textContent = fftScaleMode === 'db' ? 'dB' : 'Linear';
    const unit = document.getElementById('fftUnitLabel');
    if(unit) unit.textContent = fftScaleMode === 'db'
        ? 'Power · dB re 1 µV²'
        : 'Amplitude derived from mean power · µV';
    window.drawFFT(true);
};

function updateFftHoverTooltip(event) {
    if(!fftCanvas || !fftHoverModel) return;
    const rect = fftCanvas.getBoundingClientRect();
    if(rect.width <= 0 || rect.height <= 0) return;
    const x = (event.clientX - rect.left) * (fftCanvas.width / rect.width);
    const y = (event.clientY - rect.top) * (fftCanvas.height / rect.height);
    fftHoverPoint = { x, y };
    const model = fftHoverModel;
    const hit = (model.bars || []).find(bar =>
        x >= bar.x - 1
        && x <= bar.x + bar.barWidth + 1
        && y >= bar.top
        && y <= model.plotBottom + 2
    );
    const tooltip = fftTooltip();
    if(!tooltip || !hit) {
        if(tooltip) tooltip.hidden = true;
        return;
    }
    const scaleText = model.scaleMode === 'log' ? 'log scale' : 'linear scale';
    tooltip.textContent = `${hit.hz.toFixed(1)} Hz  |  ${formatUvLabel(hit.mag)} uV (${scaleText})`;
    const left = Math.min(rect.width - 12, Math.max(12, event.clientX - rect.left));
    const top = Math.max(12, event.clientY - rect.top);
    tooltip.style.left = `${left}px`;
    tooltip.style.top = `${top}px`;
    tooltip.hidden = false;
}

if(fftCanvas) {
    fftCanvas.addEventListener('mousemove', updateFftHoverTooltip);
    fftCanvas.addEventListener('mouseleave', hideFftTooltip);
}

// Navigation Logic
const viewsData = {
    'view-eeg-flightdeck': [
        { id: 'section-hardware-eeg', title: 'EEG Connection', contentKey: 'sections.hardware_eeg' },
        { id: 'section-eeg-stream', title: 'Live Stream', contentKey: 'sections.eeg_stream' },
        { id: 'section-eeg-fft', title: 'Frequency Spectrum', contentKey: 'sections.eeg_fft' },
        { id: 'section-eeg-spectrogram', title: 'Spectrogram' },
        { id: 'section-eeg-phase50', title: 'Target-Cycle Phase' },
        { id: 'section-eeg-coherent-waveform', title: 'Coherent Waveform' },
        { id: 'section-eeg-headmap', title: '10-20 Head Map', contentKey: 'sections.eeg_headmap' }
    ],
    'view-vr-flightdeck': [
        { id: 'section-sandbox-power', title: 'Connected Headset', contentKey: 'sections.sandbox_power' },
        { id: 'section-sandbox-launch', title: 'WebXR Launch & Preview', contentKey: 'sections.sandbox_webxr' }
    ],
    'view-experiments': [
        { id: 'protocolOverview', title: 'Overview' },
        { id: 'protocolSequence', title: 'Protocol Details' },
        { id: 'protocolConditions', title: 'Conditions' },
        { id: 'protocolCounterbalancing', title: 'Counterbalancing' },
        { id: 'protocolTargets', title: 'Target Frequencies' },
        { id: 'protocolAnalysis', title: 'Analysis Plan' },
        { id: 'protocolQualityControl', title: 'Quality Control' },
        { id: 'experimentRunSetup', title: 'Run Setup' },
        { id: 'protocolRunState', title: 'Run State' }
    ],
    'view-data-management': [
        { id: 'section-data-browser', title: 'Run Data Library', contentKey: 'sections.data_browser' },
        { id: 'section-data-bin', title: 'Bin' }
    ],
    'view-analysis': [
        { id: 'section-data-analysis', title: 'Run Analysis', contentKey: 'sections.analysis_runner' }
    ],
    'view-diagnostics-testing': [
        { id: 'section-diagnostics-overview', title: '1. Overview' },
        { id: 'section-diagnostics-software', title: '2. Software tests' },
        { id: 'section-diagnostics-hardware', title: '3. Hardware checks' },
        { id: 'section-diagnostics-results', title: '4. Saved results' },
        { id: 'section-diagnostics-advanced', title: '5. Older records and glossary' }
    ],
};
