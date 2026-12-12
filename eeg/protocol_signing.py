"""Atomic, snapshot-bound Protocol signing (OF-04/05).

The browser is deliberately not an authority here. A GET returns one
canonical projection of the protocol, setup evidence and live identities.
POST supplies only that projection's digest, an entered name and an
acknowledgement; the server rebuilds the projection before writing anything.
"""

from __future__ import annotations

import contextlib
import contextvars
import copy
import hashlib
import json
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping

from eeg.contracts.canonical_json import canonical_json_sha256
from eeg.contracts.study_state import METHODOLOGY_FILE
from eeg.device_state import board_identity_kind
from eeg.runtime_fingerprint import is_known_fingerprint
from eeg.eeg_preflight import evaluate_setup_evidence_applicability
from eeg.study_config import validate_signer_name
from eeg.study_config import fingerprint as study_config_fingerprint
from eeg.study_config import load as load_study_config


# pm154: the signature RECORDS the preregistration file's sha256 for information
# (None when the file is absent); it never requires, compares or pins it.
METHODOLOGY_PATH = Path(__file__).resolve().parents[1] / METHODOLOGY_FILE
TIMING_PROFILE = "technical_validation_cyton_daisy_timing.v1"
STALE_SNAPSHOT_MESSAGE = "The protocol changed since you reviewed it. Review again and sign."

# a protocol signature taken on emulator sources is a
# rehearsal / hardware-system-test scoped signature, never a Main one. The
# scope names mirror the J1 device-source scoping rule of
# ``eeg.hardware_system_test_qc.propose_refresh_settling_duration``.
SIGNATURE_SCOPE_MAIN = "main_and_hardware_system_test"
SIGNATURE_SCOPE_EMULATOR = "hardware_system_test_or_rehearsal_only"
# real-hardware sources but no eligible Cyton-Daisy timing verdict. The
# timing verdict is optional for a hardware-system-test signature; a signature
# without it is scoped to the hardware system test and is never Main-eligible.
SIGNATURE_SCOPE_HARDWARE_SYSTEM_TEST = "hardware_system_test_only"
HARDWARE_SYSTEM_TEST_SIGNATURE_MESSAGE = (
    "Signature was taken without an eligible Cyton-Daisy timing verdict (hardware system "
    "test scope); sign again with an eligible timing verdict before Main."
)
EMULATOR_SIGNATURE_MESSAGE = "Signature was taken on emulator sources; sign in the hardware session."
LEGACY_SIGNATURE_MESSAGE = (
    "Signature carries no device provenance; sign again in the hardware session."
)
UNKNOWN_SOURCES_SIGNATURE_MESSAGE = (
    "Signature was taken without confirmed real device sources; sign in the hardware session."
)
NOT_RECORDED_EMULATOR = "not recorded (emulator-sourced)"
NOT_RECORDED_HARDWARE_SYSTEM_TEST = "not recorded (hardware system test; not required)"

# D-WALK-2 fix (c), PM pm156: a Cyton-Daisy timing check that is on record but
# cannot be used (it stopped, failed or did not verify) is never erased; Sign
# refuses it FIRST, saying how it ended and that step 3b must be run again.
TIMING_CHECK_NOT_USABLE_REASON = "timing_check_not_usable"
TIMING_CHECK_NOT_USABLE_MESSAGE = (
    "The last Cyton-Daisy timing check did not finish ({stop}). "
    "Run step 3b again until it reads Done."
)
# pm376 point 2: a check whose recording is done and that waits only for its card file
# (workflow status awaiting_sd) did not fail; the refusal says what it waits for.
TIMING_CHECK_WAITING_FOR_CARD_MESSAGE = (
    "The last Cyton-Daisy timing check is waiting for its card file. Copy the file to the drop "
    "folder and press \"Recheck matched SD\" in step 3b until it reads Done."
)


def timing_check_not_usable(timing: Mapping[str, Any] | None) -> bool:
    """A timing check is on record (an evidence id) but is not an eligible result."""

    timing = timing if isinstance(timing, Mapping) else {}
    return bool(timing.get("evidence_id")) and timing.get("eligible") is not True


def timing_check_stop_text(timing: Mapping[str, Any] | None) -> str:
    """``<status>: <reason>`` for a timing check on record: its workflow status and
    the reason it stopped (else the verdict and the verifier's reason)."""

    timing = timing if isinstance(timing, Mapping) else {}
    status = str(timing.get("workflow_status") or timing.get("verdict") or "unknown").strip()
    reason = str(timing.get("stop_reason") or timing.get("reason") or "no reason was recorded")
    return f"{status}: {reason.strip().rstrip('.')}"

# (confirmed by
# the operator) the Main gate requires a CURRENT, Main-scoped
# protocol signature -- not merely the absence of an emulator-scoped one.
# ``signature_main_refusal`` below already refuses a *current* signature that
# is emulator-scoped or legacy-shaped; these two messages cover the two
# cases it was never asked about: no signature exists at all, or the latest
# signature is no longer current (stale/invalidated).
UNSIGNED_PROTOCOL_MAIN_MESSAGE = (
    "The Protocol has not been signed; sign a current, Main-scoped Protocol "
    "before starting Main."
)
STALE_PROTOCOL_MAIN_MESSAGE = (
    "The Protocol signature is no longer current; sign again before starting Main."
)
# P5 (L1): the technical-validation set is recorded only by the Protocol
# signature (its "technical_validation_set" item); there is no separate
# technical-validation approval any more. Pre-run step 5 ("Sign protocol").
TECHNICAL_VALIDATION_SET_MAIN_MESSAGE = (
    # pm224: a SIGNATURE item, not a campaign (constant name and reason codes kept).
    "The signature's validation items are not signed or no longer current; sign "
    "the Protocol (Preparation, step 5) before starting Main."
)


def carried_settling_allowed(settling: Mapping[str, Any], provenance: Mapping[str, Any]) -> bool:
    """a headset response check carried over from a paused technical-validation
    campaign's earlier runtime may back ONLY a hardware-system-test scoped signature.
    A check made on the live runtime is unaffected."""

    if not (isinstance(settling, Mapping) and settling.get("carried_over") is True):
        return True
    return isinstance(provenance, Mapping) and provenance.get("signature_scope") == SIGNATURE_SCOPE_HARDWARE_SYSTEM_TEST


def signature_main_refusal(content: Mapping[str, Any] | None) -> str | None:
    """Return the Main-gate refusal for a signed snapshot, or ``None``.

    Main requires device sources that were both real hardware, no emulator
    marking anywhere in the snapshot, and no headset-response record marked
    ``emulated`` (follow-up). A snapshot with no provenance block at
    all is refused (fail closed).
    """

    content = content if isinstance(content, Mapping) else {}
    provenance = content.get("device_provenance")
    if not isinstance(provenance, Mapping):
        return LEGACY_SIGNATURE_MESSAGE
    settling = content.get("fixed_settling_rule")
    settling_emulated = isinstance(settling, Mapping) and settling.get("emulated") is True
    if (
        provenance.get("signature_scope") != SIGNATURE_SCOPE_MAIN
        or provenance.get("main_eligible") is not True
        or provenance.get("emulator_sourced") is not False
        or provenance.get("eeg_source") != "hardware"
        or provenance.get("quest_source") != "hardware"
        or settling_emulated
    ):
        if (
            provenance.get("signature_scope") == SIGNATURE_SCOPE_HARDWARE_SYSTEM_TEST
            and provenance.get("emulator_sourced") is False
            and provenance.get("eeg_source") == "hardware"
            and provenance.get("quest_source") == "hardware"
            and not settling_emulated
        ):
            return HARDWARE_SYSTEM_TEST_SIGNATURE_MESSAGE
        if (
            provenance.get("emulator_sourced") is not True
            and not settling_emulated
            and provenance.get("eeg_source") != "emulator"
            and provenance.get("quest_source") != "emulator"
        ):
            return UNKNOWN_SOURCES_SIGNATURE_MESSAGE
        return EMULATOR_SIGNATURE_MESSAGE
    return None


