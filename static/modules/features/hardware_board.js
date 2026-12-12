window.startBoard = async function(options = {}) {
    // A server restart can leave this page waiting on a browser-throttled
    // reconnect timer.  Activation is a direct user signal that the live
    // dashboard is needed now, so reconnect before samples begin arriving.
    if(typeof connectWS === 'function') connectWS();
    const explicitlyRequestedMode = options.emulator === undefined ? null : (options.emulator ? 'emulator' : 'real');
    if(explicitlyRequestedMode && selectedDeviceMode('eeg') !== explicitlyRequestedMode) {
        await window.setEegEmulatorSelection(explicitlyRequestedMode);
    }
    const useEmulator = selectedDeviceMode('eeg') === 'emulator';
    // Legacy card-button toggle behaviour: when called with no explicit
    // emulator option and the emulator is currently streaming, Start = Stop.
    if(options.emulator === undefined && boardActive && currentBoardSource === 'emulator') {
        return window.stopBoard(btnStart);
    }
    setLoading(btnStart, true); log(useEmulator ? 'Starting OpenBCI emulator...' : 'Starting board...', 'info');
    boardConnecting = true;
    renderBoardConnectionStatus();
    if(typeof renderEegSourceAuthority === 'function') renderEegSourceAuthority();
    try {
        const port = document.getElementById('eegPort')?.value.trim();
        const result = await apiPost('/api/devices/eeg/activate', {
            serial_port: useEmulator ? null : (port || null),
            selected_by: 'dashboard',
            request_id: `eeg-activate-${Date.now()}-${Math.random()}`,
        });
        if(result.device) applyAuthoritativeDeviceState(result);
        else if(result.eeg) applyAuthoritativeDeviceState(result);
        if (result.lifecycle_status === 'active') {
            // Cover a socket that closed while board startup was in progress.
            if(typeof connectWS === 'function') connectWS();
            setBoardUi();
            await window.refreshEmulatorStatus();
            log(`Board started - ${result.hardware_identifier || 'OK'}`, 'success');
            await window.refreshBoardConfigurationAuthority();
        } else if (result.error || result.last_error) {
            log(`Start failed: ${result.error || result.last_error}`, 'error');
            boardStatusError = true;
            renderBoardConnectionStatus();
        }
    } catch (err) { log(`Start error: ${err.message}`, 'error'); }
    finally {
        boardConnecting = false;
    }
    setLoading(btnStart, false);
    renderBoardConnectionStatus();
    if(typeof renderEegSourceAuthority === 'function') renderEegSourceAuthority();
    window.refreshEmulatorUi();
}

window.stopBoard = async function(actionButton = btnStop) {
    const wasEmulator = currentBoardSource === 'emulator';
    setLoading(actionButton, true); log(wasEmulator ? 'Stopping OpenBCI emulator...' : 'Stopping board...', 'info');
    try {
        const result = await apiPost('/api/devices/eeg/mode', {
            selected_mode: 'off', selected_by: 'dashboard',
            request_id: `eeg-off-${Date.now()}-${Math.random()}`,
        }, { timeoutMs: EEG_STOP_REQUEST_TIMEOUT_MS });
        if(result.device) applyAuthoritativeDeviceState(result);
        else if(result.eeg) applyAuthoritativeDeviceState(result);
        if(result.error) throw new Error(result.error);
        const stoppedState = authoritativeDeviceState.eeg || {};
        if(stoppedState.active_source !== 'none' || stoppedState.lifecycle_status !== 'idle') {
            throw new Error(`Backend returned ${stoppedState.lifecycle_status || 'unknown'} instead of idle`);
        }
        setBoardUi();
        renderEmulatorStatus({ enabled: false });
        log(wasEmulator ? 'OpenBCI emulator stopped' : 'Board stopped', 'success');
        await window.refreshBoardConfigurationAuthority();
    } catch (err) {
        log(`Stop error: ${err.message}`, 'error');
        try {
            const devices = await apiGet('/api/devices/state', { timeoutMs: 2000 });
            applyAuthoritativeDeviceState(devices);
            const reconciled = authoritativeDeviceState.eeg || {};
            if(reconciled.active_source === 'none' && reconciled.lifecycle_status === 'idle') {
                renderEmulatorStatus({ enabled: false });
                log('EEG stop state reconciled: emulator is closed', 'success');
            }
        } catch(reconcileError) {
            reportEegDiagnostic(
                'eeg_stop_reconcile_error',
                'error',
                reconcileError,
                { original_error: err.message },
            );
        }
    } finally {
        setLoading(actionButton, false);
        setBoardUi(boardActive, currentBoardSource);
        window.refreshEmulatorUi().catch(refreshError => {
            reportEegDiagnostic('eeg_stop_ui_refresh_error', 'warning', refreshError);
        });
    }
}

