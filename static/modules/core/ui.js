function contentValue(path, fallback = '') {
    if(!path) return fallback;
    const value = path.split('.').reduce((acc, key) => {
        if(acc && Object.prototype.hasOwnProperty.call(acc, key)) return acc[key];
        return undefined;
    }, uiContent);
    return value === undefined || value === null ? fallback : value;
}

function normalizeAppSettings(settings = {}) {
    const theme = APP_THEMES.includes(settings.theme) ? settings.theme : 'dark';
    const rawFontPx = Number(settings.fontPx ?? APP_FONT_DEFAULT_PX);
    const fontPx = Math.min(APP_FONT_MAX_PX, Math.max(APP_FONT_MIN_PX, Math.round(rawFontPx)));
    // Item 5 (UX clarity slice): one global switch hides every help (?)
    // affordance at once. Defaults to visible (helpVisible: true) so an
    // operator who has never opened Settings sees help exactly as before.
    const helpVisible = settings.helpVisible !== false;
    return { theme, fontPx, helpVisible };
}

function loadAppSettings() {
    try {
        return normalizeAppSettings(JSON.parse(localStorage.getItem(APP_SETTINGS_KEY) || '{}'));
    } catch(err) {
        return normalizeAppSettings();
    }
}

function saveAppSettings(nextSettings) {
    appSettings = normalizeAppSettings(nextSettings);
    try {
        localStorage.setItem(APP_SETTINGS_KEY, JSON.stringify(appSettings));
    } catch(err) {}
    applyAppSettings(appSettings);
    renderSettingsControls();
}

function applyAppSettings(settings) {
    const normalized = normalizeAppSettings(settings);
    document.body.dataset.theme = normalized.theme;
    document.documentElement.style.setProperty('--app-font-size', `${normalized.fontPx}px`);
    document.body.classList.toggle('help-hidden', !normalized.helpVisible);
}

const FLIGHTDECK_SECTION_STATE_KEY = 'eegVrEmiFlightdeckSections.v2';
const FLIGHTDECK_RENDER_SECTIONS = Object.freeze({
    connection: 'section-hardware-eeg',
    stream: 'section-eeg-stream',
    fft: 'section-eeg-fft',
    spectrogram: 'section-eeg-spectrogram',
    phase: 'section-eeg-phase50',
    coherent: 'section-eeg-coherent-waveform',
    headmap: 'section-eeg-headmap',
});
let flightdeckSectionsInitialized = false;

function loadFlightdeckSectionState() {
    try {
        const value = JSON.parse(localStorage.getItem(FLIGHTDECK_SECTION_STATE_KEY) || '{}');
        return value && typeof value === 'object' ? value : {};
    } catch(_error) {
        return {};
    }
}

function saveFlightdeckSectionState() {
    const state = {};
    Object.values(FLIGHTDECK_RENDER_SECTIONS).forEach(sectionId => {
        const section = document.getElementById(sectionId);
        if(section) state[sectionId] = !section.classList.contains('flightdeck-section--collapsed');
    });
    try {
        localStorage.setItem(FLIGHTDECK_SECTION_STATE_KEY, JSON.stringify(state));
    } catch(_error) {}
}

function dispatchFlightdeckRenderLifecycleChange(reason, sectionId = null) {
    window.dispatchEvent(new CustomEvent('flightdeck-render-lifecycle-change', {
        detail: {
            reason,
            section_id: sectionId,
            view_id: document.querySelector('.view.active')?.id || null,
            document_visible: !document.hidden,
        },
    }));
}

function setFlightdeckSectionExpanded(sectionId, expanded, { persist = true, notify = true } = {}) {
    const section = document.getElementById(sectionId);
    if(!section) return false;
    const nextExpanded = expanded !== false;
    const body = section.querySelector(':scope > .flightdeck-section-body');
    const toggle = section.querySelector(':scope > .section-header .flightdeck-section-toggle');
    section.classList.toggle('flightdeck-section--collapsed', !nextExpanded);
    if(body) body.hidden = !nextExpanded;
    if(toggle) toggle.setAttribute('aria-expanded', String(nextExpanded));
    if(persist) saveFlightdeckSectionState();
    if(notify) dispatchFlightdeckRenderLifecycleChange('section', sectionId);
    return nextExpanded;
}

