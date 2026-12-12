"""Declared display rates (decision F, pm254/pm256): the one reader of the record.

The headset is asked for 72, 80, 90 and 120 Hz (the nominal labels), but on the EEG
board's own sample clock it runs a little below each. Decision F builds the H1-H3
components, their target windows and their controls at the DECLARED rates, measured
on the board clock, and refuses a Run whose headset rate is more than
``refusal_limit_hz`` from the declared rate.

The record lives at ``experiment_manifests/experiment1_declared_display_rates.v1.json``
(inside the D-67 runtime fingerprint). While ``status`` is ``placeholder`` the rates
are the technical-validation board-clock estimates; before the freeze they are replaced
from a board-only card recording (``tools/declared_rates``): the board rate is card rows per
computer second, from the marker send times against the card rows over gap-free intervals.

This module never reads data. Every caller goes through :func:`load_declared_rates`
(the loader validates and fails closed with reason ``declared_rates_invalid``).

API (frozen for the other lanes, contract section 7):

    load_declared_rates(path=None) -> DeclaredRates
    DeclaredRates(status, rates_hz, factor, refusal_limit_hz, control_margin_hz,
                  record_id, record_digest, ...)
    DeclaredRates.rate_check(label, measured_board_hz) -> {"deviation_hz", "within", ...}
    rate_check(label, measured_board_hz, declared=None)  # module-level convenience
"""

from __future__ import annotations

import json
import math
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping

from eeg.contracts.canonical_json import canonical_json_sha256

REPOSITORY_ROOT = Path(__file__).resolve().parents[2]
RECORD_RELATIVE_PATH = "experiment_manifests/experiment1_declared_display_rates.v1.json"
SCHEMA_RELATIVE_PATH = (
    "experiment_manifests/schemas/experiment1_declared_display_rates.v1.schema.json"
)
#: The committed record. Tests may monkeypatch this to point at another record.
RECORD_PATH = REPOSITORY_ROOT / RECORD_RELATIVE_PATH

SCHEMA_VERSION = "experiment1_declared_display_rates.v1"
NOMINAL_LABELS_HZ = (72, 80, 90, 120)
STATUSES = ("placeholder", "final")
STATUS_PLACEHOLDER = "placeholder"
STATUS_FINAL = "final"
CLOCK = "eeg_board_sample_clock"
FINAL_SOURCE_KIND = "test_sitting_card_clock_fits"
#: pm262 integration: a final record made from a board-only card recording (the board factor
#: from gap-free card rows per host second; the headset rates on the computer clock). Its
#: source states that kind truthfully; it is never recorded as test-sitting card clock fits.
BOARD_CARD_RECORDING_SOURCE_KIND = "board_card_recording"
FINAL_SOURCE_KINDS = (FINAL_SOURCE_KIND, BOARD_CARD_RECORDING_SOURCE_KIND)
PLACEHOLDER_SOURCE_KIND = "technical_validation_board_clock_estimate"
#: The schema's ceiling on the refusal limit (pm256 answer 3: 0.15 Hz, tested <= 0.16).
REFUSAL_LIMIT_MAX_HZ = 0.16
#: The decimals at which a rate departure is compared with the limit (pm261: exactly the
#: limit passes), the same resolution the Run-level checks use.
RATE_COMPARISON_DECIMALS = 9
#: A declared rate must sit within this distance of its nominal label.
MAX_LABEL_DISTANCE_HZ = 1.0

INVALID_REASON = "declared_rates_invalid"
DIGEST_MISMATCH_REASON = "declared_rates_digest_mismatch"
PLACEHOLDER_REASON = "declared_rates_placeholder"
INVALID_TEXT = "The declared display-rate record is missing or invalid: {detail}."
PLACEHOLDER_TEXT = (
    "The declared display rates are still placeholders; a Main analysis needs the final "
    "rates from a board-only card recording."
)
DIGEST_MISMATCH_TEXT = (
    "The Run features were built at different declared display rates ({detail})."
)

_TOP_LEVEL_KEYS = frozenset(
    {
        "schema_version", "record_id", "decision", "status", "clock", "rates_hz",
        "rate_decimals", "source", "board_to_computer", "refusal_limit_hz",
        "control_margin_hz", "leakage_exclusion_distance_hz", "record_digest",
    }
)


class DeclaredRatesError(ValueError):
    """The record is missing or invalid. ``reason_code`` is ``declared_rates_invalid``."""

    reason_code = INVALID_REASON

    def __init__(self, detail: str) -> None:
        self.detail = str(detail)
        super().__init__(INVALID_TEXT.format(detail=self.detail))


