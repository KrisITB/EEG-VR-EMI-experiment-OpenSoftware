"""What Main would still refuse after the freeze (D6, pm146). Read-only.

The freeze preview (GET .../study-state/freeze-preview) lists these rows as
information: they never make the freeze refuse. Each row is
``{"key", "state", "text", "source"}`` with ``state`` one of ``ok``,
``refuses`` or ``unknown``; ``text`` is the plain sentence the operator reads.

Sources:
- ``MainExperimentAuthority.status()`` blockers (the same read-only status the
  Main start and the pre-run checks use), mapped to plain sentences. The two
  blockers the freeze itself clears are left out.
- ``thresholds_signed``: the one Main prerequisite that status does not check,
  read at the Main attempt snapshot (``eeg/acquisition/main_experiment.py``,
  ``_attempt_authority_snapshot``, the D1 region): since D1(a) the approval of
  the quality limits is the SIGNED ``operational_qc_policy`` line the protocol
  signature writes, and it must pin the exact limits record the study
  configuration names (path and digest). This row reads the same two inputs
  with the same conditions; it writes nothing.

The two former pending-ruling rows are gone: the config file's
``approvals.operational_qc_thresholds`` line is no longer read by Main (D1(a)),
and the SD-card preparation record gate is retired (D2).
"""

from __future__ import annotations

from typing import Any, Mapping

from eeg.protocol_signing import (
    EMULATOR_SIGNATURE_MESSAGE,
    HARDWARE_SYSTEM_TEST_SIGNATURE_MESSAGE,
    LEGACY_SIGNATURE_MESSAGE,
    STALE_PROTOCOL_MAIN_MESSAGE,
    TECHNICAL_VALIDATION_SET_MAIN_MESSAGE,
    UNKNOWN_SOURCES_SIGNATURE_MESSAGE,
    UNSIGNED_PROTOCOL_MAIN_MESSAGE,
)

#: Blockers the freeze itself clears; not "after the freeze".
CLEARED_BY_THE_FREEZE = frozenset({
    "Preregistration freeze is absent",
    "Main collection phase has not started",
})

SIGNATURE_BLOCKERS: dict[str, str] = {
    UNSIGNED_PROTOCOL_MAIN_MESSAGE: (
        "The protocol is not signed. Sign it (Preparation, step 5) after the timing check "
        "(step 3b), so the signature covers Main."
    ),
    STALE_PROTOCOL_MAIN_MESSAGE: "The protocol signature is no longer current. Sign again (Preparation, step 5).",
    HARDWARE_SYSTEM_TEST_SIGNATURE_MESSAGE: (
        "The protocol signature covers hardware system tests only, not Main: run the timing check "
        "(Preparation step 3b), then sign again (step 5)."
    ),
    EMULATOR_SIGNATURE_MESSAGE: (
        "The protocol was signed on emulators. Sign again with the real EEG board and the real "
        "headset connected (Preparation, step 5)."
    ),
    LEGACY_SIGNATURE_MESSAGE: (
        "The protocol signature does not record which devices were used. Sign again with both "
        "real devices connected (Preparation, step 5)."
    ),
    UNKNOWN_SOURCES_SIGNATURE_MESSAGE: (
        "The protocol signature does not confirm real devices. Sign again with both real devices "
        "connected (Preparation, step 5)."
    ),
}

OTHER_BLOCKERS: dict[str, str] = {
    "Approved operational QC thresholds are absent": (
        "Recording-quality limits measured on the real board are not on record. Record them "
        "(Preparation, step 3)."
    ),
    "Approved refresh settling duration is absent": (
        "The waiting time after a refresh-rate change is not signed for Main. Run the headset "
        "response check (step 4), then sign (step 5) with the timing check (step 3b) done."
    ),
    "Approved watermelon-phantom contact policy is absent": (
        "The phantom contact policy is not approved. It is approved when the protocol is signed "
        "(Preparation, step 5)."
    ),
    "Approved impedance measurement method is absent": (
        "The impedance measurement method is not approved. It is approved when the protocol is "
        "signed (Preparation, step 5)."
    ),
    "Real EEG hardware is required": "Main needs the real EEG board connected (Preparation, step 2).",
    "Real Quest hardware is required": "Main needs the real Quest headset connected (Preparation, step 2).",
}


def _sentence(text: str) -> str:
    text = str(text).strip()
    return text if text.endswith((".", "!", "?")) else f"{text}."


