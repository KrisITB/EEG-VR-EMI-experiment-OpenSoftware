# EEG Emulator Logic

## Purpose and boundary

The EEG emulator is a deterministic, BrainFlow-compatible stand-in for a 16-channel OpenBCI Cyton+Daisy system. It exists to exercise acquisition, synchronization, impedance gates, SD transfer, aliasing analysis, and failure visibility without participant data or physical EEG hardware.

The signal is an EMI bench model, not a physiological EEG generator. Its core is `SyntheticOpenBCIBoard` in `emulators/openbci.py`; `BrainFlowManager` in `eeg/board.py` adapts that board to the same application surface used by hardware.

## Data flow

```text
EEG device facade selection + activation API
    -> BrainFlowManager starts SyntheticOpenBCIBoard
    -> elapsed monotonic time determines how many samples are due
    -> one indexed authoritative source generates 250 Hz post-ADS frames
    -> Cyton+Daisy packet pairing derives the 125 Hz wireless rows
    -> raw live rows go to LSL/recording; persistent display filters feed WebSocket consumers
    -> authoritative frames go to an OpenBCI-like OBCI_*.TXT file with embedded sync events
```

The live path runs at 125 Hz and the emulated SD path at 250 Hz. Both derive from the same indexed 250 Hz generator, so their deterministic components share one time base while each output exhibits its own transfer and Nyquist folding. Pulls are capped to two seconds for live/dashboard data and five seconds for SD flushing to avoid unbounded catch-up work.

## Signal construction

For authoritative sample index `n`, time is `t = n / 250`. Each physical component is generated before the ideal ADS1299 sinc-cubed magnitude stage; the live path then applies the modeled adjacent-sample average. The model includes:

- explicit nonformal mains H1/H2/H3 components at a selectable 50 or 60 Hz fundamental, with source amplitudes 30/6/2.4 microvolts and fixed channel multipliers;
- Quest panel refresh H1/H2/H3 components when the emulated VR display is active and awake;
- deterministic indexed 3-microvolt standard-deviation acquisition-output white noise;
- an optional, explicitly nonformal impedance-barcode physical source;
- optional hard railing at 187,500 microvolts for explicit failure-path tests.

It does not currently generate physiological rhythms, 1/f background activity, cumulative drift, or signal-amplitude changes from the separately reported contact-impedance state.

Aliased frequencies are reported with the folding rule:

```text
r = abs(frequency) mod sample_rate
alias = r                    when r <= sample_rate / 2
alias = sample_rate - r      otherwise
```

This is descriptive metadata as well as observable sampled behaviour; the generator emits the original interference frequencies and sampling produces the fold.

## VR-to-EEG coupling

`QuestSyntheticDisplayAdapter` is the only Quest-to-EEG physical-state path. It reads `synthetic_active_rate_hz`, visual state, brightness, wake state, and display activity from the deterministic Quest model. Browser telemetry, frontend fields, requested conditions, nominal observations, and verification status cannot write the signal source.

When VR Emulator is active, the EEG emulator continues generating the actual synthetic Quest refresh source even if refresh verification is missing or invalid. Verification controls interval eligibility, not physics. VR Off, an inactive synthetic display, and VR Real disable this coupling. The current authoritative amplitudes are fixed per H1/H2/H3 component; visual color and brightness remain status/condition metadata and do not rescale generated samples. Real Quest evidence is descriptive in VR Real + EEG Emulator unless a separate validation mode is later approved. Real EEG is never altered.

## Contact impedance

Each channel has a seeded `SyntheticImpedanceContact`. Its impedance:

1. exponentially settles from an initial value toward a lower wet-contact value;
2. begins an exponential gel-evaporation rise after the configured onset;
3. receives two small deterministic slow variations;
4. is clamped to bounded physical-test limits.

Simulated impedance sweeps produce the same per-channel pass/fail surface as hardware-facing code. The contact model does not currently rescale the authoritative EEG components. A configured railed channel always remains a visible QC failure; it is not repaired or interpolated.

## SD recording and synchronization

`SyntheticSDCardRecorder` writes numbered `OBCI_*.TXT` files with metadata headers, 16 channels, timestamps, and an `sd_sync_events` column. It accepts OpenBCI-style duration commands and the stop command `j`.

Protocol markers are parsed and only the H1 synchronization set is compacted into `H1SYNCv1` tokens. Before a token is queued, samples are flushed to the current monotonic time; the event is then attached to the next sample index. A re-entrant lock protects file writes and marker-triggered flushes.

## State and lifecycle

`prepare_session`, `start_stream`, `stop_stream`, `release_session`, `is_prepared`, `get_board_data`, `get_current_board_data`, and `config_board` mirror the BrainFlow calls used by the application. Starting a stream resets sample clocks and the contact-age clock. Stopping or releasing also closes active SD recording.

`EEGDeviceFacade` owns explicit source selection and lifecycle state. It keeps hardware and emulator mutually exclusive while preserving selection-before-activation. `BrainFlowManager` remains the low-level resource owner: it creates LSL outlets using the active sample rate, forwards markers directly into the synthetic board, exposes emulator status, and coordinates simulated impedance and SD operations.

## Public control surfaces

The relevant application surfaces are:

- `GET /api/devices/state`, `POST /api/devices/eeg/mode`, and `POST /api/devices/eeg/activate`;
- `GET /api/status` and `GET /api/emulator/status`;
- explicit emulator mains-source frequency selection and emulator railed-channel controls; Notch and Full independently remain fixed 50/60-removal modes;
- impedance endpoints, routed to the simulated sweep when the emulator is active;
- the EEG WebSocket, which streams live and optional 250 Hz dashboard data;
- the backend-owned deterministic Quest display-state adapter.

## Reproducibility and limitations

The default random seed makes phases, contact offsets, indexed noise, and deterministic components reproducible for a fresh board instance. Signal values are indexed, so changing pull chunk boundaries does not change the generated sequence. Different control timelines still intentionally produce different files.

The emulator validates application behaviour, line-filter routing, and expected aliasing signatures. Its mains and refresh sources are explicit nonformal diagnostics; they do not establish biological realism, electromagnetic field strength, or equivalence to a physical headset/participant setup, and they cannot authorize formal acquisition or confirmatory inference.

## Source authority

The authoritative implementation lives in `emulators/openbci.py` and the active EEG runtime modules. A generated Markdown source mirror is intentionally not retained.
