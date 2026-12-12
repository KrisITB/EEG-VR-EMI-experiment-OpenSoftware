# EEG x VR EMI aliasing: Experiment 1

Software and documentation for a preregistered study of electromagnetic-interference (EMI) aliasing
between a Meta Quest 2 VR headset and an OpenBCI Cyton+Daisy EEG system. This repository is
intended to let independent researchers inspect, run and replicate the study.

## 1. What this is

The study asks whether the headset's display refresh-rate conditions leave an aliased EMI signature in
an EEG recording. The scope is limited to EMI associated with the display refresh-rate conditions.
It makes no claim about tracking cameras, positional tracking or the Guardian boundary service.

The software is a start-to-finish pipeline:

1. connect to the EEG board and the headset;
2. run the experiment protocol;
3. collect data;
4. run the analysis;
5. generate the results report.

It is a FastAPI/Uvicorn backend with browser-based operator pages. The stages are decoupled: each
stage reads the durable on-disk output of the previous one, never live state. Changing the analysis or
the report therefore never requires re-collecting data. Data are stored so that external tools can
analyse them. Architecture: [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md). Documentation index:
[`docs/README.md`](docs/README.md).

## 2. Hardware and versions

| Item | Version / note |
|---|---|
| VR headset | Meta Quest 2, connected by USB, controlled over ADB (`adb` must be on `PATH`). The Quest system software build is not recorded in this repository; note yours with your results. |
| EEG | OpenBCI Cyton + Daisy (16 channels), USB radio dongle. Board firmware **v3.1.2**. |
| Host OS | Ubuntu Linux (the only OS the study was run on). A `start.ps1` exists for Windows, but the study was not run on it and real-hardware use there is untested. The study ran on a current Ubuntu LTS release. |
| Python | **3.13.7** (`.python-version`; hashed lock file `requirements.lock.txt`) |
| BrainFlow | **5.22.2** (`brainflow==5.22.2` in `requirements.lock.txt`) |
| Node.js | Needed for the front-end tests only (not to run the application). Use a current Node.js LTS release; `package.json` declares no `engines` field, so no exact version is pinned. Dependencies: `jsdom ^29.1.1`, `@playwright/test ^1.61.1`. |
| Phantom | A watermelon phantom (see sections 5 and 6). |

## 3. Install and set up

**This release folder is its own git repository.** The software fingerprints the files it runs by asking
`git` which files are tracked, so a copy without git cannot record or check its own version. If you copy the
folder out of a git checkout, run `git init`, `git add -A` and make one commit in it before starting the server.


```bash
git clone <repository-url>      # TODO: repository URL (not known until publication)
cd <repository-folder>
./start.sh        # creates .venv from the pinned interpreter and hashed locks if absent
npm install       # only needed for the front-end and browser tests
```

- `./start.sh` verifies an existing `.venv` without changing it. If `.venv` is absent it creates one from an
  interpreter that is exactly CPython 3.13.7 and installs the hashed `requirements-tooling.lock.txt` and
  `requirements.lock.txt` (`pip --require-hashes`). Do not change the
  lock files or the Python version if you want to reproduce the study's environment.
  Runtime notes: [`docs/PYTHON_RUNTIME_REPRODUCIBILITY.md`](docs/PYTHON_RUNTIME_REPRODUCIBILITY.md).
  `start.sh` does **not** download Python: install CPython 3.13.7 yourself first (it looks for `python3.13`,
  `python3` or `python` on `PATH`, or the executable named in the `PYTHON` environment variable) and refuses
  to start on any other version. If `adb` is not on `PATH`, `start.sh` downloads Google's Android
  platform-tools into `.eeg-live/` on Linux and macOS; set `EEG_SKIP_ADB_INSTALL=1` to skip that.
- It then starts the server on `0.0.0.0:8000`. Set `EEG_HOST=127.0.0.1` to listen on this machine only,
  and `EEG_PORT` to change the port. Open `http://localhost:8000`.
- Start options (all off unless you give them; give them again at every start that needs them). On Windows the
  PowerShell switches are in brackets.

  | Option | What it switches on |
  |---|---|
  | `--tv-mode` (`-TvMode`) | Technical-validation campaigns, an optional development tool (section 5). |
  | `--allow-freeze` (`-AllowFreeze`) | The one-way **Freeze for Main** button (section 6a). |
  | `--main-test-mode` (`-MainTestMode`) | A rehearsal of Main in a separate folder ([`docs/operator/main-test-mode.md`](docs/operator/main-test-mode.md)). |

  `--tv-mode` and `--allow-freeze` change no file, so restarting with or without them does not make a
  signature or a check record out of date.
