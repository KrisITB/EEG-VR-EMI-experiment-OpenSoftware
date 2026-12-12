function activePreviewCondition(session = activeSession) {
    return session?.current_visual_state || session?.control_profile || '--';
}

function updatePreviewConditionClock(session = activeSession) {
    if (!session) return;
    const nextState = activePreviewCondition(session);
    if (nextState !== questPreviewConditionState) {
        questPreviewConditionState = nextState;
        questPreviewConditionStartedAt = session ? Date.now() : null;
    }
}

function positiveNumber(value) {
    const numeric = typeof value === 'number' ? value : numberFromText(value);
    return Number.isFinite(numeric) && numeric > 0 ? numeric : null;
}

function firstPositiveNumber(...values) {
    for (const value of values) {
        const numeric = positiveNumber(value);
        if (numeric !== null) return numeric;
    }
    return null;
}

function formatIntegerHz(value) {
    const hz = positiveNumber(value);
    return hz === null ? '-- Hz' : `${Math.round(hz)} Hz`;
}

function currentQuestPreviewRefreshHz() {
    return firstPositiveNumber(
        questPreviewRefreshHz,
        activeSession?.current_rate_hz,
        sourcePreviewRate,
        document.getElementById('vrRefresh')?.textContent,
        document.getElementById('sandboxConditionRate')?.value
    );
}

function currentQuestPreviewBrightnessText() {
    const cached = textOrNull(questPreviewBrightness);
    if (cached) return cached;
    const labelPercent = positiveNumber(document.getElementById('questBrightnessLabel')?.textContent);
    return labelPercent === null ? '--' : `${Math.round(labelPercent)}%`;
}

function updateQuestPreviewOverlay() {
    updatePreviewConditionClock();
    const now = Date.now();
    const refreshText = formatIntegerHz(currentQuestPreviewRefreshHz());
    const conditionTime = questPreviewConditionStartedAt ? formatDurationMs(now - questPreviewConditionStartedAt) : '00:00';
    const totalTime = activeSession?.started_at ? formatElapsed(activeSession.started_at) : '00:00';
    const frameAge = questPreviewLastFrameAt ? `${Math.max(0, Math.round((now - questPreviewLastFrameAt) / 1000))}s ago` : '--';

    setText('questPreviewTotalTime', totalTime);
    setText('questPreviewConditionTime', conditionTime);
    setText('questPreviewCondition', intendedVisualLabel(questPreviewConditionState));
    setText('questPreviewRefresh', refreshText);
    setText('questPreviewBrightness', currentQuestPreviewBrightnessText());
    setText('questPreviewFrameAge', frameAge);
    
    renderSourcePreview();
}

// B2: the VR preview clocks (1 s) write their text only while the VR flight deck is open and
// the tab is visible; the condition clock's state is still followed every second, and the
// view/visibility lifecycle event (core/ui.js) repaints the text at once on return.
function questPreviewClockVisible() {
    return !document.hidden && isDashboardViewActive('view-vr-flightdeck'); // core/ui.js
}
function questPreviewClockTick() {
    if (!questPreviewClockVisible()) { updatePreviewConditionClock(); return false; }
    updateQuestPreviewOverlay();
    return true;
}
window.addEventListener('flightdeck-render-lifecycle-change', () => questPreviewClockTick());
// end B2 VR preview clocks

function ensureQuestPreviewClock() {
    if (questPreviewClockTimer) return;
    updateQuestPreviewOverlay();
    questPreviewClockTimer = setInterval(questPreviewClockTick, 1000);
}

function colorForVisualState(state) {
    const normalized = String(state || '').toUpperCase();
    if (normalized === 'WHITE') return '#ffffff';
    if (normalized === 'YELLOW') return '#ffff00';
    if (normalized === 'RED') return '#ff0000';
    if (normalized === 'GRAY') return '#808080';
    return '#000000';
}

function stateFromColor(color) {
    const normalized = String(color || '').trim().toLowerCase();
    if (normalized === '#ffffff' || normalized === 'white') return 'WHITE';
    if (normalized === '#ffff00' || normalized === 'yellow') return 'YELLOW';
    if (normalized === '#ff0000' || normalized === 'red') return 'RED';
    if (normalized === '#808080' || normalized === 'gray' || normalized === 'grey') return 'GRAY';
    if (normalized === '#000000' || normalized === 'black') return 'BLACK';
    return normalized ? normalized.toUpperCase() : '--';
}

function normalizeVisualLabel(value) {
    const raw = String(value || '').trim();
    if (!raw) return '--';
    if (raw.startsWith('#')) return stateFromColor(raw);
    return raw.toUpperCase();
}

// P9 (g): the preview overlays show the condition the software ASKED the
// headset to display (the intended state), not what its frames were measured
// to show, so they say "intended: WHITE" rather than a bare "WHITE".
function intendedVisualLabel(value) {
    const label = normalizeVisualLabel(value);
    return label === '--' ? '--' : `intended: ${label}`;
}

function textOrNull(value) {
    const text = String(value || '').trim();
    if (!text || text === '--' || text.toLowerCase() === 'unknown') return null;
    return text;
}

function numberFromText(value) {
    const match = String(value ?? '').match(/-?\d+(\.\d+)?/);
    return match ? Number(match[0]) : null;
}

function renderSourcePreview() {
    const fill = document.getElementById('sourcePreviewFill');
    const status = document.getElementById('sourcePreviewStatus');
    const state = normalizeVisualLabel(sourcePreviewState);
    const now = Date.now();
    const totalTime = activeSession?.started_at ? formatElapsed(activeSession.started_at) : '00:00';
    const conditionTime = questPreviewConditionStartedAt ? formatDurationMs(now - questPreviewConditionStartedAt) : '00:00';
    const lastSend = sourcePreviewLastSendAt ? `${Math.max(0, Math.round((now - sourcePreviewLastSendAt) / 1000))}s ago` : '--';
    const ackAge = sourcePreviewVrAckAt ? `${sourcePreviewVrAck} (${Math.max(0, Math.round((now - sourcePreviewVrAckAt) / 1000))}s)` : sourcePreviewVrAck;

    if (fill) {
        const isNoise = state === 'NOISE';
        fill.classList.toggle('noise', isNoise);
        fill.style.backgroundColor = isNoise ? '#000000' : colorForVisualState(state);
    }

    setText('sourcePreviewTotalTime', totalTime);
    setText('sourcePreviewConditionTime', conditionTime);
    setText('sourcePreviewState', state);
    setText('sourcePreviewRate', sourcePreviewRate ? `${sourcePreviewRate} Hz` : '-- Hz');
    setText('sourcePreviewLastSend', lastSend);
    setText('sourcePreviewVrAck', ackAge);
    setText('sourcePreviewCommandCount', sourcePreviewCommandCount);

    if (status) {
        status.style.color = state === '--' ? 'var(--text-muted)' : 'var(--text-secondary)';
        status.textContent = state === '--'
            ? 'Source preview is waiting for a sandbox condition.'
            : `Source preview is showing the intended ${state} stimulus at ${sourcePreviewRate || '--'} Hz.`;
    }
}

