// Compatibility entry point for tests and older script references.
//
// Browser pages should load vr_sequence.js, vr_runner.js, and vr_aframe.js
// directly. Node tests can keep requiring this file.

(function attachVrStimulus(root) {
    if (typeof module !== 'undefined' && module.exports) {
        module.exports = {
            ...require('./vr_sequence.js'),
            ...require('./vr_runner.js'),
        };
        return;
    }

    root.VrStimulus = {
        ...(root.VrStimulusSequence || {}),
        ...(root.VrStimulusRunner || {}),
    };
})(typeof globalThis !== 'undefined' ? globalThis : this);