- The server runs without file watching. `EEG_RELOAD=1` turns on uvicorn reload (development only,
  never during a Run).
- **There is no authentication.** Do not expose the port to the internet or an untrusted network.
- Optional: PDF report output needs `requirements-pdf.lock.txt` and `pdflatex` on `PATH`.
- Optional: the knowledge-graph tooling needs SQLite 3.38 or later; the application does not.
- To keep the server's output as a record, append to a timestamped file: `./start.sh >> logs/server_$(date -u +%Y%m%dT%H%M%SZ).log 2>&1`

## 4. Try it without hardware

Both devices have emulators (`emulators/`: `openbci.py` for the Cyton+Daisy, `quest.py` for the Quest 2).

- The EEG and Quest sources are selected independently with a three-way switch, **Emulator | Off | Real**,
  in the operator pages' side panel (the Preparation page's **Connect both devices (REAL board and REAL headset)** button sets both
  to Real). Switch through **Off** when changing source. With both set to **Emulator** you get a complete
  no-hardware pipeline test.
  Details: [`docs/EMULATION_AND_DRY_RUN.md`](docs/EMULATION_AND_DRY_RUN.md).
- The EEG emulator produces a deterministic synthetic EMI bench signal, **not participant EEG**. Its
  seed is `EEG_EMULATOR_SEED`. Signal model: [`docs/EEG_EMULATOR_LOGIC.md`](docs/EEG_EMULATOR_LOGIC.md);
  headset side: [`docs/VR_EMULATOR_LOGIC.md`](docs/VR_EMULATOR_LOGIC.md).
- The emulated contact check steps channel by channel. Set `EEG_EMULATOR_IMPEDANCE_CHANNEL_DELAY_S=0.01`
  before starting the server to make it fast.
- What to expect: the pre-run checks, protocol, collection, SD ingest, analysis and report all work
  against synthetic data. Emulated data prove the software runs; they say nothing about the physical
  effect. Anything produced with an emulator is test data and must not be reported as a result.
  The pipeline-test analysis and the quality thresholds that apply to emulated sources are
  separate from the real-hardware ones (see `docs/ARCHITECTURE.md`).

## 5. Technical-validation (TV) campaigns: an optional development tool

**The protocol requires no technical-validation campaign**: none before the freeze and none before Main
(decision D-147). A TV campaign is a tool for testing the software or a rig during development. It is a hardware
system test on a phantom, not a participant study. **Real runs need the OpenBCI Cyton+Daisy (firmware v3.1.2)
and the Meta Quest 2.** Without hardware you can still try the whole pipeline with the emulators (section 4).
Operator sheet: [`docs/operator/technical-validation-campaign.md`](docs/operator/technical-validation-campaign.md).
Read it in full before a sitting; companion pages are in [`docs/operator/`](docs/operator/)
([preparing](docs/operator/preparing.md), [protocol and signing](docs/operator/protocol-and-signing.md),
[collection and recovery](docs/operator/collection-and-recovery.md)).