function updateSourcePreviewFromSession(session = activeSession) {
    if (!session) {
        sourcePreviewState = '--';
        sourcePreviewRate = null;
        renderSourcePreview();
        return;
    }
    const previousState = sourcePreviewState && sourcePreviewState !== '--' ? sourcePreviewState : null;
    sourcePreviewState = session.current_visual_state || previousState || session.control_profile || '--';
    sourcePreviewRate = session.current_rate_hz || sourcePreviewRate || null;
    questPreviewRefreshHz = sourcePreviewRate || questPreviewRefreshHz;
    renderSourcePreview();
}

function noteSourceCommand({ visualState = null, rateHz = null } = {}) {
    sourcePreviewCommandCount += 1;
    sourcePreviewLastSendAt = Date.now();
    if (visualState) {
        const normalizedState = normalizeVisualLabel(visualState);
        sourcePreviewState = normalizedState;
        questPreviewConditionState = normalizedState;
    }
    if (rateHz) {
        const hz = positiveNumber(rateHz);
        if (hz !== null) {
            sourcePreviewRate = Math.round(hz);
            questPreviewRefreshHz = Math.round(hz);
        }
    }
    updateQuestPreviewOverlay();
}

function questStatusPayload(result = {}) {
    if (!result || typeof result !== 'object') return {};
    if (result.quest_emulator && typeof result.quest_emulator === 'object') return result.quest_emulator;
    if (result.refresh_rate && typeof result.refresh_rate === 'object') {
        return { ...result, ...result.refresh_rate };
    }
    if (result.brightness && typeof result.brightness === 'object') {
        return { ...result, ...result.brightness };
    }
    return result;
}

function questStatusAckLabel(status = {}) {
    const state = normalizeVisualLabel(status.visual_state || status.activeColor || sourcePreviewState);
    const explicitRequested = positiveNumber(status.requested_target_rate_hz);
    const legacyRequested = firstPositiveNumber(status.rate_hz, status.refresh_rate_hz);
    const rateHz = explicitRequested !== null ? explicitRequested : legacyRequested;
    if (state !== '--' && rateHz !== null) return `${state} @ ${Math.round(rateHz)}Hz`;
    if (status.browser_is_visible_vr === true) return 'visible';
    if (String(status.wakefulness || '').toLowerCase() === 'asleep') return 'asleep';
    return null;
}

function questDisplayRateEvidence(status = {}) {
    const candidates = [
        ['verified_active_rate_hz', status.verified_active_rate_hz],
        ['synthetic_active_rate_hz', status.synthetic_active_rate_hz],
        ['adb_active_mode_hz', status.adb_active_mode_hz],
        ['observed_nominal_rate_hz', status.observed_nominal_rate_hz],
        ['requested_target_rate_hz', status.requested_target_rate_hz],
        ['legacy_requested_condition', status.refresh_rate_hz],
    ];
    for(const [source, value] of candidates) {
        const hz = positiveNumber(value);
        if(hz !== null) return { hz, source };
    }
    return { hz: null, source: 'unavailable' };
}

function syncQuestPreviewFromStatus(result = {}, options = {}) {
    const status = questStatusPayload(result);
    if (!status || typeof status !== 'object') return;

    const rateEvidence = questDisplayRateEvidence(status);
    const rateHz = rateEvidence.hz;
    if (rateHz !== null) {
        questPreviewRefreshHz = Math.round(rateHz);
        setText('vrRefresh', `${Math.round(rateHz)} Hz`);
        const refreshNode = document.getElementById('vrRefresh');
        if(refreshNode) refreshNode.dataset.rateEvidenceSource = rateEvidence.source;
        if (options.updateSourceRate === true) sourcePreviewRate = Math.round(rateHz);
    }

    const brightnessPercent = firstPositiveNumber(
        status.brightness_percent,
        status.percent,
        status.screen_brightness_for_vr ? (Number(status.screen_brightness_for_vr) / 255) * 100 : null,
        status.screen_brightness ? (Number(status.screen_brightness) / 255) * 100 : null
    );
    if (brightnessPercent !== null) {
        const percent = Math.max(1, Math.min(100, Math.round(brightnessPercent)));
        questPreviewBrightness = `${percent}%`;
        const slider = document.getElementById('questBrightnessSlider');
        if (slider) slider.value = String(percent);
        if (typeof window.updateBrightnessLabel === 'function') {
            window.updateBrightnessLabel(percent);
        } else {
            setText('questBrightnessLabel', `${percent}%`);
        }
    }

    const visualState = status.visual_state || status.activeColor || result.visual_state || result.activeColor;
    if (visualState) {
        const normalizedState = normalizeVisualLabel(visualState);
        questPreviewConditionState = normalizedState;
        if (options.updateSourceState === true) sourcePreviewState = normalizedState;
    }

    if (options.recordAck !== false) {
        const ackLabel = options.ackLabel || questStatusAckLabel(status);
        if (ackLabel) {
            sourcePreviewVrAck = ackLabel;
            sourcePreviewVrAckAt = Date.now();
        }
    }

    updateQuestPreviewOverlay();
}

function parseAdbDeviceModel(device = {}) {
    const details = device.details || '';
    const match = details.match(/model:([^\s]+)/);
    if (!match) return 'Quest headset';
    return match[1].replace(/_/g, ' ');
}

