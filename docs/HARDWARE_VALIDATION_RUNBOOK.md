# Experiment 1 hardware-validation runbook

Hardware-validation operations are started only from Diagnostic. The Run
page's formal collection action is reserved for the server-authoritative
`MAIN_EXPERIMENT` current slot and remains blocked until the Protocol
signature's validation items, approved operational thresholds, preregistration freeze, the
collection phase, and real devices are all present. Its separate EEG-emulator
mock rehearsal is `PIPELINE_TEST`, performs no hardware validation, and cannot
alter those gates or the formal ledger.

Diagnostics presents the checks in operator order: Board Clock & Marker, then
the Cyton-Daisy timing self-check. The empirical refresh-change settling
measurement (Workflow 5) is deleted (P6, pre-freeze batch); its saved results
stay reviewable as a removed check. The settling value Main uses comes from the
headset response check (Pre-run, step 4, D-50) and is recorded by the Protocol
signature. The former dry-hardware and phantom reversal-pair workflows are
deleted (P5, pre-freeze batch); technical-validation Runs are recorded through
the ordinary campaign on the Campaign page. Technical-validation campaigns are an
optional development tool that no step of the protocol requires (D-147); they
need a server started with `./start.sh --tv-mode`.
The default page labels every hardware workflow as a quality check with no
scientific conclusion; advanced probe cases and internal identities are
collapsed. A recommendation or completed QC result is never an approval.

The operational-QC approval panel creates the threshold record only after the investigator enters explicit values and selects supporting hardware-validation evidence. The record names its methodology and sources, provides values, units and comparison rules, identifies the investigator and approval time, and carries a verified digest. Candidate summaries and completed workflows are not approvals. No production threshold instance is supplied by the software closeout.

Begin by reviewing the active software-validation record and its applicability status. An exact Git match or investigator carry-forward resolves software applicability; a mismatch alone is a review warning and not a hardware-run prohibition. Software status does not approve technical validation, freeze operational thresholds, or enable the Main Experiment.

Technical-validation evidence is permanently QC-only. It must never be passed to scientific feature, analysis, or report services, and it must never be relabeled as empirical Experiment 1 evidence.


> **Amended by D-84.** Scientific analysis of technical-validation data stays forbidden. A complete 24-Run technical-validation campaign run with the headset at least 2 m away and not facing the phantom may be put through analysis and report in pipeline-test mode, marked as a pipeline test, never cited, with its data never joining Main. Acquisition purpose TECHNICAL_VALIDATION stays QC-only.

Native SPSS or MATLAB execution is not required for hardware-validation readiness. The release package provides software-neutral CSV and HDF5 data. SPSS and MATLAB scripts are optional import and reanalysis aids.

Before connecting equipment, confirm: the research export package is verified; software-neutral data sufficiency is verified; the package/source commit relationship is resolved; public-release metadata remains intentionally investigator-controlled; no critical/high software finding is unresolved; the tracked worktree is clean; and real-hardware validation still reports `not_started`.

## Required equipment and conditions

- Real OpenBCI Cyton+Daisy, USB dongle, and OpenBCI SD card.
- Real Meta Quest 2 with working ADB and WebXR.
- Stable dummy load suitable for all EEG inputs.
- Investigator supervision and an identified operator.
- Real-time execution at 1×. Acceleration and virtual time are prohibited.

## Operator sequence

1. Confirm the software-readiness record, compare its tested/current Git commits, and record an explicit applicability decision when they differ.
2. Connect the real Cyton+Daisy, dongle, and SD card.
3. Connect the real Quest 2 and verify ADB/WebXR.
4. Use a stable dummy load.
5. Run the Cyton AUX clock/marker capability probe.
6. Run **Cyton-Daisy timing self-check** for 25 seconds, then attach the exact
   stock-SD recording and review its QC-only reconstruction result.
7. Review packet, row, marker, clock, refresh, and boundary metrics.
8. Freeze operational thresholds only after investigator review.
9. Sign the Protocol (Pre-run, step 5); the signature records its validation
   items.
10. Review the QC-only results; do not request scientific outputs.
11. Finalize preregistration and investigator-controlled freeze records.
12. Enable `MAIN_EXPERIMENT` only after every independent gate passes.

## Physical marker and SD authority