def signature_scope_if_signed(content: Mapping[str, Any] | None) -> dict[str, Any]:
    """D5 (pm146): the scope a signature made NOW on ``content`` would have.

    Read-only, computed from the same snapshot content the Sign press binds
    (``device_provenance`` and the timing verdict). Real hardware with no
    Cyton-Daisy timing evidence gives a hardware-system-test-only signature
    (``_default_content``); the page warns before Sign. Never claims Main for
    content it cannot read."""

    content = content if isinstance(content, Mapping) else {}
    provenance = content.get("device_provenance")
    provenance = provenance if isinstance(provenance, Mapping) else {}
    evidence = content.get("evidence")
    timing = evidence.get("timing_verdict") if isinstance(evidence, Mapping) else None
    timing = timing if isinstance(timing, Mapping) else {}
    scope = provenance.get("signature_scope")
    covers_main = (
        scope == SIGNATURE_SCOPE_MAIN
        and provenance.get("main_eligible") is True
        and provenance.get("emulator_sourced") is False
    )
    limited = scope == SIGNATURE_SCOPE_HARDWARE_SYSTEM_TEST
    # D-WALK-2 fix (c): a Main-scoped content whose timing check is on record but
    # not usable is refused by Sign, so it never covers Main.
    not_usable = scope == SIGNATURE_SCOPE_MAIN and timing_check_not_usable(timing)
    if not_usable:
        covers_main = False
    if covers_main:
        reason = None
    elif not_usable:
        reason = TIMING_CHECK_NOT_USABLE_REASON
    elif limited:
        reason = "no_timing_check"
    elif provenance.get("emulator_sourced") is True or scope == SIGNATURE_SCOPE_EMULATOR:
        reason = "emulator_sources"
    else:
        reason = "sources_unconfirmed"
    return {
        "scope": scope,
        "covers_main": covers_main,
        "limited_to_hardware_system_test": limited,
        "limited_reason": reason,
        "timing_check_on_record": bool(timing.get("evidence_id")),
        "timing_check_eligible": timing.get("eligible") is True,
        "timing_check_stop": timing_check_stop_text(timing) if timing_check_not_usable(timing) else None,
    }


# (option 1) a LIVE device fact that is
# ABSENT (disconnected, stream stopped, sources not yet re-selected after a
# restart) is "nothing to compare" -- the / validate_qc_threshold_record
# convention -- when judging whether the signed content is still current. A
# present, different value still invalidates; the config fingerprint, software
# identity and every evidence identity/digest are always
# compared (None there is drift); the preregistration digest never (recorded only, pm154). Readiness to collect stays with the Arm and
# admission gates. This changes only the live-vs-signed comparison, never what
# is signed.
_PROVENANCE_DEVICE_KEYS = ("eeg_source", "quest_source", "board_identity", "headset_identity")
_PROVENANCE_DERIVED_KEYS = ("emulator_sourced", "main_eligible", "signature_scope")
_IDENTITY_KEYS = ("board_identity", "headset_identity")


def identity_compatible(signed: Mapping[str, Any] | None, live: Mapping[str, Any] | None) -> bool:
    """Every PRESENT live identity value equals the signed one."""

    signed = signed or {}
    live = live or {}
    return all(
        live.get(key) is None or _compared_identity(key, live.get(key)) == _compared_identity(key, signed.get(key))
        for key in _IDENTITY_KEYS
    )


def _compared_identity(key: str, value: Any) -> Any:
    """(operator) the board identity is the
    serial port path; it is compared by kind only (``board_identity_kind``)."""

    return board_identity_kind(value) if key == "board_identity" else value


def _without_port_path(block: Any) -> Any:
    """``block`` with its ``board_identity`` port path reduced to its kind."""

    if isinstance(block, Mapping) and "board_identity" in block:
        return {**block, "board_identity": board_identity_kind(block.get("board_identity"))}
    return block


def _software_currency_view(software: Any) -> dict[str, Any]:
    """only the runtime fingerprint decides whether the software is
    still the signed one. ``commit`` and the dirty flags stay in the signed
    snapshot for provenance; a legacy signature without a fingerprint compares
    as ``None`` and so reads as no longer current."""

    value = software.get("runtime_fingerprint") if isinstance(software, Mapping) else None
    return {"runtime_fingerprint": value if is_known_fingerprint(value) else None}


def _runtime_unknown(content: Mapping[str, Any]) -> bool:
    """fail-closed: True when ``content`` carries no known runtime
    fingerprint (git unavailable, or a legacy signature)."""

    protocol = content.get("protocol_identity") if isinstance(content, Mapping) else None
    software = protocol.get("software") if isinstance(protocol, Mapping) else None
    return not is_known_fingerprint(
        software.get("runtime_fingerprint") if isinstance(software, Mapping) else None
    )


def _currency_view(content: Mapping[str, Any]) -> dict[str, Any]:
    """``content`` as compared for currency: identical except that the
    software block is reduced to its runtime fingerprint. The study-config
    fingerprint still binds exactly. The preregistration digest is never compared,
    for any signature scope or use (pm154): it stays in the signed snapshot as a
    record only. ``evidence.latest_contact`` is
    dropped too (informational), and every ``board_identity``
    (the serial port path) is compared by kind only: stored and live alike, so a signature stored with its port
    path inside still reads current on another port."""

    view = dict(content)
    evidence = view.get("evidence")
    if isinstance(evidence, Mapping) and ({"latest_contact", "timing_information"} & set(evidence)):
        # the setup contact record is informational (Arm no longer
        # needs one; each Run scans its own contact at Run start), so an optional
        # scan taken after signing never makes the signature stale. pm235: the
        # clock-timing information block is information only in the same way: a
        # later information recording never makes the signature stale.
        view["evidence"] = {
            k: v for k, v in evidence.items() if k not in {"latest_contact", "timing_information"}
        }
    for key in ("device_identity", "device_provenance"):
        if key in view:
            view[key] = _without_port_path(view[key])
    evidence = view.get("evidence")
    timing = evidence.get("timing_verdict") if isinstance(evidence, Mapping) else None
    if isinstance(timing, Mapping) and "recorded_identity" in timing:
        view["evidence"] = {
            **evidence,
            "timing_verdict": {**timing, "recorded_identity": _without_port_path(timing.get("recorded_identity"))},
        }
    protocol = view.get("protocol_identity")
    if isinstance(protocol, Mapping):
        view["protocol_identity"] = {
            **protocol,
            "software": _software_currency_view(protocol.get("software")),
        }
        methodology = protocol.get("methodology")
        if isinstance(methodology, Mapping):
            view["protocol_identity"]["methodology"] = {
                key: value for key, value in methodology.items() if key != "digest"
            }
    return view


def mask_absent_device_facts(signed: Mapping[str, Any], live: Mapping[str, Any]) -> dict[str, Any]:
    """``live`` with every ABSENT device fact replaced by the signed value, so
    that comparing it with ``signed`` ignores them and only them."""

    masked = dict(live)
    signed_identity = signed.get("device_identity") if isinstance(signed.get("device_identity"), Mapping) else {}
    live_identity = live.get("device_identity") if isinstance(live.get("device_identity"), Mapping) else {}
    if isinstance(live.get("device_identity"), Mapping):
        masked["device_identity"] = {
            **live_identity,
            **{k: signed_identity.get(k) for k in _IDENTITY_KEYS if live_identity.get(k) is None},
        }
    signed_prov = signed.get("device_provenance")
    live_prov = live.get("device_provenance")
    if isinstance(signed_prov, Mapping) and isinstance(live_prov, Mapping):
        merged = dict(live_prov)
        for key in _PROVENANCE_DEVICE_KEYS:
            if live_prov.get(key) is None:
                merged[key] = signed_prov.get(key)
        if live_prov.get("eeg_source") is None or live_prov.get("quest_source") is None:
            # The derived trio is computed from both sources; with one absent
            # it is not a live fact either.
            for key in _PROVENANCE_DERIVED_KEYS:
                merged[key] = signed_prov.get(key)
        masked["device_provenance"] = merged
    return masked