function adbAuthorizedCount(result = {}) {
    if (Number.isFinite(Number(result.authorized_count))) return Number(result.authorized_count);
    const devices = Array.isArray(result.devices) ? result.devices : [];
    return devices.filter(device => device.state === 'device').length;
}

function isGenericVrModel(model) {
    const normalized = String(model || '').trim().toLowerCase();
    return !normalized || normalized === 'unknown' || normalized === 'unknown vr headset' || normalized === 'generic webxr headset';
}

function resolveVrModel(telemetryModel) {
    if (!isGenericVrModel(telemetryModel)) return telemetryModel;
    return adbHeadsetModel || telemetryModel || 'Unknown';
}

function renderConnectedHeadsetFromAdb(result) {
    // A Run is being recorded: the server did not query the headset
    // ({busy: true}). Say so, and keep the serial and model already shown;
    // never show "Ready" or "Not ready" from an answer that checked nothing.
    if (result && result.busy === true) {
        setText('vrAdbState', 'Not checked during a Run');
        setText('vrLastUpdate', connectedHeadsetTime());
        const busyState = document.getElementById('vrAdbState');
        if (busyState) {
            busyState.style.color = 'var(--accent-amber)';
            busyState.title = result.message || 'Not checked during a Run.';
        }
        return;
    }
    const devices = result?.devices || [];
    const readyDevice = devices.find(device => device.state === 'device') || devices[0];
    const stateText = result?.message || 'ADB not checked';
    const telemetryFresh = lastVrTelemetryAt && (Date.now() - lastVrTelemetryAt) < 10000;
    const syntheticQuest = result?.synthetic === true || result?.emulated === true || result?.status === 'emulated';

    // Show the HEADSET's own ADB state (not "VR telemetry" from the WebXR page):
    // the card must reflect the hardware/emulator queried over ADB.
    setText('vrAdbState', syntheticQuest ? 'Emulated' : (result?.authorized ? 'Ready' : (result?.status || 'Not ready')));
    setText('vrSerial', readyDevice?.serial || '--');

    if (readyDevice) {
        adbHeadsetModel = parseAdbDeviceModel(readyDevice);
        adbHeadsetModelAt = Date.now();
        setText('vrModel', syntheticQuest ? 'Meta Quest 2 Emulator' : resolveVrModel(adbHeadsetModel));
        if (syntheticQuest) setText('vrModel', 'Meta Quest 2 Emulator');
    } else {
        adbHeadsetModel = null;
        adbHeadsetModelAt = 0;
        if (!lastVrTelemetryAt) {
            setText('vrModel', result?.adb_available ? 'No headset detected' : 'ADB unavailable');
        }
    }

    if (!lastVrTelemetryAt) {
        if (syntheticQuest && result?.quest_emulator && typeof syncQuestPreviewFromStatus === 'function') {
            syncQuestPreviewFromStatus(result, { updateSourceRate: true, recordAck: false });
        } else if (!syntheticQuest) {
            setText('vrRefresh', '-- Hz');
        }
        setText('vrDrops', '--');
    }

    setText('vrLastUpdate', connectedHeadsetTime());

    const adbState = document.getElementById('vrAdbState');
    if (adbState) {
        adbState.style.color = syntheticQuest
            ? 'var(--accent-amber)'
            : result?.authorized
            ? 'var(--accent-emerald)'
            : result?.status === 'unauthorized'
                ? 'var(--accent-amber)'
                : 'var(--accent-rose)';
        adbState.title = syntheticQuest ? 'Synthetic Quest headset emulator is active.' : stateText;
    }
}

async function refreshConnectedHeadsetStatus() {
    if (window.QuestRunBusy && window.QuestRunBusy.active()) return { status: 'busy', busy: true };
    try {
        const result = await apiGet('/api/quest/adb_status');
        if (window.QuestRunBusy) window.QuestRunBusy.note(result);
        renderConnectedHeadsetFromAdb(result);
        if(result?.busy !== true && result?.authorized && authoritativeDeviceState.vr?.active_source !== 'none') {
            refreshConnectedHeadsetAdbDetails();
        }
        return result;
    } catch (err) {
        setText('vrAdbState', 'Error');
        setText('vrSerial', '--');
        if (!lastVrTelemetryAt) setText('vrModel', 'ADB check failed');
        setText('vrLastUpdate', connectedHeadsetTime());
        const adbState = document.getElementById('vrAdbState');
        if (adbState) {
            adbState.style.color = 'var(--accent-rose)';
            adbState.title = err.message;
        }
        return { status: 'error', message: err.message };
    }
}

// The active display refresh rate for the Connected Headset card, read from the
// HEADSET over ADB (renderFrameRate) -- NOT the WebXR page. Call after
// renderConnectedHeadsetFromAdb so it wins over that function's '-- Hz' default.
function setConnectedHeadsetRefreshFromAdb(refresh) {
    const hz = Number(refresh?.adb_active_mode_hz);
    if (Number.isFinite(hz) && hz > 0) setText('vrRefresh', `${Math.round(hz)} Hz`);
}

// pm297 F3 (issue #588): a retained-window failure is shown to the operator at
// once (the label, and one log line per refresh revision), not first at Main QC.
let questRetainedFailureLoggedKey = null;
let questStoppedEpochLoggedKey = null;

