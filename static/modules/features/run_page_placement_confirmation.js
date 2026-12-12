(function runPagePlacementConfirmationModule(root) {
    'use strict';

    // on the Campaign page a technical test (Purpose: Hardware system test)
    // needs one signed confirmation that the headset is at least 2 m from the
    // phantom and not facing it (D-152). GET/POST /api/headset-placement/confirmation.
    // The block is built into the page ONLY while the server says
    // `applicable: true`; for Main and every other context nothing exists in
    // the DOM. The statement text always comes from the server.
    const ROUTE = '/api/headset-placement/confirmation';
    const MOUNT_ID = 'runPagePlacementMount';
    const BLOCK_ID = 'runPagePlacementConfirmation';
    const START_BUTTON_ID = 'preRunGoToStart';
    const POLL_MS = 10000;
    const el = id => root.document.getElementById(id);

    let view = null;          // last GET body
    let renderedKey = null;
    let inFlight = false;
    let pending = false;
    let message = '';         // result of the last confirm press
    let posting = false;      // a confirm POST is pending: ignore re-entry
    let purposeGuard = null;  // last purpose announced by the page; non-technical hides the block
    let poll = null;          // VisiblePoll handle (idle-polling gate)

    // Idle-polling gate: a refresh that the page triggers by itself (an event
    // from another panel, a queued re-read) asks the server only while the poll
    // could run: tab visible, the Campaign page open and (B1b) the purpose is
    // the technical test the block exists for. Under Main or any other purpose
    // the server always answers `applicable: false`, so nothing is asked.
    // Otherwise it is skipped; VisiblePoll makes ONE immediate read when the
    // poll becomes active again.
    function mayFetch() {
        if (poll) return poll.isActive();
        return !(root.document && root.document.hidden) && isTechnicalPurpose();
    }
    function refreshIfActive() { return mayFetch() ? refresh() : Promise.resolve(view); }

    function whenText(iso) {
        if (!iso) return 'time not recorded';
        const d = new Date(iso);
        return Number.isNaN(d.getTime()) ? String(iso) : d.toLocaleString();
    }

    // The purpose this page holds: the last one announced, else the server's
    // purpose already read by the shared state (pre_run_shared_state.js). Not
    // known yet counts as technical, so the first read is never lost.
    function currentPurpose() { return purposeGuard || root.__preRunSelectedPurpose || null; }
    function isTechnicalPurpose() { const p = currentPurpose(); return p === null || p === 'hardware_system_test'; }
    function isApplicable(v) { return !!(v && v.applicable === true && v.statement) && isTechnicalPurpose(); }
    // Same paused set as the campaign panel (pre_run_campaign.js isPausedState).
    function isPaused(v) { return !!v && /paused|interrupted|restart_recovery/.test(String(v.campaign_state || '')); }
    function isRunning(v) { return !!v && (v.campaign_state === 'running' || v.campaign_state === 'stopping'); }

    // Start a NEW collection is locked only for a technical test that is not
    // running or paused and has no unused confirmation.
    function startLockedText(v) {
        if (!isApplicable(v) || isRunning(v) || isPaused(v) || v.confirmed_for_next_start === true) return '';
        return 'Confirm the headset placement first (the red statement above): enter your name and press "Confirm and record". Each new collection needs a fresh confirmation.';
    }

    function statusText(v) {
        if (isRunning(v)) return 'A campaign is running. Pause it to confirm for the next Resume.';
        // P9: a paused campaign continues only through Re-arm and resume, so
        // "Start a NEW collection" is never offered for it.
        const next = isPaused(v) ? 'Resume' : 'Start a NEW collection';
        const last = v.last_confirmation;
        if (v.confirmed_for_next_start === true && last) {
            return `Confirmed by ${last.confirmed_by} at ${whenText(last.confirmed_at)}. `
                + `It will be used up by the next ${next}; you will be asked again after that.`;
        }
        const when = last ? ` The last confirmation (${last.confirmed_by}, ${whenText(last.confirmed_at)}) has been used.` : '';
        return `Not confirmed yet. ${next} is locked until you confirm.${when}`;
    }

    function build(v) {
        const doc = root.document;
        const section = doc.createElement('section');
        section.id = BLOCK_ID;
        section.className = 'section run-page-placement';
        section.setAttribute('aria-labelledby', 'runPagePlacementTitle');

        const title = doc.createElement('h3');
        title.id = 'runPagePlacementTitle';
        title.className = 'run-page-step-title';
        title.textContent = 'Headset placement (technical test)';
        section.appendChild(title);

        const statement = doc.createElement('p');
        statement.id = 'runPagePlacementStatement';
        statement.className = 'run-page-placement-statement';
        statement.textContent = v.statement;
        section.appendChild(statement);

        const form = doc.createElement('form');
        form.id = 'runPagePlacementForm';
        const label = doc.createElement('label');
        label.setAttribute('for', 'runPagePlacementName');
        label.textContent = 'Your name (experimenter) ';
        const input = doc.createElement('input');
        input.type = 'text';
        input.id = 'runPagePlacementName';
        input.autocomplete = 'name';
        input.maxLength = 200;
        input.setAttribute('aria-describedby', 'runPagePlacementStatement runPagePlacementStatus');
        label.appendChild(input);
        const button = doc.createElement('button');
        button.type = 'submit';
        button.id = 'runPagePlacementConfirm';
        button.className = 'btn btn--secondary';
        button.textContent = 'Confirm and record';
        form.appendChild(label);
        form.appendChild(button);
        form.addEventListener('submit', submit);
        section.appendChild(form);

        const status = doc.createElement('p');
        status.id = 'runPagePlacementStatus';
        status.className = 'run-page-placement-status';
        status.setAttribute('role', 'status');
        status.setAttribute('aria-live', 'polite');
        section.appendChild(status);
        return section;
    }

    function applyStartGate() {
        const btn = el(START_BUTTON_ID);
        if (!btn) return;
        const locked = startLockedText(view);
        if (locked) {
            btn.setAttribute('aria-disabled', 'true');
            btn.dataset.placementLocked = 'true';
            btn.title = locked;
        } else if (btn.dataset.placementLocked) {
            btn.removeAttribute('aria-disabled');
            delete btn.dataset.placementLocked;
            btn.removeAttribute('title');
        }
    }

    function render() {
        const mount = el(MOUNT_ID);
        if (!mount) return;
        if (!isApplicable(view)) {
            if (mount.firstChild) mount.replaceChildren();
            renderedKey = null;
            applyStartGate();
            return;
        }
        let block = el(BLOCK_ID);
        if (!block) { block = build(view); mount.replaceChildren(block); }
        const key = JSON.stringify([view.statement, view.campaign_state, view.confirmed_for_next_start,
            view.last_confirmation && view.last_confirmation.confirmation_id]);
        const status = el('runPagePlacementStatus');
        const text = message || statusText(view);
        if (status && status.textContent !== text) status.textContent = text;
        const running = isRunning(view);
        el('runPagePlacementConfirm').disabled = running || posting;
        el('runPagePlacementName').disabled = running;
        block.dataset.confirmed = view.confirmed_for_next_start === true ? 'true' : 'false';
        renderedKey = key;
        applyStartGate();
    }

    async function refresh() {
        if (inFlight) { pending = true; return view; }
        inFlight = true;
        try {
            const res = await root.fetch(ROUTE);
            if (res.ok) {
                const next = await res.json();
                const changed = JSON.stringify(next) !== JSON.stringify(view);
                view = next;
                if (changed) message = '';
                render();
            }
        } catch (err) { /* keep what is shown; a non-technical purpose still hides the block */ render(); }
        finally {
            inFlight = false;
            if (pending) { pending = false; refreshIfActive(); }
        }
        return view;
    }

    async function submit(event) {
        if (event) event.preventDefault();
        if (posting) return;
        const input = el('runPagePlacementName');
        const status = el('runPagePlacementStatus');
        const name = input ? input.value.trim() : '';
        if (!name) {
            message = 'Enter your name, then press "Confirm and record".';
            if (status) status.textContent = message;
            if (input) input.focus();
            return;
        }
        message = 'Recording…';
        if (status) status.textContent = message;
        posting = true;
        const confirmBtn = el('runPagePlacementConfirm');
        if (confirmBtn) confirmBtn.disabled = true;
        try {
            const res = await root.fetch(ROUTE, {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ name }),
            });
            const data = await res.json().catch(() => ({}));
            if (!res.ok) {
                message = `Not recorded: ${data.error || 'the server refused the confirmation.'}`;
                if (status) status.textContent = message;
                return;
            }
            // recorded:false means the existing pending confirmation was kept;
            // the refresh below shows its 'Confirmed by <name> at <time>' text.
            message = '';
        } catch (err) {
            message = 'Not recorded: could not reach the server.';
            if (status) status.textContent = message;
            return;
        } finally {
            posting = false;
            const b = el('runPagePlacementConfirm');
            if (b) b.disabled = isRunning(view);
        }
        await refresh();
    }

    function onStartClick(event) {
        const locked = startLockedText(view);
        if (!locked) return;
        event.preventDefault();
        event.stopImmediatePropagation();
        const msg = el('preRunCampaignMessage');
        if (msg) msg.textContent = locked;
        el('runPagePlacementName')?.focus();
        refresh();
    }

    const api = { refresh, refreshIfActive, submit, startLockedText, statusText, __view: () => view };
    root.RunPagePlacementConfirmation = api;
    if (root.document) {
        root.document.addEventListener('DOMContentLoaded', () => {
            // Capture phase, so a locked Start never reaches the Start handler.
            el(START_BUTTON_ID)?.addEventListener('click', onStartClick, true);
            // Idle-polling gate: only while visible, the Campaign page is open and
            // (B1b) the purpose is the technical test. `immediate` makes the one
            // first read when that already holds.
            if (root.VisiblePoll) {
                poll = root.VisiblePoll.start(refresh, POLL_MS, { views: ['view-experiments'], panel: isTechnicalPurpose, immediate: true });
            } else {
                refreshIfActive();
                if (typeof root.setInterval === 'function') root.setInterval(refreshIfActive, POLL_MS);
            }
        });
        // A campaign answer that lands after the tab was hidden (or while
        // another page is open) must not start a request of its own.
        root.document.addEventListener('campaign-status-updated', refreshIfActive);
        root.document.addEventListener('pre-run-purpose-changed', event => {
            const wasTechnical = isTechnicalPurpose();
            const p = event && event.detail && event.detail.purpose;
            if (typeof p === 'string' && p) purposeGuard = p;
            render(); // a non-technical purpose removes the block at once
            // B1b: entering or leaving the technical purpose starts or stops the
            // poll (entering = one immediate read); staying in it re-reads once.
            if (poll && wasTechnical !== isTechnicalPurpose()) poll.recheck();
            else refreshIfActive();
        });
        root.document.addEventListener('pre-run-gate-changed', refreshIfActive);
    }
})(typeof window !== 'undefined' ? window : globalThis);