- **It appears only on a server started with `./start.sh --tv-mode`** (Windows: `.\start.ps1 -TvMode`). Without
  the option the server refuses to start, resume or restart a TV campaign, to start a technical-validation Run
  directly, and to build the TV analysis dataset ("This server was not started in technical-validation mode.
  Restart it with --tv-mode."), and the pages hide those controls. Preparation still works; its purpose is then
  labelled **Preparation (rig check)**. A TV campaign left paused or unfinished stays visible: **restart with
  `--tv-mode` to continue it**. **End campaign** works either way.
- Set the **Number of Runs** box on the Campaign page (it starts at 24; any even count from 2 to 24 is accepted).
  Watermelon phantom, Quest 2 at least 2 m from the phantom and not facing it, run over one or more sittings.
- A Run took about 43 min on the hardware (about 57 min under the strict procedure): for example, 8 Runs are
  roughly 5 h 45 min to 7 h 36 min of Run time and about 4.5 GB of disk (raw data about 2.6 GB, the derived copy
  from Analyse about 1.7 GB); have at least 15 GB free before starting 8 Runs.
- Sitting order: start the server with `--tv-mode`; end any old campaign you will not resume; power the board on
  (fresh or charged batteries) and press **Connect both devices** (this also prepares the headset over ADB);
  **Record and calculate limits** (contact check, all 16 channels); **Run headset response check**;
  **Sign protocol**; then on the Campaign page confirm the headset placement and press **Start a NEW collection**.
  The pre-run checks run when you press Start, at every Resume, and at every Run's own start.
- Contact limits (phantom): each channel 500 kOhm or lower; no channel above 3x the median of the 16 in one
  scan; no channel above 2x its earlier value between before-Run and after-Run scans.
- Purpose selector: for a TV campaign choose **Hardware system test**. Never choose "Main experiment" unless you
  are running Main.
- **Pause after this pair** lets the pair of Runs in flight finish, then pauses the campaign before the next
  pair; **Cancel pause after this pair** withdraws it. Nothing is aborted. Continue at the next sitting with **Resume**.
- **Stop this Run now** is the emergency stop. It asks you to confirm, then ends the Run in progress at once
  (graceful: the stimulus stops, the board's SD file is closed, the headset is returned to its normal
  settings). The campaign **pauses; it does not end**. The stopped Run is kept as an aborted attempt, never
  deleted, and the pair is recorded again at Resume. After a stop, press **Connect both devices** (the stop
  put the headset back to its normal settings) **before** you press **Resume**. **End campaign** ends it,
  keeping all finished Runs.
- Resume is refused if the signed protocol, the runtime files, the study configuration, the headset serial,
  the board firmware version or the Daisy flag changed. Do not update the software between sittings.
- A Run that fails during recording repeats its own slot. A failed boundary contact scan, or an interrupted
  first-and-second-Run pair, repeats the reversal pair.
- A hardware system test accepts an even number of Runs from 2 to 24 (whole reversal pairs; an odd number is
  refused when the campaign is created). The planned Run count is set when the campaign is created; the
  dataset, analysis and report require exactly that many Runs (operator sheet, section 8a). Main uses the count
  chosen in the Campaign page's **Planned Main runs** box (section 6).

## 6. Main collection

A Main Run is all 24 permutations of condition order, each with 4 epochs. Before the first Main Run the
Campaign page's **Planned Main runs** box sets how many Runs Main plans (an even number from 8 to 24;
24 by default); the number is recorded at the first Main Run and locked. If a pair is set aside after the
last planned Run, the Start button reads **Record the pair again** (with more than one pair, **Record the
2 pairs again**, and so on). The design,
protocol and QC rules are documented in `docs/` and in the preregistration (section 11).
Main collection uses the same pages as a TV campaign (section 5) with the purpose set to Main, plus the
Main-only "Import the card data" panel (`eeg/morning_after.py`). It needs no `--tv-mode`.

**The order, from a normal start to Main** (details in
[preparing](docs/operator/preparing.md), section 4):

1. `./start.sh` (no option). **Preparation**, steps 1 to 5 including the timing check (step 3b; its second,
   information-only recording of about 10 minutes follows the 25-second check, and one card removal brings off both card files), then **Sign protocol**.
2. Stop the server.
3. `./start.sh --allow-freeze`. **Connect both devices**, then **Check what the freeze would record**, then
   **Freeze for Main** (once; it cannot be undone).
4. Stop the server.
5. `./start.sh` (no option). **Connect both devices**, then run Main from the Campaign page.

The signature and the Preparation check records stay current across these restarts as long as the software, the
study configuration, the board and the headset do not change. Only **Connect both devices** is repeated after
each restart.

**Finishing.** Report first, save the report and attachments, then End (terminal): see [finishing a campaign](docs/operator/finishing-a-campaign.md).

**Status: Main collection has not been authorised and no Main data exist at the time of this release.**
(Terms: a Run is one uninterrupted recording of all 24 permutations; a permutation is one ordering of the four
refresh-rate conditions, 4 epochs; an epoch is one retained 10-second interval under one condition. Confirm the
terms against the preregistration.)

## 6a. Freezing for Main, and running this software on your own rig

In this version, Main collection needs a **frozen protocol**. You freeze it once, with the **Freeze for Main**
card on the Preparation page; it cannot be undone.

