"""("the emulator mirrors the rig") emulator model configuration.

Reads the ``emulator`` block of ``config/study_config.yaml`` (validated by
``eeg.study_config``) -- source/board fidelity parameters and the emulator
model version, previously hardcoded as module-level constants in
``emulators/openbci.py``., step (4) "Config-ify every model parameter... move all of
these from code constants into a new ``emulator:`` block in
``config/study_config.yaml``."

``eeg.study_config`` is an application-layer module (it also enforces
frozen scientific design fields, approvals, QC-threshold authority, etc.);
``emulators/`` is otherwise a self-contained physics layer with no
dependency on it. This module is the one deliberate seam between them, so
that dependency stays in exactly one small, documented place rather than
spreading `import eeg.study_config` across the emulator's source/board
modules directly.

:func:`load_emulator_config` falls back to :func:`default_emulator_config`
only when ``config/study_config.yaml`` itself cannot be found on disk (for
example a narrow unit test that constructs emulator objects directly,
outside this repository's config/Arm machinery, with no
``config/study_config.yaml`` on its resolved path). A **present** document
-- whether it validates cleanly or is malformed -- is never silently
swallowed into the fallback: a malformed ``emulator`` block (or any other
validation failure in the document) propagates as
``eeg.study_config.StudyConfigError`` instead, exactly like every other
section of that document. This distinction matters because
``eeg.study_config.StudyConfigError`` is raised for *both* "no document to
read" and "document present but fails validation" --
#2 (Opus) found the previous version of this
function caught the bare exception type and so silently substituted a
*different* physics model for a malformed-but-present config, rather than
failing closed. This module distinguishes the two cases itself, by
checking file presence before calling :func:`eeg.study_config.load`,
rather than relying on the exception type alone.

The fallback value below is **not** claimed to be identical to
``config/study_config.yaml``'s own checked-in ``emulator`` block -- it is
a conservative, physically inert baseline (mains drift disabled) used only
when there is no document to read at all; do not assume editing the
checked-in config also requires editing this fallback to match, or vice
versa.
"""

from __future__ import annotations

import copy
from pathlib import Path
from typing import Any

from emulators.deterministic import indexed_uniform
from emulators.signal_path import AUTHORITATIVE_SAMPLE_RATE_HZ, WIRELESS_SAMPLE_RATE_HZ

import numpy as np

EMULATOR_MODEL_VERSION_DEFAULT = "experiment1_emulator_stages_v1"

_DEFAULT_EMULATOR_CONFIG: dict[str, Any] = {
    "model_version": EMULATOR_MODEL_VERSION_DEFAULT,
    "sample_rates_hz": {
        "authoritative_hz": AUTHORITATIVE_SAMPLE_RATE_HZ,
        "wireless_hz": WIRELESS_SAMPLE_RATE_HZ,
    },
    "mains": {
        "harmonic_amplitudes_uv": [30.0, 6.0, 2.4],
        # disabled by default, matching the
        # checked-in config/study_config.yaml. This fallback only ever
        # applies when no document exists at all (see module docstring),
        # so it should be the physically inert choice, not an assumption
        # about what the checked-in config currently says.
        "drift": {"enabled": False, "amplitude_hz": 0.1, "period_s": 60.0},
    },
    "refresh": {
        "harmonic_amplitudes_uv": [30.0, 10.0, 2500.0],
        "transition": {"min_settle_s": 0.46, "max_settle_s": 0.80, "model": "linear"},
    },
}


class EmulatorConfigConsistencyError(ValueError):
    """Raised when a resolved ``emulator`` block cannot actually drive the
    physics layer it claims to describe."""


def default_emulator_config() -> dict[str, Any]:
    """Return the built-in fallback ``emulator`` block (a deep copy)."""

    return copy.deepcopy(_DEFAULT_EMULATOR_CONFIG)


def _require_integer_valued_rate(value: Any, label: str) -> float:
    """Return ``value`` as a float, refusing silent truncation of a
    non-integer-valued configured sample rate. The *value* stays a
    float (rates are always compared against float physics constants); this
    only rejects a fractional Hz value instead of quietly floor-truncating
    it the way ``int(value)`` would.
    """

    numeric = float(value)
    if numeric != int(numeric):
        raise EmulatorConfigConsistencyError(
            f"{label} must be an integer-valued sample rate in Hz, got {value!r}"
        )
    return numeric