function initializeFlightdeckSections() {
    if(flightdeckSectionsInitialized) return;
    flightdeckSectionsInitialized = true;
    const saved = loadFlightdeckSectionState();
    Object.entries(FLIGHTDECK_RENDER_SECTIONS).forEach(([renderKey, sectionId]) => {
        const section = document.getElementById(sectionId);
        const header = section?.querySelector(':scope > .section-header');
        const toggle = header?.querySelector('.flightdeck-section-toggle');
        if(!section || !header || !toggle) return;

        section.dataset.flightdeckRenderKey = renderKey;
        header.classList.add('flightdeck-section-header');
        const body = document.createElement('div');
        body.className = 'flightdeck-section-body';
        body.id = `${sectionId}-body`;
        body.setAttribute('role', 'region');
        const titleText = toggle.textContent.trim();
        body.setAttribute('aria-label', titleText);
        while(header.nextSibling) body.appendChild(header.nextSibling);
        section.appendChild(body);

        toggle.setAttribute('aria-controls', body.id);
        toggle.addEventListener('click', () => {
            setFlightdeckSectionExpanded(
                sectionId,
                section.classList.contains('flightdeck-section--collapsed'),
            );
        });
        setFlightdeckSectionExpanded(sectionId, saved[sectionId] === true, {
            persist: false,
            notify: false,
        });
    });
    document.addEventListener('visibilitychange', () => {
        dispatchFlightdeckRenderLifecycleChange('document-visibility');
    });
}

function isDashboardViewActive(viewId) {
    return document.getElementById(viewId)?.classList.contains('active') === true;
}

function isFlightdeckRendererActive(renderKey) {
    const sectionId = FLIGHTDECK_RENDER_SECTIONS[renderKey];
    const section = sectionId ? document.getElementById(sectionId) : null;
    return Boolean(
        section
        && isDashboardViewActive('view-eeg-flightdeck')
        && !document.hidden
        && !section.classList.contains('flightdeck-section--collapsed')
    );
}

window.initializeFlightdeckSections = initializeFlightdeckSections;
window.setFlightdeckSectionExpanded = setFlightdeckSectionExpanded;
window.isDashboardViewActive = isDashboardViewActive;
window.isFlightdeckRendererActive = isFlightdeckRendererActive;
window.getFlightdeckRenderLifecycle = function() {
    return {
        view_active: isDashboardViewActive('view-eeg-flightdeck'),
        document_visible: !document.hidden,
        sections: Object.fromEntries(Object.entries(FLIGHTDECK_RENDER_SECTIONS).map(([key, sectionId]) => [
            key,
            {
                section_id: sectionId,
                expanded: !document.getElementById(sectionId)?.classList.contains('flightdeck-section--collapsed'),
                renderer_active: isFlightdeckRendererActive(key),
            },
        ])),
    };
};

function appendSidebarSettingsButton(sidebar) {
    const button = document.createElement('button');
    button.className = 'sidebar-settings-button';
    button.type = 'button';
    button.setAttribute('aria-haspopup', 'dialog');
    button.innerHTML = '<span class="sidebar-settings-mark">Aa</span><span>Settings</span>';
    button.addEventListener('click', event => openSettingsOverlay(event.currentTarget));
    sidebar.appendChild(button);
}

function appendSidebarFlightdeckExportButton(sidebar) {
    const button = document.createElement('button');
    button.className = 'sidebar-settings-button sidebar-export-button';
    button.id = 'exportFlightdeckSnapshot';
    button.type = 'button';
    button.title = 'Download the current diagnostic-only EEG Flightdeck state as JSON';
    button.innerHTML = '<span class="sidebar-export-mark" aria-hidden="true">&darr;</span><span>Export 60-s snapshot</span>';
    button.addEventListener('click', () => window.exportFlightdeckDiagnosticSnapshot?.());
    sidebar.appendChild(button);
}