function renderQuestRefreshVerification(result = {}) {
    const requested = Number(result.requested_target_rate_hz);
    const nominal = Number(result.observed_nominal_rate_hz);
    const verified = Number(result.verified_active_rate_hz);
    const status = String(result.verification_status || 'unverified');
    // A frame timeout that only follows the operator's own Stop is not shown as a fault
    // (pre_run_campaign.js stopExplainsFrameTimeout); the record on disk is unchanged.
    const endedByStop = result.retained_adherence_status === 'failed'
        && typeof window !== 'undefined' && window.PreRunCampaign?.stopExplainsFrameTimeout?.(result) === true;
    const retainedFailed = result.retained_adherence_status === 'failed' && !endedByStop;
    let label = 'Unverified';
    if(endedByStop && Number.isFinite(verified)) label = `${verified} Hz — epoch ended by your Stop`;
    else if(retainedFailed && Number.isFinite(verified)) label = `${verified} Hz — epoch failed rate adherence`;
    else if(status === 'requesting' && Number.isFinite(requested)) label = `Requested ${requested} Hz — requesting`;
    else if(status === 'collecting' && Number.isFinite(nominal)) label = `Nominal ${nominal} Hz — verifying`;
    else if(status === 'verified' && Number.isFinite(verified)) label = `${verified} Hz — verified`;
    else if(Number.isFinite(requested)) label = `${requested} Hz — ${status.replaceAll('_', ' ')}`;
    setText('vrRefresh', label);
    const element = document.getElementById('vrRefresh');
    if(element) {
        // Audit C14 (2026-11-24): no emulator-era "NONFORMAL / PROVISIONAL" line;
        // the emulator's own rate is named only when the emulator reports one.
        element.title = [
            result.operator_summary || label,
            `Policy: ${result.policy_name || '--'} ${result.policy_version || ''}`.trim(),
            result.synthetic_active_rate_hz != null ? `Emulator rate: ${result.synthetic_active_rate_hz} Hz` : null,
            `Nominal: ${result.observed_nominal_rate_hz ?? '--'} Hz`,
            `ADB active mode: ${result.adb_active_mode_hz ?? '--'} Hz`,
        ].filter(line => line !== null).join('\n');
    }
    const delivery = result.callback_interval_summary?.observed_callback_delivery_rate_hz;
    if(Number.isFinite(Number(delivery))) setText('vrDrops', `${Number(delivery).toFixed(1)} cb/s`);
    const failureKey = `${result.run_id ?? ''}:${result.refresh_revision ?? ''}`;
    if(endedByStop && failureKey !== questStoppedEpochLoggedKey && typeof log === 'function') {
        questStoppedEpochLoggedKey = failureKey;
        const message = 'Quest refresh: the headset sent no more frames for the epoch you stopped (callback_stream_timeout, after your Stop). This follows from the Stop and is not a new fault; it is kept on record.';
        log(message, 'info', typeof vrLogConsole !== 'undefined' && vrLogConsole ? vrLogConsole : undefined);
        if(typeof logExperimentProgress === 'function') logExperimentProgress(message, 'info');
    }
    if(retainedFailed && failureKey !== questRetainedFailureLoggedKey && typeof log === 'function') {
        questRetainedFailureLoggedKey = failureKey;
        const reasons = (result.invalidation_reasons || []).join(', ') || 'no reason recorded';
        const message = `Quest refresh: this epoch failed rate adherence (${reasons}); the failure counts in this Run's QC.`;
        log(message, 'error', typeof vrLogConsole !== 'undefined' && vrLogConsole ? vrLogConsole : undefined);
        // Review R1 / page rule U-08: also on the Campaign page the operator watches during a Run.
        if(typeof logExperimentProgress === 'function') logExperimentProgress(message, 'error');
    }
}

async function refreshConnectedHeadsetAdbDetails(options = {}) {
    const now = Date.now();
    const minIntervalMs = 30000;
    // While a Run is being recorded the headset is not queried (unless forced).
    if (!options.force && window.QuestRunBusy && window.QuestRunBusy.active()) return;
    if (!options.force && connectedHeadsetAdbDetailsLastAt && (now - connectedHeadsetAdbDetailsLastAt) < minIntervalMs) {
        return;
    }
    connectedHeadsetAdbDetailsLastAt = now;

    const tasks = [
        apiGet('/api/quest/adb_status').catch(err => ({ status: 'error', message: err.message })),
        apiGet('/api/quest/refresh_rate').catch(err => ({ status: 'error', message: err.message })),
        apiGet('/api/quest/brightness').catch(err => ({ status: 'error', message: err.message })),
        apiGet('/api/quest/power_status').catch(err => ({ status: 'error', message: err.message })),
        apiGet('/api/quest/refresh-verification').catch(err => ({ verification_status: 'unverified', message: err.message })),
    ];
    const [adb, refresh, brightness, power, verification] = await Promise.all(tasks);

    // The Connected Headset card reflects the HEADSET, queried over ADB (serial,
    // model, active refresh rate) -- NOT the WebXR page's telemetry. The emulator
    // answers the same /api/quest/* endpoints, so this also works when it stands
    // in for hardware.
    if (adb && adb.status !== 'error') renderConnectedHeadsetFromAdb(adb);
    setConnectedHeadsetRefreshFromAdb(refresh);
    renderQuestRefreshVerification(verification);

    if (refresh?.status === 'ok') {
        renderQuestEmulatorFromResponse(refresh);
        syncQuestPreviewFromStatus(refresh, { updateSourceRate: true, recordAck: false });
    }
    if (brightness?.status === 'ok') {
        renderQuestEmulatorFromResponse(brightness);
        syncQuestPreviewFromStatus(brightness, { recordAck: false });
        if (typeof renderBrightnessStatus === 'function') renderBrightnessStatus(brightness);
    }
    if (power?.status === 'ok') {
        renderQuestEmulatorFromResponse(power);
        if (typeof renderQuestPowerStatus === 'function') renderQuestPowerStatus(power);
    }
}

function setActiveSession(session) {
    // A stopped/ended session is no longer a session the operator can drive.
    if (session && (session.stopped_at || (session.status && session.status !== 'running'))) session = null;
    if (session?.session_id !== sourcePreviewSessionId) {
        sourcePreviewSessionId = session?.session_id || null;
        sourcePreviewCommandCount = 0;
        sourcePreviewLastSendAt = null;
        sourcePreviewVrAck = '--';
        sourcePreviewVrAckAt = null;
    }
    activeSession = session;
    if(sessionTimer) {
        clearInterval(sessionTimer);
        sessionTimer = null;
    }

    setText('fdSession', session ? session.session_id : '--');
    setText('fdRates', session ? session.rates.join(', ') + ' Hz' : '--');
    setText('fdState', session?.current_visual_state || '--');
    setText('fdRate', session?.current_rate_hz ? `${session.current_rate_hz} Hz` : '-- Hz');
    setText('fdLaunchUrl', session?.launch_url || 'No launch URL');
    setText('fdElapsed', session ? formatElapsed(session.started_at) : '00:00');
    updatePreviewConditionClock(session);
    updateSourcePreviewFromSession(session);
    updateQuestPreviewOverlay();

    if(session) {
        sessionTimer = setInterval(() => {
            if (!questPreviewClockTick()) return; // B2: no text while the VR flight deck is not shown
            setText('fdElapsed', formatElapsed(activeSession?.started_at));
        }, 1000);
    }
    if (typeof renderSandboxControls === 'function') renderSandboxControls();
}

