# Collection and Recovery Procedures

This guide details the procedure for executing empirical data collection and recovering safely from unexpected hardware interruptions, adhering to the boundary scan schedule and reversal-pair recovery rules.

Main runs on a server started normally (`./start.sh`), after the freeze (order: [preparing.md](preparing.md), section 4). After every server restart press **Connect both devices** first. Technical-validation campaigns are an optional development tool that needs `./start.sh --tv-mode`; none is part of the protocol (D-147).

---

## 1. Starting Collection

The screen where the campaign is run is the **Campaign page** (tab **-=CAMPAIGN=-**).

Once the Preparation checklist (Steps 1 to 5, ending with **Sign protocol**) is complete and the **Campaign page** (the **-=CAMPAIGN=-** tab) shows **Preparation complete.** with the signature digest, time and signer, **Start** is available there. There is no separate Arm step: the pre-run checks run when you press Start, and again at the start of every Run. If a check fails nothing is started and the Campaign page shows which check failed and what to do.

1. Click **Start a NEW collection** in the "Start, continue or stop" part of the Campaign page. While a campaign is running, stopping or paused this button is greyed out and says why ("Collection in progress", or "Paused: use Resume"); a paused campaign continues only through **Resume**. While a campaign is active the **Number of Runs** box shows that campaign's own number and is locked ("Fixed for this campaign.").
2. Confirm the active Run identity (for example, `Run 01 of 24`; an optional technical-validation campaign, which needs a server started with `--tv-mode`, shows its own count, for example `Run 01 of 8`). Note that the first Run's contact scan executes automatically at collection start.
3. Main has no separate **Start Run** button: pressing **Start a NEW collection** starts the whole campaign, and each Run starts by itself when the one before it ends (its pre-run checks run first). To stop at a safe point press **Pause after this pair** (the pair in flight finishes) or **Stop this Run now** (asks first). After a pause or stop, press **Connect both devices** (Preparation step 2), then **Resume**. To finish the collection press **End campaign** (see below). The Campaign page's Start button is for a Mock Run only.
4. The Run monitor displays:
   - Current condition epoch and presentation frequency
   - Active epoch counter (e.g. `Epoch 14 of 96`)
   - Real-time time-series and power spectral density traces
   - Buffer continuity and packet reception counters

**How many Main Runs.** **Freeze first, then set Planned Main runs before Run 1.** The box shows the Main count only while the purpose is **Main experiment**, and Main becomes a purpose only after the freeze (both devices real and a current signature that covers Main). The count locks at the first Main booking, not at the freeze. Before the first Main Run, the **Planned Main runs** box on the Campaign page is where you choose how many Runs the Main collection plans: an even number from 8 to 24 (24 is filled in). The number is saved when you press **Start a NEW collection** and recorded when the first Main Run starts; after that the box is locked and shows the recorded number. Any other number (odd, below 8 or above 24) is refused and nothing is started. Main test mode uses the same box.

**Recording a pair again after the last planned Run.** When every planned Main Run is recorded, the collection waits for the card files. If a pair is set aside after that (a Run failed its quality check after the card import, a card file was unusable, or the pair had to be repeated), the Start button reads **Record the pair again** (or **Record the 2 pairs again**, and so on) and names every set-aside pair. Pressing it runs the pre-run checks and records each set-aside pair again in full, odd Run first; the other Runs are kept. It is not offered (and is refused) when nothing is set aside, once the statistical analysis has started, or while a Run is being recorded.

**Ending a Main collection.** A paused Main collection continues only through **Resume**; **End campaign** finishes it instead. There is no name box: End records the name on the latest protocol signature, and its confirmation asks **"End as <signer>? Press only if you are <signer>."** (D-156). Press it only if that is your name. End is refused while a Run or its pre-run checks are in progress. In Main test mode, End is also offered when the test collection is complete (D-157). End keeps every accepted Run and deletes nothing. After End, Main in this data folder is finished; there is no new or continued Main collection. Order and what to save first: [finishing a campaign](finishing-a-campaign.md).