function appendSidebarUtilities(sidebar, { includeFlightdeckExport = false } = {}) {
    const panel = document.createElement('div');
    panel.className = 'sidebar-utility-panel';
    panel.setAttribute('aria-label', 'Sidebar utilities');
    if(includeFlightdeckExport) appendSidebarFlightdeckExportButton(panel);
    appendSidebarSettingsButton(panel);
    sidebar.appendChild(panel);
}

function boardStatusText() {
    if(boardStatusError) return 'Error';
    if(!boardActive && boardConnecting) return 'Connecting…';
    if(!boardActive) return 'Offline';
    return currentBoardSource === 'emulator' ? 'Emulator' : 'Streaming';
}

function renderBoardConnectionStatus() {
    const dot = document.getElementById('dotBoard');
    const val = document.getElementById('valBoard');
    if(dot) {
        dot.classList.toggle('active', boardActive && !boardStatusError);
        dot.classList.toggle('error', boardStatusError);
    }
    if(val) val.textContent = boardStatusText();
}

function setWsUi(text, { connected = false, error = false } = {}) {
    wsStatusText = text;
    wsConnected = connected;
    wsStatusError = error;
    renderWsConnectionStatus();
}

function renderWsConnectionStatus() {
    const dot = document.getElementById('dotWs');
    const val = document.getElementById('valWs');
    if(dot) {
        dot.classList.toggle('active', wsConnected && !wsStatusError);
        dot.classList.toggle('error', wsStatusError);
    }
    if(val) val.textContent = wsStatusText;
}

function appendSidebarEmulatorSwitches(sidebar) {
    const panel = document.createElement('div');
    panel.className = 'sidebar-emulator-panel';
    panel.setAttribute('aria-label', 'Emulator controls');

    let html = '';
    if (sidebar.children.length > 0) {
        html += '<hr class="sidebar-divider">';
    }

    // Source router switch: [ Emulator | Off | Real ]. The middle "Off" is the
    // default concave state; left starts the emulator (turns the group orange);
    // right engages real hardware. Pending activation temporarily locks both
    // source choices while Off remains the safe-release action. See
    // docs/ROUTING_SYSTEM.md for the routing contract.
    html += `
        <div class="sidebar-mode-switch" id="sidebarEegModeSwitch" data-mode="off">
            <div class="sidebar-mode-switch__header">
                <span class="sidebar-mode-switch__heading">EEG</span>
                <small class="sidebar-mode-switch__status" id="sidebarEegEmulatorStatus">Idle</small>
            </div>
            <span class="sidebar-mode-switch__group" role="group" aria-label="EEG source">
                <button type="button" class="mode-btn mode-btn--left mode-btn--convex" data-mode="emulator" onclick="setEegEmulatorSelection('emulator')">Emulator</button>
                <button type="button" class="mode-btn mode-btn--middle mode-btn--concave" data-mode="off" onclick="setEegEmulatorSelection('off')">Off</button>
                <button type="button" class="mode-btn mode-btn--right mode-btn--convex" data-mode="real" onclick="setEegEmulatorSelection('real')">Real</button>
            </span>
        </div>
        <div class="sidebar-mode-switch" id="sidebarVrModeSwitch" data-mode="off">
            <div class="sidebar-mode-switch__header">
                <span class="sidebar-mode-switch__heading">VR</span>
                <small class="sidebar-mode-switch__status" id="sidebarQuestEmulatorStatus">Idle</small>
            </div>
            <span class="sidebar-mode-switch__group" role="group" aria-label="VR source">
                <button type="button" class="mode-btn mode-btn--left mode-btn--convex" data-mode="emulator" onclick="setQuestEmulatorSelection('emulator')">Emulator</button>
                <button type="button" class="mode-btn mode-btn--middle mode-btn--concave" data-mode="off" onclick="setQuestEmulatorSelection('off')">Off</button>
                <button type="button" class="mode-btn mode-btn--right mode-btn--convex" data-mode="real" onclick="setQuestEmulatorSelection('real')">Real</button>
            </span>
        </div>
        <p class="sidebar-emulator-footer" id="sidebarEmulatorFooter" hidden role="status" aria-live="polite"></p>
    `;

    panel.innerHTML = html;
    sidebar.appendChild(panel);
    syncSidebarEmulatorSwitches();
}