// two impedance methods. "Check All" runs the default (current) method
// with NO method parameter; "Check all (legacy)" sends ?method=legacy.
// `window.impedanceDisplayedMethod` ('current' | 'legacy' | null) records which
// method produced the results now on screen. Rule for per-channel checks: a
// single-channel re-check uses the method of the displayed results (legacy
// results -> ?method=legacy, anything else -> no parameter, i.e. the default).
window.impedanceDisplayedMethod = null;
window.impedanceMethodKind = function(methodId) {
    if(!methodId) return null;
    const id = String(methodId);
    return (id === 'legacy' || id.startsWith('legacy_')) ? 'legacy' : 'current';
};
// Audit C17 (2026-11-24): the legacy check is a diagnostic (the server limits it
// to diagnostics, eeg/routes_board.py); a Main session does not show it.
function legacyImpedanceHiddenFor(purpose) {
    return String(purpose || '') === 'main';
}
window.applyLegacyImpedanceVisibility = function(purpose = window.__preRunSelectedPurpose) {
    const button = document.getElementById('btnImpedanceLegacy');
    if(button) button.hidden = legacyImpedanceHiddenFor(purpose);
    const label = document.getElementById('impedanceMethodLabel');
    if(label && label.dataset.method === 'legacy' && legacyImpedanceHiddenFor(purpose)) label.hidden = true;
};
if(typeof document !== 'undefined') {
    document.addEventListener('pre-run-purpose-changed', event => {
        window.applyLegacyImpedanceVisibility(event?.detail?.purpose ?? window.__preRunSelectedPurpose);
    });
}
window.setImpedanceMethodLabel = function(methodId, summary = null) {
    const kind = window.impedanceMethodKind(methodId);
    if(!kind) return;
    window.impedanceDisplayedMethod = kind;
    const label = document.getElementById('impedanceMethodLabel');
    if(!label) return;
    if(kind === 'legacy' && legacyImpedanceHiddenFor(window.__preRunSelectedPurpose)) {
        label.hidden = true;
        label.dataset.method = kind;
        return;
    }
    let text = kind === 'legacy'
        ? 'Method: Legacy (SRB2 disconnected, BIAS included)'
        : 'Method: Current (tone 27-37 Hz, SRB2)';
    const verification = summary && summary.lead_off_current_verification;
    if(verification && verification.status) {
        text += ` \u00b7 Lead-off current check: ${String(verification.status).replaceAll('_', ' ')}`;
    }
    label.textContent = text;
    label.dataset.method = kind;
    label.hidden = false;
};

