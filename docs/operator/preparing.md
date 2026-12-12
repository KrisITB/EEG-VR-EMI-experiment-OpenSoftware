# Preparing for an Experiment Session

This guide describes how to prepare the laboratory equipment and verify the Preparation checklist before starting an experiment session.

---

## 1. Power and Equipment Setup

Before opening the software, confirm that the physical equipment is powered and ready:

1. **Cyton and Daisy Board:**
   - Ensure the Cyton and Daisy boards are securely connected in the 16-channel configuration.
   - Insert a formatted microSD card into the Cyton board card slot if SD recording is planned. **Start Main with a freshly formatted SD card of at least 8 GB.** (The software does not check the card's free space.)
   - Connect the battery pack (3–6 V DC). Slide the power switch to the **PC** position.
   - Confirm that the blue LED illuminates steadily.
   - Plug the OpenBCI USB dongle into a USB port on the workstation. Slide the dongle switch to **GPIO_6** (normal operating position).

2. **Meta Quest Headset:**
   - Power on the Meta Quest headset and ensure the battery is charged above 50%.
   - Connect the headset to the workstation via USB cable or ensure it is connected to the dedicated laboratory Wi-Fi network.
   - Confirm that developer mode / ADB debugging is authorized. Nobody wears the headset, and you do not need to confirm the Guardian boundary by hand.
   - Open the **VR Flightdeck** and press **Connect headset** in the **Headset Connection** card at the top of its connection section. On success the card reads "Headset connected and prepared for the experiment." The software prepares the headset over the USB cable: it keeps the headset awake, pauses the Guardian boundary service, notes the headset's previous settings, and then reads every setting back to check it took.
   - If the page says **"headset not prepared: <setting>"**, the connection is not green. Do not go on; fix the cause (check cable, power, ADB authorisation) and press **Connect headset** again.
   - The headset stays prepared through the headset response check, the pre-run checks and every Run. It is **not** put back to normal between Runs.
   - **Disconnect headset** (same card) puts the headset's normal settings back and reads them back; the card reads "Headset disconnected and its settings restored.", or says some settings could NOT be restored. The same restore happens automatically at campaign end, stop, abort, failure and server shutdown. After a crash, the next **Connect headset** restores any leftover settings first.
   - The pre-run checks refuse, with a plain reason, if the headset is not prepared.
   - Headset tracking itself is not switched off. The preparation only stops the Guardian boundary prompt from interrupting the display.

   > Experiment 1 measures EMI associated with the display refresh-rate conditions. It makes no claim about EMI from the tracking cameras, positional tracking or the Guardian service. Their operation, including the cameras' sampling rates, is neither manipulated nor characterised.

3. **Phantom / Watermelon Setup (Experiment 1):**
   - Prepare the watermelon phantom with the 16-channel electrode montage according to standard 10–20 placement.
   - Ensure conductive gel is applied consistently to all electrode sites.
   - Connect the reference and ground electrodes to their designated positions.

**Start the server normally for Preparation:** `./start.sh` with no option (Windows: `.\start.ps1`). Two options are off unless given: `--tv-mode` (`-TvMode`), which switches on the optional technical-validation campaigns, and `--allow-freeze` (`-AllowFreeze`), which lets **Freeze for Main** be pressed (section 4). Neither changes any file, so a restart with or without them leaves your signature and check records current.

**Main test mode.** To rehearse the real Main start to finish without touching the real study, start the server with `./start.sh --main-test-mode`. What it records is not study data. See `docs/operator/main-test-mode.md`.

---

## 2. Opening Preparation and Selecting Purpose

Navigate to the **Preparation** page on the top navigation bar.

1. **Session Purpose:**
   - In the **Purpose** dropdown, select the purpose for the upcoming session:
     - **Rehearsal (simulated, no real data):** For operator training or software verification. Runs entirely on synthetic data with no physical hardware required.
     - **Preparation (rig check):** the real-hardware purpose used to check the rig and sign. On a server started with `--tv-mode` the same purpose is labelled **Hardware system test** and can also start a technical-validation campaign (an optional development tool). Without `--tv-mode` it starts no campaign.
     - **Main experiment:** For formal empirical recording sessions. This purpose requires real hardware on both devices and signed investigator approvals.
   - Every checklist step automatically scopes its requirements to the selected purpose.
   - The purpose follows the devices. With both devices real and before the freeze it is the rig check; after the freeze, with a current signature that covers Main, **Main experiment** is selected by default.

---

## 3. Preparation Checklist Steps

Execute the checklist steps in order:

### Step 1: Purpose
- Confirms the active session scope. Status shows the selected purpose (for example, **Rehearsal** or **Main experiment**).

### Step 2: The Two Devices
- Checks whether both the EEG board and the Quest headset are connected and communicating.
- **The two devices** refers to the OpenBCI board and the Quest headset.
- If either device is unreachable, the status shows **Blocked** with an explanation (for example, `EEG board is not reachable; Quest headset is not reachable`).
- Use the **Connect both devices (REAL board and REAL headset)** button to switch the EEG source and the VR source to Real
  directly (the same switches as the sidebar; no Flight deck visit). Each device's result is shown on
  the row and in the Preparation console; a failure is not retried automatically.

### Step 3: Set Recording-Quality Limits
One press of **Record and calculate limits** does both jobs, in order: first the contact check, then the quality-limits recording. This step is **not optional** for the purposes that need it: there is no separate contact check to press, and no separate contact row on this page. Electrode contact is checked here, inside this one press, and again automatically at the start of every Run.

1. **Contact check (first, automatic):**
   - Measures electrode contact quality across all 16 channels on the phantom, on the current connection. The progress line reads "checking electrode contact, channel n of 16".
   - For the Experiment 1 watermelon phantom, every channel must measure within the frozen phantom contact policy (`≤ 500 kΩ` absolute limit, `≤ 3×` median limit).
   - If any channel fails, **nothing is recorded and no limits are written**:
     - The page says "Nothing was recorded" and names each failed channel as **re-gel CH n**.
     - Under the button, the step lists each channel's measured resistance, with the failed channels marked **re-gel**.
     - The failed record is preserved for audit purposes.
     - Re-gel the named channels and press **Record and calculate limits** again.
2. **Operational thresholds capture (only if every channel passed):**
   - Records a baseline sample to measure 16 operational quality thresholds (including noise floor, line noise, and packet timing) plus clock synchronization.
   - The recording length is fixed at **30 seconds**. It is shown as plain text, not an input; the server uses the frozen configuration value. The recording must yield at least 5 sync anchors; if it gives fewer, report it rather than changing the value.
   - The progress line shows "Step 1 of 2" (contact, channel n of 16) then "Step 2 of 2" (recording), each with an elapsed clock and time left. The server holds this, so a reloaded page or a second browser shows it too.
   - Status displays **Captured** once limits are calculated and confirmed. For Rehearsal purpose, thresholds are not required.
   - The same press also writes the **sixteenth limit, the display-rate limit** (0.15 Hz: a Run whose headset rate is more than this from the declared display rate fails quality control; exactly 0.15 Hz passes), into the signed quality-limits record. It is copied from the committed declared display-rate record, not typed in, and it is not one of the values on the Settings page. Main judges every Run with the value in the signed record.
3. **Limits made before the display-rate limit was kept in the record:** a quality-limits record made before 29 Nov 2026 has no display-rate limit. Main readiness then shows *The signed quality-limits record has no display-rate limit (the sixteenth quality limit) ... Press Record and calculate limits again (Preparation, step 3).*, Main will not start, and a Run judged with such limits fails quality control with the same sentence. Press **Record and calculate limits** again, then sign the protocol again.
4. **Limits made on an earlier software version:** if the limits on record were made on a different software version, they cannot be used. The step then shows one information line, for example: *Limits on record: captured 20 Nov 2026 at 09:15 UTC on software a1b2c3d4; protocol last signed by <name> on 20 Nov 2026 at 10:02 UTC. They do not match this software version: press Record and calculate limits.* The line is information only: it does not let the old limits be used and does not switch on Sign or any other button. Press **Record and calculate limits** to make new limits. The Preparation console says the same once (the Policy and approvals check), not on every refresh.

### Step 3b: Cyton-Daisy timing check
Step 3b holds **two separate recordings**, each with its own card file:

- the **25-second timing check** (first, this part). It sets the step's status, and a signature that covers Main needs it;
- the **10-minute clock-timing recording** (second, [below](#step-3b-second-part-the-10-minute-clock-timing-recording-information-only)). It is information only.

**Order, so that the card comes out only once:** run the 25-second check; leave the card in and run the 10-minute recording straight after it; then take the card out once, **copy both card files**, and press each recording's own **Recheck**.

- **Start 25-second timing check** records 25 seconds from the real EEG board after you tick its three confirmations. It does not touch the headset.
- **Stop the recording** appears only while the recording runs. Pressing it cuts the recording short; the row says "Stopped. The recording was cut short and gives no timing result." If the stop fails, the row says "Could not stop the recording" and that it may still be running, and the button stays.
- The Diagnostic page only shows this check's status and earlier results; it has no Start or Stop.
- **When the row reads "Live recording complete. This check's card file is OBCI_xx.TXT. If you will also run the second recording below, do that first and leave the card in. To finish: …"** the live 25 seconds are done and the step is *awaiting SD*. The row names the card file this check wrote (the name the board reported when the card file was opened) once the page has it, a few seconds after the recording ends; meanwhile the row says it is reading the name the board reported. Only if no name arrives does it say the board did not report its number: it then shows `OBCI_xx.TXT`, and the file is the newest OBCI file on the card. Wait for the name or for that message. If you run the 10-minute recording (below), do it now and leave the card in. Then do this, in order:
  1. Switch **EEG** to **Off** in the UI.
  2. Slide the Cyton board power switch **OFF**.
  3. Take the microSD card out and copy the card file the row names (and, if you ran it, the card file the 10-minute recording's block names) into the folder `data/sd_dropzone/` inside the repository folder (the folder that holds `start.sh`). In Main test mode the folder is `main_test_root/data/sd_dropzone/` inside the repository folder instead.
  4. Put the card back in the board and slide the board power switch **ON**.
  5. Set **EEG** back to **Real** (Connect).
  6. Press **Recheck matched SD**. The press itself scans the drop folder for that one file, attaches it to this check's Run (with the same matching rule as the Data Management SD scan), then rechecks. It attaches no other file to any Run, and you do not need the Data Management **Scan** for step 3b. Nothing is scanned when the page opens.
  - If you ran the 10-minute recording, also press its **Recheck matched SD (10-minute recording)**. The two Recheck buttons are separate; neither attaches the other recording's file.
  - **Choose SD file** (on the step, available while it is awaiting the card file) can replace the copy in point 3 and the press in point 6: after point 2, take the card out and choose the card file the row names. The software copies it into the drop folder, checks only that file, shows the result, then rechecks. Still do points 4 and 5. The chosen file is attached to whichever waiting Run it matches, which can be a Run other than this check, so choose the file the row names.
  - After the press the row starts with one line saying what happened: **"Recheck: attached OBCI_xx.TXT."**, **"Recheck: OBCI_xx.TXT not found in the drop folder."** (copy the file and press again), **"Recheck: OBCI_xx.TXT was refused: …"** (for example a full card file, `card_file_full`; that file cannot be used, run the check again), **"Recheck: not scanned: a recording is running."** or **"… an SD scan is already running; press again when it ends."**. Once the file is attached the step reads **Done** when the timing result is usable.
  - Step 3b stays "awaiting SD" through EEG Off and EEG Real. Steps 2 and 3 are not made stale by reconnecting the same board: *expected, to be confirmed at the rig* (not stated elsewhere in the docs or settled by the code). Card handling here follows the same safe-removal rule as [collection-and-recovery.md](collection-and-recovery.md) (board OFF before the card comes out) and the same drop zone as [technical-validation-campaign.md](technical-validation-campaign.md) (copy `OBCI_*.TXT` into `data/sd_dropzone/`).

#### Step 3b, second part: the 10-minute clock-timing recording (information only)
The block **10-minute clock-timing recording (information only)** sits under the 25-second check. It is a second recording with its own card file. **It has no pass or fail.** It does not change step 3b's status or colour, and Sign, the freeze and Main do not wait for it.

- **Before starting:** tick the block's own three confirmations (Daisy attached, SD card ready, electrodes on the phantom with live traces that vary). The board must be the real board and no other recording may be running. While **Start 10-minute recording** is disabled, the reason is written under it.
- **Start 10-minute recording** records about 10 minutes (600 seconds) from the real EEG board, over the wireless link and onto the SD card, and sends timing markers to the board (one every 10 seconds between a start and an end marker). It does not touch the headset. Do not touch the board or the phantom. The block shows the seconds recorded; a reloaded page shows the same.
- While it records, other Diagnostics tests cannot be started.
- **Stop the 10-minute recording** appears only while it records. A stopped recording gives no timing information; start it again when ready. If the server restarts during the recording, the block reads **Interrupted**: start a new one.
- **When the block reads "Waiting for the SD card":** the line **"This check writes two card files: copy both"** names both files (a name can appear a few seconds after the recording ends). Do the card steps of the first part once: EEG **Off**, board **OFF**, take the card out, copy **both** files into `data/sd_dropzone/`, card back, board **ON**, EEG **Real**. Then press **Recheck matched SD** (25-second check) and **Recheck matched SD (10-minute recording)**.
  - **Recheck matched SD (10-minute recording)** scans the drop folder for this recording's file only and attaches it to this recording only. Reading the file can take tens of seconds.
  - **Choose SD file (10-minute recording)** copies the chosen file into the drop folder, then runs this recording's Recheck. If the page knows this recording's file name and you choose another, nothing is copied; choose the file the line names.
  - The block says how the Recheck ended, for example that the file is not in the drop folder (copy it, press again), that another card scan or a recording is running (wait, press again), that the file cannot be used, or that the figures are incomplete (see **Reason**).
- **The result:** five lines, one for each Main clock-timing limit: the live-stream loss rate (live-stream rows lost compared with the card, per million), and the RMS, median, 95th-percentile and largest synchronization residual. Each shows the measured value, the signed limit, and **within limits: yes**, **within limits: no**, **not measured** (no value) or **not compared** (no readable limit). Below them: how many markers were matched, a **Reason** line where something could not be computed, and **"Information only: Main applies these limits to every Run."**
- The figures go into the signature record if you sign afterwards, as information. They never make a signature stale.

*Expected, to be confirmed at the rig:* the card copy, Recheck and the figures of this recording have not yet been run with a real card.

### Step 4: Headset Response Check
- One button, **Run headset response check**, runs the whole headset check: it enters the immersive view, checks the screen is white, makes the twelve refresh-rate changes, then leaves the immersive view. The old separate "Headset immersive check" step is gone.
- It sends real commands over the USB cable to the Quest 2 and does not touch the EEG board; the page asks you to confirm the Quest is on, on the cable, and not being worn.
- While it runs the row shows the stage, how many of the twelve changes are done, an elapsed clock and an estimated finish (**no estimate yet** the first time). The server holds this, so a reloaded page or a second browser shows it too.
- When it passes the row states **derived wait X s — this is the value you sign**.
- If it fails, the row and the Preparation console name the stage it stopped at in plain English.
- **The pre-run checks do not check this record** (technical validation and Main): each Run checks the headset at its own start (wake, verified entry into the immersive view, and the Run stops before any stimulus if the headset is not lit). **Signing (step 5) still needs a passing, current headset response check**: it supplies the derived wait that is signed, and the pre-run checks' refresh-settling check reads that signed wait.
- If you press **Record and calculate limits** (step 3) after this check passed, the study configuration changes and the row turns amber: **Not current — run again**. Run the check again before signing. (Do the limits first and the headset check second, and this does not happen.)

### Step 5: Sign Protocol
- Press **Sign protocol** to open the Protocol page, then review and sign the whole protocol once (method, contact limits, quality limits and the derived wait from step 4). For a signature that covers Main, step 3b must read **Done** first.
- While pressing **Sign** would be refused, the **Sign** button (Protocol page, **Review and sign**) is disabled and the reason is shown beside it (for a missing device, for example, "Connect the EEG board (Preparation, step 2)."). Fix what it names; the button comes back by itself.
- The row reads **Recorded** once a current signature is on record. If it is missing, the status displays **Blocked** with the reason.

### After Step 5: Start is on the Campaign page

Preparation ends at Step 5. It is the one-time rig check and sign-off. **Start / Continue / Stop, Resume, campaign progress, pair-repeat recovery and the card data import are on the Campaign page**.

- At the top of the Campaign page, a box tells you whether Preparation is complete **according to the server**. When it is complete it shows the signature's short **digest**, the **time** it was signed and **who signed it**. When it is not complete it shows the link **"Preparation not complete — open Preparation"**, and Start stays switched off. The server also refuses Start (and Resume) without a current signature for the purpose, whatever the buttons look like.
- If the box warns that the signed protocol "may no longer match this set-up", something changed after signing. Go back to Preparation and sign again before the next Run.
- **Without `--tv-mode`, the rig check ends here:** for **Preparation (rig check)** the Campaign page offers no Start and says so. What follows applies to Main, and to a technical-validation campaign on a server started with `--tv-mode`.
- Press **Start**. There is no separate step for the pre-run checks: they run when you press Start (about 10-20 s), and again at the start of every Run, and at every **Resume** of a paused campaign. They need no contact record (each Run checks electrode contact with its own start scan) and no headset response check record (each Run checks the headset at its start). If a check fails nothing is started, and the Campaign page lists the eight checks, which one failed and what to do; fix it and press Start again. There is no boundary-calibration step. The board's marker mode and settings are checked inside each Run's own start window, so the pre-run checks send nothing to the board.
- Then **Start a NEW collection** unlocks (Main, and Hardware system test with `--tv-mode`: one press starts the whole campaign; the first Run's scan happens at collection start).
- The purpose you chose in Step 1 is held by the server. The Campaign page shows it, Start and the pre-run checks use it, and every other screen (and a reloaded page) shows the same one. It is locked, with the reason shown, while a campaign is running or paused.

---

## 4. From Preparation to Main: the freeze and the restarts

The freeze is made once and **cannot be undone**. It works only on a server started with `--allow-freeze`. No technical-validation campaign is needed for it (D-147). Follow this order:

1. **Start normally:** `./start.sh`.
2. **Preparation:** steps 1 to 5 in order, including step 3b (its card file too, so the step reads **Done**; the 10-minute recording straight after the 25-second check, one card removal for both files).
3. **Sign** (step 5).
4. **Stop the server** (Ctrl+C in its terminal).
5. **Start with the freeze option:** `./start.sh --allow-freeze` (Windows: `.\start.ps1 -AllowFreeze`).
6. **Connect both devices** (step 2), then in the **Freeze for Main** card press **Check what the freeze would record**. If it lists reasons the freeze would be refused, deal with them. Then press **Freeze for Main** and confirm once.
7. **Stop the server.**
8. **Start normally:** `./start.sh`.
9. **Connect both devices** again. On the Campaign page, check that **Planned Main runs** shows 24 (the preregistered count; 24 is filled in) before Run 1, then run **Main**. Freeze first: the box shows the Main count only once the purpose is **Main experiment**, which the freeze makes available, and the count locks at the first Main booking, not at the freeze.

**The freeze record for the registration.** Any time after the freeze, run `.venv/bin/python -m tools.registration_export --out <folder>` in the project folder (on Windows: `.venv\Scripts\python.exe -m tools.registration_export --out <folder>`), for example `--out registration_freeze`. Nothing else needs to be typed: it finds the study's records by itself. It only reads: it changes nothing in the study and needs no devices or server. It writes into that folder a short PDF, `FREEZE_RECORD_<date>.pdf`, that lists in plain words what the freeze recorded (software and release, devices, the sixteen quality limits, the declared display rates, the contact policy, settling, your signature, and the digests, including the freeze record digest the results report cites in its Appendix C; the attached JSON files hold internal fields beyond those printed), exact copies of the records it was made from as JSON files, and a `SHA256SUMS` file that lets anyone check the copies. Attach the PDF and the JSON files to the registration. Three of the copies (the current study state, its journal and the protocol signature store) show the state at the time of export and no freeze digest covers them; the signature store holds the whole approval and signature history. If the study is not frozen yet, it says so in one sentence and writes nothing; if the folder already holds these files, it also writes nothing. The same step is in the README, section 6b.

**What stays valid across the restarts.** The quality-limits record, the timing check, the headset response check record and your signature are stored on disk. They stay current while the software (runtime files), the study configuration, the EEG board (same firmware) and the headset are unchanged; the two start options change none of these. You do **not** repeat steps 3 to 5.

**What you do repeat after each restart:** **Connect both devices**. Stopping the server releases the board and puts the headset's normal settings back, and both the freeze and Main need the devices connected.

**Between Sign and the freeze, change nothing.** A software update, a changed setting, or running step 3, step 3b's 25-second check or step 4 again makes the signature stop being current: repeat what Preparation names and sign again before the freeze. (The 10-minute recording's figures are not compared: they never make a signature stale.)

**The freeze card without `--allow-freeze`** still checks and shows what the freeze would record, says "Start the server with --allow-freeze to freeze.", and its button stays disabled. The freeze is accepted from the development or the technical-validation study phase.

---

## 5. Button colours

| Colour | Meaning | Examples |
|---|---|---|
| Blue (the style of **Run headset response check**) | A step you must do to reach and run Main | Connect both devices, Record and calculate limits, the timing check Start and Recheck, Run headset response check, Sign protocol, Start a NEW collection, Resume, Analyse |
| Light blue | Optional information | Check what the freeze would record, Open Main Experiment page, Show detailed server checks |
| Plain (dark in dark mode, white in light mode) | Rarely used | Disconnect headset, Start Mock Run |
| Red | Stop, end, abort or delete | Stop this Run now, End campaign, Stop the recording |
| White, prominent (with a dark border in light mode) | The one-way freeze | Freeze for Main |

A disabled button looks faded whatever its colour; the reason is written near it where the page gives one.

---

## 6. Glossary of Terms

- **Campaign:** The whole collection, made of Runs (a Main campaign is its planned number of accepted Runs: an even number from 8 to 24, 24 by default; a technical-validation campaign, an optional development tool that needs `--tv-mode`, sets its own number).
- **Run:** One uninterrupted recording sequence of all 24 permutations, exactly 96 retained epochs. The Run is the unit of replication.
- **Permutation:** One ordering of the four refresh-rate conditions, each shown for one epoch, so a permutation is 4 epochs (24 permutations x 4 epochs = 96 epochs per Run).
- **Epoch:** One retained 10-second recording interval under one condition.
- **Campaign page:** The screen where the campaign is run (Start, Resume, progress). **Preparation** is the separate page for the one-time rig check and sign-off before it.
- **Phases:** pre-campaign, pre-run, post-run and post-campaign name the stages of work before and after the campaign and each Run.
- **Condition epoch:** A single defined stimulus presentation within a Run.
- **Reversal pair:** An odd Run followed by its exact reversed sequence in the subsequent even Run.
- **The two devices:** The OpenBCI Cyton/Daisy EEG recording board and the Meta Quest VR headset.
