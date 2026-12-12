# Protocol and Investigator Signing

This document explains the Experiment 1 protocol structure, governance policies, and the investigator review and signing procedure.

---

## 1. Protocol Architecture

Experiment 1 investigates whether Virtual Reality (VR) display refresh-rate transitions create electromagnetic interference (EMI) that aliases into EEG frequency bands.

### Key Protocol Specifications

- **Total Runs:** a Main campaign plans an even number of Runs from 8 to 24 (24 by default), set before the first Main Run in the Campaign page's **Planned Main runs** box and locked at that Run. A technical-validation campaign is an optional development tool that no step of the protocol requires (D-147); it needs a server started with `--tv-mode` and sets its own even Run count (2 to 24; the **Number of Runs** box starts at 24).
- **Run Structure:** Each Run comprises exactly 96 retained epochs divided across four refresh-rate conditions (for example, 72 Hz, 80 Hz, 90 Hz, 120 Hz).
- **Reversal Pairs:** Runs are organized into pairs (12 pairs for 24 Runs). In each pair, the odd Run presents the sequence in forward order, and the even Run presents the exact reversed presentation order to counterbalance order effects.
- **Exclusion Windows:** A waiting time (the **derived wait** from the Preparation headset response check: slowest of twelve measured settle times, times 1.5, so up to 3.0 s) is applied after every refresh-rate change to ensure steady-state conditions before analyzing EEG signals.

---

## 2. Frozen Governance Policies

To ensure scientific rigor and regulatory compliance, Experiment 1 enforces four frozen policies:

### 1. Phantom Contact Policy (Watermelon Phantom Only)
- **Target Subject:** Non-biological watermelon phantom for Experiment 1. These criteria are specific to this test bench and must **never** be used for human scalp EEG.
- **Maximum Resistance:** Every channel must measure 500 kΩ or lower.
- **Uniformity Limit:** No individual channel resistance may exceed 3× the median across all 16 channels.
- **Stability Limit:** No channel resistance may more than double between preflight and postflight checks.
- **Amplifier Railing:** Saturated or railed channels fail the check automatically.

### 2. Operational QC Thresholds (16 Items)
- Covers minimum signal amplitude, maximum allowable baseline drift, 50 Hz mains interference ceilings, packet drop limits, and sample continuity across board groups.

### 3. Impedance Measurement Method
- Specifies the automated current-injection lead-off measurement protocol implemented on the Cyton board.

### 4. Refresh Settling Window (derived)
- The waiting time after a refresh-rate change is the **derived wait** from the Preparation headset response check (the slowest of twelve measured settle times, times 1.5). It is signed here with everything else. There is no separate settling approval.

---

## 3. The Protocol Page (`/settings.html`)

The **Protocol** page shows every study setting, **read-only by default**. Nothing on it can be changed until you press **Customize**.

### Layout

From top to bottom:

1. **View switch and Customize.** Two buttons, **Real hardware** and **Emulator**, choose which set of values is shown. The page opens on **Emulator** if either the EEG board or the headset is an emulator, and on **Real hardware** otherwise (the line under the buttons says which). You can switch at any time; switching changes only what you see, not the setup.
2. **Study design**: the fixed design (refresh rates, number of Runs, epochs per Run, Run timings). All frozen.
3. **Contact policy**: the frozen watermelon-phantom contact limits and the approval records for the impedance method and the contact policy. Phantom only; never human scalp-EEG limits.
4. **Quality limits**: the 16 recording-quality limits for the view you chose (the real-hardware set or the emulator set), with where they came from.
5. **Signature**: whether the protocol is signed, who signed and when, and the **Review and sign** button (section 4 below).
6. **Advanced**: fine detail (the subject kind and, in the Emulator view, the emulator's own parameters). Closed until you open it.

Under every value there is one plain-English line saying what it does. Where nothing in the project documents a value, the line says **Not documented.** rather than guessing.

### Frozen and editable values

- **Frozen** values (marked *frozen*) never get an input box, even under Customize. The server also refuses any attempt to change them.
- **Customize** unlocks only values that are not frozen: the 16 quality limits of the view you are looking at, and the numeric emulator parameters in Advanced. Each one has its own Save button, and the server checks the value before saving. The button reads **Lock again** while Customize is on.
- Where a value came from (its *source*, and the recording it points to) is never hand-edited.
- **The 16 quality limits are set by the quality-limits recording (Preparation step 3, "Record and calculate limits", which runs the 16-channel contact check first).** Fifteen of them are shown here; the sixteenth, the display-rate limit (0.15 Hz), is written by the same press into the signed quality-limits record only, copied from the committed declared display-rate record, and has no input box. Do not retype the fifteen by hand unless you mean to: a hand-edited number no longer matches the recording it came from, and any change moves the configuration fingerprint, so the protocol must be signed again.
- The quality-limits recording length is a fixed 30 s value. It appears under **Study design** as frozen text, not an input.

- **Status and Fingerprint:** the configuration fingerprint (`SHA-256`) is shown at the top of the sections.
- **Help Links:** a link to this document is in the page header.

---

## 4. Investigator Review and Signing

Before any collection for the **Main experiment** purpose can begin, the Principal Investigator must review and sign the current protocol snapshot.

### Signing Rules and Guarantees

1. **Atomic Snapshot:**
   - The signing action captures an immutable snapshot containing:
     - Software commit hash and runtime environment
     - Active configuration fingerprint
     - Applicable hardware calibration and quality-check evidence IDs
     - Derived settling wait from the headset response check
     - Phantom contact policy and 16 operational thresholds
     - The five clock-timing figures of the newest 10-minute clock-timing recording that has them (Preparation, step 3b), if there is one. Information only: they are not compared when the software decides whether a signature is current.
     - For the Hardware system test purpose, no timing verdict is needed: the snapshot shows it as "not recorded (hardware system test; not required)" and the signature is limited to hardware system tests; the Main gate refuses it.
   - The person signing types a name once and confirms approval. **Who may sign is the lab's procedure, not the software's:** the software accepts any text of 1 to 200 characters (letters of any language, spaces, quotes and line breaks included), records it exactly as typed together with the time and the digest of the signed content, and refuses only a blank name (empty, or only spaces and line breaks) or one longer than 200 characters. It does not check the name against a list.

2. **Invalidation and Safety:**
   - If physical hardware is replaced, board firmware changes, or setup validation is re-run with different results, the existing signature becomes **No longer current**.
   - If the signature is invalidated, the Preparation checklist marks Step 5 (Sign protocol) as **Blocked**, and collection cannot start (the pre-run checks refuse) until re-signed.
   - Routine boundary contact checks executed during collection do **not** invalidate the investigator signature.

3. **When Sign is switched off:**
   - While pressing **Sign** would be refused, the **Sign** button in the **Review and sign** window is disabled and the reason is shown beside it ("Sign is not available now: …"), and in the Signature row. If a device is not connected it says so, for example "Connect the EEG board (Preparation, step 2)."
   - Fix what it names; the button comes back at the page's next check. A fully simulated (rehearsal) setup can still be signed; that signature never covers Main.

4. **Signing and the freeze:**
   - A signature taken with both devices real and a usable Cyton-Daisy timing check (Preparation, step 3b, the 25-second check) covers Main. The separate 10-minute clock-timing recording is not needed for it. It also records the **signature's validation items** (an internal record, not the result of a campaign).
   - The signature stays current across server restarts while the software, the study configuration, the recorded evidence, the board and the headset are unchanged (the 10-minute recording's figures and the information-only contact record are not compared), so it carries over the restarts around the freeze (order: [preparing.md](preparing.md), section 4).

5. **No Silent Bypasses:**
   - The application does not permit manual overrides or unverified approval records.