function appendSidebarSectionLinks(sidebar, sections, titleText = null) {
    if (sidebar.children.length > 0) {
        const divider = document.createElement('hr');
        divider.className = 'sidebar-divider';
        sidebar.appendChild(divider);
    }

    sections.forEach(sec => {
        const a = document.createElement('a');
        a.className = 'sidebar-link';
        a.href = `#${sec.id}`;
        a.textContent = contentValue(sec.contentKey, sec.title);
        a.addEventListener('click', () => {
            if(document.getElementById(sec.id)?.dataset.flightdeckRenderKey) {
                setFlightdeckSectionExpanded(sec.id, true);
            }
        });
        sidebar.appendChild(a);
    });
}

function appendSidebarDiagnosticLink(sidebar, activeTargetId) {
    const a = document.createElement('a');
    a.id = 'sidebarDiagnosticLink';
    a.className = 'sidebar-diagnostic-link';
    a.href = '#view-diagnostics-testing';
    a.textContent = 'Diagnostic';
    if(activeTargetId === 'view-diagnostics-testing') a.setAttribute('aria-current', 'page');
    a.addEventListener('click', (e) => {
        e.preventDefault();
        switchView('view-diagnostics-testing');
    });
    sidebar.appendChild(a);
}

const pageConsoleDockConfig = {
    'view-eeg-flightdeck': 'logConsole',
    'view-vr-flightdeck': 'vrLogConsole',
    'view-experiments': 'experimentLogConsole',
    'view-analysis': 'analysisLogConsole',
    'view-data-management': 'dataLogConsole',
    'view-diagnostics-testing': 'diagnosticsLogConsole',
    'view-pre-run-validation': 'preRunLogConsole',
};
let activeDockedConsole = null;
const pageConsolePlaceholders = new Map();

function consolePlaceholderFor(consoleEl) {
    if(pageConsolePlaceholders.has(consoleEl.id)) return pageConsolePlaceholders.get(consoleEl.id);
    const placeholder = document.createComment(`page-console:${consoleEl.id}`);
    consoleEl.parentNode?.insertBefore(placeholder, consoleEl);
    pageConsolePlaceholders.set(consoleEl.id, placeholder);
    return placeholder;
}

function returnDockedConsole() {
    if(!activeDockedConsole) return;
    const placeholder = pageConsolePlaceholders.get(activeDockedConsole.id);
    if(placeholder?.parentNode) {
        placeholder.parentNode.insertBefore(activeDockedConsole, placeholder.nextSibling);
    }
    activeDockedConsole = null;
}

function activatePageConsole(targetId) {
    const dock = document.getElementById('pageConsoleDock');
    const slot = document.getElementById('pageConsoleSlot');
    document.querySelectorAll('.view').forEach(view => view.classList.remove('view--console-docked'));
    if(!dock || !slot) return;

    returnDockedConsole();
    const consoleId = pageConsoleDockConfig[targetId];
    const consoleEl = consoleId ? document.getElementById(consoleId) : null;
    if(!consoleEl) {
        dock.hidden = true;
        return;
    }

    consolePlaceholderFor(consoleEl);
    consoleEl.onclick = () => consoleEl.classList.toggle('expanded');
    slot.replaceChildren(consoleEl);
    activeDockedConsole = consoleEl;
    dock.hidden = false;
    document.getElementById(targetId)?.classList.add('view--console-docked');
    consoleEl.scrollTop = consoleEl.scrollHeight;
}