def live_signature_refusal(
    investigator_validation: Any, latest: Any, *, state: Any = None, require_live: bool = False,
) -> str | None:
    """Dead-ends fix: the one live currency rule every gate uses.

    ``latest`` is the stored signature record the caller already read. Returns
    None when it is stored-current AND the live check
    (``investigator_validation.protocol_currency_provider``, i.e.
    ``ProtocolSigningService.currency``) says ``signed`` for that same
    signature; otherwise the plain reason. Fails closed when the live check
    raises. ``state`` (the app state), when given, supplies the server's own
    signing service (``state.protocol_signing.currency``), which wins over the
    store's wired provider. With no signing service wired at all (a bare
    store, as in some unit tests) only the stored flag is judged: every server
    wires one (``eeg.routes_settings.register_settings_routes``). Main passes
    ``require_live=True`` (EEG review MINOR-1) with no live check wired
    a Main gate refuses instead of trusting the stored flag alone."""

    if not isinstance(latest, Mapping):
        return UNSIGNED_PROTOCOL_MAIN_MESSAGE if latest is None else "The protocol signature record is malformed."
    if latest.get("current") is not True:
        return str(latest.get("invalidation_reason") or STALE_PROTOCOL_MAIN_MESSAGE)
    provider = getattr(getattr(state, "protocol_signing", None), "currency", None)
    if not callable(provider):
        provider = getattr(investigator_validation, "protocol_currency_provider", None)
    if not callable(provider):
        return NO_LIVE_CHECK_MESSAGE if require_live else None
    try:
        verdict = provider()
    except Exception as exc:  # noqa: BLE001 -- fail closed
        return f"The protocol signature's currency could not be checked ({type(exc).__name__})."
    if not isinstance(verdict, Mapping):
        return "The protocol signature's currency could not be checked."
    if verdict.get("status") == "signed" and verdict.get("signature_id") == latest.get("signature_id"):
        return None
    return str(verdict.get("reason") or STALE_PROTOCOL_MAIN_MESSAGE)


NO_LIVE_CHECK_MESSAGE = "The protocol signature's currency could not be checked (no live check is wired)."


#: fix 3 follow-up: the content of ONE evaluation (``one_content_build_per_evaluation``),
#: per service. ``None`` outside a scope: every call builds afresh.
_CONTENT_SCOPE: contextvars.ContextVar[dict | None] = contextvars.ContextVar(
    "protocol_signing_content_scope", default=None
)


@contextlib.contextmanager
def one_content_build_per_evaluation():
    """One Protocol content build serves one evaluation (fix 3 follow-up, PM pm385/pm389).

    A Pre-run validation evaluation reached ``ProtocolSigningService.snapshot()`` about
    19 times (the refresh-settling re-validation in ``current_approval``,
    ``approved_refresh_stabilization_duration``, ``current_technical_validation_set``, the
    Main authority snapshot, the policy and setup-evidence checks), each building the whole
    content. Inside this scope the content is built once, on first use, and every later
    ``content()`` of the same evaluation gets a copy of it. Everything else is unchanged:
    ``snapshot()`` still judges the signature state and records drift on every call, and
    ``currency()`` still judges live against that content. The value lives only in this
    context (one evaluation on one thread); it is gone when the scope ends. No time-based or
    cross-request cache: no press or gate opens this scope."""

    token = _CONTENT_SCOPE.set({})
    try:
        yield
    finally:
        _CONTENT_SCOPE.reset(token)


@contextlib.contextmanager
def _fresh_content():
    """Guard (fix 3, eeg-review F8): inside this block every ``content()`` builds afresh, even
    if an evaluation scope is open around it. ``sign`` uses it, so a Sign press can never be
    judged against an evaluation's shared copy, whoever calls it."""

    token = _CONTENT_SCOPE.set(None)
    try:
        yield
    finally:
        _CONTENT_SCOPE.reset(token)


class ProtocolSigningError(ValueError):
    """The requested signature is incomplete or no longer matches the server."""


class StaleProtocolSnapshotError(ProtocolSigningError):
    """The submitted snapshot was replaced before the signature arrived."""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def preregistration_file_digest(path: Path) -> str | None:
    """The preregistration file's sha256, recorded for information; ``None`` when
    the file is absent or unreadable (pm154: the software works without it)."""

    try:
        return "sha256:" + hashlib.sha256(Path(path).read_bytes()).hexdigest()
    except OSError:
        return None


def _compact_policy(policy: Mapping[str, Any]) -> dict[str, Any]:
    names = (
        "preflight_absolute_max",
        "postflight_absolute_max",
        "within_scan_max_to_median_ratio",
        "postflight_to_preflight_max_ratio",
        "rail_and_saturation_rule",
    )
    return {
        "policy_id": policy.get("policy_id"),
        "digest": policy.get("digest"),
        "units": policy.get("units"),
        "limits": {name: policy.get(name) for name in names},
    }