function methodologySectionHtml(label, content = [], anchorId = '') {
    const values = Array.isArray(content)
        ? content.map(item => String(item || '').trim()).filter(Boolean)
        : [String(content || '').trim()].filter(Boolean);
    if(!values.length) return '';
    const anchor = anchorId ? ` id="${escapeHtml(anchorId)}" data-sidebar-anchor="true"` : '';
    return `
        <section class="experiment-methodology-section"${anchor}>
            <h4>${escapeHtml(label)}</h4>
            ${values.map(value => `<p>${escapeHtml(value)}</p>`).join('')}
        </section>
    `;
}

function firstSentence(text) {
    const value = String(text || '').trim();
    const match = value.match(/^(.+?[.!?])(\s|$)/);
    return match ? match[1] : value;
}

function formatDurationSeconds(seconds) {
    const value = Number(seconds);
    if(!Number.isFinite(value)) return '';
    const secondsFormatted = Number.isInteger(value)
        ? String(value) : value.toFixed(1).replace(/\.0$/, '');
    if(value >= 60) {
        const minutes = value / 60;
        const formatted = Number.isInteger(minutes) ? String(minutes) : minutes.toFixed(1).replace(/\.0$/, '');
        return `${secondsFormatted} s / ${formatted} min`;
    }
    return `${secondsFormatted} s`;
}

function protocolValueText(values = [], suffix = '') {
    const list = Array.isArray(values)
        ? values.filter(item => item !== null && item !== undefined && item !== '')
        : [values].filter(item => item !== null && item !== undefined && item !== '');
    return list.map(item => `${item}${suffix}`).join(', ');
}

function experimentTableRowHtml(label, values = [], note = '') {
    const value = protocolValueText(values);
    if(!value) return '';
    return `
        <div class="experiment-plan-row">
            <div class="experiment-plan-label">${escapeHtml(label)}</div>
            <div class="experiment-plan-value">
                <strong>${escapeHtml(value)}</strong>
                ${note ? `<span>${escapeHtml(note)}</span>` : ''}
            </div>
        </div>
    `;
}

function aliasingPlanRows(protocol) {
    const physicalSd = physicalSdPlan(protocol);
    const sdDuration = physicalSd
        ? physicalSdText(physicalSd)
        : (SD_DURATION_LABELS[selectedSdDuration(protocol)] || selectedSdDuration(protocol));
    return [
        experimentTableRowHtml('Headset', [protocol.headset]),
        experimentTableRowHtml(
            'Screen Refresh Rate',
            protocol.rates?.map(rate => `${rate} Hz`) || [],
            'These are the independent variable levels.'
        ),
        experimentTableRowHtml('Screen Visual State', protocol.visual_states || [], 'Held constant so refresh rate is the only screen variable.'),
        experimentTableRowHtml(
            'Counterbalancing Method',
            [protocol.presentation_order_method || 'Paired-Reversal Exhaustive Counterbalancing with Session-Level Reversal'],
            'The Python backend is the sequence master; WebXR consumes the exact 96-epoch payload without shuffling.'
        ),
        experimentTableRowHtml(
            'Single-Run Exposure',
            [`${protocol.planned_block_count} full-white refresh-rate epochs`],
            'All 24 possible four-rate permutations are presented once in every run.'
        ),
        experimentTableRowHtml(
            'Row Pairing',
            ['Odd row representative, even row reverse'],
            'The next representative row is chosen by a seeded max-distance rule so it is as different as possible from the preceding pair.'
        ),
        experimentTableRowHtml(
            'Session Pairing',
            ['Odd session novel, even session reversed'],
            'The even valid session run is the exact reverse of the preceding odd session run to neutralize exponential impedance decay.'
        ),
        experimentTableRowHtml(
            'Exposure Epoch Duration',
            protocol.block_duration_s ? [formatDurationSeconds(protocol.block_duration_s)] : [],
            'One full-white screen exposure at one screen refresh rate.'
        ),
        experimentTableRowHtml(
            'Inter-Epoch Stabilization',
            protocol.inter_epoch_stabilization_count
                ? [`${protocol.inter_epoch_stabilization_count} boundaries x ${formatDurationSeconds(protocol.refresh_reset_buffer_s)} = ${formatDurationSeconds(protocol.planned_reset_duration_s)}`]
                : [],
            'A refresh-managed stabilization interval on a WHITE screen precedes every next epoch, including same-rate paired row joins; the next refresh rate is requested and verified there.'
        ),
        experimentTableRowHtml(
            'Planned Duration',
            [
                protocol.planned_stimulus_duration_s ? `${formatDurationSeconds(protocol.planned_stimulus_duration_s)} stimulus` : '',
                protocol.estimated_duration_s ? `${formatDurationSeconds(protocol.estimated_duration_s)} including inter-epoch stabilization` : '',
            ].filter(Boolean)
        ),
        experimentTableRowHtml(
            'SD Recording',
            [sdDuration],
            physicalSd ? 'Fixed for a real-board Run; the automatic recommendation does not apply.' : (protocol?.recommended_sd_duration_reason || '')
        ),
        experimentTableRowHtml('QC Plan', protocol.quality_control?.[0] ? [firstSentence(protocol.quality_control[0])] : []),
        experimentTableRowHtml('Backend ID', [protocol.hypothesis_name]),
    ].filter(Boolean).join('');
}

// pm303 (A): the preview holds only the "View Sequence Design Appendix" link, TV and Main. The
// static within-Run order table, legend, summary and the Main study-state block are gone; the
// Run state panel's dynamic "Run progression" (aliasing.js runStateSequenceProgressHtml) stays and
// still reads the sequence refreshAliasingSequencePreview stores (latestAliasingSequence) and the
// shared grid helpers below (aliasingSequenceOrderGridHtml, aliasingRateChipsHtml).
function aliasingSequencePreviewHtml() {
    return `
        <div class="aliasing-sequence-preview" id="aliasingSequencePreview">
            ${sequenceInspectorButtonHtml()}
        </div>
    `;
}

