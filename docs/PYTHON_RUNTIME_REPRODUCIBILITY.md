# Python runtime reproducibility

The Experiment 1 production/runtime authority is exact CPython `3.13.7`,
declared in `.python-version` and cross-checked against the existing scientific
dependency authority. This policy does not change any scientific, BrainFlow,
acquisition, or timing-sensitive dependency identity.

## Dependency authority

- `requirements.txt` contains exact pins for every direct core/runtime/test
  dependency.
- `requirements.lock.txt` freezes the complete core graph with SHA-256 hashes.
- `requirements-pdf.txt` and `requirements-pdf.lock.txt` keep the optional PDF
  graph separate from acquisition, analysis, and the core runtime.
- `requirements-tooling.txt` and `requirements-tooling.lock.txt` freeze the
  exact pip/pip-tools lock-generation toolchain.
- `experiment_manifests/experiment1_python_runtime.v1.json` binds the intended
  Python identity, declarations, locks, scientific authority, tools, platform
  qualifications, and SHA-256 digests. Its
  `t023_verified_runtime_candidate` status records a technically verified
  T-023 runtime candidate; it is not final programme freeze authority.

Software owner acceptance followed by Manager integration can complete T-023.
T-008 is the later technical-freeze task. The runtime manifest does not itself
authorize T-008, Main, or any production promotion.

Install a clean core environment only from the hashed locks:

```bash
python3.13 -m venv .venv
.venv/bin/python -m pip install --require-hashes -r requirements-tooling.lock.txt
.venv/bin/python -m pip install --require-hashes -r requirements.lock.txt
.venv/bin/python -m eeg.runtime_environment --root .
```

Add the optional PDF graph only when presentation derivatives are needed:

```bash
.venv/bin/python -m pip install --require-hashes -r requirements-pdf.lock.txt
```

## Lock generation

Locks are generated under exact CPython `3.13.7`, pip `26.1.2`, and pip-tools
`7.6.1`. The T-023 authoritative generation environment is:

`python:3.13.7-bookworm@sha256:c900d35aba5fe4c1dc1cd358408baae2902ff2a2926a1d15cc5002c6061ddb2e`

After installing `requirements-tooling.lock.txt` in that isolated environment,
run:

```bash
bash scripts/compile_python_locks.sh
```

Review and commit declaration, lock, and runtime-manifest digest changes
together. Never hand-edit a generated transitive version.

## Startup behavior

On Linux/macOS, `start.sh` verifies an existing `.venv` without installing,
upgrading, repairing, or normalizing it. Every distribution in the core lock
must be installed at its exact locked version; unrelated extra distributions
are allowed. A wrong Python patch or any direct or transitive dependency drift
fails clearly. If `.venv` is absent, the script creates it only from an
independently verified exact CPython `3.13.7`, then installs the hashed tooling
and core locks. It never falls back to Python 3.11, 3.12, or an arbitrary 3.13
patch.

Use the hardware-free validation path when only runtime proof is required:

```bash
EEG_RUNTIME_VALIDATE_ONLY=1 EEG_SKIP_ADB_INSTALL=1 ./start.sh
```

This exits after interpreter/dependency verification, before ADB setup or
server startup.

The PowerShell launcher is not the authoritative T-023 production construction
path and retains its pre-T-023 behavior pending separately scoped Windows
reconciliation.

## CI and devcontainer qualification

Python GitHub Actions consume `.python-version` and install the hashed locks.
The devcontainer uses a digest-pinned 3.13-family developer image. The registry
does not expose an exact `3.13.7` devcontainer tag, and the pinned image observed
during T-023 contains `3.13.5`; bootstrap therefore fails closed unless its
actual interpreter becomes exactly `3.13.7`. The devcontainer is developer-only
and is not production/runtime authority. Clean production proof uses the exact
CPython image above.
