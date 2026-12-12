# Emulation, Hardware Modes, and Dry Runs

The EEG and Quest source selectors are independent. Each can be `Emulator`,
`Off`, or `Real`, and an active real route takes priority over its emulator.
Switch through `Off` when changing sources so the previous connection is fully
torn down.

## Supported combinations

1. EEG emulator + Quest emulator: complete no-hardware pipeline test.
2. EEG emulator + real Quest: exercise provisional real ADB/WebXR evidence;
   synthetic Quest-to-EEG display coupling is disabled by default.
3. Real OpenBCI + real Quest: hardware path; formal Experiment 1 remains blocked.

The real Quest runs standalone. `adb reverse tcp:8000 tcp:8000` exposes the
local WebXR page, and deterministic immersive entry launches Oculus Browser,
polls VR focus, and taps the center of one stereo eye. A frame-center tap lands
on the stereo seam and is intentionally avoided. Quest Link may take VR focus;
the hardware workflow disables that package temporarily and restores it during
cleanup.

## Synthetic signal

The OpenBCI emulator is an EMI bench signal, not participant EEG. It generates:

- nonlinear 50/60 Hz mains coupling with second and third harmonics;
- Quest display-refresh fundamentals and harmonics only from the active
  deterministic Quest emulator's physical state;
- a bounded contact-gel impedance coupling factor that settles and then rises;
- a common pickup path plus electrode-specific geometry components.

The live path is sampled at 125 Hz and the synthetic SD path at 250 Hz from the
same deterministic function. During protocol runs the SD file receives compact
`H1SYNCv1` condition/stabilization events and is passed through the same import,
marking, pairing, and report code as hardware data.

## Railed-channel dry runs

The emulator can intentionally rail channels with
`EEG_EMULATOR_RAILED_CHANNELS` (the `POST /api/emulator/railed_channels` route was removed 2026-11-24). This is
useful only for testing failure visibility.

Railed channels fail the pre/post impedance and preregistration QC gates. The
run is excluded in full and cannot be overridden, interpolated, reconstructed,
or used in confirmatory analysis. Clear the railed-channel setting and repeat
the acquisition to obtain an eligible dry run.

## What a successful dry run verifies

- 96 counterbalanced retained epochs and excluded WHITE verification boundaries;
- live LSL and board-side SD synchronization;
- one contact-impedance ceiling, read from the versioned policy record, on the synthetic path as well as the phantom path; by recorded decision D-10 (2026-09-05) the superseded 6/10 kOhm wet-scalp pair is no longer applied or published anywhere, and survives only as annotated history in `experiment_manifests/experiment1_phantom_contact_impedance_amendment.v1.json`;
- complete, finite live and SD epoch pairs;
- symmetric 1 s edge crop on both streams;
- all three filter states, Welch/multitaper PSD, and preregistered statistics;
- report and aggregate epoch-pooling artifacts.

An ADB, timing, impedance, rail, sync, or missing-data failure remains visible
in the manifest/UI and prevents analysis rather than being repaired silently.