async function runImpedanceAll(method) {
    const buttons = () => { setLoading(btnImpedance, true); setLoading(btnImpedanceHardware, true); setLoading(btnImpedanceLegacy, true); };
    const release = () => { setLoading(btnImpedance, false); setLoading(btnImpedanceHardware, false); setLoading(btnImpedanceLegacy, false); };
    const previousMethod = window.impedanceDisplayedMethod;
    buttons();
    log(method === 'legacy' ? 'Starting impedance check (legacy method)...' : 'Starting impedance check...', 'info');
    if(typeof beginImpedanceDisplay === 'function') beginImpedanceDisplay();
    experimentImpedanceRunning = true;
    updateExperimentHeadMap();
    try {
        const result = await apiPost(method === 'legacy' ? '/api/impedance?method=legacy' : '/api/impedance');
        if (result.error) {
            log(`Impedance error: ${result.error}`, 'error');
            window.impedanceDisplayedMethod = previousMethod;
            experimentImpedanceRunning = false;
            updateExperimentHeadMap();
            release();
        } else {
            if(result.method_id) window.setImpedanceMethodLabel(result.method_id);
            else window.setImpedanceMethodLabel(method === 'legacy' ? 'legacy' : 'current');
            const mode = result.emulated ? 'synthetic impedance emulation; live stream and emulated SD are paused' : 'waiting for results';
            log(`Check started (est. ${result.estimated_duration_s}s). ${mode}...`, result.emulated ? 'warning' : 'info');
        }
        // Hardware session 7: hand the outcome back so the Pre-run contact
        // check can put a refusal in the Pre-run console too.
        return result;
    } catch (err) {
        log(`Impedance error: ${err.message}`, 'error');
        experimentImpedanceRunning = false;
        updateExperimentHeadMap();
        release();
        return { error: err.message };
    }
}

window.checkImpedance = function() { return runImpedanceAll('current'); };
window.checkImpedanceLegacy = function() { return runImpedanceAll('legacy'); };

window.checkImpedanceBaseline = async function(phase, actionButton = null) {
    const btn = actionButton || document.querySelector(`[data-protocol-impedance="${phase}"]`);
    setLoading(btn, true);
    experimentImpedanceRunning = true;
    if(typeof beginImpedanceDisplay === 'function') beginImpedanceDisplay();
    updateExperimentHeadMap();
    log(`Starting ${phase}-flight safe impedance baseline...`, 'info');
    try {
        const result = await apiPost(`/api/impedance?phase=${encodeURIComponent(phase)}`);
        if (result.error) {
            log(`${phase}-flight impedance error: ${result.error}`, 'error');
            experimentImpedanceRunning = false;
            updateExperimentHeadMap();
            setLoading(btn, false);
        } else {
            log(`${phase}-flight baseline started (est. ${result.estimated_duration_s}s). Stream pause is expected.`, 'warning');
        }
    } catch (err) {
        log(`${phase}-flight impedance error: ${err.message}`, 'error');
        experimentImpedanceRunning = false;
        updateExperimentHeadMap();
        setLoading(btn, false);
    }
}

window.checkImpedanceSingle = async function() {
    if (!selectedChannelIdx) return;
    setLoading(btnImpedanceSingle, true); log(`Starting impedance check for CH${selectedChannelIdx}...`, 'info');
    if(typeof beginImpedanceDisplay === 'function') beginImpedanceDisplay(selectedChannelIdx);
    experimentImpedanceRunning = true;
    updateExperimentHeadMap();
    try {
        const methodQuery = window.impedanceDisplayedMethod === 'legacy' ? '?method=legacy' : '';
        const result = await apiPost(`/api/impedance/${selectedChannelIdx}${methodQuery}`);
        if (result.error) {
            log(`Impedance error: ${result.error}`, 'error');
            experimentImpedanceRunning = false;
            updateExperimentHeadMap();
            setLoading(btnImpedanceSingle, false);
        } else {
            const mode = result.emulated ? 'synthetic impedance emulation; live stream and emulated SD are paused' : 'waiting for result';
            log(`CH${selectedChannelIdx} check started (est. ${result.estimated_duration_s}s). ${mode}...`, result.emulated ? 'warning' : 'info');
        }
    } catch (err) {
        log(`Impedance error: ${err.message}`, 'error');
        experimentImpedanceRunning = false;
        updateExperimentHeadMap();
        setLoading(btnImpedanceSingle, false);
    }
}

