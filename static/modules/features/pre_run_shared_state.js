(function preRunSharedStateModule(root) {
    'use strict';

    // (Campaign page, stage B) the state the Pre-run page and the Campaign page
    // share, and which the SERVER holds, so two browsers (or a reload) always
    // show the same thing:
    //   GET /api/pre-run/shared-state purpose + "Pre-run complete?" + arm
    //   POST /api/pre-run/purpose {purpose} set the session purpose
    //   GET /api/pre-run/readiness-signature (inside shared-state)
    //
    // This module decides nothing. The purpose, whether Pre-run is complete,
    // the signature digest/time/signer and the lock while a campaign runs are
    // all the server's words. It never defaults a purpose
    // locally: until the server has answered, purpose is null and every
    // consumer treats that as "not known yet" (no Arm, no Start).
    //
    // It does NOT use /api/acquisition/purpose (the per-attempt scientific
    // purpose); that route is untouched.

    const PURPOSE_LABEL = {
        rehearsal: 'Rehearsal (simulated, no real data)',
        main: 'Main experiment',
        hardware_system_test: 'Hardware system test',
    };
    // pm224: with technical-validation mode off (the shipped default; the server
    // says tv_mode: false) the purpose hardware_system_test is the rig check that
    // Preparation runs, and no technical-validation campaign can start.
    const PREPARATION_LABEL = 'Preparation (rig check)';
    const POLL_MS = 5000;

    let lastArmed;
    const state = { loaded: false, unreachable: false, purposeBody: null, readiness: null, arm: null, tvMode: undefined };

    function el(id) {
        return root.document ? root.document.getElementById(id) : null;
    }

    function purpose() {
        return state.purposeBody && state.purposeBody.purpose ? state.purposeBody.purpose : null;
    }

    // the purposes the current device setup allows, or null when the
    // server did not say (older server / stand-in) then nothing is restricted here.
    function allowedPurposes() {
        const b = state.purposeBody;
        return b && Array.isArray(b.allowed_purposes) ? b.allowed_purposes.slice() : null;
    }

    function setupExplanation() {
        const b = state.purposeBody;
        return b && b.setup_explanation ? String(b.setup_explanation) : '';
    }

    // true only when the server says neither the EEG board nor the
    // headset is connected (both sources null). Absent keys (older server or
    // stand-in) never count as "nothing connected".
    function nothingConnected() {
        const b = state.purposeBody;
        return !!b && 'eeg_source' in b && 'quest_source' in b && b.eeg_source == null && b.quest_source == null;
    }

    // P24: what the server says each device is right now: 'hardware',
    // 'emulator', null (not connected), or undefined when the server did not
    // say (older server / stand-in). Display only; this decides nothing.
    function deviceSources() {
        const b = state.purposeBody;
        return {
            eeg: b && 'eeg_source' in b ? b.eeg_source : undefined,
            quest: b && 'quest_source' in b ? b.quest_source : undefined,
        };
    }

    // pm224: true / false as the server said (tv_mode on /api/pre-run/shared-state),
    // or undefined when it did not say (an older server or a partial stand-in):
    // then every page keeps today's behaviour. Only false hides and relabels.
    function tvMode() {
        return state.tvMode;
    }
    function tvModeOff() {
        return state.tvMode === false;
    }
    function setTvMode(value) {
        const next = typeof value === 'boolean' ? value : undefined;
        const changed = next !== state.tvMode;
        state.tvMode = next;
        const doc = root.document;
        if (doc && doc.documentElement) {
            // CSS hook: [data-tv-only] blocks are hidden while this reads "off".
            const attr = next === false ? 'off' : (next === true ? 'on' : '');
            if (attr) doc.documentElement.setAttribute('data-tv-mode', attr);
            else doc.documentElement.removeAttribute('data-tv-mode');
        }
        if (changed && doc && typeof root.CustomEvent === 'function') {
            doc.dispatchEvent(new root.CustomEvent('tv-mode-changed', { detail: { tvMode: next } }));
        }
    }

    function purposeLabel(p) {
        if (p === 'hardware_system_test' && tvModeOff()) return PREPARATION_LABEL;
        return PURPOSE_LABEL[p] || String(p || '');
    }

    // pm224: the operator-facing words for the purpose hardware_system_test in a
    // longer sentence: "Preparation (rig check)" with TV mode off, else unchanged.
    function hstWords(text) {
        if (!tvModeOff()) return text;
        return String(text == null ? '' : text)
            .replace(/hardware system tests?/gi, PREPARATION_LABEL);
    }

    async function requestJson(url, options) {
        const response = await root.fetch(url, options);
        let data = {};
        try { data = await response.json(); } catch (err) { data = {}; }
        // fix 3: a held (recording) snapshot answer is named on the page.
        if (root.PageSnapshotNotice) root.PageSnapshotNotice.observe(url, data, response);
        return { ok: response.ok, status: response.status, data };
    }

    // ---- gate --------------------------------------------------------

    // true / false, or null when the server has not told us yet (fail closed).
    function gateComplete() {
        // Fail closed: while the last re-read failed, whatever was shown before is stale.
        if (state.unreachable || !state.readiness) return null;
        return state.readiness.complete === true;
    }

    function gateReasonText() {
        if (state.unreachable) {
            return "The page couldn't reach the server, so it cannot tell whether Preparation is complete.";
        }
        const r = state.readiness;
        if (!r) return 'Checking whether Preparation is complete…';
        return r.link_message || 'Preparation not complete — open Preparation';
    }

    // Disable every control that starts something while the server says Pre-run
    // is not complete. A control marked data-requires-prerun="gate-only" is
    // re-enabled here when the server says complete (nothing else disables it);
    // any other marked control is only ever DISABLED here, and its owner
    // re-evaluates itself on the 'pre-run-gate-changed' event, so the gate can
    // never override the owner's own reasons for being disabled.
    let lastComplete;
    function applyGate() {
        if (!root.document) return;
        const complete = gateComplete();
        root.document.querySelectorAll('[data-requires-prerun]').forEach(node => {
            if (complete === true) {
                node.removeAttribute('data-prerun-blocked');
                if (node.dataset.prerunTitle !== undefined) {
                    node.title = node.dataset.prerunTitle;
                    delete node.dataset.prerunTitle;
                }
                // P9: a button the campaign has locked (running, stopping or
                // paused; pre_run_campaign.js) stays disabled.
                if (node.dataset.requiresPrerun === 'gate-only' && !node.dataset.campaignLocked) node.disabled = false;
            } else {
                if (node.dataset.prerunTitle === undefined) node.dataset.prerunTitle = node.title || '';
                node.setAttribute('data-prerun-blocked', 'true');
                node.title = gateReasonText();
                node.disabled = true;
            }
        });
        if (lastComplete !== complete) {
            lastComplete = complete;
            root.document.dispatchEvent(new root.CustomEvent('pre-run-gate-changed', { detail: { complete } }));
        }
    }

    function renderGate() {
        const status = el('runPageGateStatus');
        if (!status) return;
        const link = el('runPageGateLink');
        const signed = el('runPageGateSigned');
        const reason = el('runPageGateReason');
        const r = state.readiness;
        const complete = gateComplete();
        if (link) link.hidden = complete === true;
        if (signed) signed.hidden = complete !== true;
        if (complete === true) {
            status.textContent = 'Preparation complete.';
            const set = (id, text) => { const n = el(id); if (n) n.textContent = text == null ? '' : String(text); };
            set('runPageGateDigest', r.digest);
            set('runPageGateSignedAt', r.signed_at);
            set('runPageGateSignedBy', r.signed_by);
            if (reason) { reason.textContent = ''; reason.hidden = true; }
        } else {
            status.textContent = (r && !state.unreachable) ? 'Preparation is not complete. Start stays disabled.' : gateReasonText();
            if (link) link.textContent = gateReasonText();
            if (reason) {
                const detail = r && r.reason ? String(r.reason) : '';
                reason.textContent = detail;
                reason.hidden = !detail;
            }
        }
    }

    // ---- purpose ------------------------------------------------------------

    function renderPurpose() {
        const body = state.purposeBody;
        const p = purpose();
        const valueNode = el('runPagePurposeValue');
        if (valueNode) valueNode.textContent = p ? purposeLabel(p) : 'Reading from the server…';
        const locked = !!(body && body.locked_by_campaign);
        const lockText = locked
            ? `Locked while a campaign is running or paused (${purposeLabel(body.campaign_purpose || p)}). Stop the campaign to change the purpose.`
            : '';
        ['runPagePurposeLock', 'preRunPurposeLockNote'].forEach(id => {
            const n = el(id);
            if (!n) return;
            n.textContent = lockText;
            n.hidden = !locked;
        });
        const select = el('preRunPurposeSelect');
        const allowed = allowedPurposes();
        // the purpose follows the device setup. A read-only label unless
        // the server says two choices are allowed (real hardware, Main authorised).
        const readOnly = allowed !== null && !(body && body.selectable === true);
        if (select) {
            select.value = p || '';
            select.disabled = locked;
            select.title = locked ? lockText : '';
            select.hidden = readOnly;
            if (allowed !== null) {
                select.querySelectorAll('option').forEach(o => { if (o.value) o.disabled = !allowed.includes(o.value); });
            }
        }
        const label = el('preRunPurposeLabel');
        if (label) {
            label.hidden = !readOnly;
            const labelText = readOnly ? (p ? purposeLabel(p) : setupExplanation()) : '';
            // The page is a no-redraw region (static/modules/core/no_redraw.js):
            // the same text is never re-written, so the polite live region is
            // not re-announced on every poll.
            label.textContent = labelText;
            label.title = readOnly ? setupExplanation() : '';
        }
        const why = el('preRunPurposeWhy');
        if (why) {
            const whyText = readOnly && p ? setupExplanation() : '';
            why.textContent = whyText;
            why.hidden = !whyText;
        }
        if (valueNode && !p && allowed !== null) valueNode.textContent = setupExplanation() || 'No purpose is set.';
        const statusNode = el('preRunChecklistPurposeStatus');
        if (statusNode && p) {
            const shortLabel = purposeLabel(p);
            statusNode.textContent = shortLabel === PREPARATION_LABEL ? shortLabel : shortLabel.replace(/ \(.*\)$/, '');
        }
    }

    function applyPurposeBody(body) {
        const before = purpose();
        state.purposeBody = body && (body.purpose || Array.isArray(body.allowed_purposes)) ? body : state.purposeBody;
        const after = purpose();
        root.__preRunSelectedPurpose = after || undefined;
        renderPurpose();
        if (root.document && after && after !== before) {
            root.document.dispatchEvent(new root.CustomEvent('pre-run-purpose-changed', { detail: { purpose: after, source: 'server' } }));
        }
    }

    // pm218: say when the server's signature state or device sources differ from
    // the last answer, so a view that is only read on events (the Main readiness
    // card) reads again. The first answer is not a change. Announces only.
    const lastSeen = {};
    function announceChange(name, key) {
        if (key === undefined) return;
        const changed = name in lastSeen && lastSeen[name] !== key;
        lastSeen[name] = key;
        if (changed && root.document) root.document.dispatchEvent(new root.CustomEvent(name, { detail: {} }));
    }
    function announceChanges() {
        const r = state.readiness;
        announceChange('pre-run-signature-changed',
            r ? JSON.stringify([r.signature_id, r.signed_at, r.complete, r.reason_code]) : undefined);
        const sources = deviceSources();
        announceChange('pre-run-devices-changed',
            sources.eeg === undefined && sources.quest === undefined ? undefined : JSON.stringify([sources.eeg, sources.quest]));
    }

    // Re-read everything the server holds for both pages. One call.
    async function load() {
        try {
            const result = await requestJson('/api/pre-run/shared-state');
            if (!result.ok) { state.unreachable = true; renderGate(); applyGate(); return null; }
            state.unreachable = false;
            state.loaded = true;
            const data = result.data || {};
            setTvMode(typeof data.tv_mode === 'boolean' ? data.tv_mode
                : (data.purpose && typeof data.purpose.tv_mode === 'boolean' ? data.purpose.tv_mode : undefined));
            state.readiness = data.readiness_signature || null;
            state.arm = data.arm || null;
            applyPurposeBody(data.purpose);
            renderGate();
            applyGate();
            announceChanges();
            // pm406 item 2: display-only card file name prediction (pre_run_card_name.js).
            if (root.PreRunCardName) root.PreRunCardName.render(data.card_file_prediction);
            // Armed on another screen (or by a reload): the Arm section re-reads
            // /api/arm when the server's armed flag differs from what it last saw.
            const armedNow = !!(state.arm && state.arm.armed);
            if (armedNow !== lastArmed) {
                lastArmed = armedNow;
                if (typeof root.refreshArmControl === 'function') root.refreshArmControl();
            }
            return state;
        } catch (err) {
            state.unreachable = true;
            renderGate();
            applyGate();
            return null;
        }
    }

    async function setPurpose(next) {
        let result;
        try {
            result = await requestJson('/api/pre-run/purpose', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ purpose: next }),
            });
        } catch (err) {
            return { ok: false, status: 0, data: {} };
        }
        if (result.ok) applyPurposeBody(result.data);
        await load();
        return result;
    }

    // Before a button that starts something sends its request, make sure the
    // server still holds the purpose this page was showing. If another screen
    // changed it, refuse: the operator must see the new purpose first.
    async function confirmPurposeUnchanged() {
        const shown = purpose();
        const fresh = await load();
        const now = purpose();
        if (!fresh || !now) {
            return { ok: false, message: "The page couldn't read the purpose from the server. Check your connection and try again." };
        }
        if (shown && now !== shown) {
            return { ok: false, message: `The purpose was changed on another screen to ${purposeLabel(now)}. Nothing was sent. Check the purpose, then press the button again.` };
        }
        return { ok: true, purpose: now };
    }

    // WebSocket (re)open, page load: re-read every piece of server state the
    // operator pages show, so a reload or a reconnect never shows stale state.
    async function reReadAll() {
        await load();
        const tasks = [];
        const call = (fn) => { try { const r = fn(); if (r && typeof r.then === 'function') tasks.push(r.catch(() => {})); } catch (err) { /* keep going */ } };
        if (root.PreRunCampaign) call(() => root.PreRunCampaign.refreshStatus());
        if (typeof root.refreshArmControl === 'function') call(() => root.refreshArmControl());
        if (root.PreRunMorningAfter) call(() => root.PreRunMorningAfter.refreshStatus());
        if (typeof root.loadSavedContactResult === 'function') call(() => root.loadSavedContactResult());
        await Promise.all(tasks);
        return state;
    }

    const api = {
        state, purpose, purposeLabel, tvMode, tvModeOff, setTvMode, hstWords, PREPARATION_LABEL, deviceSources, allowedPurposes, setupExplanation, nothingConnected, load, setPurpose, applyGate, renderGate, gateComplete, gateReasonText,
        confirmPurposeUnchanged, reReadAll, applyPurposeBody,
    };
    root.PreRunSharedState = api;
    if (typeof module !== 'undefined' && module.exports) module.exports = api;

    if (root.document) {
        root.document.addEventListener('DOMContentLoaded', () => {
            renderPurpose();
            renderGate();
            applyGate();
            load();
        });
        // Idle-polling gate: only while the tab is visible and the Pre-run or Campaign page is open.
        if (root.VisiblePoll) root.VisiblePoll.start(() => load(), POLL_MS, { views: ['view-experiments','view-pre-run-validation','view-diagnostics-testing'] });
        else if (typeof root.setInterval === 'function') root.setInterval(() => { load(); }, POLL_MS);
    }
})(typeof window !== 'undefined' ? window : globalThis);