def _row(key: str, state: str, text: str, source: str) -> dict[str, str]:
    return {"key": key, "state": state, "text": _sentence(text), "source": source}


THRESHOLDS_SIGNED_SOURCE = "signed approval"


def _thresholds_signed(
    study_config: Mapping[str, Any] | None,
    quality_line: Mapping[str, Any] | None,
    quality_error: str | None,
) -> dict[str, str]:
    """D1(a): the same check Main's attempt snapshot makes, read-only.

    Main refuses ``..._thresholds_unapproved`` when the signed
    ``operational_qc_policy`` line is absent, ``not_recorded`` or pins no
    record, and ``..._thresholds_signature_mismatch`` when the pinned record is
    not the configuration's ``operational_qc_thresholds.record`` (path, digest).
    """

    key, source = "thresholds_signed", THRESHOLDS_SIGNED_SOURCE
    if quality_error:
        return _row(key, "unknown", f"Whether the quality limits are signed could not be read ({quality_error})", source)
    if not isinstance(study_config, Mapping):
        return _row(key, "unknown",
                    "The study configuration could not be read, so the signed quality limits cannot be "
                    "compared with the limits record on file", source)
    if (
        not isinstance(quality_line, Mapping)
        or quality_line.get("not_recorded")
        or not quality_line.get("source_record_id")
        or not quality_line.get("source_record_digest")
    ):
        return _row(key, "refuses", "The quality limits are not signed yet: sign the protocol (Preparation step 5)", source)
    qc = study_config.get("operational_qc_thresholds")
    limits_record = (qc.get("record") if isinstance(qc, Mapping) else None) or {}
    if not isinstance(limits_record, Mapping) or (
        quality_line.get("source_record_id") != limits_record.get("path")
        or quality_line.get("source_record_digest") != limits_record.get("digest")
    ):
        return _row(key, "refuses",
                    "The signed quality limits are not the limits record on file: sign the protocol again "
                    "(Preparation step 5)", source)
    return _row(key, "ok", "The quality limits are signed, and the signature covers the limits record on file", source)


def main_readiness_rows(
    *,
    authority_status: Mapping[str, Any] | None,
    study_config: Mapping[str, Any] | None,
    record_refs: Mapping[str, Any] | None,
    authority_error: str | None = None,
    quality_limits_approval: Mapping[str, Any] | None = None,
    quality_limits_error: str | None = None,
) -> list[dict[str, str]]:
    """The rows, in a fixed order: signature scope, technical-validation set,
    the other status blockers, then whether the quality limits are signed.
    Pure. ``quality_limits_approval`` is the current signed
    ``operational_qc_policy`` approval (``None`` when there is none);
    ``quality_limits_error`` says why it could not be read. ``record_refs`` is
    accepted for the caller's shape and not read by any row since D2."""

    rows: list[dict[str, str]] = []
    source = "MainExperimentAuthority.status"
    if not isinstance(authority_status, Mapping):
        rows.append(_row("main_authority", "unknown",
                         f"The Main readiness could not be read ({authority_error or 'no status'})", source))
    else:
        blockers = [str(b) for b in authority_status.get("blocking_reasons") or [] if str(b) not in CLEARED_BY_THE_FREEZE]
        signature = [SIGNATURE_BLOCKERS[b] for b in blockers if b in SIGNATURE_BLOCKERS]
        rows.append(_row("signature_scope", "refuses", signature[0], source) if signature else _row(
            "signature_scope", "ok", "The protocol signature is current and covers Main", source))
        if TECHNICAL_VALIDATION_SET_MAIN_MESSAGE in blockers:
            rows.append(_row("technical_validation_set", "refuses",
                             "The signature's validation items are not signed or no longer current. They are "
                             "recorded when the protocol is signed (Preparation, step 5)", source))
        else:
            rows.append(_row("technical_validation_set", "ok", "The signature's validation items are current", source))
        for blocker in blockers:
            if blocker in SIGNATURE_BLOCKERS or blocker == TECHNICAL_VALIDATION_SET_MAIN_MESSAGE:
                continue
            rows.append(_row("main_authority", "refuses", OTHER_BLOCKERS.get(blocker, blocker), source))
    rows.append(_thresholds_signed(study_config, quality_limits_approval, quality_limits_error))
    return rows


__all__ = ["CLEARED_BY_THE_FREEZE", "THRESHOLDS_SIGNED_SOURCE", "main_readiness_rows"]