function renderBoardConfigurationAuthority(status = {}) {
    const configuration = status.configuration || {};
    const firmware = status.firmware_identity || {};
    const hardwareIdentity = status.hardware_identity || {};
    const known = configuration.known === true;
    const recoveryRequired = status.recovery_required === true;
    const physicalStreaming = status.physical_streaming === true;
    const impedanceActive = status.impedance_operation_active === true;
    const source = ['hardware', 'emulator', 'idle'].includes(status.source)
        ? status.source
        : physicalStreaming ? 'hardware' : 'idle';
    const realHardwareActive = source === 'hardware';
    const emulatorActive = source === 'emulator';
    const firmwareEstablished = firmware.status === 'established' && Boolean(firmware.identity);
    const firmwareDefaulted = firmware.status === 'defaulted_unknown';
    const badge = document.getElementById('boardConfigurationBadge');
    const summary = document.getElementById('boardConfigurationSummary');
    const headline = document.getElementById('boardConfigurationHeadline');
    const guidance = document.getElementById('boardConfigurationGuidance');
    const firmwareSummary = document.getElementById('boardFirmwareSummary');
    const firmwareHeadline = document.getElementById('boardFirmwareHeadline');
    const firmwareGuidance = document.getElementById('boardFirmwareGuidance');
    const compactIdentity = document.getElementById('boardHardwareIdentityCompact');
    const facts = document.getElementById('boardConfigurationFacts');
    const recovery = document.getElementById('boardRecoveryPanel');
    const reason = document.getElementById('boardRecoveryReason');
    let presentation;
    if(recoveryRequired) {
        presentation = {
            badge: 'Action required', css: 'diagnostics-blockers', tone: 'blocked',
            headline: 'Do not record - configuration recovery is required',
            guidance: 'The board did not acknowledge a safe restoration. Use the recovery action below before live acquisition or another impedance check.',
        };
    } else if(emulatorActive) {
        presentation = {
            badge: 'Synthetic source', css: 'status-label--attention', tone: 'attention',
            headline: 'Emulator active - Cyton authority is not applicable',
            guidance: 'Synthetic streaming can exercise the software UI, but it cannot establish or validate physical Cyton+Daisy configuration.',
        };
    } else if(source === 'idle') {
        presentation = {
            badge: 'Expected while disconnected', css: '', tone: 'neutral',
            headline: 'Board disconnected - no action is required here',
            guidance: 'Configuration is intentionally forgotten when a board session closes. Connect the real board and the application will automatically apply and acknowledge all 16 frozen settings.',
        };
    } else if(impedanceActive) {
        presentation = {
            badge: 'Impedance check active', css: 'status-label--attention', tone: 'attention',
            headline: 'Impedance transaction in progress',
            guidance: 'The live stream is temporarily paused. Normal acquisition resumes only after every tested channel is restored and acknowledged.',
        };
    } else if(realHardwareActive && known && physicalStreaming) {
        presentation = {
            badge: 'Ready for acquisition', css: 'diagnostics-ok', tone: 'ok',
            headline: 'All 16 frozen channel settings are acknowledged',
            guidance: 'This connection is operationally safe for normal acquisition. Whether the contact-check method may be used in this study is set by the investigator\'s approval line, which does not claim empirical validation was completed; this ready state checks the connection only and is not a validation result.',
        };
    } else {
        presentation = {
            badge: 'Action required', css: 'diagnostics-blockers', tone: 'blocked',
            headline: 'Real-board configuration is unknown',
            guidance: 'Normal acquisition fails closed. Disconnect and reconnect, or use explicit recovery if the recovery control is available.',
        };
    }
    if(badge) {
        badge.textContent = presentation.badge;
        badge.className = `status-label ${presentation.css}`.trim();
    }
    if(summary) summary.className = `board-configuration-summary board-configuration-summary--${presentation.tone}`;
    if(headline) headline.textContent = presentation.headline;
    if(guidance) guidance.textContent = presentation.guidance;
    if(firmwareSummary) {
        const firmwareTone = !emulatorActive && firmwareEstablished ? 'board-firmware-summary--recorded' : '';
        firmwareSummary.className = `board-firmware-summary ${firmwareTone}`.trim();
    }
    if(firmwareHeadline) firmwareHeadline.textContent = emulatorActive
        ? 'Firmware evidence is not applicable to the emulator'
        : firmwareEstablished ? 'Firmware identified automatically'
            : firmwareDefaulted ? 'Firmware version is UNKNOWN' : 'Firmware is read when the board connects';
    if(firmwareGuidance) firmwareGuidance.textContent = emulatorActive
        ? 'The emulator has no physical firmware to identify.'
        : firmwareEstablished
            ? `${firmware.identity} - queried from the prepared, stopped BrainFlow session with uppercase V.`
            : firmwareDefaulted
                ? 'No operator action is needed. The automatic query did not establish a version, so it is recorded as UNKNOWN. No version was invented and no reset was sent.'
                : 'No operator action is needed. The application queries the firmware automatically after the real board connects; nothing has been queried yet.';
    if(compactIdentity) compactIdentity.textContent = hardwareIdentity.compact_readout
        || 'Cyton + Daisy · port not established · 16 ch · FW not established · BrainFlow not established';
    if(facts) facts.innerHTML = `
        <dt>Board ID / family</dt><dd>${escapeHtml(hardwareIdentity.brainflow_board_id ?? '--')} / ${escapeHtml(hardwareIdentity.board_family || '--')}</dd>
        <dt>Hardware description</dt><dd>${escapeHtml(hardwareIdentity.hardware_description || '--')}</dd>
        <dt>Serial port</dt><dd>${escapeHtml(hardwareIdentity.serial_port || '--')}</dd>
        <dt>Configured channels</dt><dd>${escapeHtml(hardwareIdentity.configured_channel_count ?? '--')}</dd>
        <dt>Source</dt><dd>${emulatorActive ? 'Synthetic emulator' : realHardwareActive ? 'Real Cyton+Daisy' : 'No active board session'}</dd>
        <dt>Configuration</dt><dd>${emulatorActive ? 'Not applicable to synthetic source' : known ? 'Frozen Experiment 1 settings established' : source === 'idle' ? 'Not established while disconnected - expected' : 'Unknown - real acquisition is blocked'}</dd>
        <dt>Connection generation</dt><dd>${escapeHtml(status.connection_generation ?? '--')}</dd>
        <dt>Configuration generation</dt><dd>${escapeHtml(configuration.configuration_generation ?? '--')}</dd>
        <dt>Physical stream</dt><dd>${physicalStreaming ? 'Running' : impedanceActive ? 'Paused for impedance transaction' : 'Stopped'}</dd>
        <dt>Impedance transaction</dt><dd>${impedanceActive ? 'Active' : 'Idle'}</dd>
        <dt>Cyton firmware identity</dt><dd>${firmwareEstablished ? escapeHtml(firmware.identity) : firmwareDefaulted ? 'UNKNOWN - no operator action needed' : 'Not queried yet - no operator action needed'}</dd>
        <dt>Firmware query status</dt><dd>${escapeHtml(firmware.firmware_query_status || 'not_established')}</dd>
        <dt>Firmware raw response</dt><dd>${escapeHtml(firmware.raw_response ?? 'No response retained')}</dd>
        <dt>BrainFlow version</dt><dd>${escapeHtml(hardwareIdentity.brainflow_version || '--')}</dd>`;
    if(recovery) recovery.hidden = !recoveryRequired;
    if(reason && recoveryRequired) reason.textContent = status.recovery_reason
        || 'Normal acquisition is blocked until the frozen channel settings are re-established.';
    const recoverButton = document.getElementById('recoverBoardConfiguration');
    if(recoverButton) recoverButton.disabled = !recoveryRequired || status.impedance_operation_active === true;
}