@dataclass(frozen=True, eq=True)
class DeclaredRates:
    status: str
    rates_hz: Mapping[int, float]
    factor: float
    refusal_limit_hz: float
    control_margin_hz: float
    record_id: str
    record_digest: str
    leakage_exclusion_distance_hz: float = 1.0
    schema_version: str = SCHEMA_VERSION
    clock: str = CLOCK
    rate_decimals: int = 3
    record: Mapping[str, Any] = field(default_factory=dict, compare=False, repr=False)

    __hash__ = None  # type: ignore[assignment]  # holds dicts

    @property
    def is_placeholder(self) -> bool:
        return self.status == STATUS_PLACEHOLDER

    @property
    def control_exclusion_distance_hz(self) -> float:
        """Leakage exclusion distance plus the control margin (1.0 + 0.1 = 1.1 Hz)."""

        return float(self.leakage_exclusion_distance_hz) + float(self.control_margin_hz)

    def rate_hz(self, label: int) -> float:
        try:
            return float(self.rates_hz[int(label)])
        except (KeyError, TypeError, ValueError) as exc:
            raise DeclaredRatesError(f"no declared rate for the {label!r} Hz label") from exc

    def board_hz_from_computer(self, measured_computer_hz: float) -> float:
        """f_board = f_computer / factor.

        ``factor`` = board seconds per computer second = card rows per host monotonic
        second over gap-free intervals, divided by 250 (``eeg/extraction/host_placement``
        ``board_model``, ``board_rate_hz_vs_host``); never the five-limit drift fit, which
        tracks live-row loss (pm258).
        """

        return float(measured_computer_hz) / float(self.factor)

    def rate_check(self, label: int, measured_board_hz: float) -> dict:
        """|measured - declared| against the refusal limit, on the board clock."""

        declared = self.rate_hz(label)
        measured = float(measured_board_hz)
        deviation = measured - declared
        # pm261: exactly the limit passes. Compared at RATE_COMPARISON_DECIMALS (1 nHz), as the
        # Run-level checks compare (vr.declared_rate_check, eeg.operational_qc.board_clock_rates),
        # so float noise from a subtraction (71.846 - 71.696 = 0.15000000000000568) never refuses.
        within = math.isfinite(deviation) and round(abs(deviation), RATE_COMPARISON_DECIMALS) <= round(
            float(self.refusal_limit_hz), RATE_COMPARISON_DECIMALS
        )
        return {
            "label_hz": int(label),
            "declared_rate_hz": declared,
            "measured_board_hz": measured,
            "deviation_hz": deviation,
            "rate_limit_hz": float(self.refusal_limit_hz),
            "within": bool(within),
        }

    def binding(self) -> dict:
        """What a registry, policy, manifest or freeze record binds."""

        return {
            "record_id": self.record_id,
            "status": self.status,
            "record_digest": self.record_digest,
        }

    def rates_by_label(self) -> dict[str, float]:
        return {str(label): float(self.rates_hz[label]) for label in NOMINAL_LABELS_HZ}


def record_digest_of(record: Mapping[str, Any]) -> str:
    """``sha256:`` + canonical JSON SHA-256 of every field except ``record_digest``."""

    body = {key: value for key, value in dict(record).items() if key != "record_digest"}
    return canonical_json_sha256(body)


