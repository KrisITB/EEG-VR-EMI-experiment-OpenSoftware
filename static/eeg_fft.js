(function(root, factory) {
    if (typeof module !== 'undefined' && module.exports) {
        module.exports = factory();
    } else {
        root.EegFft = factory();
    }
})(typeof self !== 'undefined' ? self : this, function() {
    function aliasFrequencyHz(frequencyHz, sampleRateHz) {
        const frequency = Math.abs(Number(frequencyHz));
        const sampleRate = Number(sampleRateHz);
        if(!Number.isFinite(frequency) || !Number.isFinite(sampleRate) || sampleRate <= 0) return null;
        let folded = frequency % sampleRate;
        const nyquist = sampleRate / 2;
        if(folded > nyquist) folded = sampleRate - folded;
        return Math.abs(folded) < 1e-9 ? 0 : folded;
    }

    // Refresh H1 contrast on the Campaign page (display only). The running
    // condition is drawn in red and ONE contrast condition in green. The
    // contrast is a collision-safe control for the running condition, read
    // from the frozen control registry the backend serves
    // (GET /api/run-page/refresh-h1-controls, built by
    // eeg.analysis.components.build_component_registry); nothing here holds a
    // copy of that table. Among the safe controls the previous condition in
    // the block is preferred (a block is one row of four conditions; the first
    // condition of a block takes the last condition of the same block);
    // otherwise the first safe control in registry order.
    const REFRESH_CONDITIONS_PER_BLOCK = 4;

    function finiteRates(value) {
        if(!Array.isArray(value) || !value.length) return null;
        const rates = value.map(Number);
        return rates.every(rate => Number.isFinite(rate) && rate > 0) ? rates : null;
    }

    // the running Run's own planned sequence first; the Main allocation
    // sequence only when the running Run did not send one.
    function runRefreshSequence(activeRun, fallbackSequence) {
        const config = activeRun && typeof activeRun === 'object' && activeRun.config && typeof activeRun.config === 'object'
            ? activeRun.config
            : {};
        const own = finiteRates(config.presentation_order_rates)
            || finiteRates(config.aliasing_sequence && config.aliasing_sequence.sequence);
        if(own) return { sequence: own, source: 'running_run' };
        const main = finiteRates(fallbackSequence);
        if(main) return { sequence: main, source: 'main_allocation' };
        return { sequence: [], source: 'none' };
    }

    function registryCondition(controls, rateHz) {
        const rows = controls && Array.isArray(controls.conditions) ? controls.conditions : null;
        if(!rows) return null;
        return rows.find(row => Number(row.condition_hz) === Number(rateHz)) || null;
    }

    // Where the Refresh H1 card folds a condition: the served registry's folded
    // value (declared display rate) and nothing else. When there is none the
    // card says so; it never folds the nominal condition label instead.
    function servedRefreshFold({ controls, rateHz, sampleRateHz } = {}) {
        if(!controls || !Array.isArray(controls.conditions)) return { status: 'fold_unavailable' };
        if(Number(controls.wireless_sample_rate_hz) !== Number(sampleRateHz)) return { status: 'rate_mismatch' };
        const foldHz = registryCondition(controls, rateHz)?.wireless_alias_hz;
        if(!Number.isFinite(foldHz)) return { status: 'not_listed' };
        return { status: 'ok', foldHz };
    }

    // The emulator's display tones where its status reply says they are, on the
    // live (wireless) or SD sample rate. Empty when the reply has no folded
    // value for this rate.
    function servedEmulatorFolds(components, sampleRateHz) {
        const sampleRate = Number(sampleRateHz);
        return (Array.isArray(components) ? components : []).map(component => {
            let foldHz = null;
            if(component?.wireless_sample_rate_hz === sampleRate) foldHz = component.wireless_alias_hz;
            else if(component?.sd_sample_rate_hz === sampleRate) foldHz = component.sd_alias_hz;
            return { harmonic: component?.harmonic_order, physicalHz: component?.physical_frequency_hz, foldHz };
        }).filter(row => Number.isFinite(row.foldHz) && Number.isFinite(row.physicalHz));
    }

    function refreshContrastCondition({ sequence, currentIndex, currentRateHz, controls } = {}) {
        const current = Number(currentRateHz);
        const rates = finiteRates(sequence);
        if(!rates) return { status: 'no_sequence', currentRateHz: current };
        if(currentIndex === null || currentIndex === undefined || currentIndex === '') return { status: 'no_index', currentRateHz: current };
        const index = Number(currentIndex);
        if(!Number.isInteger(index) || index < 0 || index >= rates.length) return { status: 'no_index', currentRateHz: current };
        if(rates[index] !== current) {
            return { status: 'mismatch', currentRateHz: current, index, plannedRateHz: rates[index] };
        }
        const entry = registryCondition(controls, current);
        if(!entry || !Array.isArray(entry.final_control_conditions_hz)) {
            return { status: 'no_registry', currentRateHz: current, index };
        }
        const safe = entry.final_control_conditions_hz.map(Number).filter(rate => Number.isFinite(rate) && rate !== current);
        if(!safe.length) return { status: 'none_safe', currentRateHz: current, index };
        const blockStart = index - (index % REFRESH_CONDITIONS_PER_BLOCK);
        const blockEnd = Math.min(blockStart + REFRESH_CONDITIONS_PER_BLOCK, rates.length) - 1;
        const previousIndex = index === blockStart ? blockEnd : index - 1;
        const previousRateHz = previousIndex !== index ? rates[previousIndex] : null;
        let rateHz;
        let rule;
        let contrastIndex = null;
        if(previousRateHz !== null && safe.includes(previousRateHz)) {
            rateHz = previousRateHz;
            contrastIndex = previousIndex;
            rule = index === blockStart ? 'last_in_block' : 'previous_in_block';
        } else {
            rateHz = safe[0];
            rule = 'first_safe_control';
        }
        const contrastEntry = registryCondition(controls, rateHz);
        return {
            status: 'ok',
            currentRateHz: current,
            index,
            rateHz,
            rule,
            previousRateHz,
            ...(contrastIndex !== null ? { contrastIndex } : {}),
            currentFoldHz: Number(entry.wireless_alias_hz),
            contrastFoldHz: contrastEntry ? Number(contrastEntry.wireless_alias_hz) : null,
        };
    }

    function hzLabel(value) {
        const numeric = Number(value);
        if(!Number.isFinite(numeric)) return '--';
        return Math.abs(numeric - Math.round(numeric)) < 0.05 ? String(Math.round(numeric)) : numeric.toFixed(1);
    }

    // The plain-words legend under the Refresh H1 card.
    function refreshContrastLegendText(result, { sequenceSource = 'running_run' } = {}) {
        const status = result && result.status;
        if(status === 'waiting') return 'Contrast: shown once a refresh condition is running.';
        if(status === 'waiting_samples') return 'Contrast: not shown yet. Waiting for the live signal to fill its window.';
        if(status === 'above_nyquist') return 'Contrast: not shown. The running refresh rate is above what the live EEG rate can show.';
        if(status === 'no_channels') return 'Contrast: not shown. No live channel is usable right now.';
        if(status === 'no_sequence') return 'Contrast: not shown. No planned sequence is available for the running Run.';
        if(status === 'no_index') return 'Contrast: not shown. The running condition has no position in the planned sequence yet.';
        if(status === 'mismatch') {
            return `Contrast: not shown: the planned sequence does not match the running condition (condition ${result.index + 1} is planned at ${hzLabel(result.plannedRateHz)} Hz; ${hzLabel(result.currentRateHz)} Hz is running).`;
        }
        if(status === 'no_registry') return 'Contrast: not shown. The list of safe contrasts has not loaded yet.';
        if(status === 'none_safe') return `Contrast: not shown. No other condition is a safe contrast for ${hzLabel(result.currentRateHz)} Hz.`;
        if(status === 'rate_mismatch') return 'Contrast: not shown, and no red trace. The live display is not at the 125 Hz wireless rate the server\'s folded frequencies are for.';
        if(status === 'fold_unavailable') return 'Contrast: not shown, and no red trace. The folded frequencies have not loaded from the server; the page keeps asking. The nominal rate is not used instead.';
        if(status === 'not_listed') return 'Contrast: not shown, and no red trace. The server\'s list has no folded frequency for the running rate. The nominal rate is not used instead.';
        if(status !== 'ok') return 'Contrast: not shown.';
        const why = result.rule === 'previous_in_block'
            ? 'the previous condition in this block'
            : result.rule === 'last_in_block'
                ? 'the last condition of this block (the running condition is the first in its block)'
                : `the previous condition in this block, ${hzLabel(result.previousRateHz)} Hz, is not a safe contrast for ${hzLabel(result.currentRateHz)} Hz, so the first safe contrast is used`;
        const source = sequenceSource === 'main_allocation'
            ? ' Block order taken from the Main allocation, because this Run did not send its own sequence.'
            : '';
        return `Current ${hzLabel(result.currentRateHz)} Hz -> ${hzLabel(result.currentFoldHz)} Hz (red); `
            + `contrast ${hzLabel(result.rateHz)} Hz -> ${hzLabel(result.contrastFoldHz)} Hz (green, dashed): ${why}. `
            + 'The contrast is a condition the study\'s frozen control list marks as safe for the running one. '
            + `The green trace is the same live window folded at the contrast frequency; it is not a recording of the ${hzLabel(result.rateHz)} Hz condition.`
            + source;
    }

    // P9 (j): the short caption under the Refresh H1 card. The full
    // explanation (refreshContrastLegendText) is behind the (i) next to it and
    // in the caption's tooltip. Every number comes from the live values.
    function refreshContrastCaptionText(result, options = {}) {
        if(!result || result.status !== 'ok') return refreshContrastLegendText(result, options);
        return `Now ${hzLabel(result.currentRateHz)} Hz \u2192 ${hzLabel(result.currentFoldHz)} Hz (red) \u00b7 `
            + `contrast ${hzLabel(result.rateHz)} Hz \u2192 ${hzLabel(result.contrastFoldHz)} Hz (green, dashed; same live window)`;
    }

    // The Campaign page spectrogram's view line: which view is showing, filtered or
    // not, so the operator never has to infer it from the picture.
    function spectrogramFilterViewText(mode, pendingMode, { liveSignalSeen = true } = {}) {
        const names = { full: 'Full filter', notch: 'Notch filter', hp: 'High-pass filter' };
        const filtersOff = mode === 'raw';
        if(pendingMode && pendingMode !== mode) {
            return {
                filtersOff,
                text: pendingMode === 'raw'
                    ? 'Switching to the unfiltered signal…'
                    : 'Switching to the filtered signal…',
            };
        }
        // until the first stream message confirms the filter, say so
        // instead of naming a filter the page has not seen yet.
        if(!liveSignalSeen) return { filtersOff, text: 'Showing: waiting for the live signal' };
        return {
            filtersOff,
            text: filtersOff
                ? 'Showing: unfiltered signal (filters off)'
                : `Showing: filtered signal (${names[mode] || 'filter'})`,
        };
    }

    function visibleFftHz(sampleRateHz, maxHz) {
        const sampleRate = Number(sampleRateHz);
        const maxVisible = Number(maxHz);
        if(!Number.isFinite(sampleRate) || sampleRate <= 0) return 0;
        if(!Number.isFinite(maxVisible) || maxVisible <= 0) return sampleRate / 2;
        return Math.min(maxVisible, sampleRate / 2);
    }

    function fftTickValues(visibleHz, widthPx) {
        const visible = Number(visibleHz);
        if(!Number.isFinite(visible) || visible <= 0) return [0];
        const compact = Number(widthPx) < 280;
        const tickStep = compact
            ? (visible <= 70 ? 10 : 25)
            : (visible <= 70 ? 5 : 10);
        const ticks = [];
        for(let hz = 0; hz <= visible + 1e-6; hz += tickStep) {
            ticks.push(hz);
        }
        if(ticks[ticks.length - 1] < visible - (tickStep * 0.25)) {
            ticks.push(visible);
        }
        return ticks;
    }

    function fftFrequencyView(focusHz, spanHz, maximumHz, options = {}) {
        return spectrogramFrequencyView(focusHz, spanHz, {
            maximumHz,
            focusMaximumHz: options.focusMaximumHz ?? maximumHz,
            focusStepHz: 0.5,
        });
    }

    function fftRangeTickValues(minimumHz, maximumHz, widthPx) {
        const minimum = Number(minimumHz);
        const maximum = Number(maximumHz);
        if(!Number.isFinite(minimum) || !Number.isFinite(maximum) || maximum <= minimum) {
            return [Number.isFinite(minimum) ? minimum : 0];
        }
        const span = maximum - minimum;
        const compact = Number(widthPx) < 280;
        const candidateSteps = compact
            ? [0.1, 0.2, 0.25, 0.5, 1, 2, 5, 10, 25, 50]
            : [0.05, 0.1, 0.2, 0.25, 0.5, 1, 2, 5, 10, 25, 50];
        const targetIntervals = compact ? 5 : 10;
        const step = candidateSteps.find(value => span / value <= targetIntervals)
            || candidateSteps.at(-1);
        const ticks = [minimum];
        let value = Math.ceil((minimum + 1e-12) / step) * step;
        while(value < maximum - 1e-9) {
            ticks.push(Number(value.toFixed(9)));
            value += step;
        }
        if(Math.abs(ticks.at(-1) - maximum) > 1e-9) ticks.push(maximum);
        return ticks;
    }

    function fftFocusedFrequencyGrid(frequencyView, sampleRateHz, fftSize, pointCount = 255) {
        const view = frequencyView || {};
        const sampleRate = Math.max(1, Number(sampleRateHz) || 125);
        const size = Math.max(2, Math.floor(Number(fftSize) || 512));
        const minimumHz = Math.max(0, Number(view.minimumHz) || 0);
        const maximumHz = Math.min(sampleRate / 2, Number(view.maximumHz) || sampleRate / 2);
        const count = Math.max(2, Math.floor(Number(pointCount) || 255));
        const spanHz = maximumHz - minimumHz;
        if(view.zoomed !== true || !(spanHz > 0)) {
            return {
                enabled: false,
                frequenciesHz: [],
                pointCount: 0,
                evaluationSpacingHz: sampleRate / size,
                nativeSpacingHz: sampleRate / size,
                effectiveBandwidthHz: 1.5 * sampleRate / Math.max(1, size - 1),
            };
        }
        const evaluationSpacingHz = spanHz / count;
        const frequenciesHz = Array.from(
            { length: count },
            (_item, index) => minimumHz + ((index + 0.5) * evaluationSpacingHz),
        );
        return {
            enabled: true,
            sampleRate,
            fftSize: size,
            frequenciesHz,
            pointCount: count,
            minimumHz,
            maximumHz,
            evaluationSpacingHz,
            nativeSpacingHz: sampleRate / size,
            effectiveBandwidthHz: 1.5 * sampleRate / Math.max(1, size - 1),
            method: 'direct_hann_evaluation',
        };
    }

    function fftPowerBins(linearPower, frequenciesHz, minimumHz, maximumHz) {
        const power = Array.isArray(linearPower) || ArrayBuffer.isView(linearPower)
            ? Array.from(linearPower, Number)
            : [];
        const frequencies = Array.isArray(frequenciesHz) || ArrayBuffer.isView(frequenciesHz)
            ? Array.from(frequenciesHz, Number)
            : [];
        if(
            power.length !== frequencies.length
            || power.length === 0
            || !power.every(value => Number.isFinite(value) && value >= 0)
            || !frequencies.every(Number.isFinite)
        ) return [];
        const lowerBound = Number(minimumHz);
        const upperBound = Number(maximumHz);
        return power.map((value, index) => ({
            index,
            endIndex: index,
            startHz: index === 0
                ? lowerBound
                : (frequencies[index - 1] + frequencies[index]) / 2,
            endHz: index === frequencies.length - 1
                ? upperBound
                : (frequencies[index] + frequencies[index + 1]) / 2,
            hz: frequencies[index],
            mag: amplitudeFromPowerUv2(value),
        }));
    }

    function fftTimeStabilityConfig(value) {
        const options = [
            { key: 'short', label: 'Short', durationSeconds: 0 },
            { key: 'medium', label: 'Medium', durationSeconds: 2 },
            { key: 'long', label: 'Long', durationSeconds: 8 },
        ];
        const index = Math.max(0, Math.min(
            options.length - 1,
            Math.round(Number(value) || 0),
        ));
        return { index, ...options[index] };
    }

    function appendFftStabilityHistory(history, entry, sampleRate, maximumDurationSeconds = 8) {
        const source = Array.isArray(history) ? history : [];
        const sampleClock = Number(entry?.sampleClock);
        if(!Number.isFinite(sampleClock) || !entry?.snapshot) return [...source];
        if(source.some(item => Number(item?.sampleClock) === sampleClock)) return [...source];
        const rate = Math.max(1, Number(sampleRate) || 1);
        const maximumSamples = Math.max(0, Number(maximumDurationSeconds) || 0) * rate;
        const minimumClock = sampleClock - maximumSamples;
        return [...source, entry]
            .filter(item => Number(item?.sampleClock) >= minimumClock)
            .sort((left, right) => Number(left.sampleClock) - Number(right.sampleClock));
    }

    function fftStabilityHistoryWindow(history, sampleClock, sampleRate, durationSeconds) {
        const source = Array.isArray(history) ? history : [];
        if(source.length === 0) return [];
        const latestClock = Number.isFinite(Number(sampleClock))
            ? Number(sampleClock)
            : Number(source.at(-1)?.sampleClock);
        const duration = Math.max(0, Number(durationSeconds) || 0);
        if(duration === 0) return [source.at(-1)];
        const minimumClock = latestClock - (duration * Math.max(1, Number(sampleRate) || 1));
        return source.filter(entry => Number(entry?.sampleClock) >= minimumClock);
    }

    function meanFftPowerSnapshots(snapshots) {
        const source = Array.isArray(snapshots) ? snapshots : [];
        const channelCount = source.reduce(
            (maximum, snapshot) => Math.max(maximum, snapshot?.channelPowerSpectra?.length || 0),
            0,
        );
        const channelPowerSpectra = Array.from({ length: channelCount }, (_item, channelIndex) => {
            const spectra = [];
            // Never carry a pre-rail estimate across an unavailable boundary.
            // Walk backward from the latest snapshot and only average the
            // channel's current contiguous run of valid spectra.
            for(let index = source.length - 1; index >= 0; index -= 1) {
                const power = source[index]?.channelPowerSpectra?.[channelIndex];
                if(!finitePowerGrid(power)) break;
                spectra.unshift(power);
            }
            if(spectra.length === 0) return null;
            const first = spectra[0];
            const valid = spectra.filter(power => samePowerGridShape(first, power));
            return scalePowerGrid(
                valid.reduce(
                    (aggregate, power) => addPowerGrid(aggregate, power),
                    zeroPowerGrid(first),
                ),
                valid.length,
            );
        });
        const aggregate = meanLinearPowerSpectra(channelPowerSpectra);
        return {
            channelPowerSpectra,
            wholeHeadPower: aggregate.linearPower,
            contributingChannelCount: aggregate.contributingChannelCount,
            snapshotCount: source.length,
        };
    }

    function spectrogramFrequencyView(focusHz, spanHz, options = {}) {
        const maximumHz = Math.max(0, Number(options.maximumHz) || 65);
        const focusMaximumHz = Math.min(
            maximumHz,
            Math.max(0, Number(options.focusMaximumHz) || 63),
        );
        const focusStepHz = Math.max(1e-9, Number(options.focusStepHz) || 1);
        const quantizedFocus = Math.round((Number(focusHz) || 0) / focusStepHz) * focusStepHz;
        const focus = Math.max(0, Math.min(
            focusMaximumHz,
            Number(quantizedFocus.toFixed(9)),
        ));
        const focusActive = focus > 0 && focus < focusMaximumHz;
        const maximumSpan = focusActive
            ? Math.max(0, Math.floor(2 * Math.min(focus, maximumHz - focus)))
            : 0;
        const span = focusActive
            ? Math.max(1, Math.min(maximumSpan, Math.round(Number(spanHz) || 0)))
            : 0;
        const zoomed = span > 0;
        return {
            focusHz: focus,
            spanHz: span,
            maximumSpanHz: maximumSpan,
            minimumHz: zoomed ? focus - (span / 2) : 0,
            maximumHz: zoomed ? focus + (span / 2) : maximumHz,
            zoomed,
            spanDisabled: !focusActive,
        };
    }

    function spectrogramFftSize(spanHz, sampleRateHz, options = {}) {
        const baseSize = Math.max(2, Math.floor(Number(options.baseSize) || 512));
        const maximumSize = Math.max(baseSize, Math.floor(Number(options.maximumSize) || 4096));
        const targetVisibleBins = Math.max(1, Number(options.targetVisibleBins) || 32);
        const span = Number(spanHz);
        const sampleRate = Number(sampleRateHz);
        if(!Number.isFinite(span) || span <= 0 || !Number.isFinite(sampleRate) || sampleRate <= 0) {
            return baseSize;
        }
        const requiredSize = Math.max(baseSize, Math.ceil(sampleRate * targetVisibleBins / span));
        let fftSize = 1;
        while(fftSize < requiredSize && fftSize < maximumSize) fftSize *= 2;
        return Math.min(maximumSize, Math.max(baseSize, fftSize));
    }

    function spectrogramAnalysisConfig(_frequencyView, sampleRateHz, options = {}) {
        const sampleRate = Math.max(1, Number(sampleRateHz) || 125);
        const fftSize = Math.max(2, Math.floor(Number(options.fftSize) || 512));
        const updateIntervalMs = Math.max(1, Number(options.updateIntervalMs) || 100);
        return {
            sampleRate,
            fftSize,
            windowDurationMs: fftSize * 1000 / sampleRate,
            binSpacingHz: sampleRate / fftSize,
            updateIntervalMs,
        };
    }

    function spectrogramAnalysisWindowConfig(index, sampleRateHz, options = {}) {
        const sampleRate = Math.max(1, Number(sampleRateHz) || 125);
        const configuredSizes = Array.isArray(options.fftSizes) && options.fftSizes.length
            ? options.fftSizes
            : [256, 512, 1024, 2048, 4096];
        const fftSizes = configuredSizes.map(value => Math.max(2, Math.floor(Number(value) || 2)));
        const labels = Array.isArray(options.labels) && options.labels.length === fftSizes.length
            ? options.labels.map(String)
            : ['Local', 'Balanced', 'Long', 'Extended', 'Ultra'].slice(0, fftSizes.length);
        const defaultIndex = Math.max(
            0,
            Math.min(fftSizes.length - 1, Math.round(Number(options.defaultIndex) || 1)),
        );
        const requestedIndex = Number(index);
        const boundedIndex = Math.max(
            0,
            Math.min(
                fftSizes.length - 1,
                Number.isFinite(requestedIndex) ? Math.round(requestedIndex) : defaultIndex,
            ),
        );
        const fftSize = fftSizes[boundedIndex];
        return {
            index: boundedIndex,
            label: labels[boundedIndex] || `Window ${boundedIndex + 1}`,
            sampleRate,
            fftSize,
            windowDurationMs: fftSize * 1000 / sampleRate,
            binSpacingHz: sampleRate / fftSize,
        };
    }

    function spectrogramFocusedAnalysisConfig(index, frequencyView, sampleRateHz, fftSize, options = {}) {
        const labels = ['Native', 'Fine', 'Precision', 'Laser'];
        const factors = [1, 2, 4, 8];
        const requested = Number(index);
        const boundedIndex = Math.max(
            0,
            Math.min(factors.length - 1, Number.isFinite(requested) ? Math.round(requested) : 0),
        );
        const sampleRate = Math.max(1, Number(sampleRateHz) || 125);
        const windowSamples = Math.max(2, Math.floor(Number(fftSize) || 512));
        const nativeSpacingHz = sampleRate / windowSamples;
        const effectiveBandwidthHz = 1.5 * sampleRate / Math.max(1, windowSamples - 1);
        const oversamplingFactor = factors[boundedIndex];
        const evaluationSpacingHz = nativeSpacingHz / oversamplingFactor;
        const view = frequencyView || {};
        const minimumHz = Math.max(0, Number(view.minimumHz) || 0);
        const maximumHz = Math.min(sampleRate / 2, Number(view.maximumHz) || sampleRate / 2);
        const base = {
            index: boundedIndex,
            label: labels[boundedIndex],
            enabled: false,
            reason: boundedIndex === 0 ? 'native' : null,
            oversamplingFactor,
            nativeSpacingHz,
            evaluationSpacingHz,
            effectiveBandwidthHz,
            analysisMinimumHz: minimumHz,
            analysisMaximumHz: maximumHz,
            frequenciesHz: [],
        };
        if(boundedIndex === 0) return base;
        if(view.zoomed !== true || !(maximumHz > minimumHz)) {
            return { ...base, reason: 'zoom_required' };
        }

        // Evaluate a guard region so the displayed edge never depends on an
        // independently cropped transform. The grid is anchored to 0 Hz, so
        // overlapping zoom requests evaluate shared frequencies identically.
        const guardBandwidths = Math.max(1, Number(options.guardBandwidths) || 2);
        const guardHz = guardBandwidths * effectiveBandwidthHz;
        const nyquistHz = sampleRate / 2;
        const firstIndex = Math.max(0, Math.floor((minimumHz - guardHz) / evaluationSpacingHz));
        const lastIndex = Math.min(
            Math.floor(nyquistHz / evaluationSpacingHz),
            Math.ceil((maximumHz + guardHz) / evaluationSpacingHz),
        );
        const pointCount = Math.max(0, lastIndex - firstIndex + 1);
        const maximumPoints = Math.max(16, Math.floor(Number(options.maximumPoints) || 512));
        if(pointCount < 2 || pointCount > maximumPoints) {
            return { ...base, reason: pointCount > maximumPoints ? 'point_limit' : 'empty_band' };
        }
        const frequenciesHz = Array.from(
            { length: pointCount },
            (_item, offset) => (firstIndex + offset) * evaluationSpacingHz,
        );
        return {
            ...base,
            enabled: true,
            reason: null,
            analysisMinimumHz: frequenciesHz[0],
            analysisMaximumHz: frequenciesHz.at(-1),
            frequenciesHz,
        };
    }

    function focusedPowerDensity(samples, frequenciesHz, sampleRateHz) {
        const values = Array.isArray(samples) || ArrayBuffer.isView(samples)
            ? Array.from(samples, Number)
            : [];
        const frequencies = Array.isArray(frequenciesHz) || ArrayBuffer.isView(frequenciesHz)
            ? Array.from(frequenciesHz, Number)
            : [];
        const sampleRate = Number(sampleRateHz);
        if(
            values.length < 4
            || !values.every(Number.isFinite)
            || !frequencies.length
            || !frequencies.every(value => Number.isFinite(value) && value >= 0 && value <= sampleRate / 2)
            || !Number.isFinite(sampleRate)
            || sampleRate <= 0
        ) return null;

        const count = values.length;
        const mean = values.reduce((total, value) => total + value, 0) / count;
        const weighted = new Float64Array(count);
        let windowEnergy = 0;
        let windowSum = 0;
        for(let index = 0; index < count; index++) {
            const coefficient = 0.5 * (1 - Math.cos((2 * Math.PI * index) / (count - 1)));
            weighted[index] = (values[index] - mean) * coefficient;
            windowEnergy += coefficient * coefficient;
            windowSum += coefficient;
        }
        if(!(windowEnergy > 0) || !(windowSum > 0)) return null;

        const powerDensityUv2PerHz = frequencies.map(frequencyHz => {
            const angle = -2 * Math.PI * frequencyHz / sampleRate;
            const stepReal = Math.cos(angle);
            const stepImaginary = Math.sin(angle);
            let kernelReal = 1;
            let kernelImaginary = 0;
            let sumReal = 0;
            let sumImaginary = 0;
            for(let index = 0; index < count; index++) {
                const value = weighted[index];
                sumReal += value * kernelReal;
                sumImaginary += value * kernelImaginary;
                const nextReal = kernelReal * stepReal - kernelImaginary * stepImaginary;
                kernelImaginary = kernelReal * stepImaginary + kernelImaginary * stepReal;
                kernelReal = nextReal;
            }
            const boundary = frequencyHz < 1e-12 || Math.abs(frequencyHz - sampleRate / 2) < 1e-12;
            const oneSidedFactor = boundary ? 1 : 2;
            return oneSidedFactor * (
                (sumReal * sumReal) + (sumImaginary * sumImaginary)
            ) / (sampleRate * windowEnergy);
        });
        return {
            frequenciesHz: frequencies,
            powerDensityUv2PerHz,
            sampleRate,
            sampleCount: count,
            nativeSpacingHz: sampleRate / count,
            effectiveBandwidthHz: sampleRate * windowEnergy / (windowSum * windowSum),
            window: 'symmetric_hann',
            detrend: 'constant',
            scaling: 'one_sided_density',
        };
    }

    function radix2Magnitudes(realValues, normalizationSize) {
        const real = Array.from(realValues, Number);
        const count = real.length;
        if(count < 2 || (count & (count - 1)) !== 0 || !real.every(Number.isFinite)) return null;
        const imaginary = new Float64Array(count);
        let reverse = 0;
        for(let index = 1; index < count; index++) {
            let bit = count >> 1;
            for(; reverse & bit; bit >>= 1) reverse ^= bit;
            reverse ^= bit;
            if(index < reverse) {
                const temporary = real[index];
                real[index] = real[reverse];
                real[reverse] = temporary;
            }
        }
        for(let length = 2; length <= count; length <<= 1) {
            const angle = -2 * Math.PI / length;
            const stepReal = Math.cos(angle);
            const stepImaginary = Math.sin(angle);
            for(let start = 0; start < count; start += length) {
                let kernelReal = 1;
                let kernelImaginary = 0;
                for(let offset = 0; offset < length / 2; offset++) {
                    const left = start + offset;
                    const right = left + length / 2;
                    const rightReal = real[right] * kernelReal - imaginary[right] * kernelImaginary;
                    const rightImaginary = real[right] * kernelImaginary + imaginary[right] * kernelReal;
                    const leftReal = real[left];
                    const leftImaginary = imaginary[left];
                    real[left] = leftReal + rightReal;
                    imaginary[left] = leftImaginary + rightImaginary;
                    real[right] = leftReal - rightReal;
                    imaginary[right] = leftImaginary - rightImaginary;
                    const nextReal = kernelReal * stepReal - kernelImaginary * stepImaginary;
                    kernelImaginary = kernelReal * stepImaginary + kernelImaginary * stepReal;
                    kernelReal = nextReal;
                }
            }
        }
        const amplitudeNormalization = 4 / Math.max(1, Number(normalizationSize) || count);
        return Array.from(
            { length: count / 2 + 1 },
            (_item, index) => amplitudeNormalization * Math.hypot(real[index], imaginary[index]),
        );
    }

    function focusedPowerDensityZoomFft(samples, config, sampleRateHz) {
        const values = Array.isArray(samples) || ArrayBuffer.isView(samples)
            ? Array.from(samples, Number)
            : [];
        const frequencies = config?.frequenciesHz;
        const factor = Math.max(1, Math.floor(Number(config?.oversamplingFactor) || 1));
        const sampleRate = Number(sampleRateHz);
        if(
            values.length < 4
            || !values.every(Number.isFinite)
            || !(Array.isArray(frequencies) || ArrayBuffer.isView(frequencies))
            || !frequencies.length
            || !Number.isFinite(sampleRate)
            || sampleRate <= 0
        ) return null;
        const paddedCount = values.length * factor;
        if((paddedCount & (paddedCount - 1)) !== 0) return null;
        const mean = values.reduce((total, value) => total + value, 0) / values.length;
        const padded = new Float64Array(paddedCount);
        let windowEnergy = 0;
        let windowSum = 0;
        values.forEach((value, index) => {
            const coefficient = 0.5 * (1 - Math.cos((2 * Math.PI * index) / (values.length - 1)));
            padded[index] = (value - mean) * coefficient;
            windowEnergy += coefficient * coefficient;
            windowSum += coefficient;
        });
        const magnitudes = radix2Magnitudes(padded, values.length);
        if(!magnitudes || !(windowEnergy > 0)) return null;
        const spacingHz = sampleRate / paddedCount;
        const powerDensityUv2PerHz = Array.from(frequencies, frequencyHz => {
            const bin = Math.round(Number(frequencyHz) / spacingHz);
            return magnitudePowerDensityUv2PerHz(
                magnitudes[bin],
                sampleRate,
                values.length,
                windowEnergy,
            );
        });
        return {
            frequenciesHz: Array.from(frequencies, Number),
            powerDensityUv2PerHz,
            sampleRate,
            sampleCount: values.length,
            nativeSpacingHz: sampleRate / values.length,
            evaluationSpacingHz: spacingHz,
            effectiveBandwidthHz: sampleRate * windowEnergy / (windowSum * windowSum),
            window: 'symmetric_hann',
            detrend: 'constant',
            scaling: 'one_sided_density',
            method: 'zero_padded_radix2_zoom_fft',
        };
    }

    function spectrogramColorContextConfig(index) {
        const labels = ['Absolute', 'Broad', 'Balanced', 'Local', 'Focused'];
        const requested = Number(index);
        const bounded = Math.max(
            0,
            Math.min(labels.length - 1, Number.isFinite(requested) ? Math.round(requested) : 0),
        );
        return {
            index: bounded,
            label: labels[bounded],
            localBlend: bounded / (labels.length - 1),
        };
    }

    function numericPercentile(sortedValues, percentile) {
        if(!Array.isArray(sortedValues) || !sortedValues.length) return null;
        const bounded = Math.max(0, Math.min(1, Number(percentile) || 0));
        const position = bounded * (sortedValues.length - 1);
        const lower = Math.floor(position);
        const upper = Math.ceil(position);
        const fraction = position - lower;
        return sortedValues[lower] + ((sortedValues[upper] - sortedValues[lower]) * fraction);
    }

    function spectrogramColorBounds(powerValues, contextLevel, options = {}) {
        const context = spectrogramColorContextConfig(contextLevel);
        const fixedMinimumDb = Number.isFinite(Number(options.fixedMinimumDb))
            ? Number(options.fixedMinimumDb)
            : -30;
        const fixedMaximumDb = Number.isFinite(Number(options.fixedMaximumDb))
            ? Number(options.fixedMaximumDb)
            : 40;
        if(context.index === 0) {
            return {
                minimumDb: fixedMinimumDb,
                maximumDb: fixedMaximumDb,
                contextLevel: context.index,
                contextLabel: context.label,
            };
        }
        const dbValues = (Array.isArray(powerValues) || ArrayBuffer.isView(powerValues))
            ? Array.from(powerValues, value => {
                const power = Number(value);
                return Number.isFinite(power) && power > 0 ? 10 * Math.log10(power) : null;
            }).filter(Number.isFinite).sort((left, right) => left - right)
            : [];
        if(!dbValues.length) {
            return {
                minimumDb: fixedMinimumDb,
                maximumDb: fixedMaximumDb,
                contextLevel: context.index,
                contextLabel: context.label,
            };
        }
        let localMinimumDb = numericPercentile(dbValues, options.lowerPercentile ?? 0.05);
        let localMaximumDb = numericPercentile(dbValues, options.upperPercentile ?? 0.98);
        const minimumDynamicRangeDb = Math.max(1, Number(options.minimumDynamicRangeDb) || 12);
        if(localMaximumDb - localMinimumDb < minimumDynamicRangeDb) {
            const midpoint = (localMinimumDb + localMaximumDb) / 2;
            localMinimumDb = midpoint - (minimumDynamicRangeDb / 2);
            localMaximumDb = midpoint + (minimumDynamicRangeDb / 2);
        }
        const blend = context.localBlend;
        return {
            minimumDb: fixedMinimumDb + ((localMinimumDb - fixedMinimumDb) * blend),
            maximumDb: fixedMaximumDb + ((localMaximumDb - fixedMaximumDb) * blend),
            contextLevel: context.index,
            contextLabel: context.label,
        };
    }

    function knobDragStepDelta(deltaX, deltaY, pixelsPerStep = 18) {
        const scale = Math.max(1, Number(pixelsPerStep) || 18);
        return Math.round(((Number(deltaX) || 0) - (Number(deltaY) || 0)) / scale);
    }

    function spectrogramCoverageColumns(intervalMs, rasterIntervalMs) {
        const interval = Math.max(1, Number(intervalMs) || 1);
        const rasterInterval = Math.max(1, Number(rasterIntervalMs) || 1);
        return Math.max(1, Math.ceil(interval / rasterInterval));
    }

    function spectrogramGridTimestampMs(timestampMs, intervalMs = 100) {
        const timestamp = Number(timestampMs);
        if(!Number.isFinite(timestamp)) return null;
        const interval = Math.max(1, Number(intervalMs) || 1);
        return Math.floor(timestamp / interval) * interval;
    }

    function mergeSpectrogramColumns(replayedColumns, liveColumns, replayEndMs, maximumLength) {
        const limit = Math.max(1, Math.floor(Number(maximumLength) || 1));
        const replayed = Array.isArray(replayedColumns) ? replayedColumns : [];
        // A history response may end before its requested end timestamp because
        // the server only has complete acquisition chunks up to that point.
        // Preserve every live column after the last column actually replayed,
        // rather than throwing away that unreplayed tail.
        const replayedEnd = replayed.reduce((latest, column) => {
            const timestamp = Number(column?.timestampMs);
            return Number.isFinite(timestamp) ? Math.max(latest, timestamp) : latest;
        }, Number.NEGATIVE_INFINITY);
        const mergeAfter = Number.isFinite(replayedEnd) ? replayedEnd : Number(replayEndMs);
        const live = (Array.isArray(liveColumns) ? liveColumns : []).filter(
            column => Number(column?.timestampMs) > mergeAfter,
        );
        return [...replayed, ...live]
            .sort((left, right) => Number(left?.timestampMs) - Number(right?.timestampMs))
            .slice(-limit);
    }

    function interpolateSpectrogramPower(previousPower, nextPower, fraction) {
        const previous = Array.isArray(previousPower) || ArrayBuffer.isView(previousPower)
            ? Array.from(previousPower, Number)
            : [];
        const next = Array.isArray(nextPower) || ArrayBuffer.isView(nextPower)
            ? Array.from(nextPower, Number)
            : [];
        if(
            previous.length === 0
            || previous.length !== next.length
            || !previous.every(Number.isFinite)
            || !next.every(Number.isFinite)
        ) return null;
        const weight = Math.max(0, Math.min(1, Number(fraction) || 0));
        return previous.map((value, index) => value + ((next[index] - value) * weight));
    }

    function spectrogramTickValues(minimumHz, maximumHz, compact = false) {
        const minimum = Number(minimumHz);
        const maximum = Number(maximumHz);
        if(!Number.isFinite(minimum) || !Number.isFinite(maximum) || maximum <= minimum) {
            return [Number.isFinite(minimum) ? minimum : 0];
        }
        const span = maximum - minimum;
        const desiredStep = span / (compact ? 6 : 13);
        const magnitude = 10 ** Math.floor(Math.log10(desiredStep));
        const candidates = [1, 2, 2.5, 5, 10].map(multiplier => multiplier * magnitude);
        const step = candidates.reduce((best, candidate) =>
            Math.abs(candidate - desiredStep) < Math.abs(best - desiredStep) ? candidate : best
        );
        const precision = Math.max(0, Math.ceil(-Math.log10(step)) + 1);
        const rounded = value => Number(value.toFixed(precision));
        const ticks = [];
        for(
            let value = Math.ceil((minimum - 1e-9) / step) * step;
            value <= maximum + 1e-9;
            value += step
        ) {
            ticks.push(rounded(value));
        }
        if(!ticks.length || Math.abs(ticks[0] - minimum) > step * 0.2) ticks.unshift(rounded(minimum));
        if(Math.abs(ticks[ticks.length - 1] - maximum) > step * 0.2) ticks.push(rounded(maximum));
        return [...new Set(ticks)];
    }

    function millisPerPixelForWindow(widthPx, targetWindowMs, fallbackMillisPerPixel) {
        const width = Number(widthPx);
        const target = Number(targetWindowMs);
        const fallback = Number(fallbackMillisPerPixel);
        if(!Number.isFinite(width) || width <= 0 || !Number.isFinite(target) || target <= 0) {
            return Number.isFinite(fallback) && fallback > 0 ? fallback : 1;
        }
        return Math.max(0.05, target / width);
    }

    function magnitudeDbUv(magUv) {
        return powerDbUv2(magnitudePowerUv2(magUv));
    }

    function magnitudePowerUv2(magUv) {
        const magnitude = Number(magUv);
        return Number.isFinite(magnitude) ? Math.max(0, magnitude * magnitude) : 0;
    }

    function magnitudePowerDensityUv2PerHz(
        magUv,
        sampleRateHz,
        normalizationSize,
        windowEnergy,
    ) {
        const magnitudePower = magnitudePowerUv2(magUv);
        const sampleRate = Number(sampleRateHz);
        const size = Number(normalizationSize);
        const energy = Number(windowEnergy);
        if(
            !Number.isFinite(sampleRate)
            || sampleRate <= 0
            || !Number.isFinite(size)
            || size <= 0
            || !Number.isFinite(energy)
            || energy <= 0
        ) return 0;
        // computeFFT reports a Hann coherent-gain-corrected one-sided
        // amplitude, 4*|FFT|/N. Convert that back to the standard one-sided
        // periodogram 2*|FFT|^2/(fs*sum(window^2)).
        return magnitudePower * size * size / (8 * sampleRate * energy);
    }

    function amplitudeFromPowerUv2(powerUv2) {
        const power = Number(powerUv2);
        return Number.isFinite(power) ? Math.sqrt(Math.max(0, power)) : 0;
    }

    function powerDbUv2(powerUv2, referencePowerUv2 = 1) {
        const power = Number(powerUv2);
        const reference = Number(referencePowerUv2);
        if(!Number.isFinite(reference) || reference <= 0) return null;
        return 10 * Math.log10(Math.max(Number.isFinite(power) ? power : 0, 1e-12) / reference);
    }

    function finitePowerGrid(value) {
        if(Array.isArray(value)) return value.length > 0 && value.every(finitePowerGrid);
        return typeof value === 'number' && Number.isFinite(value) && value >= 0;
    }

    function samePowerGridShape(left, right) {
        if(Array.isArray(left) !== Array.isArray(right)) return false;
        if(!Array.isArray(left)) return true;
        return left.length === right.length
            && left.every((item, index) => samePowerGridShape(item, right[index]));
    }

    function zeroPowerGrid(template) {
        return Array.isArray(template) ? template.map(zeroPowerGrid) : 0;
    }

    function addPowerGrid(target, source) {
        if(!Array.isArray(target)) return target + Number(source);
        return target.map((item, index) => addPowerGrid(item, source[index]));
    }

    function scalePowerGrid(value, divisor) {
        if(!Array.isArray(value)) return value / divisor;
        return value.map(item => scalePowerGrid(item, divisor));
    }

    function meanLinearPowerSpectra(channelPowerSpectra) {
        const channels = Array.isArray(channelPowerSpectra) ? channelPowerSpectra : [];
        const first = channels.find(finitePowerGrid);
        if(first === undefined) return { linearPower: [], contributingChannelCount: 0 };
        const valid = channels.filter(channel =>
            finitePowerGrid(channel) && samePowerGridShape(first, channel)
        );
        if(valid.length === 0) return { linearPower: [], contributingChannelCount: 0 };
        const total = valid.reduce(
            (aggregate, channel) => addPowerGrid(aggregate, channel),
            zeroPowerGrid(first),
        );
        return {
            linearPower: scalePowerGrid(total, valid.length),
            contributingChannelCount: valid.length,
        };
    }

    function adaptiveYRange(range, minSpan = 1, paddingFactor = 1.1) {
        const minimumSpan = Math.max(Number(minSpan) || 0, 1e-6);
        const padding = Math.max(Number(paddingFactor) || 0, 1);
        const min = Number(range?.min);
        const max = Number(range?.max);
        const invalidEmptyBounds = min === Number.MAX_VALUE || max === Number.MIN_VALUE;

        if(!Number.isFinite(min) || !Number.isFinite(max) || invalidEmptyBounds || min > max) {
            return { min: -minimumSpan / 2, max: minimumSpan / 2 };
        }

        const center = (min + max) / 2;
        const span = max - min;
        const paddedSpan = span <= 1e-6
            ? minimumSpan
            : Math.max(span * padding, minimumSpan);
        return {
            min: center - paddedSpan / 2,
            max: center + paddedSpan / 2,
        };
    }

    function adaptivePeakScale(
        previousMax,
        currentMax,
        elapsedMs,
        minimum = 0.1,
        releaseHalfLifeMs = 900,
    ) {
        const floor = Math.max(Number(minimum) || 0, 1e-6);
        const current = Math.max(Number(currentMax) || 0, floor);
        const previous = Math.max(Number(previousMax) || 0, floor);
        if(current >= previous) return current;

        const elapsed = Math.max(0, Number(elapsedMs) || 0);
        const halfLife = Math.max(1, Number(releaseHalfLifeMs) || 1);
        const retainedDifference = Math.pow(0.5, elapsed / halfLife);
        return Math.max(
            current,
            current + ((previous - current) * retainedDifference),
        );
    }

    function visibleSeriesRange(seriesList, startTimestampMs, endTimestampMs) {
        const start = Number(startTimestampMs);
        const end = Number(endTimestampMs);
        if(!Number.isFinite(start) || !Number.isFinite(end) || end < start) return null;
        let min = Infinity;
        let max = -Infinity;
        let count = 0;
        (seriesList || []).forEach(series => {
            const data = Array.isArray(series?.data) ? series.data : [];
            for(let index = data.length - 1; index >= 0; index--) {
                const point = data[index];
                const timestamp = Number(point?.[0]);
                const value = Number(point?.[1]);
                if(!Number.isFinite(timestamp)) continue;
                if(timestamp > end) continue;
                if(timestamp < start) break;
                if(Number.isFinite(value)) {
                    min = Math.min(min, value);
                    max = Math.max(max, value);
                    count += 1;
                }
            }
        });
        return count > 0 ? { min, max, count } : null;
    }

    function averageChannels(sample, indices) {
        if(!sample || typeof sample.length !== 'number' || !Array.isArray(indices) || indices.length === 0) return 0;
        let total = 0;
        let count = 0;
        indices.forEach(index => {
            const value = Number(sample[index]);
            if(Number.isFinite(value)) {
                total += value;
                count += 1;
            }
        });
        return count > 0 ? total / count : 0;
    }

    function aggregateChannels(sample, groups) {
        if(!Array.isArray(groups)) return [];
        return groups.map(group => ({
            key: group.key,
            label: group.label,
            value: averageChannels(sample, group.indices || []),
        }));
    }

    function streamVisualAveragingFactor(sampleRateHz, windowMs, preserveAmplitude = false) {
        if(preserveAmplitude === true || preserveAmplitude?.preserveAmplitude === true) return 1;
        const sampleRate = Number(sampleRateHz);
        const window = Number(windowMs);
        if(!Number.isFinite(sampleRate) || sampleRate <= 0) return 1;
        if(!Number.isFinite(window) || window <= 0) return 1;
        const minWindowMs = 100;
        const maxWindowMs = 10000;
        const minDisplayRate = Math.min(sampleRate, 25);
        if(minDisplayRate >= sampleRate) return 1;
        const clampedWindow = Math.max(minWindowMs, Math.min(maxWindowMs, window));
        const normalized = Math.log10(clampedWindow / minWindowMs) / Math.log10(maxWindowMs / minWindowMs);
        const shaped = Math.pow(Math.max(0, Math.min(1, normalized)), 1.7);
        const targetDisplayRate = sampleRate - ((sampleRate - minDisplayRate) * shaped);
        return Math.max(1, Math.round(sampleRate / Math.max(1, targetDisplayRate)));
    }

    function averageSampleWindow(samples, channelCount) {
        if(!Array.isArray(samples) || samples.length === 0) return [];
        const count = Math.max(1, Number(channelCount) || samples[0]?.length || 0);
        const totals = Array.from({ length: count }, () => 0);
        const validCounts = Array.from({ length: count }, () => 0);
        samples.forEach(sample => {
            if(!sample || typeof sample.length !== 'number') return;
            for(let index = 0; index < count; index++) {
                const value = Number(sample[index]);
                if(Number.isFinite(value)) {
                    totals[index] += value;
                    validCounts[index] += 1;
                }
            }
        });
        return totals.map((total, index) => validCounts[index] > 0 ? total / validCounts[index] : 0);
    }

    function fftMagnitudeBins(magnitudes, sampleRateHz, fftSize, visibleHz, groupSize = 1) {
        const mags = Array.isArray(magnitudes) ? magnitudes : [];
        const sampleRate = Number(sampleRateHz);
        const size = Number(fftSize);
        const visible = Number(visibleHz);
        const width = Math.max(1, Math.floor(Number(groupSize) || 1));
        if(!Number.isFinite(sampleRate) || sampleRate <= 0 || !Number.isFinite(size) || size <= 0) return [];
        const binHz = sampleRate / size;
        const limitHz = Number.isFinite(visible) ? visible : sampleRate / 2;
        const bins = [];
        for(let index = 1; index < mags.length; index += width) {
            const centerHz = index * binHz;
            if(centerHz > limitHz) break;
            let magnitude = 0;
            let endIndex = index;
            for(let offset = 0; offset < width && index + offset < mags.length; offset++) {
                endIndex = index + offset;
                if(endIndex * binHz > limitHz) break;
                magnitude = Math.max(magnitude, Number(mags[endIndex]) || 0);
            }
            bins.push({
                index,
                endIndex,
                startHz: Math.max(0, (index - 0.5) * binHz),
                endHz: Math.min(limitHz, (endIndex + 0.5) * binHz),
                hz: ((index + endIndex) / 2) * binHz,
                mag: magnitude,
            });
        }
        return bins;
    }

    function nearestFftBin(bins, targetHz) {
        const target = Number(targetHz);
        if(!Number.isFinite(target) || !Array.isArray(bins) || bins.length === 0) return null;
        return bins.reduce((best, bin) => {
            const distance = Math.abs(target - Number(bin.hz));
            return distance < best.distance ? { ...bin, distance } : best;
        }, { distance: Infinity, mag: 0 });
    }

    function refreshAliasMeasurement(bins, options = {}) {
        if(options.active !== true) return { active: false };
        const refreshRateHz = Number(options.refreshRateHz);
        const sampleRateHz = Number(options.sampleRateHz);
        const visibleHz = Number(options.visibleHz);
        const aliasHz = aliasFrequencyHz(refreshRateHz, sampleRateHz);
        if(!Number.isFinite(aliasHz)) return { active: false };
        if(Number.isFinite(visibleHz) && aliasHz > visibleHz) {
            return { active: false, refreshRateHz, aliasHz, outOfView: true };
        }
        const bin = nearestFftBin(bins, aliasHz);
        if(!bin) return { active: false, refreshRateHz, aliasHz };
        return { active: true, refreshRateHz, aliasHz, bin };
    }

    function phaseFoldPhasor(samples, frequencyHz, sampleRateHz, absoluteStart = 0, phaseBinCount = 72) {
        const values = Array.isArray(samples) ? samples : [];
        const frequency = Number(frequencyHz);
        const sampleRate = Number(sampleRateHz);
        const start = Number(absoluteStart);
        const binCount = Math.max(8, Math.floor(Number(phaseBinCount) || 72));
        if(
            values.length < 2
            || !Number.isFinite(frequency)
            || frequency < 0
            || !Number.isFinite(sampleRate)
            || sampleRate <= 0
            || !Number.isFinite(start)
        ) return null;

        let weightTotal = 0;
        let weightedMean = 0;
        const weightedValues = [];
        values.forEach((rawValue, index) => {
            const value = Number(rawValue);
            if(!Number.isFinite(value)) return;
            const weight = 0.5 * (1 - Math.cos((2 * Math.PI * index) / Math.max(1, values.length - 1)));
            weightedValues.push({ index, value, weight });
            weightTotal += weight;
            weightedMean += weight * value;
        });
        if(weightedValues.length < 2 || weightTotal <= 0) return null;
        weightedMean /= weightTotal;

        let cosine = 0;
        let sine = 0;
        weightedValues.forEach(item => {
            const theta = 2 * Math.PI * frequency * (start + item.index) / sampleRate;
            const centered = item.value - weightedMean;
            cosine += item.weight * centered * Math.cos(theta);
            sine += item.weight * centered * Math.sin(theta);
        });
        const cosineUv = 2 * cosine / weightTotal;
        const sineUv = 2 * sine / weightTotal;
        const amplitudeUv = Math.hypot(cosineUv, sineUv);
        const phaseRad = Math.atan2(sineUv, cosineUv);
        return {
            cosineUv,
            sineUv,
            amplitudeUv,
            powerUv2: amplitudeUv * amplitudeUv / 2,
            phaseRad,
            waveform: Array.from({ length: binCount }, (_item, phaseIndex) => {
                const theta = 2 * Math.PI * phaseIndex / binCount;
                return cosineUv * Math.cos(theta) + sineUv * Math.sin(theta);
            }),
        };
    }

    function wrapPhaseDegrees(phaseDeg) {
        const value = Number(phaseDeg);
        if(!Number.isFinite(value)) return null;
        return ((value + 180) % 360 + 360) % 360 - 180;
    }

    function circularPhaseSummaryDegrees(phasesDeg, minimumCount = 1) {
        const required = Math.max(1, Math.floor(Number(minimumCount) || 1));
        const phases = (Array.isArray(phasesDeg) ? phasesDeg : [])
            .map(Number)
            .filter(Number.isFinite);
        if(phases.length < required) return null;
        const vector = phases.reduce((sum, phaseDeg) => {
            const phaseRad = phaseDeg * Math.PI / 180;
            sum.cos += Math.cos(phaseRad);
            sum.sin += Math.sin(phaseRad);
            return sum;
        }, { cos: 0, sin: 0 });
        const concentration = Math.min(1, Math.hypot(vector.cos, vector.sin) / phases.length);
        const meanDeg = wrapPhaseDegrees(Math.atan2(vector.sin, vector.cos) * 180 / Math.PI);
        // Standard circular deviation: sqrt(-2 ln R). It is undefined when
        // the mean resultant length R is zero, so no spread is displayed then.
        const spreadDeg = concentration > 0
            ? Math.sqrt(Math.max(0, -2 * Math.log(concentration))) * 180 / Math.PI
            : null;
        return {
            count: phases.length,
            meanDeg,
            concentration,
            spreadDeg,
        };
    }

    function periodicCatmullRom(values, subdivisions = 12) {
        const nodes = (Array.isArray(values) ? values : []).map(Number);
        const steps = Math.max(1, Math.floor(Number(subdivisions) || 1));
        if(nodes.length < 3 || !nodes.every(Number.isFinite)) return [];
        const points = [];
        const count = nodes.length;
        for(let index = 0; index < count; index += 1) {
            const p0 = nodes[(index - 1 + count) % count];
            const p1 = nodes[index];
            const p2 = nodes[(index + 1) % count];
            const p3 = nodes[(index + 2) % count];
            for(let step = 0; step < steps; step += 1) {
                const t = step / steps;
                const t2 = t * t;
                const t3 = t2 * t;
                const value = 0.5 * (
                    (2 * p1)
                    + (-p0 + p2) * t
                    + (2 * p0 - 5 * p1 + 4 * p2 - p3) * t2
                    + (-p0 + 3 * p1 - 3 * p2 + p3) * t3
                );
                points.push({ phaseDeg: (index + t) * 360 / count, value });
            }
        }
        points.push({ phaseDeg: 360, value: nodes[0] });
        return points;
    }

    function cycleWaveformRadialFractions(
        values,
        radialScaleUv,
        zeroFraction = 0.65,
        displacementFraction = 0.28,
    ) {
        const scale = Number(radialScaleUv);
        const zero = Number(zeroFraction);
        const displacement = Number(displacementFraction);
        if(!Number.isFinite(scale) || scale <= 0) return [];
        if(!Number.isFinite(zero) || !Number.isFinite(displacement) || displacement < 0) return [];
        return (Array.isArray(values) ? values : []).map(value => {
            const numeric = Number(value);
            if(!Number.isFinite(numeric)) return null;
            const normalized = Math.max(-1, Math.min(1, numeric / scale));
            return zero + displacement * normalized;
        });
    }

    function coherentCycleComponent(amplitudeUv, phaseDeg, pointCount = 360, cycleSpan = 1) {
        const amplitude = Number(amplitudeUv);
        const phase = Number(phaseDeg);
        const count = Math.max(4, Math.floor(Number(pointCount) || 360));
        const span = Number(cycleSpan);
        if(!Number.isFinite(amplitude) || amplitude < 0 || !Number.isFinite(phase) || ![1, 2, 4].includes(span)) return [];
        return Array.from({ length: count + 1 }, (_item, index) => {
            const thetaDeg = 360 * index / count;
            return {
                phaseDeg: thetaDeg,
                value: amplitude * Math.cos((span * thetaDeg - phase) * Math.PI / 180),
            };
        });
    }

    function coherentComponentSamples(component, frequencyHz, cycleCount = 3, pointsPerCycle = 120) {
        const real = Number(component?.real_uv ?? component?.real);
        const imag = Number(component?.imag_uv ?? component?.imag);
        const frequency = Number(frequencyHz);
        const cycles = Number(cycleCount);
        const density = Math.max(24, Math.floor(Number(pointsPerCycle) || 120));
        const magnitudeUv = Math.hypot(real, imag);
        if(
            !Number.isFinite(real)
            || !Number.isFinite(imag)
            || magnitudeUv <= 0
            || !Number.isFinite(frequency)
            || frequency <= 0
            || !Number.isInteger(cycles)
            || cycles < 1
        ) return null;
        const phaseDeg = Math.atan2(imag, real) * 180 / Math.PI;
        const periodMs = 1000 / frequency;
        const durationMs = cycles * periodMs;
        const oneCycle = coherentCycleComponent(1, phaseDeg, density, 1);
        const samples = [];
        for(let cycle = 0; cycle < cycles; cycle += 1) {
            oneCycle.forEach((point, index) => {
                if(cycle > 0 && index === 0) return;
                samples.push({
                    timeMs: periodMs * (cycle + point.phaseDeg / 360),
                    value: point.value,
                });
            });
        }
        // Add analytically located extrema so the sampled representation includes
        // the coefficient-normalized peaks without normalizing rendered samples.
        for(let halfCycle = -2 * cycles; halfCycle <= 4 * cycles; halfCycle += 1) {
            const phaseCoordinateDeg = (phaseDeg + halfCycle * 180) / cycles;
            if(phaseCoordinateDeg < 0 || phaseCoordinateDeg > 360) continue;
            samples.push({
                timeMs: durationMs * phaseCoordinateDeg / 360,
                value: halfCycle % 2 === 0 ? 1 : -1,
            });
        }
        samples.sort((left, right) => left.timeMs - right.timeMs);
        return {
            coefficientMagnitudeUv: magnitudeUv,
            phaseDeg: wrapPhaseDegrees(phaseDeg),
            periodMs,
            durationMs,
            cycleCount: cycles,
            samples,
        };
    }

    function equivalentCyclePhaseDirections(coefficientPhaseDeg, cycleSpan = 1) {
        const phase = Number(coefficientPhaseDeg);
        const span = Number(cycleSpan);
        if(!Number.isFinite(phase) || ![1, 2, 4].includes(span)) return [];
        const firstDirection = phase / span;
        return Array.from({ length: span }, (_item, index) =>
            wrapPhaseDegrees(firstDirection + 360 * index / span)
        );
    }

    function targetComponentPowerVisuals(components) {
        const powersUv2 = (Array.isArray(components) ? components : []).map(component => {
            const real = Number(component?.real_uv ?? component?.real);
            const imag = Number(component?.imag_uv ?? component?.imag);
            return Number.isFinite(real) && Number.isFinite(imag)
                ? real ** 2 + imag ** 2
                : null;
        });
        const validPowers = powersUv2.filter(Number.isFinite);
        const maximumPowerUv2 = Math.max(0, ...validPowers);
        const summedPowerUv2 = validPowers.reduce((sum, power) => sum + power, 0);
        return powersUv2.map(powerUv2 => {
            if(!Number.isFinite(powerUv2)) return null;
            const relativePower = maximumPowerUv2 > 0 ? powerUv2 / maximumPowerUv2 : 0;
            return {
                powerUv2,
                powerShare: summedPowerUv2 > 0 ? powerUv2 / summedPowerUv2 : null,
                relativePower,
                alpha: Math.max(0.25, Math.min(1, 0.25 + 0.75 * relativePower)),
            };
        });
    }

    function polarVectorRadiusFractions(amplitudesUv, magnitudeMode, sharedScaleUv) {
        const mode = String(magnitudeMode);
        const scale = Number(sharedScaleUv);
        if(!['normalized', 'relative'].includes(mode)) return [];
        if(mode === 'relative' && (!Number.isFinite(scale) || scale <= 0)) return [];
        return (Array.isArray(amplitudesUv) ? amplitudesUv : []).map(amplitude => {
            const value = Number(amplitude);
            if(!Number.isFinite(value) || value < 0) return null;
            return mode === 'normalized' ? 1 : Math.max(0, Math.min(1, value / scale));
        });
    }

    function relativeAmplitudeScale(values, maxDisplayFraction = 0.92, epsilon = 1e-12) {
        const fraction = Number(maxDisplayFraction);
        const threshold = Math.max(0, Number(epsilon) || 0);
        if(!Number.isFinite(fraction) || fraction <= 0 || fraction > 1) return null;
        const valid = (Array.isArray(values) ? values : [])
            .flat(Infinity)
            .filter(value => value !== null && value !== undefined)
            .map(Number)
            .filter(Number.isFinite)
            .map(Math.abs);
        const maximumUv = Math.max(0, ...valid);
        return {
            available: maximumUv > threshold,
            maximumUv,
            denominatorUv: maximumUv > threshold ? maximumUv / fraction : 1,
            maxDisplayFraction: fraction,
        };
    }

    function sortPhaseChannels(channels, groupName, mode = 'channel') {
        const selected = (Array.isArray(channels) ? channels : [])
            .filter(channel => channel?.group === groupName)
            .slice();
        const channelNumber = channel => Number(channel?.channel);
        if(mode === 'amplitude') {
            selected.sort((left, right) => {
                const leftAmplitude = Number(left?.amplitude_uv);
                const rightAmplitude = Number(right?.amplitude_uv);
                const leftValid = left?.amplitude_uv !== null && left?.amplitude_uv !== undefined && Number.isFinite(leftAmplitude);
                const rightValid = right?.amplitude_uv !== null && right?.amplitude_uv !== undefined && Number.isFinite(rightAmplitude);
                if(leftValid !== rightValid) return leftValid ? -1 : 1;
                if(leftValid && rightValid && rightAmplitude !== leftAmplitude) return rightAmplitude - leftAmplitude;
                return channelNumber(left) - channelNumber(right);
            });
        } else if(mode === 'phase') {
            selected.sort((left, right) => {
                const leftPhase = Number(left?.phase_sort_deg ?? left?.relative_phase_deg ?? left?.phase_deg);
                const rightPhase = Number(right?.phase_sort_deg ?? right?.relative_phase_deg ?? right?.phase_deg);
                const leftValid = Number.isFinite(leftPhase);
                const rightValid = Number.isFinite(rightPhase);
                if(leftValid !== rightValid) return leftValid ? -1 : 1;
                if(leftValid && rightValid && leftPhase !== rightPhase) return leftPhase - rightPhase;
                return channelNumber(left) - channelNumber(right);
            });
        } else {
            selected.sort((left, right) => channelNumber(left) - channelNumber(right));
        }
        return selected;
    }

    function phaseReferenceValue(channel, referenceMode = 'cyton') {
        const value = referenceMode === 'stream'
            ? channel?.phase_deg
            : channel?.relative_phase_deg;
        if(value === null || value === undefined) return null;
        const numeric = Number(value);
        return Number.isFinite(numeric) ? wrapPhaseDegrees(numeric) : null;
    }

    function advanceTrackedPhaseReference(previous, {
        frequencyHz,
        transitionSampleIndex,
        sampleRateHz,
        streamGeneration = null,
    } = {}) {
        const frequency = Number(frequencyHz);
        const transition = Number(transitionSampleIndex);
        const sampleRate = Number(sampleRateHz);
        if(
            !Number.isFinite(frequency) || frequency <= 0
            || !Number.isFinite(transition)
            || !Number.isFinite(sampleRate) || sampleRate <= 0
        ) return null;

        const cycleRemainder = value => ((value % 1) + 1) % 1;
        const reset = !previous
            || Number(previous?.sample_rate_hz) !== sampleRate
            || previous?.stream_generation !== streamGeneration
            || !Number.isFinite(Number(previous?.frequency_hz))
            || !Number.isFinite(Number(previous?.anchor_sample_index))
            || !Number.isFinite(Number(previous?.anchor_phase_cycles));
        if(reset) {
            return {
                frequency_hz: frequency,
                sample_rate_hz: sampleRate,
                stream_generation: streamGeneration,
                anchor_sample_index: transition,
                anchor_phase_cycles: cycleRemainder(frequency * transition / sampleRate),
                correction_deg: 0,
            };
        }
        if(Number(previous.frequency_hz) === frequency) return previous;

        // Carry the old oscillator to the exact tracker transition, then change
        // only its slope. A new tracked frequency must not redefine the
        // arbitrary display reference at stream-generation sample zero.
        const phaseAtTransition = cycleRemainder(
            Number(previous.anchor_phase_cycles)
            + Number(previous.frequency_hz)
                * (transition - Number(previous.anchor_sample_index)) / sampleRate
        );
        const absolutePhaseAtTransition = cycleRemainder(frequency * transition / sampleRate);
        return {
            frequency_hz: frequency,
            sample_rate_hz: sampleRate,
            stream_generation: streamGeneration,
            anchor_sample_index: transition,
            anchor_phase_cycles: phaseAtTransition,
            correction_deg: wrapPhaseDegrees(
                360 * (phaseAtTransition - absolutePhaseAtTransition)
            ),
        };
    }

    function applyTrackedPhaseCorrectionDeg(phaseDeg, correctionDeg = 0) {
        if(phaseDeg === null || phaseDeg === undefined) return null;
        const phase = Number(phaseDeg);
        const correction = Number(correctionDeg);
        return Number.isFinite(phase) && Number.isFinite(correction)
            ? wrapPhaseDegrees(phase - correction)
            : null;
    }

    function theoreticalGuidePhase(frequencyHz, referenceMode = 'cyton', cytonStreamPhaseDeg = null) {
        const frequency = Number(frequencyHz);
        if(!Number.isFinite(frequency)) return null;
        const lag = -360 * frequency * 0.004;
        if(referenceMode !== 'stream') return wrapPhaseDegrees(lag);
        if(cytonStreamPhaseDeg === null || cytonStreamPhaseDeg === undefined) return null;
        const cyton = Number(cytonStreamPhaseDeg);
        return Number.isFinite(cyton) ? wrapPhaseDegrees(cyton + lag) : null;
    }

    function polarTraceDisplayValues(values, magnitudeMode) {
        const mode = String(magnitudeMode);
        const numeric = (Array.isArray(values) ? values : []).map(Number);
        if(!['normalized', 'relative'].includes(mode) || !numeric.every(Number.isFinite)) return [];
        if(mode === 'relative') return numeric;
        const peak = Math.max(0, ...numeric.map(Math.abs));
        return peak > 0 ? numeric.map(value => value / peak) : numeric.map(() => 0);
    }

    function strongestTargetPowerContributor(amplitudesUv) {
        const valid = (Array.isArray(amplitudesUv) ? amplitudesUv : [])
            .map((amplitude, index) => ({ index, rawAmplitude: amplitude }))
            .filter(item => item.rawAmplitude !== null && item.rawAmplitude !== undefined)
            .map(item => ({ index: item.index, amplitudeUv: Number(item.rawAmplitude) }))
            .filter(item => Number.isFinite(item.amplitudeUv) && item.amplitudeUv >= 0)
            .map(item => ({ ...item, powerProxyUv2: item.amplitudeUv ** 2 }));
        const summedPowerProxyUv2 = valid.reduce((sum, item) => sum + item.powerProxyUv2, 0);
        if(valid.length === 0 || summedPowerProxyUv2 <= 0) return null;
        const strongest = valid.reduce(
            (best, item) => item.powerProxyUv2 > best.powerProxyUv2 ? item : best,
            valid[0],
        );
        return {
            ...strongest,
            summedPowerProxyUv2,
            powerShare: strongest.powerProxyUv2 / summedPowerProxyUv2,
        };
    }

    function appendBoundedPhaseHistory(history, diagnostic, options = {}) {
        const config = typeof options === 'number' ? { maximumLength: options } : (options || {});
        const nowMs = Number.isFinite(Number(config.nowMs)) ? Number(config.nowMs) : Date.now();
        const durationMs = Math.max(1000, Number(config.durationMs) || 60000);
        const limit = Math.max(1, Math.floor(Number(config.maximumLength) || 600));
        const cutoffMs = nowMs - durationMs;
        const retained = (Array.isArray(history) ? history : [])
            .filter(item => Number.isFinite(Number(item?.timestampMs)) && Number(item.timestampMs) >= cutoffMs)
            .slice(-limit);
        const rawValues = [
            diagnostic?.groups?.cyton?.phase_deg,
            diagnostic?.groups?.daisy?.phase_deg,
            diagnostic?.groups?.cyton?.concentration,
            diagnostic?.groups?.daisy?.concentration,
        ];
        const [cytonPhaseDeg, daisyPhaseDeg, cytonR, daisyR] = rawValues.map(Number);
        if(
            diagnostic?.status !== 'established'
            || rawValues.some(value => value === null || value === undefined)
            || ![cytonPhaseDeg, daisyPhaseDeg, cytonR, daisyR].every(Number.isFinite)
        ) return retained;
        const channelPhasesDeg = Array.from({ length: 16 }, (_item, index) => {
            const phase = diagnostic?.channels?.[index]?.relative_phase_deg;
            return phase === null || phase === undefined ? null : wrapPhaseDegrees(phase);
        });
        const next = [
            ...retained,
            {
                timestampMs: nowMs,
                cytonPhaseDeg: wrapPhaseDegrees(cytonPhaseDeg),
                daisyPhaseDeg: wrapPhaseDegrees(daisyPhaseDeg),
                cytonR,
                daisyR,
                channelPhasesDeg,
            },
        ];
        return next.slice(-limit);
    }

    function appendBoundedDiagnosticHistory(history, entry, options = {}) {
        const nowMs = Number.isFinite(Number(options.nowMs)) ? Number(options.nowMs) : Date.now();
        const timestampMs = Number.isFinite(Number(options.timestampMs))
            ? Number(options.timestampMs)
            : nowMs;
        const durationMs = Math.max(1000, Number(options.durationMs) || 60000);
        const maximumLength = Math.max(1, Math.floor(Number(options.maximumLength) || 600));
        const cutoffMs = nowMs - durationMs;
        return [
            ...(Array.isArray(history) ? history : []).filter(item =>
                Number.isFinite(Number(item?.timestamp_ms))
                && Number(item.timestamp_ms) >= cutoffMs
            ),
            { ...(entry || {}), timestamp_ms: timestampMs },
        ].slice(-maximumLength);
    }

    function monotonicChunkSamples(chunks, options = {}) {
        const sampleField = String(options.sampleField || 'data');
        const sampleRateFields = Array.isArray(options.sampleRateFields)
            ? options.sampleRateFields
            : ['sample_rate_hz'];
        const defaultSampleRate = Math.max(1, Number(options.defaultSampleRate) || 125);
        const startTimestampMs = Number.isFinite(Number(options.startTimestampMs))
            ? Number(options.startTimestampMs)
            : Number.NEGATIVE_INFINITY;
        const endTimestampMs = Number.isFinite(Number(options.endTimestampMs))
            ? Number(options.endTimestampMs)
            : Number.POSITIVE_INFINITY;
        const forwardGapThresholdMs = Math.max(0, Number(options.forwardGapThresholdMs) || 1000);
        const includeChunk = typeof options.includeChunk === 'function'
            ? options.includeChunk
            : () => true;
        const output = [];
        let previousTimestampMs = null;
        let previousSampleRate = null;

        for(const chunk of Array.isArray(chunks) ? chunks : []) {
            const samples = chunk?.[sampleField];
            if(!Array.isArray(samples) || !samples.length || !includeChunk(chunk)) {
                previousTimestampMs = null;
                previousSampleRate = null;
                continue;
            }
            const rateValue = sampleRateFields
                .map(field => Number(chunk?.[field]))
                .find(value => Number.isFinite(value) && value > 0);
            const rate = rateValue || defaultSampleRate;
            const stepMs = 1000 / rate;
            const observedEndMs = Number(chunk?.ts) * 1000;
            if(!Number.isFinite(observedEndMs)) {
                previousTimestampMs = null;
                previousSampleRate = null;
                continue;
            }
            const observedStartMs = observedEndMs - ((samples.length - 1) * stepMs);
            const expectedStartMs = previousTimestampMs === null || previousSampleRate !== rate
                ? observedStartMs
                : previousTimestampMs + stepMs;
            const chunkStartMs = observedStartMs - expectedStartMs > forwardGapThresholdMs
                ? observedStartMs
                : expectedStartMs;
            samples.forEach((sample, index) => {
                const timestampMs = chunkStartMs + (index * stepMs);
                if(timestampMs >= startTimestampMs && timestampMs <= endTimestampMs) {
                    output.push({ sample, timestampMs, stepMs });
                }
            });
            previousTimestampMs = chunkStartMs + ((samples.length - 1) * stepMs);
            previousSampleRate = rate;
        }
        return output;
    }

    return {
        aliasFrequencyHz,
        runRefreshSequence,
        refreshContrastCondition,
        refreshContrastLegendText,
        refreshContrastCaptionText,
        servedRefreshFold,
        servedEmulatorFolds,
        spectrogramFilterViewText,
        visibleFftHz,
        fftTickValues,
        fftFrequencyView,
        fftRangeTickValues,
        fftFocusedFrequencyGrid,
        fftPowerBins,
        fftTimeStabilityConfig,
        appendFftStabilityHistory,
        fftStabilityHistoryWindow,
        meanFftPowerSnapshots,
        spectrogramFrequencyView,
        spectrogramFftSize,
        spectrogramAnalysisConfig,
        spectrogramAnalysisWindowConfig,
        spectrogramFocusedAnalysisConfig,
        focusedPowerDensity,
        focusedPowerDensityZoomFft,
        spectrogramColorContextConfig,
        spectrogramColorBounds,
        knobDragStepDelta,
        spectrogramGridTimestampMs,
        spectrogramCoverageColumns,
        mergeSpectrogramColumns,
        interpolateSpectrogramPower,
        spectrogramTickValues,
        millisPerPixelForWindow,
        magnitudeDbUv,
        magnitudePowerUv2,
        magnitudePowerDensityUv2PerHz,
        amplitudeFromPowerUv2,
        powerDbUv2,
        meanLinearPowerSpectra,
        adaptiveYRange,
        adaptivePeakScale,
        visibleSeriesRange,
        averageChannels,
        aggregateChannels,
        streamVisualAveragingFactor,
        averageSampleWindow,
        fftMagnitudeBins,
        nearestFftBin,
        refreshAliasMeasurement,
        phaseFoldPhasor,
        wrapPhaseDegrees,
        circularPhaseSummaryDegrees,
        periodicCatmullRom,
        cycleWaveformRadialFractions,
        coherentCycleComponent,
        coherentComponentSamples,
        equivalentCyclePhaseDirections,
        targetComponentPowerVisuals,
        polarVectorRadiusFractions,
        relativeAmplitudeScale,
        sortPhaseChannels,
        phaseReferenceValue,
        advanceTrackedPhaseReference,
        applyTrackedPhaseCorrectionDeg,
        theoreticalGuidePhase,
        polarTraceDisplayValues,
        strongestTargetPowerContributor,
        appendBoundedPhaseHistory,
        appendBoundedDiagnosticHistory,
        monotonicChunkSamples,
    };
});
