// Deterministic stimulus parsing and sequence generation.

(function attachVrSequence(root, factory) {
    if (typeof module !== 'undefined' && module.exports) {
        module.exports = factory();
        return;
    }
    const api = factory();
    root.VrStimulusSequence = api;
    root.stimulusConfig = api.parseStimulusConfig(root.location ? root.location.search : '');
})(typeof globalThis !== 'undefined' ? globalThis : this, function createVrSequenceApi() {
    const VISUAL_STATES = ['BLACK', 'GRAY', 'RED', 'YELLOW', 'WHITE', 'NOISE'];
    const PROTOCOL_DEFAULT_SEEDS = {};
    const PRNG_ALGORITHM = 'xmur3_mulberry32';
    const ALIASING_PROTOCOL = 'aliasing_nyquist_proof';
    const ALIASING_PROTOCOL_ALIASES = new Set(['aliasing', ALIASING_PROTOCOL]);

    function parseColors(value) {
        if (!value) return ['BLACK'];
        const colors = value.split(',')
            .map(v => v.trim().toUpperCase())
            .filter(v => VISUAL_STATES.includes(v));
        return colors.length ? colors : ['BLACK'];
    }

    function parseRates(value, fallbackRate) {
        const fallback = Number.isFinite(Number(fallbackRate)) ? Number(fallbackRate) : 90;
        if (!value) return [fallback];
        const rates = value.split(',')
            .map(v => Number(v.trim()))
            .filter(v => Number.isFinite(v) && v > 0);
        return rates.length ? rates : [fallback];
    }

    function xmur3(seedText) {
        let h = 1779033703 ^ String(seedText).length;
        for (let i = 0; i < String(seedText).length; i += 1) {
            h = Math.imul(h ^ String(seedText).charCodeAt(i), 3432918353);
            h = (h << 13) | (h >>> 19);
        }
        return function seedHash() {
            h = Math.imul(h ^ (h >>> 16), 2246822507);
            h = Math.imul(h ^ (h >>> 13), 3266489909);
            return (h ^= h >>> 16) >>> 0;
        };
    }

    function mulberry32(seed) {
        return function random() {
            let t = seed += 0x6D2B79F5;
            t = Math.imul(t ^ (t >>> 15), t | 1);
            t ^= t + Math.imul(t ^ (t >>> 7), t | 61);
            return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
        };
    }

    function createSeededRng(seedText) {
        const seed = xmur3(seedText)();
        return mulberry32(seed);
    }

    function deterministicShuffle(items, seedText) {
        const shuffled = items.slice();
        const rng = createSeededRng(seedText);
        for (let i = shuffled.length - 1; i > 0; i -= 1) {
            const j = Math.floor(rng() * (i + 1));
            [shuffled[i], shuffled[j]] = [shuffled[j], shuffled[i]];
        }
        return shuffled;
    }

    function normalizeProtocolName(value) {
        const clean = String(value || '').trim();
        return ALIASING_PROTOCOL_ALIASES.has(clean) ? ALIASING_PROTOCOL : clean;
    }

    function isAliasingProtocol(value) {
        return normalizeProtocolName(value) === ALIASING_PROTOCOL;
    }

    function sequenceFromRateArray(rates, {
        hypothesisName = ALIASING_PROTOCOL,
        durationS = 10,
        visualState = 'WHITE',
    } = {}) {
        const duration = Number.isFinite(Number(durationS)) ? Math.max(0.1, Number(durationS)) : 10;
        return (Array.isArray(rates) ? rates : [])
            .map(rate => Number(rate))
            .filter(rate => Number.isFinite(rate) && rate > 0)
            .map((rate, index) => ({
                index,
                condition_id: `${hypothesisName || ALIASING_PROTOCOL}-${String(index + 1).padStart(3, '0')}`,
                visual_state: visualState,
                rate_hz: rate,
                duration_s: duration,
            }));
    }

    function buildStimulusSequence({
        hypothesisName = '',
        colors = ['BLACK'],
        rates = [90],
        durationS = 10,
        seed = '',
    } = {}) {
        const cleanColors = (colors && colors.length ? colors : ['BLACK'])
            .map(v => String(v).trim().toUpperCase())
            .filter(v => VISUAL_STATES.includes(v));
        const states = seed
            ? deterministicShuffle(cleanColors.length ? cleanColors : ['BLACK'], seed)
            : (cleanColors.length ? cleanColors : ['BLACK']);
        const cleanRates = (rates && rates.length ? rates : [90])
            .map(v => Number(v))
            .filter(v => Number.isFinite(v) && v > 0);
        const usableRates = cleanRates.length ? cleanRates : [90];
        const duration = Number.isFinite(Number(durationS)) ? Math.max(0.1, Number(durationS)) : 10;

        if (usableRates.length > 1 && states.length === 1) {
            return usableRates.map((rate, index) => ({
                index,
                condition_id: `${hypothesisName || 'protocol'}-${String(index + 1).padStart(3, '0')}`,
                visual_state: states[0],
                rate_hz: rate,
                duration_s: duration,
            }));
        }

        return states.map((state, index) => ({
            index,
            condition_id: `${hypothesisName || 'protocol'}-${String(index + 1).padStart(3, '0')}`,
            visual_state: state,
            rate_hz: usableRates[index % usableRates.length],
            duration_s: duration,
        }));
    }

    function parseStimulusConfig(search) {
        const params = new URLSearchParams(search || '');
        const rate = Number(params.get('rate') || 90);
        const duration = Number(params.get('dur') || 10);
        const hypothesisName = normalizeProtocolName(params.get('protocol') || params.get('hypothesis') || '');
        const mode = params.get('mode') || (hypothesisName ? 'protocol' : 'sandbox');
        const control = params.get('control') || (mode === 'protocol' ? 'backend' : 'local');
        const colors = parseColors(params.get('colors'));
        const rates = parseRates(params.get('rates'), Number.isFinite(rate) ? rate : 90);
        const prngSeed = params.get('seed') || PROTOCOL_DEFAULT_SEEDS[hypothesisName] || '';
        const durationS = Number.isFinite(duration) ? Math.max(0.1, duration) : 10;
        const sequence = buildStimulusSequence({
            hypothesisName,
            colors,
            rates: mode === 'protocol' ? rates : [Number.isFinite(rate) ? rate : 90],
            durationS,
            seed: prngSeed,
        });
        return {
            mode,
            control,
            hypothesisName,
            sessionId: params.get('session') || '',
            rate: Number.isFinite(rate) ? rate : 90,
            rates,
            colors,
            durationS,
            prngSeed,
            prngAlgorithm: prngSeed ? PRNG_ALGORITHM : null,
            sequence,
        };
    }

    async function loadAliasingStimulusPayload(config, fetchImpl = null) {
        if (!config || !isAliasingProtocol(config.hypothesisName)) return null;
        const requester = fetchImpl || (typeof fetch !== 'undefined' ? fetch : null);
        if (!requester) return null;
        const response = await requester('/api/protocols/aliasing_nyquist_proof/stimulus_payload');
        if (!response || response.ok === false) {
            throw new Error('Could not load H1 aliasing stimulus payload.');
        }
        const payload = await response.json();
        const sequence = sequenceFromRateArray(payload.sequence, {
            hypothesisName: ALIASING_PROTOCOL,
            durationS: config.durationS,
            visualState: 'WHITE',
        });
        if (sequence.length !== 96) {
            throw new Error('H1 aliasing stimulus payload must contain exactly 96 epochs.');
        }
        config.hypothesisName = ALIASING_PROTOCOL;
        config.sequence = sequence;
        config.rates = payload.sequence.slice();
        config.aliasingPayload = payload;
        config.prngSeed = '';
        config.prngAlgorithm = null;
        return payload;
    }

    return {
        VISUAL_STATES,
        PROTOCOL_DEFAULT_SEEDS,
        PRNG_ALGORITHM,
        ALIASING_PROTOCOL,
        parseColors,
        parseRates,
        parseStimulusConfig,
        buildStimulusSequence,
        sequenceFromRateArray,
        loadAliasingStimulusPayload,
        createSeededRng,
        deterministicShuffle,
        normalizeProtocolName,
        isAliasingProtocol,
    };
});