---

## 2. Boundary Contact Scans

Data integrity across all 24 empirical Runs is governed by **one 25-scan boundary schedule**, optimizing participant comfort while strictly enforcing contact quality:

1. **One 25-Scan Schedule:**
   - A complete 24-Run empirical collection requires exactly 25 boundary contact scans under uninterrupted conditions: Scan 01 precedes Run 01, Scans 02 through 24 sit between successive Runs, and Scan 25 concludes Run 24.
2. **Dual-Role Boundary Scans:**
   - A boundary scan between successive Runs serves two roles simultaneously: it functions as the post-scan of Run $N$ and the pre-scan of Run $N+1$ while applicable.
   - For example, Scan 02 validates that electrode contact remained stable through Run 01 and also certifies baseline contact quality for starting Run 02.
3. **When Sharing Ends:**
   - Dual-role boundary sharing applies strictly while continuity is unbroken.
   - Boundary sharing ends immediately if any of the following events occur between or during Runs:
     - **Pause** (operator pauses the experiment)
     - **Reconnect** (board wireless link lost or reconnected)
     - **Re-gel** (operator adjusts or re-gels any electrode)
     - **Fail** (contact scan or run fails quality limits)
     - **Abort** (run aborted by operator or system alarm)
     - **Retry** (repeating an interrupted or invalid run)
   - When sharing ends, the previous scan cannot serve as the pre-scan for the next Run; a fresh, independent contact scan must be executed and passed before the next Run can start.
4. **Exclusion Separation:**
   - Contact qualification scans are distinct from empirical recording intervals. No retained epoch ever overlaps with an active contact scan.

---

## 3. Handling Stream Loss and Connection Interruptions

If communication with either device is interrupted during a Run:

### EEG Stream Interruption
- **Detection:** The system detects missed packets or radio link failure within 500 ms.
- **Immediate State:** The recording is paused immediately to avoid acquiring ungrounded or out-of-sync signals.
- **Visible Notification:** A high-visibility banner informs the operator:
  `"Recording could not finish. EEG board stream was interrupted. Check dongle USB connection and restart Run."`
- **Recovery:**
  1. Inspect the physical USB connection to the dongle and verify battery voltage.
  2. Re-establish connection on the EEG flightdeck.
  3. Because reconnect ends boundary sharing, execute a fresh contact check before restarting.
  4. Follow the reversal-pair recovery rule below.

### VR Link Loss
- **Detection:** If the Meta Quest headset loses tracking, enters standby, or exits the immersive WebXR view.
- **Immediate State:** Stimulus presentation pauses automatically.
- **Visible Notification:**
  `"VR presentation paused. Headset tracking or focus was lost. Disconnect and reconnect the headset (this re-applies the preparation)."`
- **Recovery:** Nobody wears the headset. If the page says "The headset is showing its tracking message. Disconnect and reconnect the headset (this re-applies the preparation)", go to the **Headset Connection** card at the top of the **VR Flightdeck** connection section, press **Disconnect headset**, then **Connect headset**. Connect re-prepares the headset (keeps it awake, pauses the Guardian boundary service) and reads every setting back. If it says "headset not prepared: <setting>", the connection is not green; do not proceed. The pre-run checks refuse, with a plain reason, while the headset is not prepared.
- The headset stays prepared across Runs and is not restored between them. Disconnect, campaign end, stop, abort, failure and server shutdown restore its normal settings and read them back; after a crash the next Connect restores leftovers first.
- Scope: Experiment 1 measures EMI associated with the display refresh-rate conditions. It makes no claim about EMI from the tracking cameras, positional tracking or the Guardian service. Their operation, including the cameras' sampling rates, is neither manipulated nor characterised.

---

## 4. Handling Failed Runs and Preserving Reversal Pairs