function operationalQcCheckLabel(result, key) {
    const value = result?.hard_invariant_checks?.[key];
    if(!value) return 'NOT EVALUABLE';
    return value.status === 'passed' ? 'PASS' : 'FAIL';
}

// T-432, record only: the Run's wireless packet skips, counted after the Run against
// the SD card. A plain fact line; no verdict, and nothing on this panel gates on it.
function wirelessPacketSkipsRowHtml(qc = {}) {
    const skips = qc && qc.wireless_packet_skips;
    if(!skips || !skips.line) return '';
    return `<dt>Wireless packet skips (record only)</dt><dd>${escapeHtml(skips.line)}</dd>`;
}

function mainOperationalQcPanelHtml(qc = {}, authority = {}) {
    const result = qc.publication?.result || {};
    const status = result.overall_status || qc.status || 'not_evaluable';
    const summary = result.summary || {};
    const conditions = summary.conditions || {};
    const failures = [...(result.blocking_failures || []), ...(result.blockers || [])];
    const thresholdIdentity = result.threshold_authority ?? authority.threshold_authority ?? 'absent';
    const phantomPolicy = result.phantom_contact_policy ?? authority.phantom_contact_policy ?? { status: 'absent' };
    const displayStatus = {
        passed: 'PASS',
        failed: 'FAIL',
        blocked_pending_thresholds: 'BLOCKED — THRESHOLDS ABSENT',
        not_evaluable: 'NOT EVALUABLE',
    }[status] || String(status).toUpperCase();
    const canAccept = status === 'passed' && authority.current_attempt?.status === 'QC_PASSED';
    // Audit A row 7 (2026-11-24): with no saved QC result there is nothing to
    // list check by check; the panel says why once instead of a column of
    // NOT EVALUABLE / ABSENT rows (the server's reason, in plain words).
    const noQcResult = status === 'not_evaluable' && !qc.publication?.result;
    const noQcReason = !qc.attempt
        ? 'No Main attempt is waiting for acceptance.'
        : 'The QC record of this Run is not saved yet.';
    // B3 the
    // Accept button must be gated on the server's own reconcile/readiness
    // signal, not only the client's QC-only computation above. When the
    // Main collection controller's own reconciliation
    // (eeg.routes_protocols.reconcile_main_collection_attempt) finds this
    // Run's own post-scan was ever blocked, it reports
    // reason_code "own_boundary_scan_failed_repeat_pair" and next_action
    // "repeat_both_runs_of_reversal_pair" on the collection-controller
    // status (window.mainCollectionState, kept live by
    // renderMainCollectionController in aliasing.js on every poll) -- read
    // live here, never cached, so a stale render can't still offer Accept
    // after the server has already refused it. Main experiment status now
    // also carries the same fact as `own_boundary_scan_failed`
    // ({run_id, attempt_id, reason_code, next_action, reversal_pair}) and
    // omits "Accept Run and Advance" from `available_actions` in that case;
    // both are honoured below in addition to the collection-controller
    // signal. (The stale note that the hand-accept route did not enforce
    // this was removed: the server-side status now carries it.)
    const collectionState = (typeof window !== 'undefined' && window.mainCollectionState) || {};
    const ownScanFailed = authority.own_boundary_scan_failed && typeof authority.own_boundary_scan_failed === 'object'
        ? authority.own_boundary_scan_failed : null;
    const acceptOfferedByServer = !Array.isArray(authority.available_actions)
        || authority.available_actions.includes('Accept Run and Advance');
    const repeatPairRequired = collectionState.pause_reason_code === 'own_boundary_scan_failed_repeat_pair'
        || (ownScanFailed !== null && ownScanFailed.reason_code === 'own_boundary_scan_failed_repeat_pair');
    const reversalPair = ownScanFailed && ownScanFailed.reversal_pair != null ? ` (reversal pair ${ownScanFailed.reversal_pair})` : '';
    // A not-valid end-of-Run contact check (block kind "post_scan_not_valid", a
    // board fault) is not a contact failure: the pair is recorded again from its
    // odd Run and the Preparation button is "Repeat the pair" (no fresh scan).
    const blockKind = (ownScanFailed && ownScanFailed.kind) || collectionState.pause_block_kind || null;
    const notValidRepeat = blockKind === 'post_scan_not_valid';
    const repeatFromRun = Number((ownScanFailed && ownScanFailed.repeat_from_run) ?? collectionState.pause_block_repeat_from_run);
    const repeatFromText = Number.isInteger(repeatFromRun) && repeatFromRun > 0
        ? `This pair is recorded again from Run ${repeatFromRun}` : 'This pair is recorded again from its first Run';
    const repeatPairHtml = notValidRepeat
        ? `<div class="diagnostics-blockers"><strong>${escapeHtml(repeatFromText)}.</strong><p>${escapeHtml(collectionState.human_pause_reason || 'The end-of-Run contact check was not valid (board fault), so this Run cannot be accepted.')}</p><p>This Run cannot be accepted here. Reset the board (EEG Off, board off and on, EEG Real), then press &quot;Repeat the pair&quot; on the Campaign page.</p></div>`
        : `<div class="diagnostics-blockers"><strong>Both Runs of the reversal pair must be repeated${escapeHtml(reversalPair)}.</strong><p>${escapeHtml(collectionState.human_pause_reason || 'This Run\'s own boundary contact scan failed, so it cannot be accepted.')}</p><p>This Run cannot be accepted here. Re-gel the failed electrode(s), then press Resume on the Campaign page; both Runs of the pair are recorded again.</p></div>`;
    const acceptanceControlHtml = repeatPairRequired
        ? repeatPairHtml
        : (canAccept && acceptOfferedByServer ? `<button class="btn btn--primary btn--level-primary" type="button" onclick="window.acceptMainRunAndAdvance()">Accept Run and Advance</button>` : '');
    if(noQcResult) {
        return `
        <dl class="diagnostics-facts">
            <dt>Overall status</dt><dd>${escapeHtml(displayStatus)}</dd>${wirelessPacketSkipsRowHtml(qc)}
        </dl>
        <p class="muted">${escapeHtml(noQcReason)}</p>
        ${acceptanceControlHtml}`;
    }
    return `
        <dl class="diagnostics-facts">
            <dt>Overall status</dt><dd>${escapeHtml(displayStatus)}</dd>
            <dt>Epochs</dt><dd>${Number(summary.epochs || 0)} / 96</dd>
            <dt>Condition balance</dt><dd>${Number(conditions['72'] || 0)} / ${Number(conditions['80'] || 0)} / ${Number(conditions['90'] || 0)} / ${Number(conditions['120'] || 0)}</dd>
            <dt>Wireless sample counts</dt><dd>${summary.wireless_samples_exact ? 'PASS' : (status === 'failed' ? 'FAIL' : 'NOT EVALUABLE')}</dd>
            <dt>SD sample counts</dt><dd>${summary.sd_samples_exact ? 'PASS' : (status === 'failed' ? 'FAIL' : 'NOT EVALUABLE')}</dd>
            <dt>Channels</dt><dd>${Number(summary.channels || 0)} / 16</dd>
            <dt>Rails</dt><dd>${operationalQcCheckLabel(result, 'rails_and_saturation')}</dd>
            <dt>Packet continuity</dt><dd>${operationalQcCheckLabel(result, 'packet_continuity')}</dd>${wirelessPacketSkipsRowHtml(qc)}
            <dt>SD continuity</dt><dd>${operationalQcCheckLabel(result, 'sd_continuity')}</dd>
            <dt>Markers</dt><dd>${operationalQcCheckLabel(result, 'markers')}</dd>
            <dt>Synchronization evidence</dt><dd>${operationalQcCheckLabel(result, 'synchronization_evidence')}</dd>
            <dt>Approved synchronization thresholds</dt><dd>${thresholdIdentity === 'absent' ? 'ABSENT' : 'VERIFIED'}</dd>
            <dt>Refresh evidence</dt><dd>${operationalQcCheckLabel(result, 'refresh_evidence_structure')}</dd>
            <dt>Approved refresh thresholds</dt><dd>${thresholdIdentity === 'absent' ? 'ABSENT' : 'VERIFIED'}</dd>
            <dt>Phantom contact evidence</dt><dd>${operationalQcCheckLabel(result, 'phantom_impedance_evidence')}</dd>
            <dt>Phantom contact QC</dt><dd>${operationalQcCheckLabel(result, 'phantom_impedance_qc')}</dd>
            <dt>Approved phantom policy</dt><dd>${phantomPolicy.status === 'approved' ? 'VERIFIED' : 'ABSENT'}</dd>
            <dt>Seals and publications</dt><dd>${operationalQcCheckLabel(result, 'publication_integrity')}</dd>
        </dl>
        ${failures.length ? `<div class="diagnostics-blockers"><strong>Operator review:</strong><ul>${failures.map(reason => `<li>${escapeHtml(reason)}</li>`).join('')}</ul></div>` : ''}
        ${acceptanceControlHtml}
    `;
}