function switchView(targetId) {
    document.querySelectorAll('.nav-tab').forEach(t => t.classList.remove('active'));
    const tab = document.querySelector(`[data-target="${targetId}"]`);
    if(tab) tab.classList.add('active');
    const mobileSelect = document.getElementById('topNavMobileSelect');
    if(mobileSelect) mobileSelect.value = targetId;

    document.querySelectorAll('.view').forEach(v => v.classList.remove('active'));
    const view = document.getElementById(targetId);
    if(view) view.classList.add('active');
    dispatchFlightdeckRenderLifecycleChange('view');
    activatePageConsole(targetId);

    // Build Sidebar
    const sidebar = document.getElementById('sidebar');
    if(sidebar) {
        sidebar.innerHTML = '';

        if(targetId === 'view-experiments') {
            appendSidebarSectionLinks(sidebar, viewsData[targetId] || [], 'Protocol Sections');
            appendSidebarEmulatorSwitches(sidebar);
            appendSidebarUtilities(sidebar);
            appendSidebarDiagnosticLink(sidebar, targetId);
            refreshAliasingSequencePreview();
            setTimeout(refreshSidebarObservers, 0);
            return;
        }

        const sections = viewsData[targetId] || [];
        appendSidebarSectionLinks(sidebar, sections);

        appendSidebarEmulatorSwitches(sidebar);
        appendSidebarUtilities(sidebar, {
            includeFlightdeckExport: targetId === 'view-eeg-flightdeck',
        });
        appendSidebarDiagnosticLink(sidebar, targetId);
    }

    if(targetId === 'view-sequence-inspector') {
        if(typeof refreshAliasingSequenceInspector === 'function') {
            refreshAliasingSequenceInspector({ forceReload: true });
        }
    }
    if(targetId === 'view-data-management') {
        setTimeout(() => {
            // P13: opening this page only READS what is already there. The SD drop zone
            // is scanned (and files attached to Runs) only when the operator presses the Scan button.
            if(typeof refreshDataManagement === 'function') refreshDataManagement();
            if(typeof refreshAnalysisRuns === 'function') refreshAnalysisRuns();
            // P22 (c)/(h): the technical-validation re-record list and the build check are
            // re-read every time this page opens, not only on a full page load. Both are reads.
            if(typeof refreshTvSdRerecord === 'function') refreshTvSdRerecord();
            if(typeof window !== 'undefined' && typeof window.checkServedBuild === 'function') window.checkServedBuild();
        }, 0);
    }
    if(targetId === 'view-diagnostics-testing') {
        setTimeout(() => {
            if(typeof window.refreshDiagnosticsTesting === 'function') window.refreshDiagnosticsTesting();
        }, 0);
    }
    if(targetId === 'view-pre-run-validation') {
        setTimeout(() => {
            if(typeof window.refreshPreRunValidation === 'function') window.refreshPreRunValidation();
            // pm218: the Main readiness card on this page is re-read on every opening.
            if(typeof window.refreshMainReadiness === 'function') window.refreshMainReadiness();
        }, 0);
    }
    // "one button: Arm" --
    // docs/coordination/ARM_SEQUENCE_DESIGN_2026-09-11.md. Arm is now the
    // primary pre-run path; refresh its armed/manifest state on tab entry,
    // same convention as Diagnostic/Pre-run validation above.
    // Arm moved to the Campaign page. Entering it re-reads every piece of
    // server state it shows (purpose, Pre-run complete?, arm, campaign,
    // morning-after).
    if(targetId === 'view-experiments') {
        setTimeout(() => {
            if(window.PreRunSharedState) window.PreRunSharedState.reReadAll();
            else if(typeof window.refreshArmControl === 'function') window.refreshArmControl();
        }, 0);
    }
    setTimeout(() => {
        if(typeof refreshSidebarObservers === 'function') refreshSidebarObservers();
    }, 0);
}


// Scrollspy for sidebar
let sidebarObserver = null;
function refreshSidebarObservers() {
    if(!sidebarObserver) return;
    sidebarObserver.disconnect();
    document.querySelectorAll('.section, [data-sidebar-anchor="true"]').forEach(sec => sidebarObserver.observe(sec));
}

const observer = new IntersectionObserver((entries) => {
    entries.forEach(entry => {
        if(entry.isIntersecting) {
            const id = entry.target.id;
            document.querySelectorAll('.sidebar-link').forEach(link => {
                link.classList.toggle('active', link.getAttribute('href') === `#${id}`);
            });
        }
    });
}, { root: document.getElementById('viewContainer'), rootMargin: '0px 0px -60% 0px', threshold: 0.1 });

sidebarObserver = observer;

// Logging