def _number(value: Any, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise DeclaredRatesError(f"{name} must be a number")
    number = float(value)
    if not math.isfinite(number):
        raise DeclaredRatesError(f"{name} must be finite")
    return number


def validate_record(record: Any) -> DeclaredRates:
    """Validate one record (fail closed) and return its :class:`DeclaredRates`."""

    if not isinstance(record, Mapping):
        raise DeclaredRatesError("the record is not a JSON object")
    keys = set(record)
    missing = sorted(_TOP_LEVEL_KEYS - keys)
    extra = sorted(keys - _TOP_LEVEL_KEYS)
    if missing:
        raise DeclaredRatesError(f"missing fields {missing}")
    if extra:
        raise DeclaredRatesError(f"unknown fields {extra}")
    if record["schema_version"] != SCHEMA_VERSION:
        raise DeclaredRatesError(f"schema_version must be {SCHEMA_VERSION}")
    record_id = record["record_id"]
    if not isinstance(record_id, str) or not record_id:
        raise DeclaredRatesError("record_id must be a non-empty string")
    status = record["status"]
    if status not in STATUSES:
        raise DeclaredRatesError("status must be 'placeholder' or 'final'")
    if record["clock"] != CLOCK:
        raise DeclaredRatesError(f"clock must be {CLOCK}")
    rates = record["rates_hz"]
    if not isinstance(rates, Mapping) or set(rates) != {str(v) for v in NOMINAL_LABELS_HZ}:
        raise DeclaredRatesError('rates_hz must have exactly the keys "72", "80", "90", "120"')
    parsed: dict[int, float] = {}
    for label in NOMINAL_LABELS_HZ:
        value = _number(rates[str(label)], f"rates_hz[{label}]")
        if value <= 0 or abs(value - label) > MAX_LABEL_DISTANCE_HZ:
            raise DeclaredRatesError(
                f"rates_hz[{label}] = {value} is not within {MAX_LABEL_DISTANCE_HZ} Hz of {label} Hz"
            )
        parsed[label] = value
    decimals = record["rate_decimals"]
    if isinstance(decimals, bool) or not isinstance(decimals, int) or not 0 <= decimals <= 6:
        raise DeclaredRatesError("rate_decimals must be an integer 0-6")
    limit = _number(record["refusal_limit_hz"], "refusal_limit_hz")
    if not 0.0 < limit <= REFUSAL_LIMIT_MAX_HZ:
        raise DeclaredRatesError(
            f"refusal_limit_hz must be above 0 and at most {REFUSAL_LIMIT_MAX_HZ} Hz"
        )
    margin = _number(record["control_margin_hz"], "control_margin_hz")
    if margin <= 0:
        raise DeclaredRatesError("control_margin_hz must be above 0")
    leakage = _number(record["leakage_exclusion_distance_hz"], "leakage_exclusion_distance_hz")
    if leakage <= 0:
        raise DeclaredRatesError("leakage_exclusion_distance_hz must be above 0")
    board = record["board_to_computer"]
    if not isinstance(board, Mapping) or "factor" not in board:
        raise DeclaredRatesError("board_to_computer.factor is required")
    if not isinstance(board.get("definition"), str) or "250" not in board["definition"]:
        raise DeclaredRatesError(
            "board_to_computer.definition must state the card-row definition (rows per host second / 250)"
        )
    factor = _number(board["factor"], "board_to_computer.factor")
    if factor <= 0:
        raise DeclaredRatesError("board_to_computer.factor must be above 0")
    source = record["source"]
    if not isinstance(source, Mapping) or not isinstance(source.get("records"), list):
        raise DeclaredRatesError("source.records must be a list")
    if status == STATUS_FINAL:
        if source.get("kind") not in FINAL_SOURCE_KINDS:
            raise DeclaredRatesError(
                f"a final record needs source.kind {FINAL_SOURCE_KIND} or {BOARD_CARD_RECORDING_SOURCE_KIND}"
            )
        conditions = set()
        for row in source["records"]:
            if not isinstance(row, Mapping):
                raise DeclaredRatesError("source.records rows must be objects")
            if not row.get("path") or not row.get("sha256"):
                raise DeclaredRatesError("a final record's source rows need path and sha256")
            conditions.add(row.get("condition_hz"))
        lacking = [label for label in NOMINAL_LABELS_HZ if label not in conditions]
        if lacking:
            raise DeclaredRatesError(f"a final record needs source rows for {lacking} Hz")
    digest = record["record_digest"]
    if not isinstance(digest, str) or digest != record_digest_of(record):
        raise DeclaredRatesError("record_digest does not recompute")
    return DeclaredRates(
        status=status,
        rates_hz=parsed,
        factor=factor,
        refusal_limit_hz=limit,
        control_margin_hz=margin,
        record_id=record_id,
        record_digest=digest,
        leakage_exclusion_distance_hz=leakage,
        schema_version=SCHEMA_VERSION,
        clock=CLOCK,
        rate_decimals=decimals,
        record=json.loads(json.dumps(dict(record))),
    )


_CACHE: dict[tuple[str, int, int], DeclaredRates] = {}


def load_declared_rates(path: str | Path | None = None) -> DeclaredRates:
    """Read and validate the declared-rate record (default: the committed one).

    The result is cached per (path, mtime, size), so a rewritten record is re-read.
    """

    target = Path(RECORD_PATH if path is None else path)
    try:
        stat = target.stat()
    except OSError as exc:
        raise DeclaredRatesError(f"{target.name} is missing") from exc
    key = (str(target.resolve()), int(stat.st_mtime_ns), int(stat.st_size))
    cached = _CACHE.get(key)
    if cached is not None:
        return cached
    try:
        record = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise DeclaredRatesError(f"{target.name} is not readable JSON") from exc
    value = validate_record(record)
    _CACHE.clear()
    _CACHE[key] = value
    return value


def rate_check(
    label: int, measured_board_hz: float, declared: DeclaredRates | None = None
) -> dict:
    """Module-level form of :meth:`DeclaredRates.rate_check` on the committed record."""

    return (declared or load_declared_rates()).rate_check(label, measured_board_hz)


def declared_rates_binding(declared: DeclaredRates | None = None) -> dict:
    return (declared or load_declared_rates()).binding()
