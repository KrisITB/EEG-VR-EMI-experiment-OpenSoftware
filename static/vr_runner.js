// One-shot and backend-commanded stimulus runner.

(function attachVrRunner(root, factory) {
    if (typeof module !== 'undefined' && module.exports) {
        module.exports = factory(require('./vr_sequence.js'));
        return;
    }
    root.VrStimulusRunner = factory(root.VrStimulusSequence);
})(typeof globalThis !== 'undefined' ? globalThis : this, function createVrRunnerApi(sequenceApi) {
    const { buildStimulusSequence } = sequenceApi;

    class OneShotStimulusRunner {
        constructor(config = (typeof window !== 'undefined' ? window.stimulusConfig : {})) {
            this.config = config || {};
            this.started = false;
            this.completed = false;
            this.colorIndex = 0;
            this.lastChangeTime = null;
            this.currentConditionOpen = false;
            this.fetch = (typeof global !== 'undefined' && global.fetch) ? global.fetch.bind(global) :
                         (typeof window !== 'undefined' ? window.fetch.bind(window) : null);
        }

        start(session, onStateChange, onTelemetry) {
            if (this.started) return;
            this.started = true;
            this._showCurrent(session, onStateChange, onTelemetry);
        }

        tick(time, session, onStateChange, onTelemetry) {
            if (this.config.mode === 'sandbox') {
                if (!this.started) {
                    this.start(session, onStateChange, onTelemetry);
                }
                return;
            }
            if (this._isProtocolMode() && this.config.control === 'backend') {
                return;
            }
            if (this.completed) return;
            if (!this.started) {
                this.start(session, onStateChange, onTelemetry);
                this.lastChangeTime = time;
                return;
            }

            const elapsed = time - this.lastChangeTime;
            const durationS = this._currentCondition().duration_s || this.config.durationS;
            if (elapsed < durationS * 1000) return;

            this._postConditionEnd();
            this.colorIndex += 1;
            this.lastChangeTime = time;
            if (this.colorIndex >= this._sequence().length) {
                this._complete(onStateChange, onTelemetry);
                return;
            }
            this._showCurrent(session, onStateChange, onTelemetry);
        }

        applyProtocolCommand(command, session, onStateChange, onTelemetry, onAck) {
            if (!this._isProtocolMode()) return null;
            const condition = command.condition || command.block || {};
            const sequenceIndex = Number.isFinite(Number(command.sequence_index))
                ? Number(command.sequence_index)
                : Number(condition.index || 0);
            this.colorIndex = sequenceIndex;
            if (command.sequence && Array.isArray(command.sequence)) {
                this.config.sequence = command.sequence;
            }
            const state = (condition.visual_state || 'BLACK').toUpperCase();
            const rate = Number(condition.rate_hz || this.config.rate || 90);
            this.started = true;
            this.completed = false;
            this.lastChangeTime = null;
            if (command.refresh_managed !== true) this._setRate(session, rate);
            if (onStateChange) onStateChange(state);
            if (onTelemetry) onTelemetry(rate, state);
            const ack = {
                type: 'protocol_visual_applied.v1',
                ack_semantics: 'visual_state_applied_only',
                run_id: command.run_id || this.config.sessionId,
                session_id: command.session_id || this.config.sessionId,
                hypothesis_name: command.hypothesis_name || this.config.hypothesisName,
                condition_id: command.condition_id || condition.condition_id,
                sequence_index: sequenceIndex,
                visual_state: state,
                rate_hz: rate,
                refresh_revision: command.refresh_revision || null,
                verification_status: command.verification_status || null,
            };
            if (onAck) onAck(ack);
            return ack;
        }

        _setRate(session, explicitRate = null) {
            const condition = this._currentCondition();
            const rate = explicitRate || condition.rate_hz || this.config.rate;
            if (session && session.updateTargetFrameRate) {
                try {
                    session.updateTargetFrameRate(rate);
                } catch(e) {
                    console.warn('Could not update target frame rate', e);
                }
            }
        }

        _showCurrent(session, onStateChange, onTelemetry) {
            const condition = this._currentCondition();
            const state = condition.visual_state || 'BLACK';
            const rate = condition.rate_hz || this.config.rate;
            this._setRate(session);
            if (this._isProtocolMode() && !this.startedProtocolMarker) {
                this.startedProtocolMarker = true;
                this._postProtocolMarker('PROTOCOL_START', {});
            }
            if (onStateChange) onStateChange(state);
            if (onTelemetry) onTelemetry(rate, state);
            this._postConditionStart();
        }

        _complete(onStateChange, onTelemetry) {
            if (this.completed) return;
            this.completed = true;
            this._postConditionEnd();
            if (onStateChange) onStateChange('BLACK');
            if (onTelemetry) onTelemetry(this.config.rate, 'COMPLETE');
            if (this._isProtocolMode()) {
                this._postProtocolMarker('PROTOCOL_STOP', { status: 'complete' });
            }
        }

        _sequence() {
            if (this.config.sequence && this.config.sequence.length) return this.config.sequence;
            return buildStimulusSequence({
                hypothesisName: this.config.hypothesisName,
                colors: this.config.colors,
                rates: this.config.rates || [this.config.rate],
                durationS: this.config.durationS,
                seed: this.config.prngSeed,
            });
        }

        _currentCondition() {
            const colors = this.config.colors || ['BLACK'];
            return this._sequence()[this.colorIndex] || {
                index: this.colorIndex,
                condition_id: `${this.config.hypothesisName || 'protocol'}-${String(this.colorIndex + 1).padStart(3, '0')}`,
                visual_state: colors[this.colorIndex] || 'BLACK',
                rate_hz: this.config.rate,
                duration_s: this.config.durationS,
            };
        }

        _isProtocolMode() {
            return this.config.mode === 'protocol' || Boolean(this.config.hypothesisName);
        }

        _postConditionStart() {
            if (!this._isProtocolMode() || this.currentConditionOpen) return;
            this.currentConditionOpen = true;
            this._postProtocolMarker('CONDITION_START', {
                sequence_index: this.colorIndex,
                condition: this._currentCondition(),
            });
        }

        _postConditionEnd() {
            if (!this._isProtocolMode() || !this.currentConditionOpen) return;
            this._postProtocolMarker('CONDITION_END', {
                sequence_index: this.colorIndex,
                condition: this._currentCondition(),
            });
            this.currentConditionOpen = false;
        }

        _postProtocolMarker(markerType, extraPayload) {
            if (!this.fetch) return;
            const payload = {
                hypothesis_name: this.config.hypothesisName,
                run_id: this.config.sessionId,
                session_id: this.config.sessionId,
                prng_seed: this.config.prngSeed || null,
                prng_algorithm: this.config.prngAlgorithm || null,
                sequence: this._sequence(),
                ...extraPayload,
            };
            const marker = `${markerType}:${JSON.stringify(payload)}`;
            this.fetch('/api/marker', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({
                    session_id: this.config.sessionId,
                    marker,
                }),
            }).catch(err => console.error(`${markerType} marker fetch failed:`, err));
        }
    }

    // G6: after a backend-commanded hide of the evidence panel, the page
    // acknowledges on the same visual-ACK path, reporting the panel's own
    // visible state as the page reads it (never assumed). Only a hide that
    // names an ack_condition_id is acknowledged. ``details`` carries the page
    // clock at the hide and how many frames were rendered after it (vr review V2).
    function evidenceOverlayHiddenAck(message, overlayVisible, sessionId, details = {}) {
        if (!message || message.visible !== false || !message.ack_condition_id) return null;
        return {
            type: 'protocol_visual_applied.v1',
            ack_semantics: 'evidence_overlay_hidden',
            run_id: message.run_id || sessionId,
            session_id: message.session_id || sessionId,
            condition_id: message.ack_condition_id,
            protocol_condition_id: message.condition_id || null,
            sequence_index: Number.isFinite(Number(message.sequence_index)) ? Number(message.sequence_index) : null,
            visual_state: 'WHITE',
            evidence_overlay_visible: overlayVisible === true,
            hidden_applied_page_ms: Number.isFinite(details.hiddenAppliedPageMs) ? details.hiddenAppliedPageMs : null,
            frames_rendered_after_hide: Number.isFinite(details.framesRenderedAfterHide) ? details.framesRenderedAfterHide : null,
            page_monotonic_timestamp: (typeof performance !== 'undefined' && performance.now) ? performance.now() : null,
        };
    }

    // vr review V2: callbacks run on the scene's own frame loop (A-Frame tick,
    // driven by the XR session's frames in immersive mode), never on window
    // requestAnimationFrame. A waiter for N frames runs on the (N+1)th tick
    // after it was added, so N frames have been rendered since.
    class SceneFrameWaiters {
        constructor() { this.waiters = []; }
        add(framesToRender, callback) {
            this.waiters.push({ remaining: Math.max(1, Number(framesToRender) || 1) + 1, callback });
        }
        tick(time) {
            const due = [];
            this.waiters = this.waiters.filter((waiter) => {
                waiter.remaining -= 1;
                if (waiter.remaining <= 0) { due.push(waiter); return false; }
                return true;
            });
            due.forEach((waiter) => {
                try { waiter.callback(time); } catch (e) { console.warn('frame waiter failed', e); }
            });
        }
    }

    return { OneShotStimulusRunner, evidenceOverlayHiddenAck, SceneFrameWaiters };
});