class ProtocolSigningService:
    """Build and atomically sign the exact current Protocol projection."""

    def __init__(
        self,
        investigator_validation,
        *,
        state: Any = None,
        repository_root: str | Path | None = None,
        content_provider: Callable[[], Mapping[str, Any]] | None = None,
        clock: Callable[[], str] = _now,
        impedance_record_provider: Callable[[], Mapping[str, Any]] | None = None,
    ) -> None:
        self.investigator_validation = investigator_validation
        # D18: the method record the impedance approval statement is built
        # from (``approval_statements``); the active record by default.
        self.impedance_record_provider = impedance_record_provider
        self.state = state
        self.repository_root = Path(
            repository_root or Path(__file__).resolve().parents[1]
        ).resolve(strict=False)
        self.content_provider = content_provider
        self.clock = clock
        self._lock = threading.RLock()
        self.content_builds = 0  # how many times the content was built (tests and diagnostics)
        self.investigator_validation.protocol_snapshot_provider = self.snapshot
        # Dead-ends fix: every gate checks currency live through this.
        self.investigator_validation.protocol_currency_provider = self.currency

    def _software_identity(self) -> dict[str, Any]:
        boot = getattr(self.state, "backend_boot_identity", None)
        if hasattr(boot, "to_dict"):
            boot = boot.to_dict()
        boot = dict(boot) if isinstance(boot, Mapping) else {}
        return {
            "commit": boot.get("boot_source_commit")
            or self.investigator_validation.commit_provider(),
            "tracked_worktree_clean": boot.get("boot_tracked_worktree_clean"),
            # ``commit`` is provenance; currency is judged by this.
            "runtime_fingerprint": boot.get("boot_runtime_fingerprint"),
            "runtime_dirty": boot.get("boot_runtime_dirty"),
        }

    def _headset_settling_evidence(self) -> dict[str, Any]:
        """(operator) the exclusion window this Protocol snapshot's
        ``fixed_settling_rule`` block now carries, sourced from the latest
        durable **headset response check** record for the current headset
        (``vr.refresh_response_check.find_latest_headset_response_check``)
        instead of the frozen ``config/study_config.yaml``
        ``refresh_settling_s`` constant, which supersedes for the real
        signing path (that constant now documents only the EMULATOR
        default -- see its own comment in ``config/study_config.yaml``).

        Looked up by headset identity (``quest_serial``), with software
        identity (``commit_sha``) and the live config fingerprint as
        secondary matches -- the same "``None`` on either side is nothing
        to compare" convention
        ``vr.refresh_response_check.find_latest_headset_response_check``
        documents, mirroring the contact-record lookup. Returns
        ``{"value_s", "record_id", "digest", "blocked", "label"}``; every
        field is ``None``/``False`` when no applicable check has been run
        yet, or when the latest one is itself blocked -- :meth:`_default_content`
        never fabricates a window from nothing, and :meth:`_assert_signable`
        below refuses to sign without a passing one.

        The approval-writer side is in step: ``eeg/investigator_validation.py``
        writes the ``"refresh_settling"`` approval line AS
        (``source="headset_response_check"``, ``decision=""``, the check
        record id and digest) and re-validates it against the live check
        record. A stored ``fixed_window_config`` line is never treated as a
        current approval by any reader, and the writer methods for it were
        deleted (Pre-run clean-up, and its
        the earlier "known scope gap" note here is closed).
        """

        try:
            from vr.refresh_response_check import find_latest_headset_response_check
        except Exception:
            return {"value_s": None, "record_id": None, "digest": None, "blocked": None, "label": None, "emulated": None}

        # Read the headset serial directly off live VR device state, the
        # same field vr.refresh_response_check._headset_identity reads --
        # NOT through self._device_identity, which only resolves anything
        # when a board manager (self.state.bfm) is also present (it calls
        # live_device_identity(self.state, bfm) only when bfm is not None).
        # A headset-only identity fact must not silently depend on the
        # board being connected too.
        quest_serial = None
        try:
            quest_serial = self.state.vr_device.state.hardware_identifier
        except AttributeError:
            quest_serial = None
        if not quest_serial:
            # Absent live headset (stream stopped / not yet re-selected): look
            # up the evidence for the SIGNED headset so the live projection
            # compares the same evidence identity (the record is still
            # re-read and digest-verified from disk; if it is gone this is
            # still drift).
            latest = self.investigator_validation.latest_protocol_signature()
            signed_identity = (((latest or {}).get("snapshot") or {}).get("content") or {}).get("device_identity") or {}
            quest_serial = signed_identity.get("headset_identity")
        software = self._software_identity()
        # only a PAUSED hardware-system-test campaign supplies runtimes to carry.
        carried = self._paused_campaign_runtimes()
        record = find_latest_headset_response_check(
            quest_serial,
            software_identity={
                "commit_sha": software.get("commit"),
                "runtime_fingerprint": (
                    software.get("runtime_fingerprint")
                    if is_known_fingerprint(software.get("runtime_fingerprint"))
                    else None
                ),
            },
            config_fingerprint=study_config_fingerprint(),
            **({"carry_runtimes": carried} if carried else {}),
        )
        if record is None:
            return {"value_s": None, "record_id": None, "digest": None, "blocked": None, "label": None, "emulated": None}
        record_runtime = (record.get("software_identity") or {}).get("runtime_fingerprint")
        record_id = record.get("measured_at")
        value_s = record.get("derived_window_s")
        label = None
        if value_s is not None and record_id is not None:
            label = f"exclusion window = {float(value_s):g} s from headset response check {record_id}"
        return {
            "value_s": value_s,
            "record_id": record_id,
            "digest": record.get("record_digest"),
            "blocked": bool(record.get("blocked")),
            "label": label,
            "emulated": record.get("emulated") is True,
            # True when the check was made on a paused technical-validation
            # campaign's earlier runtime (usable only for a hardware-system-test
            # scoped signature; see carried_settling_allowed).
            "carried_over": record_runtime != software.get("runtime_fingerprint"),
        }

    def _paused_campaign_runtimes(self) -> frozenset:
        """the runtimes of a PAUSED hardware-system-test campaign (empty
        otherwise, and always empty while a Main collection is paused or active)."""

        hook = getattr(self.state, "campaign_rearm", None)
        provider = getattr(hook, "carryover_runtimes", None)
        if not callable(provider):
            return frozenset()
        try:
            return frozenset(provider("hardware_system_test") or ())
        except Exception:  # noqa: BLE001 -- unreadable campaign state carries nothing
            return frozenset()

    def _device_identity(self) -> dict[str, Any]:
        from eeg.operational_qc.qc_record import live_device_identity

        bfm = getattr(self.state, "bfm", None)
        identity = live_device_identity(self.state, bfm) if bfm is not None else {}
        # binds to the devices, not a transient connection identity or
        # generation. Acquisition-shape values remain evidence metadata
        # but only these two identities govern this part of applicability.
        return {
            "board_identity": identity.get("board_identity"),
            "headset_identity": identity.get("quest_serial"),
        }

    def _device_provenance(self, settling: Mapping[str, Any]) -> dict[str, Any]:
        """which sources were real vs emulator, with identities."""

        def _source(device: str) -> str | None:
            try:
                value = getattr(self.state, device).state.active_source
            except AttributeError:
                return None
            value = getattr(value, "value", value)
            if not isinstance(value, str):
                return None
            value = value.strip().lower()
            return value if value in {"hardware", "emulator"} else None

        eeg_source = _source("eeg_device")
        quest_source = _source("vr_device")
        identity = self._device_identity()
        emulator_sourced = (
            eeg_source == "emulator"
            or quest_source == "emulator"
            or settling.get("emulated") is True
        )
        main_eligible = (
            eeg_source == "hardware" and quest_source == "hardware" and not emulator_sourced
        )
        return {
            "eeg_source": eeg_source,
            "quest_source": quest_source,
            "board_identity": identity.get("board_identity"),
            "headset_identity": identity.get("headset_identity"),
            "emulator_sourced": emulator_sourced,
            "main_eligible": main_eligible,
            "signature_scope": SIGNATURE_SCOPE_MAIN if main_eligible else SIGNATURE_SCOPE_EMULATOR,
        }

    def _quality_limits(self, config: Mapping[str, Any]) -> dict[str, Any]:
        block = config.get("operational_qc_thresholds") or {}
        record = block.get("record") or {}
        return {
            "evidence_id": record.get("path"),
            "digest": record.get("digest"),
            "source": block.get("source"),
            "thresholds": dict(block.get("thresholds") or {}),
            # the contact record the limits record was made right
            # after; the record's own digest above already covers it, and it
            # is repeated here so the signed snapshot names both.
            "contact_record": self._quality_limits_contact_record(record.get("path"), record.get("digest")),
        }

    def _contact_record_root(self) -> Path:
        from eeg.operational_qc.contact_record import DEFAULT_CONTACT_RECORD_ROOT

        bfm = getattr(self.state, "bfm", None)
        return Path(getattr(bfm, "contact_record_root", None) or DEFAULT_CONTACT_RECORD_ROOT)

    def _quality_limits_contact_record(
        self, record_path: Any, config_digest: Any
    ) -> dict[str, Any] | None:
        """The contact record the limits record names -- opened and verified
        on disk. The pointer is returned unchanged when the named record
        is there, verifies and agrees with it; otherwise it carries an
        ``unverified_reason`` and signing refuses."""

        from eeg.operational_qc.contact_record import find_contact_record_by_digest

        if not record_path:
            return None
        try:
            raw = json.loads((self.repository_root / str(record_path)).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        contact = raw.get("contact_record") if isinstance(raw, Mapping) else None
        if not isinstance(contact, Mapping):
            return None
        pointer = dict(contact)
        # F-A: the file on disk must still be the one the config's recorded
        # digest names -- otherwise its pointer is not trusted at all.
        if not config_digest or canonical_json_sha256(raw) != config_digest:
            pointer["unverified_reason"] = (
                "the quality-limits record on disk does not match the digest "
                "recorded in the study configuration"
            )
            return pointer
        named = pointer.get("digest") or pointer.get("id")
        record = find_contact_record_by_digest(named, data_root=self._contact_record_root())
        reason = None
        if record is not None and record.get("phase") is not None:
            reason = "the named contact record is a Run-boundary record, not the setup record"
        elif (
            record is not None
            # The writer's own pointer (hardware_system_test_qc) carries only
            # id/digest/measured_at, so an absent identity cannot be required;
            # one that IS present must match the record's board identity.
            and pointer.get("connection_identity") is not None
            and pointer.get("connection_identity")
            != (record.get("board_identity") or {}).get("connection_identity")
        ):
            reason = "the pointer's connection identity does not match the contact record's"
        elif record is None:
            reason = "the named contact record is not on disk or fails its own digest check"
        elif pointer.get("measured_at") not in (None, record.get("measured_at")):
            reason = "the named contact record was measured at a different time than the pointer says"
        elif pointer.get("id") not in (None, record.get("record_digest")) or pointer.get(
            "digest"
        ) not in (None, record.get("record_digest")):
            reason = "the pointer's id and digest do not match the contact record"
        if reason is not None:
            pointer["unverified_reason"] = reason
        return pointer

    def _timing_information(self) -> dict[str, Any] | None:
        """pm235: the newest stored clock-timing information block, read from the
        information recording's small state files only (no evidence, no card), or
        ``None``. Never raises: information only."""

        store = getattr(self.state, "clock_timing_information_workflows", None)
        if store is None:
            return None
        try:
            block = store.latest_complete_information()
        except Exception:  # noqa: BLE001 -- information only
            return None
        return dict(block) if isinstance(block, Mapping) else None

    def _timing_verdict(self) -> dict[str, Any]:
        workflows = getattr(self.state, "technical_validation_workflows", None)
        if workflows is None:
            return {"evidence_id": None, "digest": None, "verdict": "not_recorded"}
        latest = workflows.latest(TIMING_PROFILE)
        if not latest:
            return {"evidence_id": None, "digest": None, "verdict": "not_recorded"}
        workflow_id = str(latest.get("workflow_id") or "")
        authority = workflows.result_authority(workflow_id) if workflow_id else {}
        evidence = latest.get("timing_evidence") or {}
        result = authority.get("result") or latest.get("result") or {}
        return {
            "evidence_id": evidence.get("evidence_id") or workflow_id or None,
            "digest": evidence.get("digest") or canonical_json_sha256(dict(result)),
            "verdict": result.get("status") or latest.get("status") or "not_recorded",
            "eligible": authority.get("eligible"),
            "reason": authority.get("reason"),
            # D-WALK-2 fix (c): how the workflow ended, for the step 3b row and Sign.
            "workflow_status": latest.get("status"),
            "stop_reason": next(
                (str(item) for item in (latest.get("blocking_reasons") or []) if item), None
            ),
            # the identity the timing was collected under, so signing
            # can compare it with the live one.
            "recorded_identity": self._timing_recorded_identity(workflows, workflow_id, evidence),
        }

    @staticmethod
    def _timing_recorded_identity(workflows, workflow_id: str, evidence: Mapping[str, Any]) -> dict[str, Any]:
        """Board / software / config identity read from the durable timing
        evidence file. Missing or unreadable -> ``None`` values (nothing to
        compare, per ``evaluate_setup_evidence_applicability``'s convention)."""

        recorded: dict[str, Any] = {
            "board_identity": None, "commit_sha": None, "runtime_fingerprint": None,
            "evidence_readable": False,
        }
        try:
            relative = evidence.get("relative_path")
            if workflow_id and relative:
                document = json.loads((Path(workflows._path(workflow_id)) / str(relative)).read_text(encoding="utf-8"))
                hardware = document.get("hardware_identity") or {}
                software = document.get("software_provenance") or {}
                recorded["board_identity"] = hardware.get("serial_port")
                recorded["commit_sha"] = software.get("git_commit")  # provenance only
                recorded["runtime_fingerprint"] = software.get("runtime_fingerprint")
                # Legacy evidence collected before the collector recorded a
                # fingerprint has none: absent = "nothing to compare"
                # (convention). Whether Main signing must REQUIRE a
                # fingerprint (re-collecting timing) is a call.
                if document.get("config_fingerprint"):
                    recorded["config_fingerprint"] = document["config_fingerprint"]
                recorded["evidence_readable"] = True
        except (OSError, ValueError, AttributeError):
            pass
        return recorded

    def _contact_evidence(self) -> dict[str, Any]:
        from eeg.operational_qc.contact_record import (
            ContactRecordError,
            DEFAULT_CONTACT_RECORD_ROOT,
            _read_verified_record,
            contact_record_method_qualifies,
            evaluate_contact_record,
            find_contact_record_by_digest,
        )

        bfm = getattr(self.state, "bfm", None)
        if bfm is None:
            return {"evidence_id": None, "digest": None, "verdict": "not_recorded"}
        root = Path(getattr(bfm, "contact_record_root", None) or DEFAULT_CONTACT_RECORD_ROOT)
        try:
            connection_identity = getattr(bfm, "connection_identity", None)
            directory = root / str(connection_identity) if connection_identity else None
            record = None
            if directory is not None and directory.is_dir():
                for path in reversed(sorted(directory.glob("*.json"))):
                    candidate = _read_verified_record(path, str(connection_identity))
                    # A Run boundary is not setup evidence and must not
                    # replace or invalidate the signed setup-contact record.
                    # nor may a legacy-method (diagnostic only) or
                    # record -- same rule as Arm step 7
                    # (find_latest_setup_contact_record).
                    if candidate.get("phase") is None and contact_record_method_qualifies(candidate):
                        record = candidate
                        break
        except ContactRecordError as exc:
            return {
                "evidence_id": None,
                "digest": None,
                "verdict": "record_corrupt",
                "reason": str(exc),
            }
        if record is None:
            # a reconnect does not un-measure setup evidence. Reuse
            # the signed setup record when the actual board/headset identity
            # is unchanged; never bind applicability to connection identity.
            latest = self.investigator_validation.latest_protocol_signature()
            signed_content = (latest or {}).get("snapshot", {}).get("content", {})
            signed_contact = (signed_content.get("evidence") or {}).get("latest_contact")
            if (
                identity_compatible(signed_content.get("device_identity"), self._device_identity())
                and isinstance(signed_contact, Mapping)
            ):
                # r3-: never reuse the signed pointer on its word. Re-open
                # the named setup record on disk (it may be a different
                # connection's), verify it and judge it afresh.
                named = signed_contact.get("digest") or signed_contact.get("evidence_id")
                if named:
                    record = find_contact_record_by_digest(named, data_root=root)
                    if (
                        record is not None
                        and record.get("phase") is None
                        and contact_record_method_qualifies(record)
                    ):
                        return self._judged_contact_evidence(record, evaluate_contact_record)
                    return {
                        "evidence_id": None,
                        "digest": None,
                        "verdict": "record_missing",
                        "reason": (
                            "The setup contact record named by the signature is not on "
                            "disk or fails its own digest check."
                        ),
                    }
            return {"evidence_id": None, "digest": None, "verdict": "not_recorded"}
        return self._judged_contact_evidence(record, evaluate_contact_record)

    def _judged_contact_evidence(self, record: Mapping[str, Any], evaluate) -> dict[str, Any]:
        from eeg.operational_qc.contact_record import ContactRecordError

        try:
            judged = evaluate(
                record,
                investigator_approval=self.investigator_validation.current_approval(
                    "phantom_contact_policy"
                ),
            )
        except ContactRecordError as exc:
            return {
                "evidence_id": record.get("record_digest"),
                "digest": record.get("record_digest"),
                "verdict": "record_corrupt",
                "reason": str(exc),
            }
        return {
            "evidence_id": record.get("record_digest"),
            "digest": record.get("record_digest"),
            "measured_at": record.get("measured_at"),
            "verdict": "qualified" if judged.get("passed") else "out_of_policy",
            "passed": bool(judged.get("passed")),
            "reason": None if judged.get("passed") else "The setup contact record does not meet policy.",
            "policy": judged.get("policy"),
        }

    def _default_content(self) -> dict[str, Any]:
        from eeg.impedance_method_authority import load_active_impedance_method_authority
        from eeg.phantom_impedance_policy import load_active_phantom_impedance_policy

        config = load_study_config()
        policy = load_active_phantom_impedance_policy()
        impedance = load_active_impedance_method_authority()
        methodology_path = self.repository_root / METHODOLOGY_PATH.name
        quality_limits = self._quality_limits(config)
        timing_verdict = self._timing_verdict()
        latest_contact = self._contact_evidence()
        settling = self._headset_settling_evidence()
        provenance = self._device_provenance(settling)
        if provenance["emulator_sourced"]:
            # never fabricate the human-owned records; say plainly
            # that an emulator-sourced signature does not have them.
            if not quality_limits.get("evidence_id"):
                quality_limits = {**quality_limits, "status": NOT_RECORDED_EMULATOR}
            if not timing_verdict.get("evidence_id"):
                timing_verdict = {**timing_verdict, "verdict": NOT_RECORDED_EMULATOR}
        elif provenance["main_eligible"] is True and not timing_verdict.get("evidence_id"):
            # both sources real hardware and NO timing evidence at all ->
            # a hardware-system-test scoped signature that records the verdict
            # as not recorded. Present-but-ineligible evidence (failed,
            # incomplete, tampered) is never erased: it keeps its refusal.
            # Unknown sources (main_eligible False) keep their earlier refusal.
            provenance = {
                **provenance,
                "main_eligible": False,
                "signature_scope": SIGNATURE_SCOPE_HARDWARE_SYSTEM_TEST,
            }
            timing_verdict = {
                "evidence_id": None,
                "digest": None,
                "verdict": NOT_RECORDED_HARDWARE_SYSTEM_TEST,
            }
        if not carried_settling_allowed(settling, provenance):
            # a check carried from a paused technical-validation campaign's
            # earlier runtime never backs a Main (or emulator) scoped signature.
            settling = {"value_s": None, "record_id": None, "digest": None, "blocked": None,
                        "label": None, "emulated": None, "carried_over": False}
        return {
            "schema_version": "experiment1_protocol_signing_snapshot.v1",
            "protocol_identity": {
                "study_config_fingerprint": study_config_fingerprint(),
                "methodology": {
                    "path": methodology_path.name,
                    "digest": preregistration_file_digest(methodology_path),
                },
                "software": self._software_identity(),
            },
            "device_identity": self._device_identity(),
            "device_provenance": provenance,
            "evidence": {
                "quality_limits": quality_limits,
                "timing_verdict": timing_verdict,
                "latest_contact": latest_contact,
                # pm235: the 10-minute clock-timing INFORMATION recording's block,
                # information only (dropped from the currency comparison, below).
                "timing_information": self._timing_information(),
            },
            # supersedes the fixed 1.5 s constant: the window here
            # is now derived from the latest headset response check for the
            # current headset, not read from config/study_config.yaml. The
            # dict key stays "fixed_settling_rule" for schema continuity
            # (eeg.investigator_validation._approval_fields_from_protocol_snapshot
            # still reads this key -- see _headset_settling_evidence's own
            # docstring for what is and is not updated on that side).
            "fixed_settling_rule": {
                "value_s": settling["value_s"],
                "source": "headset_response_check",
                "decision": "D-50",
                "record_id": settling["record_id"],
                "digest": settling["digest"],
                "blocked": settling["blocked"],
                "emulated": settling["emulated"],
                "label": settling["label"],
                "provenance": (
                    "Derived from the headset's own reported settle across the twelve "
                    "refresh-rate changes in the headset response check: window = slowest "
                    "measured settle x1.5, checked live over ADB/DevTools when the headset "
                    "response check is run on the Preparation page -- "
                    "not an EEG-measured calibration, and no longer the old fixed 1.5 s "
                    "constant."
                ),
            },
            "frozen_contact_policy": _compact_policy(policy),
            "approval_items": [
                {
                    "kind": "impedance_method",
                    "label": "Impedance measurement method",
                    "record_id": impedance.get("method_id"),
                    "digest": impedance.get("digest"),
                },
                {
                    "kind": "phantom_contact_policy",
                    "label": "Frozen phantom contact policy",
                    "record_id": policy.get("policy_id"),
                    "digest": policy.get("digest"),
                },
                {
                    "kind": "operational_qc_policy",
                    "label": "Operational recording-quality limits",
                    "record_id": quality_limits.get("evidence_id")
                    or (NOT_RECORDED_EMULATOR if provenance["emulator_sourced"] else None),
                    "digest": quality_limits.get("digest"),
                },
                {
                    "kind": "refresh_settling",
                    "label": "Settling window from the headset response check",
                    "record_id": settling["record_id"],
                    "digest": settling["digest"],
                },
                {
                    "kind": "technical_validation_set",
                    "label": "Applicable setup-validation evidence set",
                    "record_id": "protocol_snapshot",
                    # latest_contact is informational and not part of
                    # this digest, so an optional contact scan never moves it.
                    "digest": canonical_json_sha256({
                        "quality_limits": quality_limits,
                        "timing_verdict": timing_verdict,
                    }),
                },
            ],
        }

    def content(self) -> dict[str, Any]:
        """The current Protocol content. Built afresh on every call, except inside
        :func:`one_content_build_per_evaluation`, where the first build serves every
        later call of the same evaluation (each caller gets its own copy; a failed
        build raises the same error to every caller). Sign, Arm, Run start, freeze,
        End and re-arm never open that scope, so every press builds afresh."""

        scope = _CONTENT_SCOPE.get()
        if scope is None:
            return self._build_content()
        hit = scope.get(id(self))
        if hit is None or hit[0] is not self:
            try:
                hit = (self, "ok", self._build_content())
            except Exception as exc:  # noqa: BLE001 -- raised to every caller in this evaluation
                hit = (self, "error", exc)
            scope[id(self)] = hit
        if hit[1] == "error":
            raise hit[2]
        return copy.deepcopy(hit[2])

    def _build_content(self) -> dict[str, Any]:
        self.content_builds = getattr(self, "content_builds", 0) + 1
        value = self.content_provider() if self.content_provider is not None else self._default_content()
        if not isinstance(value, Mapping):
            raise ProtocolSigningError("The protocol signing snapshot is unavailable")
        return dict(value)

    @staticmethod
    def _identity_change_reason(old: Mapping[str, Any], new: Mapping[str, Any]) -> str:
        old_protocol = old.get("protocol_identity") or {}
        new_protocol = new.get("protocol_identity") or {}
        if old_protocol.get("study_config_fingerprint") != new_protocol.get("study_config_fingerprint"):
            return "The study configuration fingerprint changed since signing."
        if _runtime_unknown(old) or _runtime_unknown(new) or _software_currency_view(
            old_protocol.get("software")
        ) != _software_currency_view(new_protocol.get("software")):
            return "The software identity changed since signing."
        if not isinstance(old.get("device_provenance"), Mapping):
            return LEGACY_SIGNATURE_MESSAGE
        # r3-: the specific board / headset reasons must come BEFORE the
        # general provenance comparison, which also carries both identities and
        # would otherwise always win (making them unreachable).
        old_devices = old.get("device_identity") or {}
        new_devices = new.get("device_identity") or {}
        if board_identity_kind(old_devices.get("board_identity")) != board_identity_kind(
            new_devices.get("board_identity")
        ):
            return "The EEG board identity changed since signing."
        if old_devices.get("headset_identity") != new_devices.get("headset_identity"):
            return "The headset identity changed since signing."
        if _without_port_path(old.get("device_provenance")) != _without_port_path(new.get("device_provenance")):
            return "The device sources or signature scope changed since signing."
        return "Protocol or setup evidence changed since signing."

    def _signature_state(self, content: Mapping[str, Any]) -> dict[str, Any]:
        latest = self.investigator_validation.latest_protocol_signature()
        if latest is None:
            return {"status": "unsigned"}
        common = {
            "signed_by": latest.get("name"),
            "signed_at": latest.get("at"),
            "snapshot_id": latest.get("snapshot_id"),
            "signature_id": latest.get("signature_id"),
        }
        if latest.get("current") is not True:
            return {
                "status": "no_longer_current",
                **common,
                "reason": latest.get("invalidation_reason") or "The prior signature was invalidated.",
            }
        signed_content = (latest.get("snapshot") or {}).get("content") or {}
        if _runtime_unknown(signed_content) or _runtime_unknown(content):
            # fail-closed: an unknown runtime fingerprint on either side
            # (legacy signature, or git could not answer at boot) never
            # compares equal.
            return {
                "status": "no_longer_current",
                **common,
                "reason": (
                    "The software runtime fingerprint could not be computed (git unavailable)."
                    if _runtime_unknown(content)
                    else "The software identity changed since signing."
                ),
            }
        if canonical_json_sha256(_currency_view(signed_content)) != canonical_json_sha256(
            _currency_view(mask_absent_device_facts(signed_content, content))
        ):
            return {
                "status": "no_longer_current",
                **common,
                # r3-: reason from the SAME masked content the comparison
                # used -- an absent live device fact is "nothing to compare",
                # never a reported change.
                "reason": self._identity_change_reason(
                    signed_content, mask_absent_device_facts(signed_content, content)
                ),
            }
        return {"status": "signed", **common}

    def _record_currency(self, signature_state: Mapping[str, Any]) -> None:
        """Log a live drift (or its clearing) as an event; never invalidate.

        Only a signature whose STORED record is still current can drift live;
        a record already invalidated (superseded, or voided) keeps its stored reason and logs nothing. Best effort: a
        log that cannot be written never changes a gate's answer."""

        recorder = getattr(self.investigator_validation, "record_protocol_signature_currency", None)
        if not callable(recorder):
            return
        try:
            latest = self.investigator_validation.latest_protocol_signature()
            if not isinstance(latest, Mapping) or latest.get("current") is not True:
                return
            if latest.get("signature_id") != signature_state.get("signature_id"):
                return
            status = signature_state.get("status")
            if status not in ("signed", "no_longer_current"):
                return
            recorder(
                latest.get("signature_id"),
                drifted=status == "no_longer_current",
                reason=signature_state.get("reason"),
                timestamp=self.clock(),
            )
        except Exception:  # noqa: BLE001 -- the drift log is evidence, never a gate
            return

    def currency(self) -> dict[str, Any]:
        """Dead-ends fix (row 2) the LIVE currency of
        the latest signature, ``_signature_state(content)``. Non-mutating:
        it never invalidates the signature, so identical content later reads
        ``signed`` again. A drift is logged as an event (``_record_currency``).
        Safe on a worker thread: it only reads the store and appends to the
        separate drift log."""

        signature_state = self._signature_state(self.content())
        self._record_currency(signature_state)
        return signature_state

    def display_revision(self) -> tuple:
        """fix 3: the input revision of the Protocol page's DISPLAY snapshot
        (``GET /api/protocol/signing-snapshot``, ``eeg.page_snapshot.SharedSnapshot``).

        Cheap and read on the event loop: stat calls on the files and folders
        ``_default_content`` reads, and the in-memory device and build facts it
        binds. A press never uses this: ``sign`` and ``currency`` rebuild the
        content themselves. An input this does not watch (for example a rewrite
        inside a timing workflow folder) shows within the snapshot's share time,
        and a held answer during a Run says it is held."""

        from eeg.impedance_method_authority import ACTIVE_AUTHORITY_PATH
        from eeg.operational_qc.contact_record import DEFAULT_CONTACT_RECORD_ROOT
        from eeg.page_snapshot import path_identity
        from eeg import study_config as _study_config

        try:
            from vr.refresh_response_check import DEFAULT_RECORD_ROOT as headset_root
        except Exception:  # noqa: BLE001 -- no headset module: nothing to watch there
            headset_root = None
        from eeg.phantom_impedance_policy import ACTIVE_POLICY_PATH

        state = self.state
        bfm = getattr(state, "bfm", None)
        connection = getattr(bfm, "connection_identity", None)
        contact_root = Path(getattr(bfm, "contact_record_root", None) or DEFAULT_CONTACT_RECORD_ROOT)

        def attr(path: str) -> Any:
            value: Any = state
            for part in path.split("."):
                value = getattr(value, part, None)
                if value is None:
                    return None
            return getattr(value, "value", value)

        quest_serial = attr("vr_device.state.hardware_identifier")
        validation_path = getattr(self.investigator_validation, "path", None)
        workflows = getattr(state, "technical_validation_workflows", None)
        information = getattr(state, "clock_timing_information_workflows", None)
        watched = [
            _study_config.ACTIVE_CONFIG_PATH,
            ACTIVE_AUTHORITY_PATH,
            ACTIVE_POLICY_PATH,
            self.repository_root / METHODOLOGY_PATH.name,
            validation_path,
            contact_root / str(connection) if connection else None,
            Path(headset_root) / str(quest_serial) if headset_root is not None and quest_serial else None,
            getattr(workflows, "root", None),
            getattr(information, "root", None),
        ]
        boot = getattr(state, "backend_boot_identity", None)
        facts = repr((
            attr("eeg_device.state.active_source"),
            attr("vr_device.state.active_source"),
            quest_serial,
            connection,
            repr(getattr(bfm, "hardware_identity", None)),
            getattr(bfm, "sample_rate", None),
            getattr(boot, "boot_runtime_fingerprint", None),
            getattr(boot, "boot_source_commit", None),
        ))
        # A supplied content provider is opaque (nothing here can watch it): never shared.
        opaque = object() if self.content_provider is not None else None
        return (facts, opaque, tuple(path_identity(path) for path in watched if path is not None))

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return self.display_snapshot()

    def display_snapshot(self) -> dict[str, Any]:
        """The same answer as :meth:`snapshot`, without the signing lock: the page
        display builds it on a worker thread (fix 3), and a Sign press on the loop
        must never wait for a display build. ``sign`` still rebuilds under the
        lock and compares the page's snapshot id with its own fresh one."""

        content = self.content()
        # (OF-05 reopened:
        # 18:40Z, relaying 'all
        # these needs to be fixed tonight' (dead-end list, ~02:40Z 15 Nov))
        # a drift seen on a read is an event, not a durable
        # invalidation (it used to be written as one, and identical
        # content later could never turn the signature green again). The
        # gates check currency live, so nothing relies on the write.
        signature_state = self._signature_state(content)
        self._record_currency(signature_state)
        generation = self.investigator_validation.protocol_signature_generation()
        snapshot_id = canonical_json_sha256({
            "content": content,
            "signature_state": signature_state,
            "signature_generation": generation,
        })
        return {
            "snapshot_id": snapshot_id,
            "content": content,
            "signature_state": signature_state,
            # D5: derived from ``content`` (already inside snapshot_id).
            "scope_if_signed": signature_scope_if_signed(content),
            # D18: shown, never signed -- outside ``content`` so the
            # snapshot id and currency stay byte-identical.
            "approval_statements": self._approval_statements(content),
            # S5 (pm224): whether pressing Sign now would be refused, and why.
            # Outside ``content`` (snapshot id unchanged); computed from the
            # content already built here, so it adds no read or device call.
            "sign_refusal": sign_refusal_for(content),
        }

    def _approval_statements(self, content: Mapping[str, Any]) -> dict[str, Any]:
        """D18 (PM pm155 item 4): the impedance approval wording for the
        Review-and-sign overlay, ``approval_disclosure`` of the method record,
        never retyped. Kept outside the signed ``content``: putting it inside
        would move the snapshot id and the currency hash for the same inputs.
        It is tied to what is signed through the record digest: given only when
        the record's digest is the one the signed impedance approval item names
        (that digest covers every field the statement is built from); else None.
        An unreadable record gives None and never blocks the snapshot."""

        from eeg.contracts.impedance_method_disclosure import approval_disclosure

        signed_digest = next(
            (
                item.get("digest")
                for item in content.get("approval_items") or []
                if isinstance(item, Mapping) and item.get("kind") == "impedance_method"
            ),
            None,
        )
        statement = None
        try:
            if self.impedance_record_provider is not None:
                record = self.impedance_record_provider()
            else:
                from eeg.impedance_method_authority import load_active_impedance_method_authority

                record = load_active_impedance_method_authority()
            if signed_digest and isinstance(record, Mapping) and record.get("digest") == signed_digest:
                statement = approval_disclosure(record)
        except Exception:  # noqa: BLE001 -- display only; never a gate
            statement = None
        return {"impedance_method": statement}

    @staticmethod
    def _assert_signable(content: Mapping[str, Any]) -> None:
        protocol = content.get("protocol_identity") or {}
        software = protocol.get("software") or {}
        devices = content.get("device_identity") or {}
        evidence = content.get("evidence") or {}
        quality = evidence.get("quality_limits") or {}
        timing = evidence.get("timing_verdict") or {}
        missing: list[str] = []
        if not protocol.get("study_config_fingerprint"):
            missing.append("study-config fingerprint")
        if not software.get("commit") or not is_known_fingerprint(software.get("runtime_fingerprint")):
            missing.append("software identity")
        if not devices.get("board_identity") or not devices.get("headset_identity"):
            missing.append("board and headset identities")
        provenance = content.get("device_provenance")
        scoped = False
        timing_optional = False
        if not isinstance(provenance, Mapping):
            missing.append("device provenance")
        elif provenance.get("signature_scope") == SIGNATURE_SCOPE_MAIN:
            if provenance.get("main_eligible") is not True or provenance.get("emulator_sourced") is not False:
                missing.append("consistent device provenance")
        elif (
            provenance.get("signature_scope") == SIGNATURE_SCOPE_EMULATOR
            and provenance.get("main_eligible") is False
            and provenance.get("emulator_sourced") is True
        ):
            scoped = True
        elif (
            provenance.get("signature_scope") == SIGNATURE_SCOPE_HARDWARE_SYSTEM_TEST
            and provenance.get("main_eligible") is False
            and provenance.get("emulator_sourced") is False
            and provenance.get("eeg_source") == "hardware"
            and provenance.get("quest_source") == "hardware"
        ):
            # real hardware, hardware-system-test scope -- the timing
            # verdict is not required (and, if present, must not be claimed).
            timing_optional = True
        else:
            missing.append("consistent device provenance")
        # the emulator-scoped path skips ONLY the two human-owned
        # records it cannot have; they are recorded as not recorded, never
        # fabricated, and the Main scope still requires both.
        if not scoped:
            # D-WALK-2 fix (c): a timing check on record that is not usable is
            # refused FIRST -- before the records below and before the identity
            # tie -- with how it ended and what to do.
            if not timing_optional and timing_check_not_usable(timing):
                if timing.get("workflow_status") == "awaiting_sd":
                    raise ProtocolSigningError(TIMING_CHECK_WAITING_FOR_CARD_MESSAGE)
                raise ProtocolSigningError(
                    TIMING_CHECK_NOT_USABLE_MESSAGE.format(stop=timing_check_stop_text(timing))
                )
            if not quality.get("evidence_id") or not quality.get("digest"):
                missing.append("quality-limits record")
            elif not (quality.get("contact_record") or {}).get("digest"):
                # a limits record not made right after a fresh contact
                # check (it names no contact record) cannot be signed.
                missing.append("quality-limits record made right after a fresh contact check")
            elif (quality.get("contact_record") or {}).get("unverified_reason"):
                # the pointer must lead to a record that opens and verifies.
                missing.append(
                    "contact record named by the quality-limits record (it could not be "
                    "opened and verified on disk: "
                    + str(quality["contact_record"]["unverified_reason"]) + ")"
                )
            if timing_optional:
                if (
                    timing.get("evidence_id")
                    or timing.get("digest")
                    or timing.get("verdict") != NOT_RECORDED_HARDWARE_SYSTEM_TEST
                ):
                    missing.append("timing verdict marked 'not recorded' (a hardware system test does not need one)")
            elif not timing.get("evidence_id") or not timing.get("digest") or timing.get("eligible") is not True:
                missing.append("eligible timing verdict")
            # The timing evidence must still apply to the live
            # board, software and configuration this signature binds.
            recorded = timing.get("recorded_identity")
            if not timing_optional and isinstance(recorded, Mapping):
                # Main scope refuses when the evidence file could not be
                # read, or the recorded board or commit is absent -- an
                # unidentifiable timing record is not applicable evidence.
                if recorded.get("evidence_readable") is False or not recorded.get(
                    "board_identity"
                ) or not is_known_fingerprint(recorded.get("runtime_fingerprint")):
                    # legacy timing evidence without a runtime
                    # fingerprint cannot be shown to apply to this software.
                    raise ProtocolSigningError(
                        "The timing evidence cannot be tied to a board and software "
                        "runtime (evidence file unreadable or identity not recorded)."
                    )
                applicability = evaluate_setup_evidence_applicability(
                    {
                        "board_identity": recorded.get("board_identity"),
                        "runtime_fingerprint": recorded.get("runtime_fingerprint"),
                    },
                    {
                        "board_identity": devices.get("board_identity"),
                        "runtime_fingerprint": software.get("runtime_fingerprint"),
                    },
                    recorded_config_fingerprint=recorded.get("config_fingerprint"),
                    live_config_fingerprint=protocol.get("study_config_fingerprint"),
                )
                if not applicability["applicable"]:
                    raise ProtocolSigningError(
                        "The timing evidence was collected under a different setup and is "
                        "not applicable to this signature: " + str(applicability["reason"]) + "."
                    )
        # (operator, TV and Main: "we shouldn't require
        # impedance test on arm, it should be triggered when the run starts")
        # the setup contact record is informational. No contact record, or one
        # that did not pass, no longer makes the protocol unsignable; each Run's
        # own pre-flight contact scan at Run start is the gate.
        items = content.get("approval_items") or []
        required_kinds = {
            "impedance_method",
            "phantom_contact_policy",
            "operational_qc_policy",
            "refresh_settling",
            "technical_validation_set",
        }
        actual_kinds = {
            str(item.get("kind")) for item in items if isinstance(item, Mapping)
        }
        if actual_kinds != required_kinds:
            missing.append("complete approval-item list")
        if any(
            not item.get("record_id") or not item.get("digest")
            for item in items
            if isinstance(item, Mapping)
            and not (scoped and item.get("kind") == "operational_qc_policy"
                     and item.get("record_id") == NOT_RECORDED_EMULATOR)
        ):
            missing.append("complete approval-item provenance")
        settling = content.get("fixed_settling_rule") or {}
        if settling.get("source") != "headset_response_check" or settling.get("decision") != "D-50":
            missing.append("settling window taken from the headset response check (Preparation, step 4)")
        if settling.get("value_s") is None or settling.get("record_id") is None:
            missing.append("a current headset response check")
        if settling.get("blocked"):
            missing.append(
                "a headset response check that is not blocked "
                f"({settling.get('label') or 'the latest check exceeded the longest allowed settle'})"
            )
        if not scoped and isinstance(provenance, Mapping) and (content.get("fixed_settling_rule") or {}).get("emulated") is True:
            raise ProtocolSigningError(EMULATOR_SIGNATURE_MESSAGE)
        if missing:
            raise ProtocolSigningError(
                "The protocol cannot be signed until the current " + ", ".join(missing) + " is available."
            )

    def sign(self, *, snapshot_id: str, name: str, acknowledged: bool) -> dict[str, Any]:
        if not acknowledged:
            raise ProtocolSigningError("You must acknowledge the complete protocol snapshot before signing.")
        try:
            signer = validate_signer_name(name)
        except ValueError as exc:
            raise ProtocolSigningError(str(exc)) from exc
        with self._lock, _fresh_content():
            current = self.snapshot()
            if str(snapshot_id or "") != current["snapshot_id"]:
                raise StaleProtocolSnapshotError(STALE_SNAPSHOT_MESSAGE)
            self._assert_signable(current["content"])
            at = self.clock()
            signature = self.investigator_validation.approve_protocol_snapshot(
                snapshot=current,
                name=signer,
                timestamp=at,
            )
            return {
                "signed": True,
                "signature": signature,
                "signature_state": {
                    "status": "signed",
                    "signed_by": signer,
                    "signed_at": at,
                    "snapshot_id": current["snapshot_id"],
                    "signature_id": signature["signature_id"],
                },
            }



def sign_refusal_for(content: Mapping[str, Any]) -> dict[str, str] | None:
    """S5 (pm224): ``None`` when the Sign press would accept ``content``, else
    ``{"message": <plain sentence>}``. The same check the press runs
    (:meth:`ProtocolSigningService._assert_signable`), on the in-memory content: pure,
    no file read, device call or wait. A device not connected is said in plain words."""

    devices = content.get("device_identity") or {}
    absent = [name for key, name in (("board_identity", "the EEG board"), ("headset_identity", "the headset"))
              if not devices.get(key)]
    if absent:
        return {"message": "Connect " + " and ".join(absent) + " (Preparation, step 2)."}
    try:
        ProtocolSigningService._assert_signable(content)
    except ProtocolSigningError as exc:
        return {"message": str(exc)}
    except (KeyError, TypeError, ValueError) as exc:  # the press would fail too; say so plainly
        return {"message": f"The protocol cannot be signed now ({exc})."}
    return None

__all__ = [
    "EMULATOR_SIGNATURE_MESSAGE",
    "LEGACY_SIGNATURE_MESSAGE",
    "NOT_RECORDED_EMULATOR",
    "NOT_RECORDED_HARDWARE_SYSTEM_TEST",
    "SIGNATURE_SCOPE_HARDWARE_SYSTEM_TEST",
    "TIMING_CHECK_NOT_USABLE_MESSAGE",
    "TIMING_CHECK_NOT_USABLE_REASON",
    "TIMING_CHECK_WAITING_FOR_CARD_MESSAGE",
    "carried_settling_allowed",
    "timing_check_not_usable",
    "timing_check_stop_text",
    "HARDWARE_SYSTEM_TEST_SIGNATURE_MESSAGE",
    "SIGNATURE_SCOPE_EMULATOR",
    "STALE_PROTOCOL_MAIN_MESSAGE",
    "TECHNICAL_VALIDATION_SET_MAIN_MESSAGE",
    "UNKNOWN_SOURCES_SIGNATURE_MESSAGE",
    "UNSIGNED_PROTOCOL_MAIN_MESSAGE",
    "SIGNATURE_SCOPE_MAIN",
    "live_signature_refusal",
    "sign_refusal_for",
    "signature_main_refusal",
    "preregistration_file_digest",
    "signature_scope_if_signed",
    "ProtocolSigningError",
    "ProtocolSigningService",
    "STALE_SNAPSHOT_MESSAGE",
    "StaleProtocolSnapshotError",
]