window.renderBoardConfigurationAuthority = renderBoardConfigurationAuthority;

window.refreshBoardConfigurationAuthority = async function() {
    try {
        const status = await apiGet('/api/board/configuration');
        renderBoardConfigurationAuthority(status);
        return status;
    } catch(error) {
        log(`Board configuration status unavailable: ${error.message}`, 'warning');
        return null;
    }
};

window.recoverBoardConfiguration = async function() {
    const button = document.getElementById('recoverBoardConfiguration');
    setLoading(button, true);
    log('Explicit frozen channel-configuration recovery requested. No global default reset will be sent.', 'warning');
    try {
        const result = await apiPost('/api/board/configuration/recover', {});
        if(result.status !== 'recovered') throw new Error(result.error || result.reason || 'Recovery was not acknowledged');
        log('All 16 frozen channel settings were acknowledged and the clean buffer boundary was restored.', 'success');
    } catch(error) {
        log(`Board configuration recovery failed: ${error.message}`, 'error');
    } finally {
        setLoading(button, false);
        await window.refreshBoardConfigurationAuthority();
    }
};

document.getElementById('recoverBoardConfiguration')?.addEventListener('click', window.recoverBoardConfiguration);
window.refreshBoardConfigurationAuthority();

function showVrResult(html) {
    const resEl = document.getElementById('vrDetectResult');
    if (!resEl) return null;

    resEl.style.display = 'block';
    resEl.innerHTML = html;
    return resEl;
}

