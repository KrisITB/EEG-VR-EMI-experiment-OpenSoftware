"""Design-authority ``operator_mode`` contract.

A run is executed under exactly one of two operator-acknowledgement regimes:

- ``live``: the default, unchanged behavior. A human operator supplies every
  gate acknowledgement (impedance review, VR-condition ack...) the way the
  system has always required. No field on this contract may auto-satisfy an
  ack in this mode.
- ``synthetic``: a headless/testing campaign in which no human operator is
  present to click anything. Ack semantics are auto-satisfied so the
  campaign can run unattended, and -- because this changes what the data
  *is* (emulated data must be unmistakable as emulated) -- every
  manifest produced under this mode carries an explicit, unambiguous marker
  recording that it happened.

The single sanctioned entry point is :func:`operator_mode_record`. It is the
only place ``auto_operator_ack``/``emulated_data``/``emulated_data_marker``
are ever paired with an ``operator_mode`` value, so a caller cannot construct
a mismatched combination (e.g. ``live`` with ``auto_operator_ack=True``) --
there is no constructor path that accepts those fields independently of the
mode. ``OperatorModeRecord.validate`` is a second, defense-in-depth check
for any record that does reach the dataclass directly (for example one
round-tripped from a manifest already on disk).
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from enum import Enum


OPERATOR_MODE_SCHEMA_VERSION = "experiment1_operator_mode.v1"

# Unambiguous, greppable marker text stamped into every manifest a synthetic
# (headless) campaign produces. Chosen to read clearly out of context in a
# manifest diff, a results report, or a operator skimming raw JSON --
# The "unmistakable as emulated" requirement.
EMULATED_DATA_MARKER = "EMULATED_DATA_OPERATOR_MODE_SYNTHETIC_AUTO_ACK"


class OperatorMode(str, Enum):
    """Which operator-acknowledgement regime a run executes under."""

    LIVE = "live"
    SYNTHETIC = "synthetic"


class OperatorModeError(ValueError):
    """Raised when an operator_mode value or record is invalid."""


@dataclass(frozen=True)
class OperatorModeRecord:
    """The exact, matched operator_mode fact set stamped into a manifest.

    Never construct this directly with hand-picked field values -- use
    :func:`operator_mode_record`, which is the one place the mode and its
    (auto_operator_ack, emulated_data, emulated_data_marker) triple are
    paired. ``validate()`` is the defense-in-depth check that catches a
    mismatched record however it was built (including one deserialized from
    an on-disk manifest written by a future/different caller).
    """

    schema_version: str = OPERATOR_MODE_SCHEMA_VERSION
    operator_mode: str = OperatorMode.LIVE.value
    auto_operator_ack: bool = False
    emulated_data: bool = False
    emulated_data_marker: str = ""

    def validate(self) -> None:
        try:
            mode = OperatorMode(self.operator_mode)
        except ValueError as exc:
            raise OperatorModeError(
                f"operator_mode must be one of {[m.value for m in OperatorMode]}, "
                f"got {self.operator_mode!r}"
            ) from exc
        if mode is OperatorMode.SYNTHETIC:
            if not self.auto_operator_ack:
                raise OperatorModeError(
                    "operator_mode=synthetic must auto-satisfy operator acks "
                    "(auto_operator_ack must be True) -- a synthetic campaign "
                    "has no human operator to supply one"
                )
            if not self.emulated_data or not self.emulated_data_marker:
                raise OperatorModeError(
                    "operator_mode=synthetic must record an unmistakable "
                    "emulated-data marker (D-18/D-20) -- emulated_data and "
                    "emulated_data_marker must both be set"
                )
        else:
            if self.auto_operator_ack:
                raise OperatorModeError(
                    "operator_mode=live must never auto-satisfy an operator "
                    "ack -- live semantics are unchanged by this contract"
                )
            if self.emulated_data or self.emulated_data_marker:
                raise OperatorModeError(
                    "operator_mode=live must never carry an emulated-data "
                    "marker -- that marker means synthetic, unconditionally"
                )

    def to_dict(self) -> dict:
        self.validate()
        return asdict(self)


def operator_mode_record(mode: "OperatorMode | str | None") -> OperatorModeRecord:
    """Build the one matched ``OperatorModeRecord`` for ``mode``.

    ``mode`` may be an :class:`OperatorMode`, its string value, or ``None``
    (treated as the default, ``live`` -- live is unchanged and is the
    default per item 60b's brief). This is the only function that pairs an
    operator_mode with its auto_operator_ack/emulated_data/marker triple; a
    caller cannot request e.g. "synthetic without the marker" through this
    API.
    """

    if mode is None:
        resolved = OperatorMode.LIVE
    else:
        try:
            resolved = OperatorMode(mode)
        except ValueError as exc:
            raise OperatorModeError(
                f"operator_mode must be one of {[m.value for m in OperatorMode]}, "
                f"got {mode!r}"
            ) from exc
    if resolved is OperatorMode.SYNTHETIC:
        record = OperatorModeRecord(
            operator_mode=resolved.value,
            auto_operator_ack=True,
            emulated_data=True,
            emulated_data_marker=EMULATED_DATA_MARKER,
        )
    else:
        record = OperatorModeRecord(operator_mode=resolved.value)
    record.validate()
    return record
