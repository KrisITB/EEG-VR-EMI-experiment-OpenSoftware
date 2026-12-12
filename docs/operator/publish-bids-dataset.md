# Publishing the BIDS dataset

This page covers the publish step: turning a finished technical-validation campaign into a BIDS-EEG
dataset (a single zip, licence CC0) plus a small sidecar of results tables, and checking both.
Nothing here touches the headset, the EEG board or the live `data/` folder. The commands only read
the Run folders and write to the folders you name.

## 1. One-time installs

The software installs none of these for you. Run each command yourself, once.

### 1a. The official BIDS validator

Where it goes: `~/.eegvr-tools/bids-validator` (outside the repository, on purpose).

```
mkdir -p ~/.eegvr-tools/bids-validator && cd ~/.eegvr-tools/bids-validator && npm install bids-validator
```

Check it:

```
~/.eegvr-tools/bids-validator/node_modules/.bin/bids-validator --version
```

Success: it prints a version number (for the current v2 line, a `2.x.y` style number) and exits
without an error. Needs `node` and `npm` to be installed already (`node --version`).

Note: the official validator is now a Deno-compiled program published on npm as
`bids-validator` (version 2) and also as a Deno JSR package, so the npm form above should work. If the
install fails or the `.bin` path above does not exist, any `bids-validator` executable on your PATH works
in the commands below.

Version: the project's own check was run with bids-validator **1.15.0** (the legacy v1 line, which
`npm install bids-validator@1.15.0` installs exactly). Check the printed `--version` before relying on it.

### 1b. PSPP (runs the `.sps` syntax file from the sidecar)

```
sudo apt install pspp
pspp --version
```

Success: the second command prints a version line (starting with the word `pspp`) and returns.

### 1c. R and GNU Octave (run the sidecar's R and MATLAB loaders)

```
sudo apt install r-base-core octave
Rscript --version
octave-cli --version
```

The loaders use base R only and, for `load_live.m`, functions MATLAB and Octave both have (no
toolbox). They were checked with R 4.1.2, GNU Octave 6.4.0 and GNU PSPP 1.4.1.

## 2. Build the BIDS zip

From the repository root, with the campaign ID (the 32-character ID of the finished campaign):

```
.venv/bin/python -m eeg.research_export bids --campaign <campaign-id> --out <path-for-the-zip>/bids-dataset.zip
```

Options: `--data-root data` (default) and `--workdir <folder>` (a temporary build folder; by default
one is made under `local_review/` and removed afterwards).

The command refuses, with a plain message and exit code 2, when the zip path already exists, when
it lies inside the data folder or inside a Run folder, or when the campaign has no final Runs.
It never writes inside `data/`. It prints a summary of what went in and which superseded attempts
were left out (and why), and checks the folder structure before the build folder is removed.

## 3. Build the sidecar (results tables and codebook)

```
.venv/bin/python -m eeg.research_export sidecar --campaign <campaign-id> --out <empty-or-new-folder>
```

## 4. Validate

Unzip the dataset into a new empty folder (never into `data/`), then:

```
~/.eegvr-tools/bids-validator/node_modules/.bin/bids-validator <unzipped-folder>
```

The validator prints its errors and warnings; a dataset is accepted when it reports zero errors
(warnings are allowed).

## 5. Optional extra checks (run by name only)

Run these only when asked for, never while a campaign or a recording is running.

- R, Octave and PSPP on a synthetic sidecar: these are in the normal tiers and each skips
  with a plain reason when its program is not installed; to run them alone:
  `.venv/bin/python -m pytest -p no:cacheprovider tests/test_sidecar_external_tools.py`.
