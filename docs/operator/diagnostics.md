# Laboratory Diagnostics and Quality Checks

This guide explains the purpose, execution, and interpretation of the laboratory quality checks available on the **Diagnostic** page (a link at the bottom of the left side panel, no longer a main-menu tab).

---

## 1. Overview and Safety Firewalls

The **Diagnostic** page (open it from the link at the bottom of the left side panel) contains technical workflows to verify hardware capability, signal integrity, and data pipelines.

### Key Operational Principles

- **No Scientific Conclusions:** Diagnostic checks are quality verifications. They do not produce scientific results or enter experimental statistical models.
- **No Main Slot Effect:** Running a diagnostic test does **not** consume, advance, or invalidate a Main Experiment Run slot.
- **Isolated State:** Each workflow displays its previous results beside its controls. Completed results are archived under **Saved results**.

---

## 2. Software Checks (No Physical Equipment Required)

These workflows execute entirely in software on synthetic data to verify processing pipelines before involving physical subjects or hardware:

### Test 1: Check One Simulated Run
- **Scope:** Runs one complete 96-epoch synthetic session.
- **Verification:** Evaluates simulated data generation, feature extraction, filtering, and report compilation.
- **Start:** From **Preparation → Rehearsal**, where the speed (1×, 10×, or 100× max virtual) is chosen. The Diagnostic page keeps the card's history and the live progress.

### Test 2: Check the Complete 24-Run Experiment
- **Scope:** Runs all 24 frozen study Runs sequentially using synthetic data.
- **Verification:** Validates batch reporting, reversal-pair sorting, and study-level statistical pipelines.
- **Start:** From **Preparation → Rehearsal**, like Test 1. While it runs, the dashboard at the top of the Diagnostic page offers **Pause after current Run**, **Resume** and **Cancel test now**.

### Test 3: Check That Bad Data Are Rejected Safely
- **Scope:** Executes 25 automated failure injection scenarios.
- **Start:** **Run all 25 safety checks** on this page; each of the 25 checks also has its own button under **Individual checks**.
- **Verification:** Tests that corrupted packets, buffer underruns, saturated amplitudes, and dropped marker pulses are trapped safely without hanging the server or producing corrupt output files.

---

## 3. Hardware Method Checks (Real Equipment Required)

These workflows interface with physical devices to confirm hardware readiness:

### Workflow 3: Board Clock & Marker Check
- **Equipment:** Real Cyton board + USB dongle. (Daisy and SD card optional).
- **Purpose:** Checks whether board timestamps, sample counters, and software synchronization markers remain aligned across wireless streams and physical SD records.
- **Execution:** Click **Run recommended complete check** to evaluate standard marker cases. Tick **Daisy attached** and **SD ready** first if they apply, and use **Stop safely** to end a check early.

### Independent Hardware Contract: Cyton+Daisy SD Production Contract
- **Equipment:** Real Cyton + Daisy boards, microSD card, USB dongle.
- **Purpose:** Qualifies the full recording and file-closure lifecycle. Records a 3.5-minute technical validation, issues the SD close sequence, and accepts the original `OBCI_XX.TXT` file upload for bit-for-bit continuity verification.

### Workflow 4: Measure Cyton-Daisy Wireless Timing
- **Equipment:** Cyton+Daisy with physical SD card and stable input load.
- **Purpose:** Reconstructs board group values from simultaneous unaveraged physical SD samples over 25 seconds to verify inter-board packet synchronization.
- **Start:** From **Preparation, step 3b** only. **Stop the recording** is also on step 3b, shown only while it records. The Diagnostic page shows the check's status and earlier results; it has no Start or Stop.
- **Separate 10-minute recording:** step 3b also has the **10-minute clock-timing recording (information only)**, with its own Start, Stop, Recheck and figures there ([preparing.md](preparing.md)). It is not the timing check: its record is kept apart and is not among this check's earlier results. While it records, other Diagnostics tests cannot be started.

---

## 4. Retired Diagnostics (Historical Record Only)

To prevent confusion with superseded experimental procedures, the following actions have been retired from operator workflows:

- **Workflow 5 (Measure Refresh Settling Time):**
  - *Status:* **Deleted**; it was already retired.
  - *Reason:* The settling value Main uses comes from the headset response check (Preparation, step 4) and is recorded by the Protocol signature (step 5). Saved results remain reviewable under **Unassigned diagnostic records** as a removed check.
- **Workflow 6 (Complete Recording System Check) and Workflow 7 (Phantom Reversal Pair):**
  - *Status:* **Deleted**; Workflow 6 was already retired.
  - *Reason:* Neither was part of the signed technical-validation set. Saved results remain reviewable under **Unassigned diagnostic records**.

---

## 5. Reviewing Saved Results, Older Records and System Versions

- **Saved Results Index:** Provides quick navigation to saved reports, raw logs, and downloaded validation artifacts across all 7 diagnostic test profiles.
- **Current Laboratory State:** Summarizes device connectivity, software status, study phase, and operational threshold approvals.
- **System State and Versions:** Displays exact version identities for Python, backend libraries, board firmware, and operating system packages.
- **Older Records and Glossary:** The last section of the page holds the **Unassigned diagnostic records** (saved results of checks that have been removed, for review only) and a plain-language glossary.
