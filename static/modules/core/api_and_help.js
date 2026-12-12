async function apiGet(endpoint, options = {}) {
    const timeoutMs = Math.max(0, Number(options.timeoutMs) || 0);
    const controller = timeoutMs > 0 ? new AbortController() : null;
    const timeout = controller
        ? setTimeout(() => controller.abort(), timeoutMs)
        : null;
    try {
        const resp = await fetch(endpoint, controller ? { signal: controller.signal } : undefined);
        const body = await resp.json();
        // fix 3: a held (recording) snapshot answer is named on the page.
        globalThis.PageSnapshotNotice?.observe(endpoint, body, resp);
        if(!resp.ok) {
            throw Object.assign(new Error(`${body.reason_code || resp.status}: ${body.message || body.error || 'request failed'}`), { body });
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
async function apiDelete(endpoint) {
    const resp = await fetch(endpoint, { method: 'DELETE' });
    const body = await resp.json();
    if(!resp.ok) {
        throw new Error(`${body.reason_code || resp.status}: ${body.message || body.error || 'request failed'}`);
    }
    return body;
}
function setLoading(btn, loading) { if(!btn) return; if (loading) btn.classList.add('loading'); else btn.classList.remove('loading'); btn.disabled = loading; }

function activeViewId() {
    return document.querySelector('.view.active')?.id || 'view-eeg-flightdeck';
}

function applyUiContent(root = document) {
    root.querySelectorAll('[data-content-key]').forEach(el => {
        const value = contentValue(el.dataset.contentKey, el.textContent);
        if(Array.isArray(value) || typeof value === 'object') return;
        el.textContent = String(value);
    });

    root.querySelectorAll('[data-content-list]').forEach(el => {
        const items = contentValue(el.dataset.contentList, []);
        if(!Array.isArray(items)) return;
        el.innerHTML = '';
        el.hidden = items.length === 0;
        el.closest('.view-brief')?.classList.toggle('view-brief--single', items.length === 0);
        items.forEach(item => {
            const li = document.createElement('li');
            li.textContent = String(item);
            el.appendChild(li);
        });
    });

    switchView(activeViewId());
}

async function loadUiContent() {
    try {
        const bundle = await apiGet('/api/content/ui');
        uiContent = bundle.content || {};
        applyUiContent();
    } catch(err) {}
}

function formatElapsed(startIso) {
    if(!startIso) return '00:00';
    const elapsed = Math.max(0, Math.floor((Date.now() - new Date(startIso).getTime()) / 1000));
    const pad = (n) => n.toString().padStart(2, '0');
    return `${pad(Math.floor(elapsed / 60))}:${pad(elapsed % 60)}`;
}

function setText(id, value) {
    const el = document.getElementById(id);
    if(!el) return;
    // Same text: nothing is written (static/modules/core/no_redraw.js).
    if(window.NoRedraw) window.NoRedraw.text(el, value);
    else el.textContent = value;
}

function escapeHtml(value) {
    return String(value ?? '').replace(/[&<>"']/g, ch => ({
        '&': '&amp;',
        '<': '&lt;',
        '>': '&gt;',
        '"': '&quot;',
        "'": '&#39;',
    }[ch]));
}

function jsArg(value) {
    return String(value ?? '')
        .replace(/\\/g, '\\\\')
        .replace(/'/g, "\\'")
        .replace(/\r/g, '\\r')
        .replace(/\n/g, '\\n');
}

function appendDashboardHelpInlineText(parent, text) {
    const parts = String(text || '').split(/(`[^`]+`)/g).filter(Boolean);
    parts.forEach(part => {
        if(part.startsWith('`') && part.endsWith('`') && part.length > 1) {
            const code = document.createElement('code');
            code.textContent = part.slice(1, -1);
            parent.appendChild(code);
            return;
        }
        parent.appendChild(document.createTextNode(part));
    });
}

function dashboardHelpTextBlock(tagName, text, className = '') {
    const el = document.createElement(tagName);
    if(className) el.className = className;
    appendDashboardHelpInlineText(el, text);
    return el;
}

function dashboardHelpElements() {
    const overlay = document.getElementById('helpOverlay');
    return {
        overlay,
        title: document.getElementById('helpOverlayTitle'),
        body: document.getElementById('helpOverlayBody'),
        close: overlay?.querySelector('.help-overlay-close') || null,
        panel: overlay?.querySelector('.help-overlay-panel') || null,
    };
}

function setDashboardHelpMessage(message) {
    const { body } = dashboardHelpElements();
    if(!body) return;
    body.textContent = '';
    body.appendChild(dashboardHelpTextBlock('p', message));
}

async function loadDashboardHelpSections() {
    if(!dashboardHelpBundleCache) {
        dashboardHelpBundleCache = await apiGet('/api/content/help');
    }
    const sections = dashboardHelpBundleCache?.content?.sections;
    return Array.isArray(sections) ? sections : [];
}

function renderDashboardHelpSection(section) {
    const { title, body } = dashboardHelpElements();
    if(!title || !body) return;

    title.textContent = section.title || 'Help';
    body.textContent = '';
    if(section.intro) body.appendChild(dashboardHelpTextBlock('p', section.intro));

    (section.groups || []).forEach(group => {
        if(group.heading) body.appendChild(dashboardHelpTextBlock('h3', group.heading));
        const ul = document.createElement('ul');
        (group.items || []).forEach(item => {
            const li = document.createElement('li');
            appendDashboardHelpInlineText(li, item);
            ul.appendChild(li);
        });
        if(ul.children.length) body.appendChild(ul);
    });

    if(section.callout) {
        body.appendChild(dashboardHelpTextBlock('div', section.callout, 'help-overlay-callout'));
    }
}

function closeDashboardHelpOverlay() {
    const { overlay } = dashboardHelpElements();
    if(!overlay || overlay.hidden) return;
    overlay.hidden = true;
    const focusTarget = dashboardHelpReturnFocus;
    dashboardHelpReturnFocus = null;
    if(focusTarget && typeof focusTarget.focus === 'function') {
        // The help has just been read: hand focus back without showing its tooltip again.
        if(focusTarget.dataset?.tooltip) {
            focusTarget.dataset.tipDismissed = 'true';
            focusTarget.addEventListener('blur', () => delete focusTarget.dataset.tipDismissed, { once: true });
        }
        focusTarget.focus();
    }
}

async function openDashboardHelpOverlay(sectionId, trigger = null) {
    const { overlay, title, close, panel } = dashboardHelpElements();
    if(!overlay || !title) return;

    dashboardHelpReturnFocus = trigger;
    overlay.hidden = false;
    title.textContent = 'Help';
    setDashboardHelpMessage('Loading help...');
    panel?.setAttribute('tabindex', '-1');
    close?.focus();

    try {
        const sections = await loadDashboardHelpSections();
        const section = sections.find(item => item.id === sectionId);
        if(!section) {
            setDashboardHelpMessage('Help content not found.');
            return;
        }
        renderDashboardHelpSection(section);
    } catch(err) {
        setDashboardHelpMessage(`Help content could not be loaded: ${err.message}`);
    }
}

function setupDashboardHelpButtons() {
    const { overlay } = dashboardHelpElements();
    if(!overlay || overlay.dataset.bound === 'true') return;
    overlay.dataset.bound = 'true';

    document.querySelectorAll('.help-button').forEach(button => {
        // The tooltip is drawn by CSS (index.css); screen readers read it from here.
        if(button.dataset.tooltip) button.setAttribute('aria-description', button.dataset.tooltip);
        button.addEventListener('click', event => {
            const href = button.getAttribute('href') || '';
            let sectionId = '';
            try {
                sectionId = new URL(href, window.location.href).hash.replace(/^#/, '');
            } catch(err) {
                sectionId = href.split('#')[1] || '';
            }
            if(!sectionId) return;
            event.preventDefault();
            openDashboardHelpOverlay(sectionId, button);
        });
    });

    overlay.querySelectorAll('[data-help-close]').forEach(control => {
        control.addEventListener('click', closeDashboardHelpOverlay);
    });

    document.addEventListener('keydown', event => {
        if(event.key === 'Escape' && !overlay.hidden) closeDashboardHelpOverlay();
    });
}

function settingsElements() {
    const overlay = document.getElementById('settingsOverlay');
    return {
        overlay,
        close: overlay?.querySelector('.settings-overlay-close') || null,
        themeButtons: Array.from(overlay?.querySelectorAll('[data-setting-theme]') || []),
        fontRange: overlay?.querySelector('#settingsFontPx') || null,
        fontValue: overlay?.querySelector('#settingsFontValue') || null,
        helpVisibleCheckbox: overlay?.querySelector('#settingsHelpVisible') || null,
    };
}

function renderSettingsControls() {
    const { themeButtons, fontRange, fontValue, helpVisibleCheckbox } = settingsElements();
    themeButtons.forEach(button => {
        const active = button.dataset.settingTheme === appSettings.theme;
        button.classList.toggle('active', active);
        button.setAttribute('aria-pressed', active ? 'true' : 'false');
    });
    if(fontRange) fontRange.value = String(appSettings.fontPx);
    if(fontValue) fontValue.textContent = `${appSettings.fontPx}px`;
    if(helpVisibleCheckbox) helpVisibleCheckbox.checked = appSettings.helpVisible !== false;
}

function closeSettingsOverlay() {
    const { overlay } = settingsElements();
    if(!overlay || overlay.hidden) return;
    overlay.hidden = true;
    const focusTarget = settingsReturnFocus;
    settingsReturnFocus = null;
    if(focusTarget && typeof focusTarget.focus === 'function') {
        focusTarget.focus();
    }
}

function openSettingsOverlay(trigger = null) {
    const { overlay, close } = settingsElements();
    if(!overlay) return;
    settingsReturnFocus = trigger;
    renderSettingsControls();
    overlay.hidden = false;
    close?.focus();
}

function setupSettingsOverlay() {
    const { overlay } = settingsElements();
    if(!overlay || overlay.dataset.bound === 'true') return;
    overlay.dataset.bound = 'true';

    overlay.querySelectorAll('[data-settings-close]').forEach(control => {
        control.addEventListener('click', closeSettingsOverlay);
    });
    overlay.querySelectorAll('[data-setting-theme]').forEach(button => {
        button.addEventListener('click', () => {
            saveAppSettings({ ...appSettings, theme: button.dataset.settingTheme });
        });
    });
    const fontRange = overlay.querySelector('#settingsFontPx');
    fontRange?.addEventListener('input', () => {
        saveAppSettings({ ...appSettings, fontPx: Number(fontRange.value) });
    });
    const helpVisibleCheckbox = overlay.querySelector('#settingsHelpVisible');
    helpVisibleCheckbox?.addEventListener('change', () => {
        saveAppSettings({ ...appSettings, helpVisible: helpVisibleCheckbox.checked });
    });
    document.addEventListener('keydown', event => {
        if(event.key === 'Escape' && !overlay.hidden) closeSettingsOverlay();
    });
}


const pendingDeviceModeRequests = { eeg: null, vr: null };

// Session 13d: the side panel is the Connect / Disconnect control. The server
// does the work (eeg.app_runtime.state.eeg_connect / eeg_release for EEG,
// eeg.headset_session.change_headset_connection for the headset -- the same
// functions as the flight decks). The panel only remembers what it was told:
// the headset marker (from every device-state answer, no ADB) and the last
// Connect / Disconnect answer, and the last EEG Real answer.
const sidebarConnection = { headsetMarker: null, headsetAction: null, headsetActionRestoreKey: null, eegReal: null };

function headsetRestoreKey(marker) {
    const last = (marker && marker.last_restore) || null;
    return last ? `${last.reason}|${last.ok}|${last.message}` : '';
}

// Record a headset Connect / Disconnect answer (side panel, flight deck or
// Pre-run all land here) and re-render the panel.
window.noteHeadsetConnection = function(body) {
    if(!body || typeof body !== 'object') return;
    // Every answer carries the marker truth (connected = marker "prepared").
    const marker = { ...(sidebarConnection.headsetMarker || {}) };
    if(typeof body.connected === 'boolean') marker.prepared = body.connected;
    if(typeof body.restorable === 'boolean') marker.restorable = body.restorable;
    if(body.headset_restore && typeof body.headset_restore === 'object') marker.last_restore = body.headset_restore;
    sidebarConnection.headsetMarker = marker;
    sidebarConnection.headsetAction = body;
    sidebarConnection.headsetActionRestoreKey = headsetRestoreKey(sidebarConnection.headsetMarker);
    if(typeof syncSidebarEmulatorSwitches === 'function') syncSidebarEmulatorSwitches();
};

const HEADSET_RESTORE_LABELS = {
    campaign_end: 'the campaign ended',
    stop: 'the campaign was stopped',
    failure: 'after a failure',
    disconnect: 'Disconnect',
    shutdown: 'server shutdown',
};

// The VR line(s) for the side panel footer, from the marker and the last answer.
function sidebarHeadsetMessages(vrRealActive) {
    const marker = sidebarConnection.headsetMarker || {};
    let action = sidebarConnection.headsetAction;
    // A newer restore (campaign end, stop, failure) outranks an older answer.
    if(action && sidebarConnection.headsetActionRestoreKey !== headsetRestoreKey(marker)) action = null;
    const lines = [];
    if(action && action.action === 'disconnect' && action.restored === false && !action.refused) {
        lines.push(`Headset NOT restored: ${action.message || 'unknown reason'}. Press Disconnect headset to try again.`);
    }
    if(action && action.refused) lines.push(`Headset not changed: ${action.message}.`);
    if(vrRealActive && marker.prepared !== true) {
        if(action && action.action === 'connect' && action.prepared === false && !action.refused) {
            const reason = [action.message, action.detail].filter(Boolean).join(' — ') || 'unknown reason';
            lines.push(`Real, not prepared: ${reason}. Press Real again or Connect headset.`);
        } else if(marker.last_restore && marker.last_restore.ok && !action) {
            const why = HEADSET_RESTORE_LABELS[marker.last_restore.reason] || marker.last_restore.reason || 'restored';
            lines.push(`Headset restored (${why}). Select Real or press Connect headset before the next Run's pre-run checks.`);
        } else if(!lines.length) {
            lines.push('Real, not prepared: the headset has not been prepared. Press Real again or Connect headset.');
        }
    }
    return lines;
}

// The EEG line for the side panel footer when Real is selected but the board is not connected.
function sidebarEegMessage(eeg, eegHardwareActive) {
    if(eeg.selected_mode !== 'real' || eegHardwareActive) return null;
    if(['starting', 'stopping'].includes(eeg.lifecycle_status)) return null;
    const last = sidebarConnection.eegReal;
    if(last && last.connected === false && last.revision === eeg.transition_revision) return last.message;
    const reason = (eeg.last_error && shortEegErrorText(eeg.last_error).replace(/[.;]$/, ''))
        || (eeg.available === false ? 'no OpenBCI dongle was found on any serial port' : 'the board is not streaming (released or stopped)');
    return `Real, not connected: ${reason}. Plug in the dongle and switch the board on, then press Real again (or Connect on the EEG flight deck).`;
}

// A4: the first clause of a long board error, at most about 100 characters (the full text is
// kept on the EEG flight deck, #eegFlightDeckLastError).
const EEG_LINE_MAX_CHARS = 100;
function shortEegErrorText(text) {
    const raw = String(text || '').replace(/\s+/g, ' ').trim();
    const first = /^[\s\S]*?[.;](?=\s|$)/.exec(raw);
    let short = (first ? first[0] : raw).trim();
    if(short.length > EEG_LINE_MAX_CHARS) short = `${short.slice(0, EEG_LINE_MAX_CHARS - 1).trimEnd()}\u2026`;
    return short;
}

const EEG_STREAM_LOST_FALLBACK = 'EEG stream lost: the board stopped sending data. Set EEG to Off, check that the board is switched on and the dongle is plugged in, then set EEG to Real.';
const EEG_PAUSE_RELEASED_TEXT = 'The campaign was paused for 2 hours, so the board was released to save its battery. Set EEG to Real before you press Resume.';
const EEG_RELEASE_FAILED_FALLBACK = 'The EEG board could not be released automatically, so it is still streaming. Set EEG to Off in the side panel to release it.';

// SH3 (A1, A4, A5): THE one builder of the side panel's EEG line. One short line, said once:
// the automatic reconnect after a lost stream (n of 2), a lost stream, the board released after
// the reconnects failed, a held board whose release failed, the board released after 2 hours of
// pause, Real but not connected, or a board error. {text, alert} or null. The words come from the
// server's eeg_stream (device_state_payload) wherever it gives them.
function sidebarEegLine(eeg, eegHardwareActive, stream) {
    const s = stream || {};
    const reconnect = s.reconnect || {};
    const hold = s.hold || {};
    if(reconnect.state === 'retrying' && reconnect.message) return { text: String(reconnect.message), alert: true };
    if(s.lost === true && eegHardwareActive) {
        const connection = s.connection || {};
        return { text: connection.stream_lost && connection.message ? String(connection.message) : EEG_STREAM_LOST_FALLBACK, alert: true };
    }
    if(!eegHardwareActive && reconnect.state === 'released' && reconnect.message) return { text: String(reconnect.message), alert: true };
    if(hold.state === 'release_failed_still_held') return { text: String(hold.next_step || EEG_RELEASE_FAILED_FALLBACK), alert: true };
    if(!eegHardwareActive && hold.state === 'released' && hold.last_release && hold.last_release.reason === 'pause_time_limit') {
        return { text: EEG_PAUSE_RELEASED_TEXT, alert: false };
    }
    const notConnected = sidebarEegMessage(eeg, eegHardwareActive);
    if(notConnected) return { text: notConnected, alert: true };
    if(eeg.lifecycle_status === 'error' && eeg.last_error) {
        return { text: `Error: ${shortEegErrorText(eeg.last_error)} Set EEG to Off, then Real to try again (full text on the EEG flight deck).`, alert: true };
    }
    return null;
}

// A4: the full board error stays readable on the EEG flight deck, not in the side panel.
function renderEegFlightDeckLastError(eeg) {
    const node = document.getElementById('eegFlightDeckLastError');
    if(!node) return;
    const text = eeg && eeg.last_error ? `Last board error: ${eeg.last_error}` : '';
    if(node.textContent !== text) node.textContent = text;
    node.hidden = !text;
}

// Cheap periodic read of the device state (marker only on the server, no ADB,
// no serial probe): picks up a campaign end / stop / failure restore of the
// headset and a released board, so the panel never keeps saying "Real" as if
// the device were still ready.
window.refreshSidebarDeviceState = async function() {
    try {
        const devices = await apiGet('/api/devices/state');
        applyAuthoritativeDeviceState(devices);
        return devices;
    } catch(_) {
        return null; // the next poll retries
    }
};

function applyModeSwitch(switchEl, mode, buttonStates, pendingMode = null) {
    if(!switchEl) return;
    switchEl.dataset.mode = mode;
    switchEl.classList.toggle('sidebar-mode-switch--emulator', mode === 'emulator');
    switchEl.classList.toggle('sidebar-mode-switch--real', mode === 'real');
    switchEl.querySelectorAll('.mode-btn').forEach(btn => {
        const isActive = btn.dataset.mode === mode;
        btn.classList.toggle('mode-btn--concave', isActive);
        btn.classList.toggle('mode-btn--convex', !isActive);
        btn.classList.toggle('mode-btn--pending', btn.dataset.mode === pendingMode);
        btn.setAttribute('aria-pressed', isActive ? 'true' : 'false');
        btn.setAttribute('aria-busy', btn.dataset.mode === pendingMode ? 'true' : 'false');
        const st = (buttonStates && buttonStates[btn.dataset.mode]) || {};
        btn.disabled = st.enabled === false;
        if(st.tooltip !== undefined) btn.title = st.tooltip;
    });
}

function applyAuthoritativeDeviceState(payload = {}) {
    if(!payload || typeof payload !== 'object') return authoritativeDeviceState;
    const previousBoardActive = boardActive;
    const previousBoardSource = currentBoardSource;
    const previousEegTransitionRevision = Number(authoritativeDeviceState.eeg?.transition_revision || 0);
    const incomingGlobal = Number(payload.global_revision);
    // Item A: the revisions restart at 0 with each server. A full device state carries the
    // server's boot id (eeg/page_snapshot.PROCESS_NONCE); a new one is a new server life, whose
    // revisions are compared only with each other. Within one life an older answer (lower
    // revision) is still ignored; a per-device answer carries no boot id and keeps the guard.
    const incomingBoot = typeof payload.boot_id === 'string' && payload.boot_id ? payload.boot_id : null;
    if(incomingBoot && incomingBoot !== authoritativeDeviceState.boot_id) {
        // eeg-review F4: a late answer of an OLDER server (it started before the one this page already
        // follows, boot_started_at) is refused. A start time that cannot be read is not compared.
        const incomingStart = Date.parse(payload.boot_started_at || '');
        const heldStart = Date.parse(authoritativeDeviceState.boot_started_at || '');
        if(Number.isFinite(incomingStart) && Number.isFinite(heldStart) && incomingStart < heldStart) {
            return authoritativeDeviceState;
        }
        authoritativeDeviceState.boot_id = incomingBoot;
        authoritativeDeviceState.boot_started_at = payload.boot_started_at || null;
        authoritativeDeviceState.global_revision = 0;
        ['eeg', 'vr'].forEach(device => {
            if(authoritativeDeviceState[device]) authoritativeDeviceState[device].transition_revision = 0;
        });
    }
    if(Number.isFinite(incomingGlobal) && incomingGlobal < Number(authoritativeDeviceState.global_revision || 0)) {
        return authoritativeDeviceState;
    }
    const updates = payload.device ? { [payload.device]: payload } : { eeg: payload.eeg, vr: payload.vr };
    Object.entries(updates).forEach(([device, next]) => {
        if(!next || !['eeg', 'vr'].includes(device)) return;
        const current = authoritativeDeviceState[device] || {};
        const currentRevision = Number(current.transition_revision || 0);
        const nextRevision = Number(next.transition_revision || 0);
        if(nextRevision < currentRevision) return;
        authoritativeDeviceState[device] = { ...current, ...next };
    });
    if(Number.isFinite(incomingGlobal)) authoritativeDeviceState.global_revision = incomingGlobal;
    authoritativeDeviceState.schema_version = payload.schema_version || authoritativeDeviceState.schema_version;
    if(payload.headset && typeof payload.headset === 'object') sidebarConnection.headsetMarker = payload.headset;
    // A1: the server's stream-loss latch, automatic reconnect and board hold (device_state_payload["eeg_stream"]).
    if(payload.eeg_stream && typeof payload.eeg_stream === 'object') sidebarConnection.eegStream = payload.eeg_stream;

    const eeg = authoritativeDeviceState.eeg;
    const vr = authoritativeDeviceState.vr;
    boardActive = eeg.connected === true && eeg.active_source !== 'none';
    currentBoardSource = eeg.active_source === 'none' ? 'idle' : eeg.active_source;
    // The Campaign page's SD Recording row depends on real board vs emulator.
    if(previousBoardSource !== currentBoardSource && typeof renderProtocolCards === 'function') renderProtocolCards();
    if(!previousBoardActive && boardActive && typeof beginEegDisplaySettling === 'function') {
        beginEegDisplaySettling();
    } else if(previousBoardActive && !boardActive && typeof cancelEegDisplaySettling === 'function') {
        cancelEegDisplaySettling();
    }
    const eegConnectionGenerationChanged = previousBoardActive
        && boardActive
        && Number(eeg.transition_revision || 0) !== previousEegTransitionRevision;
    if(
        typeof resetStreamSignalDisplay === 'function'
        && (
            boardActive !== previousBoardActive
            || currentBoardSource !== previousBoardSource
            || eegConnectionGenerationChanged
        )
    ) {
        // A restarted or replaced source has a new timebase. Keeping the old
        // playback clock queues fresh samples behind stale history and makes
        // the FFT appear live while the waveform remains blank until Catch Up.
        resetStreamSignalDisplay();
        if(typeof resetPhase50Diagnostic === 'function') resetPhase50Diagnostic();
    }
    // G7: a released board leaves no old head map or polar picture (the one reset, eeg_stream.js).
    if(previousBoardActive && !boardActive && typeof resetRunHeadMapState === 'function') resetRunHeadMapState();
    if(typeof syncStreamSourceControls === 'function') syncStreamSourceControls();
    if(typeof renderEegSourceAuthority === 'function') {
        renderEegSourceAuthority({
            source: currentBoardSource,
            connected: boardActive,
            hardware_identifier: eeg.hardware_identifier || null,
        });
    }
    questEmulatorActive = vr.connected === true && vr.active_source === 'emulator';
    if(vr.active_source === 'hardware' && vr.hardware_identifier) {
        adbHeadsetModelAt = Date.now();
    }
    syncSidebarEmulatorSwitches();
    renderBoardConnectionStatus();
    if(typeof renderBoardStartButton === 'function') renderBoardStartButton();
    if(typeof renderProtocolActionControls === 'function') renderProtocolActionControls();
    if(typeof window.renderExperimentMockRunMode === 'function') {
        window.renderExperimentMockRunMode();
    }
    // this authoritative device_state.v1 push is the ONLY
    // place `boardActive` changes on a page that was opened BEFORE the
    // board connected -- but it never called `setBoardUi`, the one
    // function that enables `#btnImpedance`/`#btnImpedanceHardware`
    // (`btnImpedance.disabled = !boardActive`). Every render call above
    // this comment predates that finding and is left in place; this call
    // is what actually re-enables "Check All" once the board is live.
    if(typeof setBoardUi === 'function') setBoardUi();
    if(boardActive !== previousBoardActive || currentBoardSource !== previousBoardSource) {
        try { Promise.resolve(window.refreshBoardConfigurationAuthority?.()).catch(() => {}); } catch(_) { /* display refresh only */ }
    }
    return authoritativeDeviceState;
}

window.applyAuthoritativeDeviceState = applyAuthoritativeDeviceState;
// G2 / A1: what the side panel last read for the EEG board and its stream, for other modules.
window.eegDeviceSnapshot = () => ({
    eeg: typeof authoritativeDeviceState !== 'undefined' ? (authoritativeDeviceState.eeg || null) : null,
    stream: sidebarConnection.eegStream || null,
});

function deviceLifecycleLabel(state = {}) {
    const labels = {
        idle: 'Idle', selected: 'Selected', starting: 'Starting...', active: 'Active',
        stopping: 'Stopping...', unavailable: 'Unavailable', error: 'Error',
    };
    return labels[state.lifecycle_status] || 'Idle';
}

function syncSidebarEmulatorSwitches() {
    const eegSwitch = document.getElementById('sidebarEegModeSwitch');
    const vrSwitch = document.getElementById('sidebarVrModeSwitch');
    const eeg = authoritativeDeviceState.eeg || {};
    const vr = authoritativeDeviceState.vr || {};
    const eegPending = pendingDeviceModeRequests.eeg;
    const vrPending = pendingDeviceModeRequests.vr;
    const eegTransitioning = Boolean(eegPending) || ['starting', 'stopping'].includes(eeg.lifecycle_status);
    const vrTransitioning = Boolean(vrPending) || ['starting', 'stopping'].includes(vr.lifecycle_status);
    const effectiveMode = state => state.lifecycle_status === 'active'
        ? (state.selected_mode || 'off')
        : state.active_source === 'emulator'
            ? 'emulator'
            : state.active_source === 'hardware'
                ? 'real'
                : 'off';
    const selectedIntentMode = state => ['emulator', 'off', 'real'].includes(state.selected_mode)
        ? state.selected_mode
        : 'off';
    // EEG keeps selection intent when activation fails so selected Real is not
    // confused with explicit Off. Active-source and lifecycle status remain
    // independently visible. VR intentionally keeps its restore-Off behavior.
    const eegMode = selectedIntentMode(eeg);
    const vrMode = effectiveMode(vr);
    const eegActive = eeg.active_source === 'emulator' && eeg.connected === true;
    const eegHardwareActive = eeg.active_source === 'hardware' && eeg.connected === true;

    applyModeSwitch(eegSwitch, eegMode, {
        emulator: {
            enabled: !eegTransitioning,
            tooltip: 'Activate the synthetic OpenBCI source and begin streaming now.',
        },
        off: {
            enabled: eegPending?.mode !== 'off',
            tooltip: boardActive ? 'Stop the active EEG stream.' : 'No EEG source selected.',
        },
        real: {
            enabled: !eegTransitioning,
            tooltip: eeg.available === false
                ? 'Connect the dongle, then select Real again to retry automatic activation.'
                : `Activate the physical OpenBCI source now${eeg.hardware_identifier ? ` (${eeg.hardware_identifier})` : ''}.`,
        },
    }, eegPending?.mode || (['starting', 'stopping'].includes(eeg.lifecycle_status) ? eeg.selected_mode : null));
    if(eegSwitch) {
        eegSwitch.classList.toggle(
            'sidebar-mode-switch--unavailable',
            ['unavailable', 'error'].includes(eeg.lifecycle_status) && eeg.active_source === 'none',
        );
    }
    // Connection state is shown separately from the mode: Real is never shown
    // as connected unless the board is actually streaming from the hardware.
    const eegRealNotConnected = !eegPending && eegMode === 'real' && !eegHardwareActive
        && !['starting', 'stopping'].includes(eeg.lifecycle_status);
    if(eegSwitch) eegSwitch.classList.toggle('sidebar-mode-switch--not-ready', eegRealNotConnected);
    setText('sidebarEegEmulatorStatus', eegPending
        ? (eegPending.mode === 'off' ? 'Disconnecting...' : `Connecting ${eegPending.mode === 'real' ? 'Real' : 'Emulator'}...`)
        : eegMode === 'real' && !['starting', 'stopping'].includes(eeg.lifecycle_status)
            ? (eegHardwareActive && eeg.lifecycle_status === 'active' && !(sidebarConnection.eegStream && sidebarConnection.eegStream.lost === true)
                ? 'Real \u00b7 connected' : 'Real \u00b7 not connected')
            : deviceLifecycleLabel(eeg));

    applyModeSwitch(vrSwitch, vrMode, {
        emulator: {
            enabled: !vrTransitioning,
            tooltip: 'Activate the synthetic Quest headset emulator.',
        },
        off: {
            enabled: vrPending?.mode !== 'off',
            tooltip: vr.active_source !== 'none' ? 'Stop application-owned VR control.' : 'No VR source selected.',
        },
        real: {
            enabled: !vrTransitioning,
            tooltip: vr.available === false
                ? 'Connect and authorize the headset, then select Real to retry automatic activation.'
                : 'Select the physical Quest ADB route.',
        },
    }, vrPending?.mode || (['starting', 'stopping'].includes(vr.lifecycle_status) ? vr.selected_mode : null));
    // Headset preparation is shown separately from the mode (marker, no ADB).
    const vrRealActive = vrMode === 'real' && vr.active_source === 'hardware' && vr.lifecycle_status === 'active';
    const headsetPrepared = (sidebarConnection.headsetMarker || {}).prepared === true;
    if(vrSwitch) vrSwitch.classList.toggle('sidebar-mode-switch--not-ready', !vrPending && vrRealActive && !headsetPrepared);
    setText('sidebarQuestEmulatorStatus', vrPending
        ? (vrPending.mode === 'off' ? 'Restoring the headset, then Off...'
            : vrPending.mode === 'real' ? 'Connecting Real and preparing the headset...'
                : 'Restoring the headset, then Emulator...')
        : vrRealActive
            ? (headsetPrepared ? 'Real \u00b7 prepared' : 'Real \u00b7 not prepared')
            : deviceLifecycleLabel(vr));

    // Keep the in-card Quest emulator checkbox in sync (renderQuestEmulatorStatus
    // also updates it; the redundant sync here is harmless).
    const sandboxQuestToggle = document.getElementById('sandboxQuestEmulatorToggle');
    if(sandboxQuestToggle) sandboxQuestToggle.checked = vrMode === 'emulator';

    // Each footer message is its own span; the EEG line (one builder, sidebarEegLine) is red when
    // it reports a problem (A4).
    const footerMessages = [];
    if(eegActive) footerMessages.push({ text: 'EEG emulator active. Click Off to stop it.' });
    if(questEmulatorActive) footerMessages.push({ text: 'VR emulator active. Click Off to stop it.' });
    const eegLine = sidebarEegLine(eeg, eegHardwareActive, sidebarConnection.eegStream);
    if(eegLine) footerMessages.push({ text: `EEG: ${eegLine.text}`, eeg: true, alert: eegLine.alert });
    renderEegFlightDeckLastError(eeg);
    sidebarHeadsetMessages(vrRealActive).forEach(line => footerMessages.push({ text: `VR: ${line}` }));
    if(vr.lifecycle_status === 'unavailable') footerMessages.push({ text: 'VR hardware unavailable; Off restored.' });
    if(vr.selected_mode === 'off' && vr.available === false && vr.last_error) footerMessages.push({ text: `VR connection failed: ${vr.last_error}. Off is active.` });
    if(vr.lifecycle_status === 'error' && vr.last_error) footerMessages.push({ text: `VR error: ${vr.last_error}` });
    const footer = document.getElementById('sidebarEmulatorFooter');
    if(footer) {
        footer.hidden = footerMessages.length === 0;
        // Rebuilt only when what it says changes (no redraw on an unchanged poll).
        const key = JSON.stringify(footerMessages);
        if(footer.dataset.footerKey !== key) {
            footer.dataset.footerKey = key;
            footer.replaceChildren(...footerMessages.flatMap((message, index) => {
                const span = document.createElement('span');
                span.textContent = message.text;
                if(message.eeg) span.className = message.alert ? 'sidebar-footer-eeg sidebar-footer-eeg--alert' : 'sidebar-footer-eeg';
                return index ? [document.createTextNode(' '), span] : [span];
            }));
        }
    }
    syncEmulatorOutputStyling();
}

// Both mode helpers RETURN what happened ({result} = the server's device state,
// or {error}), so a caller other than the sidebar (Pre-run step 2, hardware
// session 7) can report it; the sidebar itself ignores the return value.
window.setEegEmulatorSelection = async function(mode) {
    if(mode === true) mode = 'emulator';
    if(mode === false || mode === undefined || mode === null) mode = 'off';
    const requested = String(mode);
    if(pendingDeviceModeRequests.eeg && requested !== 'off') return { error: 'an EEG mode change is already in progress' };
    if(pendingDeviceModeRequests.eeg?.mode === 'off') return { error: 'an EEG mode change is already in progress' };
    const pending = { mode: requested, token: Symbol('eeg-mode-request') };
    pendingDeviceModeRequests.eeg = pending;
    syncSidebarEmulatorSwitches();

    try {
        const result = await apiPost('/api/devices/eeg/mode', {
            selected_mode: requested,
            selected_by: 'dashboard',
            request_id: `eeg-mode-${Date.now()}-${Math.random()}`,
        });
        if(result.error) log(`EEG mode change failed: ${result.error}`, 'error');
        if(result.eeg_connection) {
            sidebarConnection.eegReal = { ...result.eeg_connection, revision: result.transition_revision };
            log(`EEG ${result.eeg_connection.message}`, result.eeg_connection.connected ? 'success' : 'error');
        }
        if(result.device) applyAuthoritativeDeviceState(result);
        else if(result.eeg) applyAuthoritativeDeviceState(result);
        await window.refreshEmulatorUi();
        try { await window.refreshBoardConfigurationAuthority?.(); } catch(_) { /* panel refresh must never fail the mode switch */ }
        return { result };
    } catch(err) {
        log(`EEG mode change error: ${err.message}`, 'error');
        return { error: err.message };
    } finally {
        if(pendingDeviceModeRequests.eeg?.token === pending.token) pendingDeviceModeRequests.eeg = null;
        syncSidebarEmulatorSwitches();
    }
};

window.setQuestEmulatorSelection = async function(mode) {
    if(mode === true) mode = 'emulator';
    if(mode === false || mode === undefined || mode === null) mode = 'off';
    const requested = String(mode);
    if(pendingDeviceModeRequests.vr && requested !== 'off') return { error: 'a VR mode change is already in progress' };
    if(pendingDeviceModeRequests.vr?.mode === 'off') return { error: 'a VR mode change is already in progress' };
    const pending = { mode: requested, token: Symbol('vr-mode-request') };
    pendingDeviceModeRequests.vr = pending;
    syncSidebarEmulatorSwitches();

    try {
        const result = await apiPost('/api/devices/vr/mode', {
            selected_mode: requested,
            selected_by: 'dashboard',
            request_id: `vr-mode-${Date.now()}-${Math.random()}`,
        });
        if(result.error) log(`VR mode change failed: ${result.error}`, 'error', vrLogConsole);
        if(result.device) applyAuthoritativeDeviceState(result);
        else if(result.vr) applyAuthoritativeDeviceState(result);
        // Real = the Connect; Off / Emulator = the restore first.
        const connection = result.headset_connection;
        if(connection) {
            window.noteHeadsetConnection(connection);
            const ok = connection.action === 'connect' ? connection.prepared === true : connection.restored === true;
            log(`Headset ${connection.action === 'connect' ? 'connect' : 'restore'}: ${connection.message || (ok ? 'done' : 'failed')}`,
                ok ? 'success' : 'error', vrLogConsole);
        }
        await window.refreshQuestEmulatorStatus();
        return { result };
    } catch(err) {
        log(`VR mode change error: ${err.message}`, 'error', vrLogConsole);
        return { error: err.message };
    } finally {
        if(pendingDeviceModeRequests.vr?.token === pending.token) pendingDeviceModeRequests.vr = null;
        syncSidebarEmulatorSwitches();
    }
};

function toggleClassForIds(ids, className, enabled) {
    ids.forEach(id => {
        const el = document.getElementById(id);
        if(el) el.classList.toggle(className, enabled);
    });
}

function syncEmulatorOutputStyling() {
    const eegActive = boardActive && currentBoardSource === 'emulator';
    toggleClassForIds(
        ['section-hardware-eeg', 'section-eeg-stream', 'section-eeg-fft', 'section-eeg-spectrogram', 'section-eeg-headmap'],
        'emulator-output-active',
        eegActive
    );
    toggleClassForIds(['emulatorStatus', 'streamSingleWrapper', 'fftSingleWrapper'], 'emulator-result-surface', eegActive);

    const vrActive = questEmulatorActive === true;
    toggleClassForIds(
        ['section-sandbox-power', 'section-sandbox-launch'],
        'emulator-output-active',
        vrActive
    );
    toggleClassForIds(
        [
            'vrDetectResult',
            'questFocusStatus',
            'sourcePreviewFrame',
            'sourcePreviewStatus',
            'questPreviewFrame',
            'questPreviewStatus',
            'sandboxQuestStatus',
            'sandboxConditionResult',
            'questBrightnessStatus',
        ],
        'emulator-result-surface',
        vrActive
    );
}
