"""Durable per-connection contact-impedance record.

Hardware Session 3 ran the impedance "Check All" scan
successfully -- 16/16 channels measured -- but the per-channel kOhm values
and the cutoff in force were only ever shown in the browser and were lost;
only the raw acquisition windows survived
(``data/operational_qc/impedance_measurements/<txn>/impedance_window.v1.npz``).
This module is the fix: it persists a durable **CONTACT RECORD** every time
a "Check All" scan completes (see ``eeg/routes_board.py``'s impedance
completion handlers, which call :func:`write_contact_record`), so a later
reader -- most importantly Arm step 7's contact sub-check,
``eeg/eeg_preflight.py`` -- can look up the *last* qualification result for
the *current* board connection without re-measuring anything.

**Arm step 7 does no measurement inside the request**. The
record this module writes is the one and only data source Arm step 7 reads;
the judgement itself happens at *read* time, in
:func:`evaluate_contact_record`, against the frozen phantom contact policy
(``config/study_config.yaml`` ``phantom_contact_policy_frozen``: 500 kOhm
absolute, 3x within-scan max/median, 2x post/pre), read through
``eeg.phantom_impedance_policy`` and judged by the same rules as
``eeg.phantom_impedance_qc`` -- the rule, which retired the separate human-set "phantom contact cutoff"
(and the ``cutoff_kohm``/``cutoff_provenance`` fields records used to
carry for it). The record stores measurements only; which limits applied is
stated in the verdict's own ``policy`` block, never in the record.

One record is written per connection: JSON files are named by their write
timestamp under a `connection_identity`-keyed directory, so a later, fresh
connection (a different physical board session, or a rebooted emulator)
never accidentally reads a stale reading recorded under a previous
connection. "Latest" is simply the lexicographically-last file in that
directory (ISO-8601 UTC timestamps sort in write order).
"""

from __future__ import annotations

import hashlib
import json
import math
import statistics
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping

SCHEMA_VERSION = "experiment1_contact_record.v1"

DEFAULT_CONTACT_RECORD_ROOT = Path("data") / "operational_qc" / "contact_records"

#: Sources a contact record may be written under. ``live_check_all`` is the
#: normal path (a completed "Check All"/measure_all or emulator scan);
#: ``backfilled_from_raw_windows`` is written only by
#: ``scripts/backfill_contact_record_from_raw_windows.py``, run by a human,
#: never automatically -- see that script's own docstring for why a
#: backfilled record is honestly weaker evidence than a live one.
CONTACT_RECORD_SOURCES = frozenset({"live_check_all", "backfilled_from_raw_windows"})

#: Phases a record may carry: the impedance-baseline phase the scan was taken
#: for, "" (stored as ``None``) for a standalone "Check All", or ``"sitting"``
#: for a between-sittings check taken while a campaign is paused (after a
#: pause and a reconnect -- relayed by: a reconnect must not void the protocol signature). A sitting
#: record is bound to its campaign (``campaign_id`` + ``sitting_number``), is
#: never a setup record (``phase`` is not ``None``) and never a boundary
#: record (``phase`` is neither ``pre`` nor ``post``).
SITTING_PHASE = "sitting"
CONTACT_RECORD_PHASES = frozenset({"", "pre", "post", SITTING_PHASE})


class ContactRecordError(ValueError):
    """A contact record could not be written or trusted as read."""


