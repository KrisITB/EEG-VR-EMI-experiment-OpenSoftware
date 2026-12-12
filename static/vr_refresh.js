// Versioned browser-side Quest refresh evidence producer.
(function attachQuestRefreshEvidence(root, factory) {
    if (typeof module !== 'undefined' && module.exports) {
        module.exports = factory();
        return;
    }
    root.QuestRefreshEvidence = factory();
})(typeof globalThis !== 'undefined' ? globalThis : this, function createApi() {
    // Reported in the page's register message so the backend can tell a stale
    // cached copy of this script from the current one. Bump on any change.
    const CLIENT_VERSION = 'quest-refresh-evidence.2026-12-04.v6-open-receipt-frame-clock';
    // ``lifecycle`` may be a provider function, re-read at each emit, so the
    // page's scene state is reported as it is then, not as it was at request.
    function readLifecycle(lifecycle) {
        const value = typeof lifecycle === 'function' ? lifecycle() : lifecycle;
        return value || {};
    }

    // pm297 (issue #588) F2: whether the page's retained window is open, from a
    // quest_refresh_state.v1 / quest_refresh_adherence.v1 message. Open while the
    // label is 'active', and also while it is 'failed' inside the window (started,
    // not yet labelled): an in-window failure does not end the window, so the page
    // keeps sending its passive evidence and sends its closing flush and marker
    // only once the label is final (retained_ended_at set).
    function retainedWindowOpen(state) {
        if(!state) return false;
        const status = state.retained_adherence_status;
        if(status === 'active') return true;
        return status === 'failed' && !!state.retained_started_at && !state.retained_ended_at;
    }

    const DEFAULTS = Object.freeze({
        maximumTimestampsPerChunk: 256,
        maximumPendingChunks: 32,
        maximumPendingBytes: 1048576,
        flushIntervalMs: 250,
        changedFinalizeMs: 2100,
        sameRateFinalizeMs: 1600,
        // updateTargetFrameRate is never waited on for longer than this; on
        // the Quest 2 its promise may never settle (the USB setting overrides it).
        requestSettleTimeoutMs: 2000,
    });

    class SerializedEvidenceQueue {
        constructor(send, limits = {}) {
            this.send = send;
            this.limits = { ...DEFAULTS, ...limits };
            this.sequence = 0;
            this.pending = [];
            this.pendingBytes = 0;
            this.diagnostics = [];
        }

        enqueue(payload) {
            const event = { ...payload, evidence_sequence: this.sequence++ };
            const serialized = JSON.stringify(event);
            const bytes = serialized.length;
            if(this.pending.length >= this.limits.maximumPendingChunks || this.pendingBytes + bytes > this.limits.maximumPendingBytes) {
                this.diagnostics.push({ reason: 'browser_evidence_queue_overflow', evidence_sequence: event.evidence_sequence });
                return false;
            }
            this.pending.push({ event, serialized, bytes });
            this.pendingBytes += bytes;
            this.drain();
            return true;
        }

        drain() {
            while(this.pending.length) {
                const item = this.pending[0];
                if(!this.send(item.serialized)) return;
                this.pending.shift();
                this.pendingBytes -= item.bytes;
            }
        }
    }

    class QuestRefreshEvidenceClient {
        constructor(options = {}) {
            this.options = { ...DEFAULTS, ...options };
            this.browserSessionId = null;
            this.connectionGeneration = null;
            this.session = null;
            this.identity = null;
            this.timestamps = [];
            this.flushTimer = null;
            this.finalizeTimer = null;
            this.listenerInstalled = false;
            this.lastCallbackTimestamp = null;
            // v6: lowest (page clock - frame clock) over the pending chunk's frames;
            // frames run on the A-Frame scene clock, not performance.now().
            this.pendingFrameClockOffsetMs = null;
            // v6 start-edge guard: when this page received the open message.
            this.retainedOpenReceivedPageMs = null;
            this.callbackIndex = 0;
            this.pendingCallbackStartIndex = 0;
            this.evidenceWindowIncomplete = false;
            this.queue = new SerializedEvidenceQueue(
                serialized => {
                    const ws = options.getWebSocket ? options.getWebSocket() : null;
                    if(!ws || ws.readyState !== 1) return false;
                    ws.send(serialized);
                    return true;
                },
                this.options,
            );
            this._onFrameRateChange = this._onFrameRateChange.bind(this);
        }

        registerBrowser(payload) {
            this.browserSessionId = payload.browser_session_id;
            this.connectionGeneration = payload.connection_generation;
            this.queue.drain();
        }

        bindSession(session) {
            if(this.session === session && this.listenerInstalled) return;
            if(this.session && this.listenerInstalled && this.session.removeEventListener) {
                this.session.removeEventListener('frameratechange', this._onFrameRateChange);
            }
            this.session = session || null;
            this.listenerInstalled = false;
            if(this.session && this.session.addEventListener) {
                // Listener installation always precedes a Phase 6B request.
                this.session.addEventListener('frameratechange', this._onFrameRateChange);
                this.listenerInstalled = true;
            }
        }

        async handleRequest(command, session, lifecycle = {}) {
            // Close the preceding retained window losslessly before replacing
            // its refresh identity with the upcoming revision.
            if(this.identity) this.flushCallbacks();
            this.bindSession(session);
            this.identity = {
                run_id: command.run_id || null,
                condition_id: command.condition_id || null,
                selection_revision: command.selection_revision,
                refresh_revision: command.refresh_revision,
                request_id: command.request_id,
                browser_session_id: this.browserSessionId,
                requested_target_rate_hz: command.requested_target_rate_hz,
            };
            this.timestamps = [];
            this.callbackIndex = 0;
            this.pendingCallbackStartIndex = 0;
            this.evidenceWindowIncomplete = false;
            // v6: a new identity has no open receipt and no frame offset yet; a missed
            // open message then shows as a missing receipt (the server fails closed).
            this.retainedOpenReceivedPageMs = null;
            this.pendingFrameClockOffsetMs = null;
            const preNominal = this._nominalRate();
            const preObservedAt = performance.now();
            this._startFlushTimer();

            // the page's own request is recorded honestly but never waited on
            // for more than requestSettleTimeoutMs, and nothing below is chained behind
            // its promise. The wait is deliberate: the post-request nominal must be read
            // after the display had time to follow the USB setting, so the request
            // result, nominal, lifecycle and finalize are emitted after AT MOST that
            // long; a boundary is up to ~2 s longer when the promise does not settle. Outcomes:
            // 'fulfilled', 'rejected', 'unsupported', or 'not_settled' (the promise did
            // not settle within requestSettleTimeoutMs); a late settlement is emitted
            // as a further request_result when it arrives.
            const identity = this.identity;
            let outcome = 'unsupported';
            let fulfilledAt = null;
            let latePromise = null;
            if(session && typeof session.updateTargetFrameRate === 'function') {
                const settled = (async () => {
                    try {
                        // Fulfillment means only that the WebXR request promise fulfilled.
                        await session.updateTargetFrameRate(Number(command.requested_target_rate_hz));
                        return { outcome: 'fulfilled', at: new Date().toISOString() };
                    } catch(error) {
                        return { outcome: 'rejected', at: null };
                    }
                })();
                let timer = null;
                const timeout = new Promise(resolve => {
                    timer = setTimeout(() => resolve(null), this.options.requestSettleTimeoutMs);
                });
                const first = await Promise.race([settled, timeout]);
                clearTimeout(timer);
                if(first) {
                    outcome = first.outcome;
                    fulfilledAt = first.at;
                } else {
                    outcome = 'not_settled';
                    latePromise = settled;
                }
            }
            this._emit('quest_refresh_request_result.v1', 'request_result', {
                request_outcome: outcome,
                request_fulfilled_at: fulfilledAt,
                pre_request_nominal_rate_hz: preNominal,
                pre_request_nominal_observed_at: preObservedAt,
                browser_monotonic_timestamp: performance.now(),
                evidence_provenance: 'webxr.updateTargetFrameRate.promise.v1',
            });
            if(latePromise) {
                latePromise.then(late => {
                    this._emit('quest_refresh_request_result.v1', 'request_result', {
                        request_outcome: late.outcome,
                        request_fulfilled_at: late.at,
                        request_result_arrived_late: true,
                        pre_request_nominal_rate_hz: preNominal,
                        pre_request_nominal_observed_at: preObservedAt,
                        browser_monotonic_timestamp: performance.now(),
                        evidence_provenance: 'webxr.updateTargetFrameRate.promise.v1',
                    }, identity);
                });
            }
            this._emitNominal('post_request');
            const current = readLifecycle(lifecycle);
            this._emit('quest_refresh_evidence.v1', 'lifecycle', {
                document_visible: current.document_visible,
                immersive_session_active: current.immersive_session_active,
                xr_callbacks_active: this.callbackIndex > 0,
                scene_visual_state: current.scene_visual_state,
                browser_monotonic_timestamp: performance.now(),
                evidence_provenance: 'browser_document_webxr_scene.v1',
            });
            const delay = command.same_rate ? this.options.sameRateFinalizeMs : this.options.changedFinalizeMs;
            clearTimeout(this.finalizeTimer);
            this.finalizeTimer = setTimeout(() => this.finalizeWindow(lifecycle), delay);
            return outcome;
        }

        recordCallback(timestamp) {
            if(!this.identity || !Number.isFinite(Number(timestamp))) {
                // Nonfinite values are still sent for backend audit when supplied.
                if(this.identity) {
                    this.timestamps.push(timestamp);
                    this.callbackIndex += 1;
                }
                return;
            }
            this.timestamps.push(Number(timestamp));
            this.callbackIndex += 1;
            this.lastCallbackTimestamp = Number(timestamp);
            const frameClockOffset = performance.now() - Number(timestamp);
            if(this.pendingFrameClockOffsetMs === null || frameClockOffset < this.pendingFrameClockOffsetMs) {
                this.pendingFrameClockOffsetMs = frameClockOffset;
            }
            if(this.timestamps.length >= this.options.maximumTimestampsPerChunk) this.flushCallbacks();
        }

        flushCallbacks() {
            if(!this.identity || !this.timestamps.length) return;
            const values = this.timestamps.splice(0, this.options.maximumTimestampsPerChunk);
            const callbackIndexStart = this.pendingCallbackStartIndex;
            this.pendingCallbackStartIndex += values.length;
            const accepted = this._emit('quest_refresh_evidence.v1', 'callback_chunk', {
                callback_timestamps_ms: values,
                callback_index_start: callbackIndexStart,
                callback_index_end: callbackIndexStart + values.length - 1,
                browser_monotonic_timestamp: values[values.length - 1],
                frame_clock_offset_ms: this.pendingFrameClockOffsetMs,
                evidence_provenance: 'webxr_animation_frame_callback.v1',
            });
            this.pendingFrameClockOffsetMs = null;
            if(!accepted) this.evidenceWindowIncomplete = true;
        }

        finalizeWindow(lifecycle = {}) {
            this.flushCallbacks();
            this._emitNominal('window_finalization');
            const current = readLifecycle(lifecycle);
            this._emit('quest_refresh_evidence.v1', 'finalize_window', {
                finalize_window: true,
                document_visible: current.document_visible,
                immersive_session_active: current.immersive_session_active,
                xr_callbacks_active: this.callbackIndex > 1,
                scene_visual_state: current.scene_visual_state,
                browser_evidence_window_incomplete: this.evidenceWindowIncomplete,
                browser_evidence_loss_diagnostics: [...this.queue.diagnostics],
                browser_monotonic_timestamp: performance.now(),
                evidence_provenance: 'browser_refresh_window_finalization.v1',
            });
            clearInterval(this.flushTimer);
            this.flushTimer = null;
        }

        // v6 start-edge guard: stamp the page's receipt of the open message.
        markRetainedWindowOpened() {
            this.retainedOpenReceivedPageMs = performance.now();
        }

        retainedEvidence(lifecycle = {}) {
            const now = performance.now();
            this._emit('quest_refresh_evidence.v1', 'retained_passive', {
                retained_open_received_page_ms: this.retainedOpenReceivedPageMs,
                ...readLifecycle(lifecycle),
                observed_nominal_rate_hz: this._nominalRate(),
                callback_stopped: this.lastCallbackTimestamp === null || (now - this.lastCallbackTimestamp) > 1000,
                browser_monotonic_timestamp: now,
                evidence_provenance: 'browser_retained_passive.v1',
            });
        }

        closeRetainedWindow() {
            // R-05: the closing flush of a retained window, then an explicit
            // marker. The backend judges late evidence for a finished window
            // only up to this marker; frames after it are diagnostics only.
            if(!this.identity) return false;
            this.flushCallbacks();
            return this._emit('quest_refresh_evidence.v1', 'retained_window_closed', {
                browser_monotonic_timestamp: performance.now(),
                evidence_provenance: 'browser_retained_window_closed.v1',
            });
        }

        _onFrameRateChange() {
            this._emit('quest_refresh_evidence.v1', 'frameratechange', {
                observed_nominal_rate_hz: this._nominalRate(),
                // where the event fell in the frame stream, on the frames'
                // own clock (the A-Frame scene clock, which is not performance.now)
                // the last frame recorded before the event fired (null if none yet).
                last_callback_timestamp_ms: this.lastCallbackTimestamp,
                callback_index_at_event: this.callbackIndex,
                browser_monotonic_timestamp: performance.now(),
                evidence_provenance: 'webxr.frameratechange.v1',
            });
        }

        _emitNominal(stage) {
            this._emit('quest_refresh_evidence.v1', 'nominal_observation', {
                observed_nominal_rate_hz: this._nominalRate(),
                nominal_rate_observed_at: performance.now(),
                observation_stage: stage,
                browser_monotonic_timestamp: performance.now(),
                evidence_provenance: 'webxr.XRSession.frameRate.v1',
            });
        }

        _nominalRate() {
            const value = this.session ? Number(this.session.frameRate) : NaN;
            return Number.isFinite(value) && value > 0 ? value : null;
        }

        _startFlushTimer() {
            clearInterval(this.flushTimer);
            this.flushTimer = setInterval(() => this.flushCallbacks(), this.options.flushIntervalMs);
        }

        _emit(type, evidenceType, fields, identity = this.identity) {
            if(!identity) return false;
            return this.queue.enqueue({
                type,
                schema_version: type,
                evidence_type: evidenceType,
                ...identity,
                ...fields,
            });
        }
    }

    return { CLIENT_VERSION, DEFAULTS, QuestRefreshEvidenceClient, SerializedEvidenceQueue, retainedWindowOpen };
});