Before a physical Main Run, the board session stops the stream, establishes
stock Cyton marker/AUX mode with `/4`, requires its positive marker-mode
acknowledgement, sends the SD duration command, and requires a response naming
the exact `OBCI_XX.TXT` board file before restarting the stream. Semantic marker
transmission then sends marker bytes only; it never repairs marker mode during
the scientific Run. At Run end the stream stops before `j`, the configured
safe-close interval completes, and `/0` restores normal operator mode. It does
not use BrainFlow's host-stream-only marker channel.

The stock Cyton+Daisy decoder accepts one 8-bit sample counter plus sixteen
signed 24-bit EEG words (17 columns), with three signed 16-bit AUX words
optionally appended (20 columns). Both shapes are one complete 250-Hz,
16-channel scientific sample. AUX presence is row metadata and never determines
EEG validity or sample rate. Only a recognized final close-truncated row is
excluded as terminal integrity evidence. Preserve the original `OBCI_XX.TXT`;
matching is by the embedded semantic signature, not by its filename alone. A
completed Run without its card remains `awaiting_sd` and must be resumed through
the same current Run authority after exact signature matching.

## Stop conditions

Stop safely and preserve the evidence if device identity is ambiguous, packets or rows are discontinuous, markers are missing or reordered, SD matching is not exact, synchronization design D cannot be verified, Quest refresh is not verified, boundary timing exceeds the reviewed threshold, raw-file integrity fails, or any QC artifact crosses the technical-validation firewall.

No result or readiness display automatically approves thresholds, promotes synchronization, freezes preregistration, or unlocks Main collection. Approval requires the separate investigator controls and the Protocol signature, which records the technical-validation set.

## Refresh-change settling

The empirical **Measure refresh-change settling time** workflow is deleted
(P6, pre-freeze batch; saved results stay reviewable as a removed check; the
method record is kept in `REFRESH_CHANGE_SETTLING_ASSESSMENT.md`). The refresh-settling value Main and
technical-validation Runs use is the headset response check on the Pre-run page
(step 4, D-50); the Protocol signature (step 5) records it with the timing
verdict, the quality limits and the contact policy as the technical-validation
set. There is no separate settling approval control.

## Watermelon-phantom contact scans

For each phantom Run: stop retained acquisition; perform the sequential CH1-CH16
N-input impedance scan; preserve the structured values and original source
evidence; restore normal SRB/BIAS/channel settings; confirm ordinary streaming is
free of rails and saturation; perform the Run; and repeat the scan postflight.
The approved policy requires every value to be at most 500 kOhm, each scan
maximum to be at most 3 times its median, and every post/pre channel ratio to be
at most 2. These limits are inclusive and use unrounded values. Any hard failure
preserves the whole attempt and retries the same frozen slot with a new attempt
identity. Do not remove a channel or inspect scientific outcomes to decide QC.

The result must be reviewed independently. The contact policy is approved
(D-06, the human researcher's decision to approve the phantom contact impedance
policy, 2026-09-05); Main readiness additionally requires approved
timing/synchronization thresholds and an approved measurement method. No
authority approves another and the software never promotes one automatically.

Contact qualification comes only from the Run's own server-recorded preflight
and postflight scans, which must belong to the exact current Run attempt and the
current method/policy authorities. The former Diagnostics phantom reversal-pair
workflow and its manual import are deleted (P5); there is no client-supplied
contact result.

## Entry from a software freeze

“Software ready for supervised impedance fixture validation” permits only the investigator-controlled fixture-planning stage; it does not mark passive-resistor, pinned-GUI, watermelon or general hardware validation complete. Confirm the checkpoint matches the clean tracked code and candidate method authority before proceeding. First record firmware identity from retained GUI/console evidence and approve the exact resistor values/tolerances, meter measurements, N/reference/BIAS topology, repeats/order and uncertainty criteria in `CYTON_IMPEDANCE_PASSIVE_FIXTURE_VALIDATION.md`.

If supervised work is later authorized, run battery-only and at 1x real time. Stop immediately on a missing/ambiguous command response, non-evaluable estimate, connection-generation change, disable/restoration failure or `recovery_required`. Do not continue acquisition and do not use global `d` as routine restore. After successful passive evidence, conduct the pinned-GUI comparison on the same board/channel/resistor/topology with explicitly matched filters and alternating repeated order. It is comparison evidence, not a correction fit. Watermelon confirmation and separate approvals remain later gates.