**The button works only on a server started with `./start.sh --allow-freeze`** (Windows:
`.\start.ps1 -AllowFreeze`). Without the option the card still checks and shows what the freeze would record, says
"Start the server with --allow-freeze to freeze.", and **Freeze for Main** stays disabled.

To freeze, the software needs:

- the study to be in its **development** or **technical-validation** phase (no TV Run has to be recorded first);
- a **current protocol signature that is valid for Main**: signed with both devices real, nothing emulated, and a
  usable Cyton-Daisy timing check (Preparation, step 3b) on record. Signing also records what the software calls
  the signature's validation items; they are not the result of a TV campaign;
- **both real devices connected** when you check and freeze.

The freeze also checks other things, among them that the running software is committed and unchanged and that a
committed `VERSION` file names the release; the card lists every reason it would refuse. **To freeze and to start
Main, the software reads no TV campaign result and counts no TV Runs.**

**Why you may still want a TV campaign.** The five clock-timing limits that the software applies to Main were
derived on the author's rig during development: a 24-Run campaign, taking the worst value seen and multiplying it
by 1.5. They are applied to Main as fixed limits. Your hardware, cables and computer may behave differently, and a
TV campaign on your rig is one way to see how it behaves.

**What Preparation does, and what a TV campaign adds.**
- Preparation (see [preparing](docs/operator/preparing.md)) is the one-time rig check and sign-off: connect
  both devices, record the quality limits (this includes the electrode contact check on all 16 channels),
  run the timing check, run the headset response check, and sign the protocol. The pre-run checks then run again
  when you press Start, at every Resume and at the start of every Run.
- Preparation checks your equipment at that time. It does not show that your rig keeps to the clock-timing
  limits over a whole campaign.
- A TV campaign adds evidence from real Runs on the phantom (see the
  [operator sheet](docs/operator/technical-validation-campaign.md)). It is optional.

## 6b. After the freeze: the file for your preregistration

Once you have pressed **Freeze for Main**, you can write out the freeze record to attach to your preregistration.
Open a terminal in the project folder (the folder this README is in) and run:

```
.venv/bin/python -m tools.registration_export --out <folder>
```

On Windows:

```
.venv\Scripts\python.exe -m tools.registration_export --out <folder>
```

Replace `<folder>` with the name of a new folder, for example `registration_freeze`. Nothing else needs to be typed:
the command finds the study's records by itself. It only reads; it changes nothing in the study and needs no
devices and no running server. It writes into that folder:

- `FREEZE_RECORD_<date>.pdf`: a short document that lists, in plain words, what the freeze recorded (software and
  release, devices, the sixteen quality limits, the declared display rates, the contact policy, settling, the
  signature and the digests, including the freeze record digest the results report cites);
- exact copies, as JSON files, of the records the PDF was made from;
- `SHA256SUMS`: a list of checksums that lets anyone check the copies are unchanged.

**On OSF, attach the PDF and the JSON files.** If the study has not been frozen yet, the command says so in one
sentence and writes nothing; if the folder already holds these files, it also writes nothing (choose an empty folder).

## 7. SD card scan and ingest

The Cyton writes `OBCI_NN.TXT` files to its SD card (firmware v3.1.2).

1. Slide the board switch to OFF before removing the card.
2. Copy the new files into `data/sd_dropzone/`; put the card back before switching the board on.
3. In **Data Management** (Run Data Library) press **Scan SD dropzone**. Each file is matched to its attempt
   by the markers recorded inside the file, never by file name, date or order.

For a single file, **Choose SD file to scan and attach** (same page) copies the chosen file into the drop zone
and checks that file only; the rest of the drop zone is not scanned.

Files from aborted attempts need not be imported. Aborted starts leave orphan files on the card; they are
expected. Do not delete card files until your analysis is done. Details:
[`docs/operator/collection-and-recovery.md`](docs/operator/collection-and-recovery.md) section 5 and
operator sheet section 8.

## 8. Export (BIDS-style selection of final attempts)