Scientific counterbalancing requires strict adherence to the reversal-pair recovery rule:

1. **Reversal-Pair Integrity (Both Runs of the Pair):**
   - Empirical runs operate in linked counterbalanced pairs (e.g., Run 01 forward and Run 02 reversed).
   - If **either** Run of a reversal pair fails, is interrupted, or is aborted (whether the odd Run or the even Run), the operator must re-run **both Runs of the pair**, not only the failed one.
   - The entire pair (e.g. both Run 01 and Run 02) must be repeated from the beginning to preserve directional counterbalancing and prevent order bias.
2. **No Silent Overwrites:**
   - If a Run is interrupted or fails the boundary contact check, the partial recording and error diagnosis are preserved as an immutable attempt record.
   - The system **never** silently deletes or overwrites failed data.
3. **Frozen Slot Retention:**
   - The active frozen Run slot remains allocated for the re-attempt sequence.
4. **Pre-Run Qualification:**
   - Because a failure or retry ends boundary sharing, a fresh pre-run contact scan is required before beginning the replacement reversal pair.
5. **After a failed contact check between Runs: re-gel, then press Resume once (D-158):**
   - The page names each failed electrode with its value and the rule it failed. Re-gel or reseat those electrodes, then press **Resume**. There is no separate scan button.
   - Resume marks the failed pair as superseded (kept, never deleted) and clears the block. The pair is then recorded again from its odd Run.
   - That odd Run starts with its own fresh contact scan, taken after your Resume press. If that scan fails, or is not valid, the Run stops before any condition and the campaign pauses again: re-gel and press Resume again; the same Run is recorded again.
   - The Run whose contact check failed is never accepted. An automatic retry never clears a contact block; only your Resume does.
   - If the failed check was after the last Run, the collection is not complete until the new last Run's own after-run contact scan has passed.

---

## 5. MicroSD Card Production File Workflow

When recording with physical Cyton and Daisy boards, data are simultaneously recorded to the onboard microSD card:

1. **Automatic Close Sequence:**
   - When the session finishes, the software sends an SD card close command (`j`) to the board to finalize the filesystem FAT table.
   - Confirm that the UI reports `"SD close sequence completed"`.
2. **Safe Card Removal:**
   - Slide the Cyton board power switch to **OFF** before removing the microSD card. Never remove the card while the board is powered.
   - Remove the microSD card and insert it into the workstation card reader.
3. **File Copy and Upload:**
   - Copy the newly written `OBCI_XX.TXT` file from the card to the workstation.
   - In the **Cyton+Daisy SD Production Contract** workflow, select the file and click **UPLOAD ORIGINAL SD FILE**.
   - The backend validates file continuity, packet counters, and marker timestamps against the wireless stream.
4. **Card drop zone (Data Management, Run Data Library):**
   - **Choose SD file to scan and attach** copies the chosen file into the drop zone (`data/sd_dropzone/`), then checks and attaches **that file only**, matched against the Runs still waiting. The rest of the drop zone is not scanned. It is refused while another SD scan is running; wait and choose the file again.
   - **Scan SD dropzone** reads every card file in the drop zone and can take several minutes. Nothing is scanned when the page opens.
   - When the answer arrives, the progress line is replaced by **Finished (N s)**, and each file shows which Run it was attached to, or why it was not attached and what to do next.
5. **Which campaign is shown:** the Run list shows an open (running or paused) campaign as **Current campaign**. A campaign that has finished is shown as **Last campaign (finished)**, marked **COMPLETE** or **ENDED**.

---

## 6. Before you start the analysis or publish the report

First check the PM rail for the independent audit's findings on the frozen version, and check it again before the report is published. If any independent-audit finding on the PM rail is marked **BLOCKING**, do not press **Analyse** (in the **Run Analysis** panel) or publish the report until the PM posts that it is closed. This is how the independent audit can block the analysis or report.
