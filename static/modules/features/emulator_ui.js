function renderBoardStartButton() {
    if(!btnStart) return;
    const startText = btnStart.querySelector('.btn-text');
    const emulatorSelected = selectedDeviceMode('eeg') === 'emulator';
    const emulatorActive = boardActive && currentBoardSource === 'emulator';
    btnStart.classList.toggle('btn--danger', emulatorActive);
    btnStart.classList.toggle('btn--success', !emulatorActive);
    btnStart.disabled = boardActive && !emulatorActive;
    btnStart.title = emulatorActive
        ? 'Stop the active OpenBCI emulator stream.'
        : (emulatorSelected ? 'Retry synthetic OpenBCI activation.' : 'Retry physical OpenBCI activation.');
    if(startText) {
        if(emulatorActive) startText.textContent = 'Stop Emulator';
        else if(boardActive) startText.textContent = currentBoardSource === 'hardware' ? 'Board Connected' : 'Streaming';
        else startText.textContent = emulatorSelected ? 'Retry Emulator' : 'Retry Board';
    }
}

function setBoardUi() {
    boardStatusError = false;
    renderBoardConnectionStatus();
    if(btnStop) btnStop.disabled = !boardActive;
    if(btnImpedance) btnImpedance.disabled = !boardActive;
    if(btnImpedanceHardware) btnImpedanceHardware.disabled = !boardActive;
    if(btnImpedanceLegacy) btnImpedanceLegacy.disabled = !boardActive;
    renderBoardStartButton();
    renderProtocolActionControls();
    const forcedLiveSource = syncStreamSourceControls();
    if(forcedLiveSource) sendDashboardStreamConfig();
    syncSidebarEmulatorSwitches();
}

function renderEmulatorStatus(result = {}) {
    const el = document.getElementById('emulatorStatus');
    syncSidebarEmulatorSwitches();
    if (!el) return;

    if (result.selected === true) {
        eegDisplayArtifactActive = false;
        eegDisplayArtifactRateHz = null;
        eegDisplayArtifactComponents = [];
        el.style.color = 'var(--accent-amber)';
        el.textContent = [
            'OPENBCI EMULATOR SELECTED',
            'Activation is starting from the EEG source selector.',
            'All samples, SD-card files, impedance values, and noise components will be synthetic.',
        ].join('\n');
        return;
    }

    const enabled = result.enabled === true;
    const sd = result.sd_card || {};
    const screen = result.screen_state || {};
    const impedanceModel = result.impedance_model || {};
    const mainsModel = result.mains_interference || {};
    const displayModel = result.display_interference || {};
    const components = Array.isArray(result.noise_components) ? result.noise_components : [];
    const mainsComponent = components.find(component => component.name === 'mains');
    const displayComponent = components.find(component => component.name === 'display_refresh');
    const mainsAliases = components.filter(component => component.origin === 'nonlinear_mains_coupling' && component.name !== 'mains');
    eegMainsInterferenceEnabled = typeof mainsModel.enabled === 'boolean'
        ? mainsModel.enabled
        : null;
    const displayRateHz = Number(displayComponent?.frequency_hz || displayModel.synthetic_active_rate_hz || result.synthetic_active_rate_hz || displayModel.refresh_rate_hz);
    eegDisplayArtifactActive = enabled && displayModel.enabled !== false && Number.isFinite(displayRateHz);
    eegDisplayArtifactRateHz = eegDisplayArtifactActive ? displayRateHz : null;
    eegDisplayArtifactComponents = eegDisplayArtifactActive && Array.isArray(displayModel.components)
        ? displayModel.components
        : [];
    syncFilterMetadata(result);
    const mainsAliasLines = mainsAliases.map(component => (
        `${component.name}: ${component.frequency_hz}Hz -> live ${component.alias_stream_hz}Hz / SD ${component.alias_sd_hz}Hz`
    ));
    const impedanceLine = impedanceModel.type
        ? [
            `impedance_model: ${impedanceModel.type} age=${impedanceModel.contact_age_s ?? '--'}s`,
            impedanceModel.mean_z_kohm !== undefined ? `mean=${impedanceModel.mean_z_kohm} kOhm` : null,
            impedanceModel.mean_evaporation_fraction !== undefined ? `evap=${Math.round(Number(impedanceModel.mean_evaporation_fraction) * 100)}%` : null,
        ].filter(Boolean).join(' | ')
        : null;
    el.style.color = enabled ? 'var(--text-secondary)' : 'var(--text-muted)';
    
    if (enabled) {
        el.textContent = 'Emulator is active.';
    } else if (result.source === 'hardware' || boardActive) {
        el.textContent = 'EEG board connected.';
    } else {
        el.textContent = 'Emulator is idle.';
    }
}

function renderQuestEmulatorStatus(result = {}) {
    const enabled = result.enabled === true || result.emulated === true || result.synthetic === true;
    ['questEmulatorToggle', 'sandboxQuestEmulatorToggle'].forEach(id => {
        const toggle = document.getElementById(id);
        if (toggle) toggle.checked = enabled;
    });
    syncSidebarEmulatorSwitches();

    if (enabled) {
        setText('vrAdbState', 'Emulated');
        setText('vrSerial', result.serial || 'SYNTH-QUEST2-USB');
        setText('vrModel', result.model || 'Meta Quest 2 Emulator');
        setText('vrRefresh', `${result.synthetic_active_rate_hz || '--'} Hz synthetic active`);
        setText('vrDrops', '0');
        setText('vrLastUpdate', connectedHeadsetTime());
        if (typeof syncQuestPreviewFromStatus === 'function') {
            syncQuestPreviewFromStatus(result, { updateSourceRate: true, recordAck: false });
        }
        const adbState = document.getElementById('vrAdbState');
        if (adbState) {
            adbState.style.color = 'var(--accent-amber)';
            adbState.title = 'Quest headset emulator is active; headset telemetry and captures are synthetic.';
        }
    }

}