A finished campaign can be exported as a BIDS-EEG dataset (a single zip) with a sidecar of results tables.
For each Run slot the export selects the newest completed attempt; aborted and superseded attempts are
not selected. Steps and checks: [`docs/operator/publish-bids-dataset.md`](docs/operator/publish-bids-dataset.md).
The BIDS validator is an external tool you install yourself (`npm install bids-validator`; the
project's check was at 1.15.0). Data export format: [`docs/RESEARCH_DATA_EXPORT.md`](docs/RESEARCH_DATA_EXPORT.md).
Command: `.venv/bin/python -m eeg.research_export bids --campaign <campaign-id> --out <path>/bids-dataset.zip`.
The exported dataset is licensed CC0 (as the operator page states).

## 9. Tests

The release includes tests that use synthetic fixtures only. They need no hardware and no network, and
a guard in `conftest.py` fails any test that tries to open a real serial port. Tests run in throwaway
workspaces and do not write into live `data/` or `config/`.

```bash
.venv/bin/python -m pytest -p no:cacheprovider --basetemp=.t -m tier1     # focused tier
npm test                                                                  # front-end unit tests
```

Tier 2 is the same suite minus slow, hardware and milestone tests, run as three shards
(`... -m "not hardware and not slow and not milestone and not tier3" --shard K/3`, K = 1, 2, 3).
Tier 3 adds the slow tests and the browser end-to-end suite (`npm run test:e2e`).
Tier 4 (a full-length synthetic campaign via `python -m eeg.testing ... campaign --release-candidate`) needs
`--confirm-full-campaign` and about 25 GB of free disk. Run every long command under `timeout 1800` and
write its output to a file. Tiers, markers, counts and timings: [`docs/TEST_TIERS.md`](docs/TEST_TIERS.md)
(its commands are written for Windows PowerShell; on Linux use `.venv/bin/python`).
The release ships only the tests that use synthetic fixtures, so the counts and some commands in
`docs/TEST_TIERS.md` describe the full development suite and may select fewer tests here.

## 10. Data layout

- Accepted-attempt data: `data/experiment1/`; technical-validation attempts under
  `experiment1/technical_validation/<context>/run_NNN/attempt_NNN`.
- SD card drop zone: `data/sd_dropzone/`.
- Extraction datasets: `data/derived/experiment1/datasets/`.
- Analyses: `data/analyses/experiment1/`.
- Results reports: `data/reports/experiment1/report_YYYYMMDD_NNN/` (manifest, outputs, figures).
- Campaign state and attempts table: `campaign_state.json`, `campaign_attempts.md` and `.csv`
  (`python -m eeg.campaign_attempt_table`).
- `config/study_config.yaml` holds study parameters and frozen design constants; the pre-run checks and
  results report record its fingerprint. Edit it through the Settings (Protocol) page. The release ships the
  study's own configuration, including its investigator approval fields.

## 11. Preregistration

The methodology text is `preregistration_experiment1_checkpoint_v1_0.md` (version 1.0). It is a reference
document, filed on OSF; it is not part of the software build and not included in the public release: the software
never checks it and runs without it. When the study is frozen for Main, the freeze records the file's sha256
for information (or "not present" if there is no such file), and the results report states that value.
TODO: the published preregistration link or DOI (OSF) and its date are not known until filing.

## 12. Citation

See [`CITATION.cff`](CITATION.cff). Cite the preregistration alongside the software.
TODO: the software DOI and release date are filled in at publication.

## 13. Licence

MIT, see [`LICENSE`](LICENSE). The exported BIDS dataset is stated to be CC0 in the operator documentation.

## 14. Limitations and safety

**Read this before running with real hardware.**

- The software sends **configuration commands to the EEG board** (register and channel settings, over the
  USB radio link) and **to the Quest 2 over USB/ADB** (wake and sleep, proximity override, browser launch,
  refresh-rate changes, screen capture, keeping it awake, pausing the Guardian boundary service, and
  restoring its declared settings at disconnect or stop). It never powers, plugs or moves devices; you do that.
- You are responsible for your own hardware, institutional approvals and (for any participant work) ethics.
  This study was run on a phantom; there is no participant safety validation here. The EEG system is a
  research device, not a medical one.
- Start every sitting with fresh or charged board batteries. Keep the headset off the phantom's line of
  sight and at least 2 m away, and do not touch the headset by hand during a campaign.
- Do not update the software between sittings of one campaign; Resume will refuse.
- The operator interface has no authentication. Keep it on a trusted network.
- Technical-validation results characterise this rig, a phantom and these refresh-rate conditions. They are not
  evidence about participants, other headsets or other boards.
- Several hardware behaviours (battery exhaustion mid-Run, the exact stop timing between Runs) are described
  in the operator sheet as read from code and not yet confirmed on hardware.
- TODO: a known-issues list and issue-tracker link are added at publication.
