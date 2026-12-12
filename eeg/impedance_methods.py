"""Experiment 1 Cyton impedance method identities.

Two methods exist side by side (option 1A)

* ``METHOD_ID`` -- the id string every existing caller already uses -- now
  denotes the **new** method: OpenBCI GUI commit 446d51a impedance-check channel
  settings (bias NOT included, SRB2 connected) and the tone-band median
  estimator (27-37 Hz Butterworth band, median of five 1-s windows).
* ``LEGACY_METHOD_ID`` -- the same string with a literal ``legacy_`` prefix --
  denotes the previous method, kept byte-for-byte: GUI v6.0.0-beta.1 settings
  (bias included, SRB2 disconnected) and the 5-50 Hz + 50/60 Hz notch filter on
  the final one second.

The default everywhere is ``METHOD_ID``. Only an explicit request (the
``method`` parameter of ``POST /api/impedance`` / ``/api/impedance/{ch}``)
selects the legacy method. Records written before carry
``METHOD_ID`` with legacy content; they are read-only history and are not
re-validated against the new method.

This module holds plain data only so that the settings, transaction and
estimator modules can all import it without an import cycle.
"""

from __future__ import annotations


METHOD_ID = "experiment1.openbci_gui_v6_0_0_beta_1_impedance_compatibility.v1"
LEGACY_METHOD_ID = "legacy_" + METHOD_ID
KNOWN_METHOD_IDS = (METHOD_ID, LEGACY_METHOD_ID)
#: Short request alias accepted by the API in addition to the full ids.
LEGACY_METHOD_ALIAS = "legacy"

# ADS1299 channel-settings fields in OpenBCI ``x<ch><fields>X`` order:
# power, gain, input type, bias, SRB2, SRB1.
#: New method: OpenBCI_GUI 446d51a ``BoardCyton.pde`` ``setCheckingImpedanceCyton``:
#: power on (0), gain x1 (0), normal input (0), Bias.NO_INCLUDE (0),
#: Srb2.CONNECT (1), Srb1.DISCONNECT (0).
IMPEDANCE_ACTIVE_SETTINGS_FIELDS = "000010"
#: Legacy method: OpenBCI_GUI v6.0.0-beta.1 (before 446d51a): Bias.INCLUDE (1),
#: Srb2.DISCONNECT (0); otherwise identical.
LEGACY_IMPEDANCE_ACTIVE_SETTINGS_FIELDS = "000100"

ACTIVE_SETTINGS_FIELDS_BY_METHOD = {
    METHOD_ID: IMPEDANCE_ACTIVE_SETTINGS_FIELDS,
    LEGACY_METHOD_ID: LEGACY_IMPEDANCE_ACTIVE_SETTINGS_FIELDS,
}

OPENBCI_GUI_IMPEDANCE_SETTINGS_COMMIT = "446d51a169ad6f7595b41ae01acc9bf45382159f"
OPENBCI_GUI_IMPEDANCE_SETTINGS_SOURCE = {
    "repository": "OpenBCI/OpenBCI_GUI",
    "commit": OPENBCI_GUI_IMPEDANCE_SETTINGS_COMMIT,
    "path": "OpenBCI_GUI/BoardCyton.pde",
    "function": "setCheckingImpedanceCyton",
    "change": "bias Bias.INCLUDE -> Bias.NO_INCLUDE; srb2 Srb2.DISCONNECT -> Srb2.CONNECT",
}


class UnknownImpedanceMethodError(ValueError):
    """An impedance method id that is neither the current nor the legacy id."""


def resolve_method_id(value: str | None) -> str:
    """Return the canonical method id for an optional request value.

    ``None`` or an empty string means the default (``METHOD_ID``). The full
    legacy id and the alias ``"legacy"`` select the legacy method. Anything
    else raises :class:`UnknownImpedanceMethodError`.
    """

    if value is None:
        return METHOD_ID
    text = str(value).strip()
    if not text or text == METHOD_ID:
        return METHOD_ID
    if text in {LEGACY_METHOD_ID, LEGACY_METHOD_ALIAS}:
        return LEGACY_METHOD_ID
    raise UnknownImpedanceMethodError(
        f"Unknown impedance method {text!r}; expected {METHOD_ID!r} (default) "
        f"or {LEGACY_METHOD_ID!r}"
    )


def is_legacy(method_id: str | None) -> bool:
    return resolve_method_id(method_id) == LEGACY_METHOD_ID