function renderAdbStatus(result) {
    // A Run is being recorded: the server did not query the headset.
    if (result && result.busy === true) {
        showVrResult('<span style="color:var(--accent-amber)">Not checked: a Run is being recorded, and the headset\'s USB connection is not queried during a Run. Check again after the Run.</span>');
        // The headset card says the same ("Not checked during a Run").
        if (typeof renderConnectedHeadsetFromAdb === 'function') renderConnectedHeadsetFromAdb(result);
        return;
    }
    renderConnectedHeadsetFromAdb(result || {});

    renderQuestEmulatorFromResponse(result);
    const syntheticQuest = result?.synthetic === true || result?.emulated === true || result?.status === 'emulated';
    const color = syntheticQuest ? 'var(--accent-amber)' : result.authorized ? 'var(--accent-emerald)' : result.status === 'unauthorized' ? 'var(--accent-amber)' : 'var(--accent-rose)';
    const label = syntheticQuest ? 'Emulated' : result.authorized ? 'Ready' : result.status === 'unauthorized' ? 'Authorization needed' : 'Not ready';
    let hint = '';
    const hostOs = result.host_os || 'Unknown';
    const isWindows = hostOs === 'Windows';
    const driverNote = isWindows
        ? 'Windows note: Oculus ADB Drivers are Windows-only. Because your headset is listed as unauthorized, USB ADB transport is already working; drivers usually matter when no headset is detected at all.'
        : `${hostOs} note: Oculus ADB Drivers are Windows-only. On Linux/macOS, use Android Platform Tools; Linux may need USB permissions/udev rules if no device is detected.`;

    if (result.status === 'unauthorized') {
        hint = `
            <div style="color:var(--text-muted); font-size:0.82rem; margin-top:10px; line-height:1.55;">
                <div style="color:var(--text-secondary); font-weight:600; margin-bottom:4px;">What this means:</div>
                <div>ADB can see the headset serial, so the USB transport and driver are working. The headset has not trusted this computer's RSA key yet.</div>
                <div style="color:var(--text-secondary); font-weight:600; margin-bottom:4px;">Try this on the Quest:</div>
                <ol style="margin-left:18px;">
                    <li>Confirm Developer Mode is enabled in the Meta Horizon mobile app for this headset.</li>
                    <li>Exit Quest Link/Air Link and return to the standalone Quest home environment.</li>
                    <li>Keep the headset awake and unlocked, then unplug and replug the USB-C data cable while wearing it.</li>
                    <li>If the USB debugging prompt appears, choose Always allow from this computer.</li>
                    <li>If no prompt appears, open Quick Settings, select the gear icon, open the Developer tab, and use Revoke USB Debugging Authorizations if available. Then unplug/replug USB again.</li>
                    <li>Click Restart ADB Server, then Recheck ADB here again.</li>
                </ol>
                <div style="margin-top:8px;">${driverNote}</div>
                <a href="https://developers.meta.com/horizon/documentation/native/android/mobile-device-setup/" target="_blank" rel="noopener noreferrer" style="color:var(--accent-indigo); display:inline-block; margin-top:8px;">Meta Quest device setup guide</a>
            </div>
        `;
    } else if (result.status === 'no_device') {
        hint = `
            <div style="color:var(--text-muted); font-size:0.82rem; margin-top:10px; line-height:1.55;">
                Check that the headset is awake, connected with a USB-C data cable, and Developer Mode is enabled.
                ${driverNote}
            </div>
        `;
    }

    if (result.synthetic || result.emulated || result.status === 'emulated') {
        hint += `<div style="color:var(--text-muted); font-size:0.82rem; margin-top:8px;">Headset is a software emulator. No USB connection required.</div>`;
    }

    const authorizedCount = typeof adbAuthorizedCount === 'function'
        ? adbAuthorizedCount(result || {})
        : (Array.isArray(result?.devices) ? result.devices.filter(device => device.state === 'device').length : Number(result?.authorized_count || 0));
    showVrResult(`<span style="color:${color}">${label}: ADB authorized for ${authorizedCount} device(s).</span>${hint}`);
    syncSidebarEmulatorSwitches();
}