// B3 test hook: exposed so a frontend test can drive this pure
// render function directly against a live-shaped server response, rather
// than only regex-checking the source.
window.mainOperationalQcPanelHtml = mainOperationalQcPanelHtml;

window.acceptMainRunAndAdvance = async function() {
    const authority = window.mainExperimentAuthority || {};
    const attempt = authority.current_attempt || {};
    const operator = window.prompt('Operator identity for formal acceptance:');
    if(!operator) return;
    const reason = window.prompt('Acceptance reason:');
    if(!reason) return;
    try {
        const qc = await apiGet('/api/experiments/experiment1.v1/main-run/qc');
        const path = qc.publication?.path;
        if(!path) throw new Error('Verified QC publication path is unavailable');
        await apiPost(`/api/experiments/experiment1.v1/main-run/${encodeURIComponent(attempt.run_id)}/accept`, {
            operator_identity: operator,
            reason,
            qc_publication_path: path,
        });
        await refreshAliasingSequencePreview();
    } catch(err) {
        log(`Main Run acceptance blocked: ${err.message}`, 'error');
    }
};

function aliasingRateColor(rate) {
    return ALIASING_RATE_COLORS[Number(rate)] || '#94a3b8';
}

function aliasingSequenceRows(sequence) {
    if(!Array.isArray(sequence) || !sequence.length) return [];
    const rows = [];
    for(let index = 0; index < sequence.length; index += 4) {
        rows.push(sequence.slice(index, index + 4).map(rate => Number(rate)));
    }
    return rows;
}

function aliasingRateChipsHtml(row, { startEpoch = null } = {}) {
    return (row || []).map((rate, positionIndex) => {
        const epochIndex = startEpoch ? startEpoch + positionIndex - 1 : null;
        const epochAttrs = epochIndex === null ? '' : ` data-epoch-index="${epochIndex}"`;
        return `
        <span
            class="aliasing-rate-chip"
            style="--rate-color:${aliasingRateColor(rate)}"
            ${epochAttrs}
            title="${startEpoch ? `Epoch ${startEpoch + positionIndex}: ` : ''}${Number(rate)} Hz"
        >${Number(rate)}</span>
    `;
    }).join('');
}

function aliasingSequenceOrderGridHtml(sequence, options = {}) {
    if(!Array.isArray(sequence) || !sequence.length) return '';
    const rows = aliasingSequenceRows(sequence);
    const columnCount = Number(options.columnCount || 4);
    const rowsPerColumn = Math.ceil(rows.length / columnCount);
    const columns = Array.from({ length: columnCount }, (_item, columnIndex) => {
        const start = columnIndex * rowsPerColumn;
        return rows.slice(start, start + rowsPerColumn).map((row, offset) => ({
            row,
            rowIndex: start + offset,
        }));
    }).filter(column => column.length);
    return `
        <div class="aliasing-order-grid aliasing-order-grid--four" aria-label="${escapeHtml(options.ariaLabel || 'Refresh-rate epoch order')}">
            ${columns.map(column => `
                <div class="aliasing-order-column">
                    ${column.map(({ row, rowIndex }) => `
                        <div class="aliasing-order-row ${rowIndex % 2 === 1 ? 'aliasing-order-row--reverse' : 'aliasing-order-row--representative'}" data-row-start="${rowIndex * 4}" data-row-end="${rowIndex * 4 + 3}" title="Pair ${Math.floor(rowIndex / 2) + 1}, ${rowIndex % 2 === 1 ? 'reverse row' : 'representative row'}">
                            <span class="aliasing-order-index">${String(rowIndex + 1).padStart(2, '0')}</span>
                            ${aliasingRateChipsHtml(row, { startEpoch: rowIndex * 4 + 1 })}
                        </div>
                    `).join('')}
                </div>
            `).join('')}
        </div>
    `;
}