# --- Decoding a stored scan summary or contact record (fix round) -----
#
# The legacy method is DIAGNOSTIC-ONLY (decision, fail closed) a legacy
# scan never satisfies or feeds any gate, baseline or pairing.
#
#   ``legacy_`` id -> legacy (diagnostic only)
#   current id WITH ``method_parameters`` -> the current (new) method
#   current id WITHOUT ``method_parameters``-> record (legacy content)
#   no method id at all -> unspecified (emulator/synthetic
#                                              summaries written
#                                              unchanged behaviour)
#   any other id -> other_id: never written by this
#                                              software (synthetic fixtures);
#                                              behaviour unchanged, but pairs
#                                              only with the same id
METHOD_STATUS_CURRENT = "current"
METHOD_STATUS_LEGACY = "legacy_diagnostic_only"
METHOD_STATUS_PRE_T246 = "pre_t246_legacy_content"
METHOD_STATUS_UNSPECIFIED = "unspecified"
METHOD_STATUS_OTHER = "other_id"
QUALIFYING_METHOD_STATUSES = frozenset(
    {METHOD_STATUS_CURRENT, METHOD_STATUS_UNSPECIFIED, METHOD_STATUS_OTHER}
)


def stored_method_status(value) -> str:
    """Decode the method of a stored summary/record (see the table above)."""

    if not hasattr(value, "get"):
        return METHOD_STATUS_UNSPECIFIED
    method_id = value.get("method_id")
    if method_id is None or method_id == "":
        return METHOD_STATUS_UNSPECIFIED
    if method_id == LEGACY_METHOD_ID:
        return METHOD_STATUS_LEGACY
    if method_id == METHOD_ID:
        parameters = value.get("method_parameters")
        if hasattr(parameters, "get") and parameters:
            return METHOD_STATUS_CURRENT
        return METHOD_STATUS_PRE_T246
    return METHOD_STATUS_OTHER


def stored_method_qualifies(value) -> bool:
    """Whether a stored summary/record may satisfy or feed a gate/baseline/pair."""

    return stored_method_status(value) in QUALIFYING_METHOD_STATUSES


def stored_method_pairing_key(value) -> tuple:
    """Two scans are the same method for post/pre pairing iff their keys match:
    the decoded status, the id, (current method) the method record digest and the
    filter identity (P14 /: a scan stamped before the steady-state filter
    start has no ``filter_id`` and never pairs with a current-filter scan)."""

    status = stored_method_status(value)
    parameters = value.get("method_parameters") if hasattr(value, "get") else None
    digest = parameters.get("method_record_digest") if hasattr(parameters, "get") else None
    method_id = value.get("method_id") if hasattr(value, "get") else None
    filter_id = parameters.get("filter_id") if hasattr(parameters, "get") else None
    return (status, method_id, digest, filter_id)


def stored_method_refusal_text(value) -> str | None:
    """Plain-English reason a stored scan cannot qualify, or ``None``."""

    status = stored_method_status(value)
    if status == METHOD_STATUS_LEGACY:
        return (
            "this scan used the legacy impedance method, which is diagnostic only "
            "and never counts for a gate, baseline or pairing"
        )
    if status == METHOD_STATUS_PRE_T246:
        return (
            "this scan was recorded before the 2026-11-09 method change (legacy "
            "content under the current method id) and no longer counts"
        )
    return None


__all__ = [
    "ACTIVE_SETTINGS_FIELDS_BY_METHOD",
    "IMPEDANCE_ACTIVE_SETTINGS_FIELDS",
    "KNOWN_METHOD_IDS",
    "LEGACY_IMPEDANCE_ACTIVE_SETTINGS_FIELDS",
    "LEGACY_METHOD_ALIAS",
    "LEGACY_METHOD_ID",
    "METHOD_ID",
    "OPENBCI_GUI_IMPEDANCE_SETTINGS_COMMIT",
    "OPENBCI_GUI_IMPEDANCE_SETTINGS_SOURCE",
    "METHOD_STATUS_CURRENT",
    "METHOD_STATUS_LEGACY",
    "METHOD_STATUS_PRE_T246",
    "METHOD_STATUS_OTHER",
    "METHOD_STATUS_UNSPECIFIED",
    "QUALIFYING_METHOD_STATUSES",
    "UnknownImpedanceMethodError",
    "is_legacy",
    "resolve_method_id",
    "stored_method_pairing_key",
    "stored_method_qualifies",
    "stored_method_refusal_text",
    "stored_method_status",
]