def _canonical_json_sha256(body: Mapping[str, Any]) -> str:
    encoded = json.dumps(body, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return "sha256:" + hashlib.sha256(encoded).hexdigest()


#: The emulator's own synthetic-fixture "good" statuses
#: (``emulators/openbci.py``'s ``SyntheticOpenBCIBoard.simulated_impedance``,
#: the SAME vocabulary ``eeg.operator_guidance.IMPEDANCE_GOOD_STATUSES``
#: already uses for this exact shape) -- used only as a fallback below, when
#: a summary carries no explicit ``evaluable`` key at all.
_SYNTHETIC_GOOD_STATUSES = frozenset({"GOOD", "OK"})


def channel_kohm_from_summary(summary: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    """Extract the durable, minimal per-channel shape this record keeps from
    an ``eeg.impedance.measure_all`` v2 summary or an emulator
    ``simulated_impedance`` summary -- both key their ``channels`` mapping
    by ``CH01``.."``CH16`` and both carry a numeric compatibility estimate
    under one of ``compatibility_estimate_kohm`` (real v2 scans) or
    ``z_kohm`` (the emulator's own synthetic-fixture summary shape,
    ``emulators/openbci.py``).

    The two shapes disagree on evaluability: a v2 scan carries an explicit
    ``evaluable`` boolean; the emulator's synthetic-fixture shape carries
    none at all (it only has ``status``/``railed``) -- treating a MISSING
    key the same as an explicit ``False`` would mark every emulator channel
    un-evaluable regardless of its actual reading. When ``evaluable`` is
    absent, this falls back to the same GOOD-status vocabulary
    ``eeg.operator_guidance.IMPEDANCE_GOOD_STATUSES``/
    ``failed_electrodes_from_impedance`` already use for this exact shape
    (status in {"GOOD", "OK"} and not railed), never a third,
    independently-invented rule."""

    channels = (summary or {}).get("channels") or {}
    out: dict[str, dict[str, Any]] = {}
    for label, result in channels.items():
        result = result or {}
        value = result.get("compatibility_estimate_kohm", result.get("z_kohm"))
        numeric = isinstance(value, (int, float)) and not isinstance(value, bool)
        # a NaN or
        # infinite reading used to round-trip through this record as
        # itself (`round(float(nan), 3)` is still `nan`), which then
        # serialises as a non-standard JSON token and reads back as a
        # value that quietly satisfies "less than the cutoff" comparisons
        # downstream. A non-finite reading is not a measurement -- it is
        # stored as `None`, exactly like a genuinely absent one.
        finite = numeric and math.isfinite(value)
        status = str(result.get("status") or "UNKNOWN")
        if "evaluable" in result:
            evaluable = bool(result.get("evaluable"))
        else:
            evaluable = status in _SYNTHETIC_GOOD_STATUSES and not bool(result.get("railed"))
        out[str(label)] = {
            "z_kohm": round(float(value), 3) if finite else None,
            "evaluable": evaluable,
            "status": status,
        }
    return out


def _transaction_attempts(transaction: Mapping[str, Any] | None) -> tuple[int, int]:
    """``(polluted_replies, retries)`` for one channel's board transaction.

    Evidence only. A *polluted reply* is a stopped-state command attempt whose
    reply carried a transport error (a residual binary stream byte made the
    reply undecodable); a *retry* is any attempt beyond the first of one
    command frame. Counted from the transaction's own recorded attempts."""

    polluted = 0
    retries = 0
    events = [e for e in ((transaction or {}).get("events") or []) if "attempt_count" in (e or {})]
    if events:
        # Every stopped-state command (prior lead-off disables, active, in-line
        # disable/restore, rollback restore) records its own attempt counts on
        # its event, so a later clean rollback reply cannot hide earlier ones.
        for event in events:
            polluted += int(event.get("polluted_replies") or 0)
            retries += int(event.get("retries") or 0)
        return polluted, retries
    for key in ("active_response", "disable_restore_response"):
        response = (transaction or {}).get(key) or {}
        for frame in (response.get("responses") or {}).values():
            attempts = (frame or {}).get("attempts") or []
            retries += max(0, len(attempts) - 1)
            polluted += sum(1 for item in attempts if (item or {}).get("transport_error"))
    return polluted, retries


def _residue_absorbed(transaction: Mapping[str, Any] | None) -> int:
    """Count of sacrificial ``//`` residue-absorb reads (evidence only; these
    are NOT polluted replies and NOT retries)."""

    return sum(
        1
        for e in ((transaction or {}).get("events") or [])
        if str((e or {}).get("step", "")).startswith("residue_absorbed")
        and (e or {}).get("status") == "ok"
    )


def _is_board_fault(result: Mapping[str, Any]) -> bool:
    """True when a channel is not evaluable because of the board link (no
    complete acknowledged transaction, or the scan never reached it), not
    because of the electrode (a railed/saturated/over-limit reading from a
    transaction that did acquire). Evidence only; decides nothing."""

    if result.get("evaluable") is True:
        return False
    transaction = result.get("transaction")
    if isinstance(transaction, Mapping):
        return transaction.get("status") != "acquired"
    return any(
        str(reason).startswith("scan_aborted")
        for reason in (result.get("blocking_reasons") or [])
    )


def transport_evidence_from_summary(summary: Mapping[str, Any]) -> dict[str, Any]:
    """Per-scan board-communication evidence for the contact record: how many
    replies were polluted and how many commands were retried, per channel and
    in total, plus which non-evaluable channels are a board fault rather than
    an electrode fault. EVIDENCE ONLY -- no gate reads it."""

    channels: dict[str, dict[str, Any]] = {}
    total_polluted = 0
    total_retries = 0
    total_residue = 0
    for label, result in ((summary or {}).get("channels") or {}).items():
        result = result or {}
        polluted, retries = _transaction_attempts(result.get("transaction"))
        total_polluted += polluted
        total_retries += retries
        residue = _residue_absorbed(result.get("transaction"))
        total_residue += residue
        channels[str(label)] = {
            "polluted_replies": polluted,
            "retries": retries,
            "board_fault": _is_board_fault(result),
        }
    scan_end = ((summary or {}).get("register_verification") or {}).get("transport") or {}
    # NIT: an unparsed ``?`` register-dump attempt is NOT a polluted
    # reply; it is counted on its own, never folded into the polluted total.
    scan_end_polluted = int(scan_end.get("restore_polluted_replies") or 0)
    register_dump_unparsed = int(scan_end.get("register_dump_unparsed_attempts") or 0)
    scan_end_retries = int(scan_end.get("restore_retries") or 0) + int(
        scan_end.get("register_dump_retries") or 0
    )
    return {
        "polluted_replies": total_polluted + scan_end_polluted,
        "retries": total_retries + scan_end_retries,
        "residue_absorbed": total_residue,
        "register_dump_unparsed_attempts": register_dump_unparsed,
        "scan_end": {
            "polluted_replies": scan_end_polluted,
            "retries": scan_end_retries,
            **{k: v for k, v in scan_end.items()},
            "register_dump_unparsed_attempts": register_dump_unparsed,
        },
        "board_fault_channels": sorted(k for k, v in channels.items() if v["board_fault"]),
        "channels": channels,
    }


def _setup_identity(bfm: Any, state: Any) -> dict[str, Any]:
    """The setup-identity facts (board/headset/software identity) this
    record is bound to, alongside the per-connection ``connection_identity``

    (operator) "Setup evidence is bound to device
    identity, not to a connection... Loss or re-establishment of a
    connection does not invalidate them." Before this fix, a setup contact
    record was keyed ONLY by ``connection_identity`` -- a fresh
    ``uuid.uuid4`` ``eeg.board.BrainFlowManager`` assigns on every
    connect -- so a real reconnect always lost the record, the exact
    opposite. This captures the SAME three facts
    ``eeg.eeg_preflight._D48_IDENTITY_LABELS`` already compares
    (``board_identity``, ``quest_serial``, ``commit_sha``, via
    ``eeg.operational_qc.qc_record.live_device_identity``) at write time, so
    :func:`find_latest_contact_record_by_identity` can find this record
    again after a reconnect, by identity rather than by the ephemeral
    connection.

    ``state`` is optional (``write_contact_record``'s only mandatory
    dependency remains ``bfm``, unchanged) -- when it is not supplied (a
    caller with no ``AppState`` to hand, e.g. some test doubles),
    ``quest_serial``/``commit_sha`` are simply ``None`` and this record is
    then only ever found by its own exact ``connection_identity``, same as
    before this fix; it never becomes a false match because
    :func:`find_latest_contact_record_by_identity` requires all three
    fields to be present before treating a record as identity-eligible."""

    if state is None:
        return {"board_identity": None, "quest_serial": None, "commit_sha": None, "runtime_fingerprint": None}
    try:
        from eeg.operational_qc.qc_record import live_device_identity

        full = live_device_identity(state, bfm)
    except Exception:
        return {"board_identity": None, "quest_serial": None, "commit_sha": None, "runtime_fingerprint": None}
    return {
        "board_identity": full.get("board_identity"),
        "quest_serial": full.get("quest_serial"),
        "commit_sha": full.get("commit_sha"),  # provenance only
        "runtime_fingerprint": full.get("runtime_fingerprint"),
    }


def _live_config_fingerprint() -> str | None:
    try:
        from eeg.study_config import fingerprint

        return fingerprint()
    except Exception:
        return None


def _board_identity(bfm: Any) -> dict[str, Any]:
    connection_identity = getattr(bfm, "connection_identity", None)
    connection_generation = int(getattr(bfm, "connection_generation", 0) or 0)
    firmware_identity: dict[str, Any] = {}
    serial_port = getattr(bfm, "serial_port", None)
    configuration_status = None
    try:
        configuration_status = bfm.configuration_status()
    except Exception:
        configuration_status = None
    if isinstance(configuration_status, Mapping):
        firmware_identity = dict(configuration_status.get("firmware_identity") or {})
        connection_generation = int(
            configuration_status.get("connection_generation") or connection_generation
        )
    return {
        "serial_port": serial_port,
        "connection_identity": str(connection_identity) if connection_identity else None,
        "connection_generation": connection_generation,
        "firmware_identity": firmware_identity,
    }


def write_contact_record(
    bfm: Any,
    summary: Mapping[str, Any],
    *,
    data_root: str | Path | None = None,
    source: str = "live_check_all",
    phase: str | None = None,
    timestamp: str | None = None,
    state: Any = None,
    campaign_id: str | None = None,
) -> dict:
    """Write one durable contact record for the board's CURRENT connection.

    Called once a "Check All" scan completes (hardware ``measure_all`` or
    the emulator's ``run_simulated_impedance``) -- never from inside Arm's
    own request path. Raises :class:`ContactRecordError` if the board has
    no established connection (``connection_identity`` unset): a record
    with no connection to bind it to could never be read back correctly.

    ``phase`` is the impedance-baseline phase the scan was taken for
    (``"pre"``/``"post"``, as ``eeg/routes_board.py`` validates it) or
    ``None`` for a standalone "Check All" -- it is what lets
    :func:`evaluate_contact_record` pair a post-scan with its pre-scan.

    ``phase="sitting"`` (a between-sittings check during a paused campaign)
    requires ``campaign_id``; the record then also carries ``campaign_id``
    and ``sitting_number`` (1 for the campaign's first sitting check, counted
    across every connection, so a reconnect does not restart the count).
    ``campaign_id`` on any other phase is refused. Records of every other
    phase keep exactly their previous keys.
    """

    if source not in CONTACT_RECORD_SOURCES:
        raise ContactRecordError(f"Unknown contact record source: {source!r}")

    board_identity = _board_identity(bfm)
    connection_identity = board_identity["connection_identity"]
    if not connection_identity:
        raise ContactRecordError(
            "Cannot write a contact record: the board has no established "
            "connection_identity."
        )

    normalized_phase = str(phase).strip().lower() if phase is not None else ""
    if normalized_phase not in CONTACT_RECORD_PHASES:
        raise ContactRecordError(f"Unknown contact record phase: {phase!r}")

    sitting_fields: dict[str, Any] = {}
    if normalized_phase == SITTING_PHASE:
        if not str(campaign_id or "").strip():
            raise ContactRecordError(
                "A sitting contact record must name the paused campaign it belongs to."
            )
    elif campaign_id is not None:
        raise ContactRecordError(
            "campaign_id applies only to a sitting contact record (phase='sitting')."
        )

    if data_root is not None:
        root = Path(data_root)
    else:
        # Same overridable-default shape as BrainFlowManager.impedance_evidence_root
        # -- a test (or a future alternate bfm) can redirect writes by setting
        # bfm.contact_record_root without every caller having to pass data_root.
        bfm_root = getattr(bfm, "contact_record_root", None)
        root = Path(bfm_root) if bfm_root is not None else DEFAULT_CONTACT_RECORD_ROOT

    if normalized_phase == SITTING_PHASE:
        sitting_fields = {
            "campaign_id": str(campaign_id),
            "sitting_number": count_sitting_records(str(campaign_id), data_root=root) + 1,
        }

    measured_at = timestamp or datetime.now(timezone.utc).isoformat()
    body = {
        "schema_version": SCHEMA_VERSION,
        "source": source,
        "measured_at": measured_at,
        "board_identity": board_identity,
        #  (BLOCKER) the setup-
        # identity facts this record is ALSO bound to (board/headset/
        # software identity + config fingerprint), alongside the existing
        # per-connection ``board_identity.connection_identity`` above --
        # see _setup_identity's own docstring. Additive, schema_version
        # unchanged: an older record on disk simply has no "setup_identity"
        # key, which find_latest_contact_record_by_identity treats as
        # "not identity-eligible" (falls back to the exact-connection
        # lookup only), never as a mismatch or a crash.
        "setup_identity": _setup_identity(bfm, state),
        "config_fingerprint": _live_config_fingerprint(),
        "phase": normalized_phase or None,
        "channels": channel_kohm_from_summary(summary),
        # Additive evidence (schema_version unchanged): polluted replies,
        # retries and board-fault channels for this scan. No gate reads it.
        "transport_evidence": transport_evidence_from_summary(summary),
        "channel_count": (summary or {}).get("channel_count"),
        "scan_status": (summary or {}).get("scan_status"),
        "scan_schema_version": (summary or {}).get("schema_version"),
        "method_id": (summary or {}).get("method_id"),
        **sitting_fields,
    }
    # (additive, schema_version unchanged, inside the digest-covered
    # body) a new-method scan's parameters (band, windows, scan settings
    # tone, current, 2200 Ohm subtraction, code commit). Absent for legacy and
    # records; readers never require it.
    method_parameters = (summary or {}).get("method_parameters")
    if isinstance(method_parameters, Mapping):
        body["method_parameters"] = dict(method_parameters)
    digest = _canonical_json_sha256(body)
    record = {**body, "record_digest": digest}

    directory = root / connection_identity
    directory.mkdir(parents=True, exist_ok=True)
    safe_timestamp = measured_at.replace(":", "").replace("+00:00", "Z")
    path = directory / f"{safe_timestamp}.json"
    temp = directory / f".{safe_timestamp}.json.tmp"
    temp.write_text(json.dumps(record, sort_keys=True, indent=2), encoding="utf-8")
    temp.replace(path)
    return record


def _read_verified_record(path: Path, connection_identity: str) -> dict:
    try:
        record = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ContactRecordError(f"Contact record {path} could not be read: {exc}") from exc
    body = {k: v for k, v in record.items() if k != "record_digest"}
    expected = _canonical_json_sha256(body)
    if record.get("record_digest") != expected:
        raise ContactRecordError(
            f"Contact record {path} failed its own digest check -- refusing to use it."
        )
    # a record is looked up
    # by the DIRECTORY it lives under (named for the requested
    # connection_identity), but its own body was never cross-checked
    # against that identity -- a record copied or symlinked into the
    # wrong connection's directory (or written by a future schema this
    # reader does not understand) would previously be accepted silently.
    # Both are refused explicitly, never accepted on a "close enough"
    # basis.
    record_identity = (record.get("board_identity") or {}).get("connection_identity")
    if record_identity != str(connection_identity):
        raise ContactRecordError(
            f"Contact record {path} is bound to connection {record_identity!r}, "
            f"not the requested {str(connection_identity)!r} -- refusing to use it."
        )
    if record.get("schema_version") != SCHEMA_VERSION:
        raise ContactRecordError(
            f"Contact record {path} has schema_version {record.get('schema_version')!r}, "
            f"expected {SCHEMA_VERSION!r} -- refusing to use it."
        )
    return record


def contact_record_method_qualifies(record: Mapping[str, Any] | None) -> bool:
    """fix round (decision, fail closed) a legacy-method record
    (``legacy_`` id, diagnostic only) and a record carrying the current id but
    no ``method_parameters`` (legacy content) never satisfy or feed
    any gate, baseline or pairing. Every reader below skips them, so they fall
    through to the existing "no qualifying record" paths."""

    from eeg.impedance_methods import stored_method_qualifies

    return stored_method_qualifies(record or {})


def _record_files(connection_identity: str | None, data_root: str | Path | None) -> list[Path]:
    if not connection_identity:
        return []
    root = Path(data_root) if data_root is not None else DEFAULT_CONTACT_RECORD_ROOT
    directory = root / str(connection_identity)
    if not directory.is_dir():
        return []
    return sorted(p for p in directory.glob("*.json") if not p.name.startswith("."))


def find_latest_contact_record(
    connection_identity: str | None,
    *,
    data_root: str | Path | None = None,
) -> dict | None:
    """Return the most recently written QUALIFYING contact record for this
    connection, or ``None`` if none exists. Verifies each record's own digest
    before using it -- a hand-edited record on disk is never trusted silently
    (:class:`ContactRecordError`). legacy-method and records
    are skipped (:func:`contact_record_method_qualifies`)."""

    for path in reversed(_record_files(connection_identity, data_root)):
        record = _read_verified_record(path, str(connection_identity))
        if contact_record_method_qualifies(record):
            return record
    return None


def find_latest_setup_contact_record(
    connection_identity: str | None,
    *,
    data_root: str | Path | None = None,
) -> dict | None:
    """The newest verified SETUP contact record (``phase`` is ``None``: a
    standalone Check all or the press) on this connection, ignoring
    boundary ``pre``/``post`` records. A corrupt file is skipped, not raised
    (this is a recency probe; judging the record is the caller's job)."""

    for path in reversed(_record_files(connection_identity, data_root)):
        try:
            record = _read_verified_record(path, str(connection_identity))
        except ContactRecordError:
            continue
        if record.get("phase") is None and contact_record_method_qualifies(record):
            return record
    return None


def _all_connection_directories(data_root: str | Path | None) -> list[Path]:
    root = Path(data_root) if data_root is not None else DEFAULT_CONTACT_RECORD_ROOT
    if not root.is_dir():
        return []
    return sorted(p for p in root.iterdir() if p.is_dir())


def count_sitting_records(
    campaign_id: str | None,
    *,
    data_root: str | Path | None = None,
) -> int:
    """How many verified sitting records exist for ``campaign_id``, across
    every connection's directory (a reconnect gets a new connection identity
    but is the same campaign). A corrupt file is skipped, not counted."""

    if not campaign_id:
        return 0
    count = 0
    for directory in _all_connection_directories(data_root):
        for path in directory.glob("*.json"):
            if path.name.startswith("."):
                continue
            try:
                record = _read_verified_record(path, directory.name)
            except ContactRecordError:
                continue
            if record.get("phase") == SITTING_PHASE and record.get("campaign_id") == campaign_id:
                count += 1
    return count


def find_contact_record_by_digest(
    record_digest: str | None,
    *,
    data_root: str | Path | None = None,
) -> dict | None:
    """Re-open the contact record NAMED by ``record_digest`` from disk.

    Scans every connection's directory (a signed or limits-record pointer
    names a record, not a connection) and returns the one whose own
    ``record_digest`` equals the name, after the same digest/schema
    verification as :func:`find_latest_contact_record`. A missing, corrupt or
    foreign-identity file is skipped; nothing found -> ``None``. Signing uses
    this so a pointer is never trusted without the record behind it
    (, r3- /)."""

    if not record_digest:
        return None
    for directory in _all_connection_directories(data_root):
        for path in sorted(directory.glob("*.json")):
            if path.name.startswith("."):
                continue
            try:
                record = _read_verified_record(path, directory.name)
            except ContactRecordError:
                continue
            if record.get("record_digest") == record_digest:
                return record
    return None


#: The three setup-identity facts a record must carry ALL of before it
#: is eligible for the identity-keyed lookup below -- same three keys
#: ``eeg.eeg_preflight._D48_IDENTITY_LABELS`` compares. A record with any of
#: the three missing (an older record written before this field existed, or
#: one written with no ``state`` available) is simply invisible to this
#: lookup -- it is not a false match candidate, and it can still be found
#: by :func:`find_latest_contact_record` on its own exact connection.
#: software currency is ``runtime_fingerprint``; ``commit_sha`` is still
#: stored in ``setup_identity`` for provenance but is never compared, so a
#: record written before (no fingerprint) is invisible here = stale.
_SETUP_IDENTITY_KEYS = ("board_identity", "quest_serial", "runtime_fingerprint")


def find_latest_contact_record_by_identity(
    setup_identity: Mapping[str, Any] | None,
    *,
    config_fingerprint: str | None = None,
    data_root: str | Path | None = None,
) -> dict | None:
    """(OF-15) identity-keyed lookup, ALONGSIDE (never replacing)
    :func:`find_latest_contact_record`'s per-connection lookup -- fix-
    forward on.

    A setup contact record's applicability is bound to board/
    headset/software identity and the config fingerprint, not to the
    ephemeral per-connection ``connection_identity`` UUID
    ``eeg.board.BrainFlowManager`` reassigns on every connect (``self.
    connection_identity = str(uuid.uuid4)``). Before this fix, a real
    reconnect always lost the setup contact record -- the reviewer's own
    probe reproduced it (same rig, fresh ``connection_identity``: a
    previously-passing contact check read "No electrode-contact check has
    been run on this connection" after reconnect) -- the exact opposite of
    the "Loss or re-establishment of a connection does not invalidate
    them."

    This scans EVERY connection's records (not only the current one) for
    the most recent one whose own stored ``setup_identity`` (written by
    :func:`write_contact_record`, when a ``state`` was available) matches
    ``setup_identity`` here, using the SAME partial-match convention
    ``eeg.eeg_preflight.evaluate_setup_evidence_applicability`` already
    uses: a key ``None`` on either side is "nothing to compare", never a
    mismatch -- but ALL THREE of :data:`_SETUP_IDENTITY_KEYS` must be
    present (non-``None``) in the STORED record before it is treated as
    identity-eligible at all, so an old/partial record can never
    accidentally satisfy this lookup by having "nothing to compare" on
    every key. ``config_fingerprint`` is compared the same way, as a fourth,
    independent fact.

    Every candidate is digest- and schema-verified exactly like
    :func:`find_latest_contact_record` (via :func:`_read_verified_record`);
    unlike that function, a corrupt or foreign-identity candidate found
    while scanning is skipped rather than raised -- this is a best-effort
    scan across many connections' directories, not a single connection's
    own authoritative record, so one bad file elsewhere must not block a
    good one from being found. Returns ``None`` if nothing eligible
    matches.

    The STORED-record guard above (all three keys required) has a mirror
    requirement on the LIVE side --
     (only reachable now that this path is reachable in
    production at all) if the caller's own ``setup_identity`` has any of
    the three keys ``None`` (a degenerate/incomplete live read), every
    comparison against it would be "nothing to compare", so it would match
    the newest identity-eligible record from ANY rig rather than refusing.
    A live identity that is not itself fully known refuses the
    identity-keyed lookup outright and falls through to "no record found"
    (the caller's per-connection :func:`find_latest_contact_record` lookup
    is unaffected)."""

    setup_identity = setup_identity or {}
    if any(setup_identity.get(key) is None for key in _SETUP_IDENTITY_KEYS):
        return None
    candidates: list[tuple[str, Path, str]] = []
    for directory in _all_connection_directories(data_root):
        for path in directory.glob("*.json"):
            if path.name.startswith("."):
                continue
            candidates.append((path.name, path, directory.name))
    # ISO-8601 UTC timestamp filenames sort in write order (same convention
    # as _record_files/find_latest_contact_record) -- newest last.
    candidates.sort(key=lambda item: item[0])
    for _, path, connection_identity in reversed(candidates):
        try:
            record = _read_verified_record(path, connection_identity)
        except ContactRecordError:
            continue
        if not contact_record_method_qualifies(record):
            continue
        record_identity = record.get("setup_identity")
        if not isinstance(record_identity, Mapping):
            continue
        if any(record_identity.get(key) is None for key in _SETUP_IDENTITY_KEYS):
            continue
        mismatch = False
        for key in _SETUP_IDENTITY_KEYS:
            live_value = setup_identity.get(key)
            if live_value is None:
                continue
            recorded_value = record_identity.get(key)
            if key == "board_identity":
                # the port path is compared by kind only.
                from eeg.device_state import board_identity_kind

                recorded_value, live_value = board_identity_kind(recorded_value), board_identity_kind(live_value)
            if recorded_value != live_value:
                mismatch = True
                break
        if mismatch:
            continue
        recorded_fp = record.get("config_fingerprint")
        if (
            recorded_fp is not None
            and config_fingerprint is not None
            and recorded_fp != config_fingerprint
        ):
            continue
        return record
    return None


# ---------------------------------------------------------------------
# Post/pre pairing rule -- specified:
#
#   "at Arm, a post-scan is compared against a passing pre-scan on the
#    same board connection; if there is none, step 7 fails with 'no
#    passing pre-scan to compare against'. Limits unchanged."
#
# So :func:`find_pre_scan_for` returns the latest earlier pre-scan on the
# same connection that itself PASSES the frozen policy -- judged by
# :func:`evaluate_contact_record`, the same evaluator -- and a post-scan
# with no such pre-scan fails with :data:`NO_PASSING_PRE_SCAN_TEXT`. A
# failing or unusable pre-scan is never paired with.
# ---------------------------------------------------------------------
NO_PASSING_PRE_SCAN_TEXT = "no passing pre-scan to compare against"

#: The complete, fixed Cyton+Daisy channel-label set a complete scan covers.
REQUIRED_CONTACT_CHANNELS = frozenset(f"CH{i:02d}" for i in range(1, 17))


def find_pre_scan_for(
    post_record: Mapping[str, Any],
    *,
    data_root: str | Path | None = None,
    policy: Mapping[str, Any] | None = None,
    investigator_approval: Mapping[str, Any] | None = None,
) -> dict | None:
    """For a record written for the ``"post"`` impedance phase, return the
    most recent ``"pre"`` record of the same connection, written before it,
    that is a complete 16-channel scan AND passes the frozen phantom
    contact policy under :func:`evaluate_contact_record` (with the same
    ``policy``/``investigator_approval``) -- the above. Returns
    ``None`` when there is no such pre-scan, or when ``post_record`` is not
    a post-scan. Every candidate is digest- and identity-verified exactly
    like :func:`find_latest_contact_record`; a corrupt candidate raises
    :class:`ContactRecordError` (fail closed) rather than being skipped. A
    policy that cannot be read raises ``PhantomImpedancePolicyError``."""

    if (post_record or {}).get("phase") != "post":
        return None
    connection_identity = (post_record.get("board_identity") or {}).get("connection_identity")
    measured_at = str(post_record.get("measured_at") or "")
    for path in reversed(_record_files(connection_identity, data_root)):
        candidate = _read_verified_record(path, str(connection_identity))
        if str(candidate.get("measured_at") or "") >= measured_at:
            continue
        if candidate.get("phase") != "pre":
            continue
        if not contact_record_method_qualifies(candidate):
            continue
        complete = contact_record_scan_completed(candidate) and set(
            candidate.get("channels") or {}
        ) == REQUIRED_CONTACT_CHANNELS
        if not complete:
            continue
        verdict = evaluate_contact_record(
            candidate, policy=policy, investigator_approval=investigator_approval,
        )
        if verdict["passed"]:
            return candidate
    return None


def contact_record_scan_completed(record: Mapping[str, Any] | None) -> bool:
    """Whether a record is a completed scan: when ``scan_status`` is
    present (the real ``measure_all`` vocabulary) it must be
    ``"completed"``; only when it is absent (the emulator summary shape)
    does ``channel_count == 16`` stand in for it. The same rule Arm step 7
    applies to the latest record (``eeg/eeg_preflight.py``)."""

    record = record or {}
    scan_status = record.get("scan_status")
    if scan_status is not None:
        return scan_status == "completed"
    return record.get("channel_count") == 16


def _evaluable_values(record: Mapping[str, Any] | None) -> dict[str, float | None]:
    """Per-channel values, ``None`` for any channel the frozen QC would call
    not evaluable: not flagged evaluable, or an estimate that is not a finite
    number greater than zero (``eeg.phantom_impedance_qc.
    is_evaluable_estimate_kohm`` -- the same predicate the frozen QC uses)."""

    from eeg.phantom_impedance_qc import is_evaluable_estimate_kohm

    values: dict[str, float | None] = {}
    for label, result in sorted(((record or {}).get("channels") or {}).items()):
        result = result or {}
        value = result.get("z_kohm")
        values[label] = (
            float(value)
            if result.get("evaluable") is True and is_evaluable_estimate_kohm(value)
            else None
        )
    return values


def _scan_failures(
    values: Mapping[str, float | None], absolute_max: float, ratio_limit: float,
) -> tuple[list[dict[str, Any]], float | None]:
    """The frozen single-scan rules (``evaluate_phantom_impedance_scan``):
    every channel evaluable; each value ``>`` the absolute limit fails; when
    all 16 are evaluable, every channel whose ``value / median`` is ``>`` the
    ratio limit fails (equivalent to ``max / median > limit`` for pass/fail,
    and it names the channels). The median is always > 0 here, because an
    all-evaluable scan has only values > 0."""

    failures: list[dict[str, Any]] = []
    for label, value in values.items():
        if value is None:
            failures.append({
                "channel": label, "rule": "not_evaluable", "value_kohm": None,
                "text": f"{label} not evaluable",
            })
        elif value > absolute_max:
            failures.append({
                "channel": label, "rule": "absolute_max", "value_kohm": round(value, 2),
                "limit": absolute_max,
                "text": f"{label} {value:.1f} kOhm is over the {absolute_max:g} kOhm absolute limit",
            })
    median = None
    if values and all(v is not None for v in values.values()):
        median = float(statistics.median(values.values()))
        for label, value in values.items():
            ratio = value / median
            if ratio > ratio_limit:
                failures.append({
                    "channel": label, "rule": "within_scan_max_to_median_ratio",
                    "value_kohm": round(value, 2), "ratio": round(ratio, 2),
                    "limit": ratio_limit,
                    "text": (
                        f"{label} {value:.1f} kOhm is {ratio:.2f}x the scan median "
                        f"{median:.1f} kOhm (limit {ratio_limit:g}x)"
                    ),
                })
    return failures, median


def scan_values_and_median_kohm(
    summary: Mapping[str, Any] | None, channel_labels: tuple[str, ...],
) -> tuple[dict[str, float | None], float | None]:
    """The values and scan median of a scan summary (real or emulator shape)
    exactly as the contact record and the single-scan rules take them, for
    display. The median is ``None`` unless every named channel has a value. No
    limit is applied and nothing is judged."""

    values = _evaluable_values({"channels": channel_kohm_from_summary(summary)})
    values = {label: values.get(label) for label in channel_labels}
    _failures, median = _scan_failures(values, math.inf, math.inf)
    return values, median


def _pre_scan_unpairable_failures(
    pre_record: Mapping[str, Any], pre_values: Mapping[str, float | None],
    post_labels: set[str],
) -> list[dict[str, Any]]:
    """a pre-scan that exists but cannot be paired fails the post-scan
    as the frozen pair QC fails when its preflight is not evaluable
    (``phantom_impedance_qc.py`` pair: preflight ``hard_failure_reasons``
    are part of the pair's reasons). Never a silent skip."""

    measured_at = pre_record.get("measured_at")
    suffix = "post/pre cannot be judged"
    failures: list[dict[str, Any]] = []
    if not contact_record_scan_completed(pre_record):
        failures.append({
            "channel": None, "rule": "pre_scan_not_evaluable", "value_kohm": None,
            "text": (
                f"pre-scan {measured_at} did not complete "
                f"(scan_status={pre_record.get('scan_status')!r}, "
                f"channel_count={pre_record.get('channel_count')!r}): {suffix}"
            ),
        })
    missing = sorted(post_labels - set(pre_values))
    extra = sorted(set(pre_values) - post_labels)
    if missing or extra:
        parts = []
        if missing:
            parts.append(f"missing {', '.join(missing)}")
        if extra:
            parts.append(f"unexpected {', '.join(extra)}")
        failures.append({
            "channel": None, "rule": "pre_scan_not_evaluable", "value_kohm": None,
            "text": (
                f"pre-scan {measured_at} has a different channel set "
                f"({'; '.join(parts)}): {suffix}"
            ),
        })
    for label, value in pre_values.items():
        if value is None and label in post_labels:
            failures.append({
                "channel": label, "rule": "pre_scan_not_evaluable", "value_kohm": None,
                "text": f"pre-scan {measured_at} is not evaluable on {label}: {suffix}",
            })
    return failures


def evaluate_contact_record(
    record: Mapping[str, Any],
    *,
    pre_record: Mapping[str, Any] | None = None,
    policy: Mapping[str, Any] | None = None,
    investigator_approval: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Judge one contact record against the frozen phantom contact policy,
    exactly as ``eeg.phantom_impedance_qc`` judges a scan and a pair.

    the separate "phantom
    contact cutoff" is retired; Arm step 7 and the contact verdict use the
    frozen policy (``config/study_config.yaml``
    ``phantom_contact_policy_frozen``).

    * The policy record is loaded and validated
      (``load_active_phantom_impedance_policy``, or
      ``validate_phantom_impedance_policy`` for a ``policy`` passed), and
      a policy whose status is not in
      ``phantom_impedance_qc.EVALUABLE_POLICY_STATES`` is refused, as
      ``evaluate_phantom_impedance_scan`` refuses it.
    * Every limit is resolved through
      ``eeg.phantom_impedance_policy.applied_phantom_limit`` with the
      investigator's current ``phantom_contact_policy`` approval -- the path
      the run manager uses, and the same "approved value over record value"
      rule as the frozen QC's ``approved_thresholds``. No number is
      kept here.
    * A channel is evaluable only when flagged evaluable AND its estimate
      is a finite number greater than zero
      (``phantom_impedance_qc.is_evaluable_estimate_kohm``) a 0 kOhm
      reading fails as "not evaluable". Ratios are only computed for
      an all-evaluable scan, whose median is therefore always > 0.
    * A post-scan with a pre-scan that exists but cannot be paired fails:
      "pre-scan... not evaluable: post/pre cannot be judged".
    * A post-scan with no ``pre_record`` fails with "no passing pre-scan to
      compare against" (see the block above
      :func:`find_pre_scan_for`, which supplies only a passing pre-scan).

    Raises ``PhantomImpedancePolicyError`` when the policy cannot be read,
    fails validation, or is rejected/superseded; callers fail closed.

    Returns ``{"passed", "failures", "failed_channels", "channels",
    "median_kohm", "policy"}``; ``failures`` holds one entry per failing
    reason, each with a plain-English ``text``.
    """

    from eeg.phantom_impedance_policy import (
        PhantomImpedancePolicyError,
        applied_phantom_limit,
        load_active_phantom_impedance_policy,
        validate_phantom_impedance_policy,
    )
    from eeg.phantom_impedance_qc import EVALUABLE_POLICY_STATES, REFUSED_POLICY_MESSAGE

    authority = (
        load_active_phantom_impedance_policy()
        if policy is None
        else validate_phantom_impedance_policy(policy)
    )
    if authority["status"] not in EVALUABLE_POLICY_STATES:
        raise PhantomImpedancePolicyError(REFUSED_POLICY_MESSAGE)

    def _limit(name: str) -> dict[str, Any]:
        return applied_phantom_limit(
            name, policy=authority, investigator_approval=investigator_approval,
        )

    phase = (record or {}).get("phase")
    # Same phase mapping as eeg.phantom_impedance_policy.phase_absolute_max_kohm.
    # A "sitting" record (between-sittings check in a paused campaign) is
    # judged like any non-post scan: the preflight absolute limit and the
    # within-scan max/median ratio. The post/pre pair rule below applies only
    # to phase "post"; a sitting check has no reference scan for it, so it is
    # NOT applied (and none is invented) -- whether it should be is a decision
    # for the operator (CLAUDE.md Sec 5), not made in this code.
    absolute = _limit(
        "postflight_absolute_max"
        if str(phase or "").strip().lower() == "post"
        else "preflight_absolute_max"
    )
    ratio = _limit("within_scan_max_to_median_ratio")
    pair = _limit("postflight_to_preflight_max_ratio")
    absolute_max = absolute["limit"]
    ratio_limit = ratio["limit"]
    pair_limit = pair["limit"]

    values = _evaluable_values(record)
    failures, median = _scan_failures(values, absolute_max, ratio_limit)
    all_evaluable = median is not None
    from eeg.impedance_methods import stored_method_pairing_key, stored_method_refusal_text

    method_refusal = stored_method_refusal_text(record or {})
    if method_refusal is not None:
        # fix round: legacy is diagnostic only; never a passing verdict.
        failures.append({
            "channel": None, "rule": "impedance_method_not_qualifying", "value_kohm": None,
            "text": method_refusal,
        })

    pair_checked = False
    if phase == "post" and pre_record is None:
        # (see the block above find_pre_scan_for).
        failures.append({
            "channel": None, "rule": "no_passing_pre_scan", "value_kohm": None,
            "text": NO_PASSING_PRE_SCAN_TEXT,
        })
    if phase == "post" and pre_record is not None:
        pre_values = _evaluable_values(pre_record)
        unpairable = _pre_scan_unpairable_failures(pre_record, pre_values, set(values))
        pre_refusal = stored_method_refusal_text(pre_record)
        if pre_refusal is not None or (
            stored_method_pairing_key(pre_record) != stored_method_pairing_key(record or {})
        ):
            # fix round: a pre of another (or a non-qualifying) method is
            # unpairable through the existing fail-closed route.
            unpairable.append({
                "channel": None, "rule": "pre_scan_not_evaluable", "value_kohm": None,
                "text": (
                    f"pre-scan {pre_record.get('measured_at')} used a different impedance "
                    f"method or filter start ({pre_record.get('method_id')!r}) from this scan "
                    f"({(record or {}).get('method_id')!r}): post/pre cannot be judged"
                ),
            })
        failures.extend(unpairable)
        if all_evaluable and not unpairable:
            pair_checked = True
            for label, value in values.items():
                pair_ratio = value / pre_values[label]
                if pair_ratio > pair_limit:
                    failures.append({
                        "channel": label, "rule": "postflight_to_preflight_max_ratio",
                        "value_kohm": round(value, 2), "ratio": round(pair_ratio, 2),
                        "limit": pair_limit,
                        "text": (
                            f"{label} {value:.1f} kOhm is {pair_ratio:.2f}x its pre-scan "
                            f"{pre_values[label]:.1f} kOhm (limit {pair_limit:g}x)"
                        ),
                    })

    failed_channels: list[str] = []
    for failure in failures:
        channel = failure["channel"]
        if channel is not None and channel not in failed_channels:
            failed_channels.append(channel)
    return {
        "passed": not failures,
        "failures": failures,
        "failed_channels": failed_channels,
        "channels": {k: (round(v, 2) if v is not None else None) for k, v in values.items()},
        "median_kohm": round(median, 2) if median is not None else None,
        "policy": {
            "source": "phantom_contact_policy_frozen",
            "policy_id": authority.get("policy_id"),
            "policy_status": authority["status"],
            "policy_digest": authority.get("digest"),
            "absolute_max_kohm": absolute_max,
            "within_scan_max_to_median_ratio": ratio_limit,
            "postflight_to_preflight_max_ratio": pair_limit,
            "limit_sources": {
                "absolute_max_kohm": absolute["source"],
                "within_scan_max_to_median_ratio": ratio["source"],
                "postflight_to_preflight_max_ratio": pair["source"],
            },
            "phase": phase,
            "pair_checked": pair_checked,
            "pre_record_measured_at": (
                (pre_record or {}).get("measured_at") if pair_checked else None
            ),
        },
    }


__all__ = [
    "ContactRecordError",
    "CONTACT_RECORD_PHASES",
    "CONTACT_RECORD_SOURCES",
    "SCHEMA_VERSION",
    "SITTING_PHASE",
    "DEFAULT_CONTACT_RECORD_ROOT",
    "NO_PASSING_PRE_SCAN_TEXT",
    "REQUIRED_CONTACT_CHANNELS",
    "channel_kohm_from_summary",
    "contact_record_method_qualifies",
    "transport_evidence_from_summary",
    "contact_record_scan_completed",
    "count_sitting_records",
    "evaluate_contact_record",
    "find_latest_contact_record",
    "find_latest_contact_record_by_identity",
    "find_pre_scan_for",
    "write_contact_record",
]
