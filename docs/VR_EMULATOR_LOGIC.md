# VR Emulator Logic

## Purpose and boundary

The VR emulator is a stateful stand-in for the Meta Quest 2 and for the ADB responses used by this application. It supports headless protocol and UI validation without claiming to emulate Android, the Quest display pipeline, WebXR timing, or physical headset hardware.

`SyntheticQuestHeadset` in `emulators/quest.py` is the state model. `SyntheticAdbRunner` and `QuestService` in `vr/quest_control.py` let the existing Quest control workflow operate against that state model. API and sandbox routes expose the same control surface to the browser.

## Architecture

```text
Dashboard / protocol / sandbox request
    -> Quest API or sandbox route
    -> QuestService
    -> real SubprocessCommandRunner OR SyntheticAdbRunner
    -> SyntheticQuestHeadset state (when emulator is enabled)
    -> marked synthetic response
    -> mirrored visual/refresh/brightness/wake state in EEG emulator
```

`QuestService` retains both a real command runner and a synthetic runner. Enabling the emulator resets runtime state and switches the active runner; disabling it restores the real runner. This preserves the service-level control path while preventing real ADB commands from being issued in emulator mode.

## Headset state

The synthetic headset tracks:

- enabled state, fixed synthetic serial, and model;
- refresh rate (72, 80, 90, or 120 Hz);
- brightness percentage;
- awake/asleep and stay-awake state;
- proximity state;
- browser running, immersive, and Guardian visibility state;
- current URL and current visual state.

Enabling a previously disabled emulator resets runtime defaults: 90 Hz, 100% brightness, awake, browser stopped, non-immersive, and white visual state. Status and operation payloads carry `emulated`, `synthetic`, and `source` markers so downstream artifacts cannot be mistaken for hardware observations.

## Synthetic ADB behaviour

`SyntheticAdbRunner` pattern-matches the ADB argument sequences produced by `QuestService`. It returns deterministic device listings and shell output, and mutates the headset for supported operations such as:

- brightness and refresh-rate settings;
- wake, sleep, timeout, and proximity commands;
- browser launch/stop and launch URL ingestion;
- Quest Link package enable/disable checks;
- taps, Guardian dismissal, and immersive entry;
- window/activity/VR-focus diagnostics;
- UI hierarchy dumps and screenshot capture.

This runner is intentionally an adapter for this application's known command vocabulary, not a general ADB interpreter.

## Conditions and protocol acknowledgements

Conditions accept named colours, recognised hex colours, or `NOISE`, plus a supported refresh rate. A launch URL can initialize refresh rate and the first colour from its query string.

For a protocol condition, the emulator updates its state and immediately creates a synthetic acknowledgement containing run/session identity, condition identity, sequence index, active visual/rate values, and timestamp. When disabled, it returns no synthetic acknowledgement.

Sandbox routes update the Quest state, send the equivalent command to any connected VR browser session, record markers, and mirror the resulting display state into the EEG emulator. Thus the headless Quest state and the synthetic EEG display-interference model remain aligned.

## Power, visibility, and immersive state

The emulator considers the browser visibly rendering in VR only when all three conditions hold: the browser is running, immersive mode is active, and the headset is awake. Sleeping clears immersive state. Stopping the browser clears both browser-running and immersive state. Wake restores wakefulness but does not itself launch the browser or enter immersive mode.

The EEG emulator receives wakefulness as a display-active flag. An asleep synthetic headset therefore suppresses display-refresh EMI while leaving other synthetic EEG components intact.

## Screenshots and telemetry

Screenshot requests produce a 640 x 360, 8-bit RGB PNG using only the Python standard library. Solid states use the chosen RGB colour scaled by brightness. `NOISE` uses a coordinate- and time-seeded pixel pattern. The response is marked synthetic in both payload metadata and HTTP headers.

Telemetry reports the synthetic model, refresh rate, visual state, brightness, zero frame drops, and a synthetic session/source marker. These values are state reports, not measurements of rendered frames.

## Public control surfaces

The primary endpoints are:

- `POST /api/devices/vr/mode` for source selection and `GET /api/devices/state` for source state;
- the existing Quest status, refresh, brightness, power, focus, wake/sleep, browser, immersive, and screenshot endpoints;
- sandbox condition/command/launch routes for visual and refresh control.

The dashboard module renders emulator status, switches sources, refreshes synthetic telemetry, and clearly labels the serial, model, screenshots, and state as synthetic.

## Limitations

The emulator does not reproduce display scan-out, dropped or duplicated physical frames, compositor behaviour, tracking, USB transport, Android scheduling, browser rendering, or ADB latency/failure modes. Its immediate protocol acknowledgement validates orchestration and data plumbing, not headset timing. Hardware-specific claims must be established with the real Quest path.

## Source authority

The authoritative implementation lives in `emulators/quest.py` and the active VR runtime modules. A generated Markdown source mirror is intentionally not retained.