function sequenceInspectorButtonHtml() {
    return `
        <div class="aliasing-sequence-actions">
            <a href="/sequence_inspector.html" target="_blank" class="experiment-appendix-link">View Sequence Design Appendix</a>
        </div>
    `;
}

window.handleAliasingRunIndexChange = function(value) {
    if(value === 'auto') {
        selectedAliasingRunIndexOverride = null;
    } else {
        const parsed = Number.parseInt(value, 10);
        selectedAliasingRunIndexOverride = Number.isFinite(parsed) && parsed > 0 ? parsed : null;
    }
    if(activeViewId() === 'view-sequence-inspector') {
        refreshAliasingSequenceInspector();
    } else {
        refreshAliasingSequencePreview();
    }
};

window.openAliasingSequenceInspector = function() {
    switchView('view-sequence-inspector');
};

// pm363: the preview's two Main reads are heavy (attempt scans, raw-file hashing), so while a
// Run is recording they wait (diagnostics_testing.js recordingNow, as the Main readiness card
// does) and are made once when it ends. The page keeps what it shows, with a line saying so.
let aliasingSequencePreviewDeferred = false;
const MAIN_QC_DEFERRED_TEXT = 'Not read while the campaign is recording (including between Runs). This section updates when it pauses or ends.';
const MAIN_QC_DEFERRED_FAILED_TEXT = 'This section could not be read after the recording. Open another page, then the Campaign page again, to read it.';

function showMainOperationalQcNote(text) {
    let note = document.getElementById('mainOperationalQcDeferredNote');
    if(!note) {
        const panel = document.getElementById('mainOperationalQcPanel');
        if(!text || !panel) return;
        note = document.createElement('p');
        note.id = 'mainOperationalQcDeferredNote';
        note.className = 'muted';
        note.setAttribute('role', 'status');
        panel.before(note);
    }
    note.textContent = text;
    note.hidden = !text;
}

window.readDeferredAliasingSequencePreview = function() {
    if(!aliasingSequencePreviewDeferred) return;
    aliasingSequencePreviewDeferred = false;
    refreshAliasingSequencePreview();
};

async function refreshAliasingSequencePreview() {
    const el = document.getElementById('aliasingSequencePreview');
    if(!el) return;
    if(window.operatorRecordingNow?.()) {
        aliasingSequencePreviewDeferred = true;
        showMainOperationalQcNote(MAIN_QC_DEFERRED_TEXT);
        // These two ask nothing heavy and stay live.
        window.renderExperimentMockRunMode?.();
        window.refreshMainCollectionController?.();
        return;
    }
    const requestId = ++aliasingSequencePreviewRequestId;
    try {
        const [authority, qcState] = await Promise.all([
            apiGet('/api/experiments/experiment1.v1/main-run'),
            apiGet('/api/experiments/experiment1.v1/main-run/qc'),
        ]);
        if(requestId !== aliasingSequencePreviewRequestId) return;
        if(authority.error) throw new Error(authority.error);
        const plan = authority.current_allocation || {};
        window.mainExperimentAuthority = authority;
        const setup = document.getElementById('experimentRunSetup');
        if(setup) {
            const mockRequested = boardActive === true && currentBoardSource === 'emulator';
            const showSetup = authority.start_allowed || mockRequested || !!activeProtocolRun;
            setup.hidden = !showSetup;
            setup.style.display = showSetup ? '' : 'none';
        }
        const qcPanel = document.getElementById('mainOperationalQcPanel');
        if(qcPanel) {
            qcPanel.innerHTML = mainOperationalQcPanelHtml(qcState, authority);
            // pm303 (B): the fold stays as the operator left it, except that it opens when it
            // carries the next action (a button: Accept / Advance), so that action is never
            // hidden. A blockers box alone does not open it: the Campaign page's pair box
            // already says that (Option 1 F3).
            const fold = document.getElementById('mainOperationalQcFold');
            if(fold && qcPanel.querySelector('button')) fold.open = true;
        }
        showMainOperationalQcNote('');
        const sequence = Array.isArray(plan.flat_sequence)
            ? plan.flat_sequence.map(rate => Number(rate)).filter(rate => Number.isFinite(rate))
            : [];
        latestAliasingSequence = sequence.slice();
        // The Run state panel shows this sequence's progression.
        if(typeof repaintProtocolStatus === 'function') repaintProtocolStatus();
        el.innerHTML = sequenceInspectorButtonHtml();
        updateAliasingOrderProgressClasses();
        if(typeof window.renderExperimentMockRunMode === 'function') {
            window.renderExperimentMockRunMode();
        }
        window.refreshMainCollectionController?.();
    } catch(err) {
        if(requestId !== aliasingSequencePreviewRequestId) return;
        const note = document.getElementById('mainOperationalQcDeferredNote');
        if(note && !note.hidden) showMainOperationalQcNote(MAIN_QC_DEFERRED_FAILED_TEXT);
        el.innerHTML = sequenceInspectorButtonHtml();
        latestAliasingSequence = [];
        if(typeof repaintProtocolStatus === 'function') repaintProtocolStatus();
    }
}

async function refreshAliasingSequenceInspector(options = {}) {
    const el = document.getElementById('aliasingSequenceInspector');
    if(!el) return;
    el.innerHTML = `
        <section class="sequence-inspector-section">
            <div class="sequence-section-heading">
                <h3>Run History and Counterbalance Audit</h3>

            </div>
            <div id="aliasingFullCyclePanel">${aliasingFullCycleCache ? aliasingFullCycleHtml(aliasingFullCycleCache) : '<div class="sequence-loading">Loading 24-run cycle...</div>'}</div>
        </section>
    `;
    if((options.forceReload || !aliasingFullCycleCache) && !aliasingFullCycleLoading) {
        window.loadAliasingFullCycle();
    }
}

function invalidateAliasingSequenceCycle() {
    aliasingFullCycleCache = null;
}