function renderQuestEmulatorFromResponse(result = {}) {
    if (result && result.quest_emulator) renderQuestEmulatorStatus(result.quest_emulator);
}

window.refreshQuestEmulatorStatus = async function() {
    try {
        const devices = await apiGet('/api/devices/state');
        applyAuthoritativeDeviceState(devices);
        const vr = authoritativeDeviceState.vr || {};
        let detail = {};
        if(vr.active_source === 'emulator') {
            const telemetry = await apiGet('/api/quest/vr_telemetry');
            detail = telemetry?.telemetry || {};
        }
        renderQuestEmulatorStatus({
            ...detail,
            enabled: vr.active_source === 'emulator' && vr.connected === true,
            emulated: vr.active_source === 'emulator',
            synthetic: vr.active_source === 'emulator',
            serial: vr.hardware_identifier,
            model: vr.active_source === 'emulator' ? 'Meta Quest 2 Emulator' : null,
        });
    } catch(err) {
        renderQuestEmulatorStatus({ enabled: false });
    }
}

window.toggleQuestEmulator = async function(enabled) {
    try {
        const device = await apiPost('/api/devices/vr/mode', {
            selected_mode: enabled === true ? 'emulator' : 'off',
            selected_by: 'dashboard', request_id: `vr-toggle-${Date.now()}-${Math.random()}`,
        });
        if(device.device) applyAuthoritativeDeviceState(device);
        else if(device.vr) applyAuthoritativeDeviceState(device);
        await window.refreshQuestEmulatorStatus();
        const result = { enabled: authoritativeDeviceState.vr?.active_source === 'emulator' };
        window.lastVrTelemetryAt = 0;
        renderAdbStatus(await apiGet('/api/quest/adb_status'));
        log(`Quest emulator ${result.enabled ? 'enabled' : 'disabled'}.`, result.enabled ? 'warning' : 'info', vrLogConsole);
    } catch(err) {
        renderQuestEmulatorStatus({ enabled: false });
        syncSidebarEmulatorSwitches();
        log(`Quest emulator toggle error: ${err.message}`, 'error', vrLogConsole);
    }
}

window.refreshEmulatorStatus = async function(options = {}) {
    try {
        const status = await apiGet('/api/emulator/status');
        // The sidebar mode switch is driven by the true board source, refreshed
        // by syncSidebarEmulatorSwitches below — no checkbox to sync anymore.
        renderEmulatorStatus(status);
        return status;
    } catch (err) {
        renderEmulatorStatus({ enabled: false });
        return { enabled: false };
    }
}

window.refreshEmulatorUi = async function() {
    const portInput = document.getElementById('eegPort');
    const useEmulator = selectedDeviceMode('eeg') === 'emulator';
    if (portInput) portInput.disabled = useEmulator && !boardActive;
    renderBoardStartButton();
    syncSidebarEmulatorSwitches();
    if (!boardActive) {
        renderEmulatorStatus(useEmulator ? { selected: true } : { enabled: false });
        return;
    }
    await window.refreshEmulatorStatus();
    syncSidebarEmulatorSwitches();
}

// Probe availability without taking ownership. The returned device state is
// authoritative; Emulator selection suppresses real serial probing.
window.refreshEegHardwareStatus = async function() {
    try {
        const result = await apiGet('/api/serial/detect');
        if(result?.device_state) applyAuthoritativeDeviceState(result.device_state);
    } catch (_) {
        // The next periodic read-only scan retries.
    }
    if (typeof syncSidebarEmulatorSwitches === 'function') syncSidebarEmulatorSwitches();
    return authoritativeDeviceState.eeg?.hardware_identifier || null;
};

async function syncBoardSourceFromBackend() {
    const devices = await apiGet('/api/devices/state');
    applyAuthoritativeDeviceState(devices);
    const status = await apiGet('/api/status');
    const isEmulator = status.streaming === true && status.source === 'emulator';
    syncFilterMetadata(status);

    if (status.streaming) {
        setBoardUi();
        if (isEmulator) {
            await window.refreshEmulatorStatus();
        } else {
            renderEmulatorStatus({ enabled: false, source: status.source || 'hardware' });
            // Hardware stream confirmed: mark the EEG hardware route as fresh.
        }
    } else {
        setBoardUi();
        renderEmulatorStatus({ enabled: false });
    }

    await window.refreshEmulatorUi();
    return status;
}

function connectedHeadsetTime() {
    return new Date().toLocaleTimeString();
}

function formatDurationMs(ms) {
    if (!Number.isFinite(ms) || ms < 0) return '00:00';
    const total = Math.floor(ms / 1000);
    const hours = Math.floor(total / 3600);
    const minutes = Math.floor((total % 3600) / 60);
    const seconds = total % 60;
    const pad = (n) => n.toString().padStart(2, '0');
    return hours > 0 ? `${hours}:${pad(minutes)}:${pad(seconds)}` : `${pad(minutes)}:${pad(seconds)}`;
}