def _validate_sample_rate_consistency(emulator: dict[str, Any]) -> None:
    """Fail closed if the configured rates diverge from the physics-layer
    constants that actually drive acquisition.

    ``config/study_config.yaml``'s ``emulator.sample_rates_hz`` is validated
    and fingerprinted by ``eeg.study_config``, but
    ``emulators/signal_path.py``'s ``AUTHORITATIVE_SAMPLE_RATE_HZ`` /
    ``WIRELESS_SAMPLE_RATE_HZ`` module constants are what the physics layer
    actually samples at -- editing only the config value would previously
    change what the system *claims* it delivered (via
    ``EMULATOR_STREAM_SAMPLE_RATE`` / ``EMULATOR_SD_SAMPLE_RATE`` published
    into status/manifests) without changing what it *actually* delivers.
    This raises rather than let the two silently diverge.
    """

    rates = emulator["sample_rates_hz"]
    authoritative_hz = _require_integer_valued_rate(
        rates["authoritative_hz"], "emulator.sample_rates_hz.authoritative_hz"
    )
    wireless_hz = _require_integer_valued_rate(
        rates["wireless_hz"], "emulator.sample_rates_hz.wireless_hz"
    )
    if (
        authoritative_hz != AUTHORITATIVE_SAMPLE_RATE_HZ
        or wireless_hz != WIRELESS_SAMPLE_RATE_HZ
    ):
        raise EmulatorConfigConsistencyError(
            "config/study_config.yaml 'emulator.sample_rates_hz' "
            f"(authoritative_hz={authoritative_hz}, wireless_hz={wireless_hz}) "
            "does not match emulators.signal_path's own "
            f"AUTHORITATIVE_SAMPLE_RATE_HZ={AUTHORITATIVE_SAMPLE_RATE_HZ} / "
            f"WIRELESS_SAMPLE_RATE_HZ={WIRELESS_SAMPLE_RATE_HZ} -- those "
            "constants are what the physics layer actually samples at, so a "
            "divergent configured value would only change what the system "
            "*claims* it delivered, not what it delivers."
        )


def load_emulator_config() -> dict[str, Any]:
    """Load the ``emulator`` block of the active study configuration.

    Falls back to :func:`default_emulator_config` only when
    ``config/study_config.yaml`` is absent from disk. A present-but-broken
    document (any validation failure, in the ``emulator`` block or
    elsewhere) propagates as ``eeg.study_config.StudyConfigError`` -- see
    module docstring.
    """

    from eeg import study_config

    config_path = Path(study_config.ACTIVE_CONFIG_PATH)
    if not config_path.is_file():
        emulator = default_emulator_config()
        _validate_sample_rate_consistency(emulator)
        return emulator

    document = study_config.load(config_path)
    emulator = document.get("emulator")
    if not isinstance(emulator, dict):
        # ``emulator`` is a required top-level key (see
        # eeg.study_config.REQUIRED_TOP_LEVEL_KEYS); study_config.load
        # already refuses a document missing it before this line can be
        # reached in practice. This is a defensive fail-closed check, not
        # a second fallback path -- it raises rather than silently
        # substituting a different physics model.
        raise study_config.StudyConfigError(
            "'emulator' block missing or malformed in the study configuration "
            "document that was otherwise successfully loaded"
        )
    _validate_sample_rate_consistency(emulator)
    return emulator


def refresh_settle_s(
    emulator_config: dict[str, Any], key: str | int | None = None
) -> float:
    """Return this transition's settle-window duration.

    ``config/study_config.yaml`` carries a ``[min_settle_s, max_settle_s]``
    range rather than one fixed number (the range's own provenance is
    provisional -- see the config's own comment; not asserted as a traced
    primary-record figure here). With ``key`` omitted, this returns the
    midpoint (back-compatible with every existing caller that has no
    per-transition identity to key off). With ``key`` given
     (#2: "actually draw from the range"), this returns a
    deterministic value drawn uniformly from the range, keyed by ``key`` --
    the same call with the same ``key`` always returns the same duration,
    but two different transitions (different seed/from/to/start_index) draw
    independently across the configured range instead of every transition
    using exactly the same midpoint.
    """

    transition = emulator_config["refresh"]["transition"]
    min_settle_s = float(transition["min_settle_s"])
    max_settle_s = float(transition["max_settle_s"])
    if key is None:
        return (min_settle_s + max_settle_s) / 2.0
    unit = float(
        indexed_uniform(key, "refresh_settle_s", np.asarray([0], dtype=np.uint64))[0]
    )
    return min_settle_s + unit * (max_settle_s - min_settle_s)


__all__ = [
    "EMULATOR_MODEL_VERSION_DEFAULT",
    "EmulatorConfigConsistencyError",
    "default_emulator_config",
    "load_emulator_config",
    "refresh_settle_s",
]
