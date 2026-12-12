appSettings = loadAppSettings();
applyAppSettings(appSettings);

let appLoadingDotsTimer = null;

function startAppLoadingScreen() {
    const dots = document.getElementById('appLoadingDots');
    if(!dots) return;
    let count = 1;
    dots.textContent = '.';
    appLoadingDotsTimer = setInterval(() => {
        count = count >= 3 ? 1 : count + 1;
        dots.textContent = '.'.repeat(count);
    }, 200);
}

function finishAppLoadingScreen() {
    if(appLoadingDotsTimer) {
        clearInterval(appLoadingDotsTimer);
        appLoadingDotsTimer = null;
    }
    const screen = document.getElementById('appLoadingScreen');
    if(!screen) return;
    screen.classList.add('is-hiding');
    window.setTimeout(() => {
        screen.hidden = true;
    }, 240);
}

startAppLoadingScreen();

// Polled pages: a poll that brings what is already shown writes nothing, and
// a change touches only the part that changed, so open folds, scroll, focus
// and typed input survive (static/modules/core/no_redraw.js). The EEG trace
// and the charts are drawing surfaces and stay live.
window.NoRedraw?.regionsWithin([
    'view-pre-run-validation', 'view-experiments', 'view-vr-flightdeck', 'view-eeg-flightdeck',
]);

(async function checkStatus() {
    try {
        const status = await runStartupStep('Board status', () => syncBoardSourceFromBackend(), 'info');
        if (status?.streaming) {
                log('Reconnected - board already streaming', 'success');
        }
        await runStartupStep('UI content', () => loadUiContent(), 'info');
        await runStartupStep('Protocol definitions', () => loadProtocolDefinitions(), 'error');
        await runStartupStep('Protocol status', () => refreshProtocolStatus(), 'info');
        await runStartupStep('EEG emulator status', () => window.refreshEmulatorUi(), 'info');
        await runStartupStep('Quest emulator status', () => window.refreshQuestEmulatorStatus(), 'info');
        const sandbox = await runStartupStep('Sandbox session', () => apiGet('/api/sandbox/session'), 'info');
        setActiveSession(sandbox?.active_session || null);
        await runStartupStep('Data management', () => refreshDataManagement(), 'info');
        await runStartupStep('Analysis runs', () => refreshAnalysisRuns(), 'info');
        await runStartupStep('Downstream stage status', () => window.refreshAnalysisResults(), 'info');
    } finally {
        finishAppLoadingScreen();
    }
})();

ensureQuestPreviewClock();


// --- EXTRACTED TOP-LEVEL CODE ---
document.querySelectorAll('.nav-tab').forEach(tab => {
    tab.addEventListener('click', (e) => switchView(e.target.dataset.target));
});
document.getElementById('topNavMobileSelect')?.addEventListener('change', (e) => switchView(e.target.value));
initializeFlightdeckSections();
// Init sidebar for default view if nav exists
if(document.querySelector('.nav-tab')) {
    switchView('view-eeg-flightdeck');
}
refreshSidebarObservers();
setupSettingsOverlay();
setupDashboardHelpButtons();
window.updateStreamTimeScale();
updateStreamPauseButton();
resetStreamPlaybackState(true);
startStreamDisplayAnimation();
window.addEventListener('resize', resizeFFTCanvas);
window.addEventListener('resize', resizeStreamGridCanvases);
window.addEventListener('resize', () => window.updateStreamTimeScale());
// Fullscreen toggles do not always fire a window 'resize' event promptly
// (the live graph scrolled slower than its
// own time ticks unless full-screen). renderStreamCharts now recomputes
// millisPerPixel every animation frame regardless, but this listener keeps
// the axis-marker/button state in sync immediately on the transition too.
document.addEventListener('fullscreenchange', () => window.updateStreamTimeScale());
connectWS();
setInterval(() => { if (ws && ws.readyState === WebSocket.OPEN) ws.send('ping'); }, 15000);
// Re-render the latest authoritative lifecycle state.
setInterval(() => { try { if (typeof syncSidebarEmulatorSwitches === 'function') syncSidebarEmulatorSwitches(); } catch (_) {} }, 15000);
// Session 13d: re-read the device state (server marker only, no ADB, no serial
// probe) so the side panel follows a campaign end / stop / failure restore of
// the headset and a released board.
window.refreshSidebarDeviceState();
// Idle-polling gate: the side panel is on every page, so only a hidden tab pauses these polls.
if (window.VisiblePoll) window.VisiblePoll.start(() => window.refreshSidebarDeviceState(), 5000);
else setInterval(() => { window.refreshSidebarDeviceState(); }, 5000);
document.addEventListener('click', window.hideDataArtifactMenu);
document.addEventListener('keydown', event => { if(event.key === 'Escape') window.hideDataArtifactMenu(); });
window.addEventListener('resize', window.hideDataArtifactMenu);
refreshConnectedHeadsetStatus();
if (window.VisiblePoll) window.VisiblePoll.start(refreshConnectedHeadsetStatus, 5000);
else setInterval(refreshConnectedHeadsetStatus, 5000);
