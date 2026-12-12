// One plain-words line, in the Run console and the EEG flight deck, whenever the
// EEG board's radio link locked and the software reset it. The wording comes from the
// server (radio_link.operator_message in /api/board/configuration); on success with no
// message the agreed fallback below is shown. Nothing here starts a physical action.
(function() {
    const RECOVERED_FALLBACK = "The EEG board's radio link stopped returning replies (a known OpenBCI radio defect). "
        + "The software reset the radio and restored the board's settings; recording continues.";
    const FAILED_FALLBACK = "The EEG board's radio link stopped returning replies and the automatic radio reset did not bring it back. "
        + "Set EEG to Off in the side panel. Switch the EEG board off and on again \u2014 the recording on the card is safe. Set EEG back to Real, then use Resume.";

    function renderRadioLinkNotice(status) {
        const link = (status && status.radio_link) || {};
        const outcome = link.outcome || null;
        const shown = outcome === 'recovered' || outcome === 'failed';
        const message = shown
            ? String(link.operator_message || (outcome === 'failed' ? FAILED_FALLBACK : RECOVERED_FALLBACK))
            : '';
        document.querySelectorAll('[data-radio-link-notice]').forEach(el => {
            el.hidden = !shown;
            el.textContent = message;
            el.classList.toggle('radio-link-notice--failed', outcome === 'failed');
            el.setAttribute('role', outcome === 'failed' ? 'alert' : 'status');
        });
    }

    async function refreshRadioLinkNotice() {
        try {
            const response = await fetch('/api/board/configuration');
            if (!response.ok) return null;
            const status = await response.json();
            renderRadioLinkNotice(status);
            return status;
        } catch (error) {
            return null;
        }
    }

    window.renderRadioLinkNotice = renderRadioLinkNotice;
    window.refreshRadioLinkNotice = refreshRadioLinkNotice;
    const start = () => {
        // Idle-polling gate: the line is shown only on the EEG flight deck and the Campaign page
        // (B2), so it is read only while one of them is open and the tab is visible; opening
        // either page reads once at once.
        if (window.VisiblePoll) {
            window.VisiblePoll.start(refreshRadioLinkNotice, 5000, { views: ['view-eeg-flightdeck', 'view-experiments'], immediate: true });
        } else {
            refreshRadioLinkNotice();
            if (typeof window.setInterval === 'function') window.setInterval(refreshRadioLinkNotice, 5000);
        }
    };
    if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', start);
    else start();
})();