window.recheckAdb = async function() {
    setLoading(btnAdbStatus, true);
    showVrResult('<span style="color:var(--text-muted)">Checking ADB connection...</span>');

    try {
        const result = await apiGet('/api/quest/adb_status');
        renderAdbStatus(result);
        if (
            result?.authorized
            && authoritativeDeviceState.vr?.active_source !== 'none'
            && typeof refreshConnectedHeadsetAdbDetails === 'function'
        ) {
            await refreshConnectedHeadsetAdbDetails({ force: true });
        }
        log(`ADB check: ${result.message}`, result.authorized ? 'success' : 'warning', vrLogConsole);
    } catch (e) {
        showVrResult(`<span style="color:var(--accent-rose)">ADB check error: ${e.message}</span>`);
        log(`ADB check error: ${e.message}`, 'error', vrLogConsole);
    } finally {
        setLoading(btnAdbStatus, false);
    }
}

window.restartAdbServer = async function() {
    setLoading(btnAdbRestart, true);
    showVrResult('<span style="color:var(--text-muted)">Restarting ADB server...</span>');

    try {
        const result = await apiPost('/api/quest/restart_adb');
        if (result.status === 'ok') {
            renderAdbStatus(result.adb || {});
            log(result.message, 'warning', vrLogConsole);
        } else {
            showVrResult(`<span style="color:var(--accent-rose)">ADB restart failed: ${result.message}</span><br><span style="color:var(--text-muted); font-size:0.8rem; display:block; margin-top:8px;">${result.details || ''}</span>`);
            log(`ADB restart failed: ${result.message}`, 'error', vrLogConsole);
        }
    } catch (e) {
        showVrResult(`<span style="color:var(--accent-rose)">ADB restart error: ${e.message}</span>`);
        log(`ADB restart error: ${e.message}`, 'error', vrLogConsole);
    } finally {
        setLoading(btnAdbRestart, false);
    }
}

async function runStartupStep(label, task, level = 'warning') {
    try {
        return await task();
    } catch(err) {
        log(`${label} unavailable: ${err.message}`, level);
        return null;
    }
}
