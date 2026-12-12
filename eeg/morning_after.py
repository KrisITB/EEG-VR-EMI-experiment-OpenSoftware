"""(backend half) the morning-after card import -> QC -> acceptance path.

After a Main Run on the real board ends "awaiting card import"
(attempt status ``AWAITING_SD``), the operator copies the card files into the
drop zone and presses one button. This module is the explicit stage-boundary
contract for what that button does, and nothing more:

1. **Import** -- match the drop-zone file by the board-reported filename AND the
   Run's semantic marker sequence (``eeg.protocols.sd_dropzone_export``), then
   attach it through the existing bundle finalizer. No date, mtime or arrival
   order is ever used.
2. **Check** -- run the Run's existing operational QC publication
   (``eeg.operational_qc.automation``) and report the result per check, together
   with the policy it was judged under, read back from the Run's own durable
   ``qc.json`` -- never from live state.
3. **Accept** -- only on a passed QC, hand the Run to the existing automatic
   acceptance (``eeg.main_auto_accept`` -> ``MainRunProgression.accept``). A Run
   whose own post-scan ever failed is never offered for acceptance; the
   FR-01 pair-repeat path (``eeg.pair_recovery``) applies instead.
4. **State** -- report each Run's campaign state: ``acquired`` / ``imported`` /
   ``accepted`` / ``superseded`` (plus ``not_started``, ``recording``,
   ``aborted``, ``rejected``), derived from the attempt registry on disk.

This module changes no threshold, QC policy, boundary-scan criterion or
acceptance rule: it only sequences the existing, already-approved steps and
reports them. The three heavy I/O steps are injected (``matcher``,
``attacher``, ``qc_publisher``) so the sequencing is testable without a real
card, and so the module never imports route or runtime state.
"""

from __future__ import annotations

import copy
import json
import logging
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Optional

from eeg import pair_recovery, pair_rerecord
from eeg.acquisition.io import append_jsonl
from eeg.contracts.canonical_json import file_sha256, always_full_rehash
from eeg.main_auto_accept import ACCEPTANCE_MODE, auto_accept_main_run
from eeg.protocol_execution import boundary_contact, post_scan_not_valid

SCOPE_MAIN = "main"
SCHEMA_VERSION = "morning_after_import.v1"
STATUS_SCHEMA_VERSION = "morning_after_status.v1"
OWN_SCAN_REASON_CODE = "own_boundary_scan_failed_repeat_pair"
REPEAT_PAIR_NEXT_ACTION = "repeat_both_runs_of_reversal_pair"
#: Main QC's software-fault reason code and note (``eeg.operational_qc.automation``, review
#: finding Q-06), mirrored here so this stage reads only the durable file and never imports the
#: QC runtime; ``tests/test_l1_main_qc_freeze_fixes.py`` holds the two equal.
QC_SOFTWARE_FAULT_REASON_CODE = "main_qc_software_fault"
QC_SOFTWARE_FAULT_FILENAME = "qc_software_fault.jsonl"
QC_SOFTWARE_FAULT_MESSAGE = (
    "The quality check stopped on a software fault, not because of the recording. Nothing was "
    "decided about this Run and it is not accepted. The check is tried again automatically on a "
    "Main status read (the Campaign page) at least 10 minutes after the fault; pressing this button "
    "again does not re-run it."
)

logger = logging.getLogger(__name__)

#: G10: every import press appends one row here (beside the pair-attempt ledger), so the outcome and its
#: reason text -- including the Main authority's own exception text -- are never lost. Append-only.
ACCEPTANCE_OUTCOMES_FILENAME = "acceptance_outcomes.v1.jsonl"
ACCEPTANCE_OUTCOME_SCHEMA = "main_acceptance_outcome.v1"
#: F1: QC passed, and the Run waits for an earlier pair (or its own partner) to be accepted first. These
#: are the slot-order rule the Main authority already applies, read before asking it; the rule is unchanged.
QC_PASSED_WAITING_STATUS = "qc_passed_waiting"
WAITING_FOR_EARLIER_PAIR = "waiting_for_earlier_pair"
WAITING_FOR_PAIR_PARTNER = "waiting_for_pair_partner"
#: Ruling Q12: the Main authority raised after it had staged the Run; the true state is reported.
QC_PASSED_WAITING_FOR_PARTNER_AFTER_ERROR = "qc_passed_waiting_for_pair_partner"

#: E1: the per-Run steps an import press reports, in order (``done`` ends every press).
IMPORT_STEPS = ("matching", "attaching", "quality_check", "acceptance", "done")

_PENDING_SD = frozenset({"ACQUISITION_COMPLETE", "AWAITING_SD"})
_IMPORTED = frozenset(
    {
        "SD_ATTACHED",
        "EXTRACTING",
        "FINALIZING",
        "QC_RUNNING",
        "QC_PASSED",
        "QC_FAILED",
        "QC_NOT_EVALUABLE",
        "QC_BLOCKED_PENDING_THRESHOLDS",
    }
)
_NOT_YET_QC = frozenset({"SD_ATTACHED", "EXTRACTING", "FINALIZING", "QC_RUNNING"})


class MorningAfterError(RuntimeError):
    def __init__(self, message: str, *, reason_code: str, status_code: int = 409) -> None:
        super().__init__(message)
        self.reason_code = reason_code
        self.status_code = status_code


# ---------------------------------------------------------------- run states


def run_state_for_attempt(item: dict, pair_states: dict, registry: Any) -> str:
    """Campaign state of one attempt record (``AttemptRegistry`` history item)."""

    if registry._is_superseded_generation(item, pair_states):
        return "superseded"
    status = str(item.get("status") or "").upper()
    if status == "ACCEPTED":
        return "accepted"
    if status in _PENDING_SD:
        return "acquired"
    if status in _IMPORTED:
        return "imported"
    if status in {"RESERVED", "RECORDING"}:
        return "recording"
    if status == "ABORTED":
        return "aborted"
    if status == "REJECTED":
        return "rejected"
    return "unknown"


_LINKED_REFUSAL = (
    "The card file of {run_id} is already linked to it, so this Run cannot be recorded again from here. "
    "Only a Run whose card file was rejected or is missing can."
)


def card_file_linked(status: str, provenance: Any = None, run_dir: Any = None) -> bool:
    """B: True when the Run's card file is linked (imported, or the attempt already holds an ``sd`` raw
    file). Read-only. A re-record is never offered or accepted for such a Run."""

    status = str(status or "").upper()
    if status in _IMPORTED or status == "ACCEPTED":
        return True
    if provenance is None or run_dir is None:
        return False
    try:
        roles = {
            item.get("role")
            for item in (provenance.load(run_dir).get("operational_metadata") or {}).get("raw_files") or []
        }
    except Exception:  # noqa: BLE001 - an unreadable manifest is not evidence of a link
        return False
    return "sd" in roles


QC_BLOCKER_NEXT_ACTION = "resolve_qc_blocker_outside_this_page"
_QC_BLOCKED = frozenset({"QC_BLOCKED_PENDING_THRESHOLDS", "QC_NOT_EVALUABLE"})


def next_action_for_qc_state(status: str) -> str:
    """Next step for a Run whose QC did not pass. A repeat press never re-publishes QC
    for a blocked/not-evaluable Run (only a Run still mid-import is re-published)."""

    return QC_BLOCKER_NEXT_ACTION if str(status).upper() in _QC_BLOCKED else "review_qc_state_then_press_again"


def import_prompted(item: dict) -> bool:
    """Ruling Q11: a Run awaiting its card is prompted for import unless its own post-scan failed (it can
    never be accepted). Such a Run stays listed (``awaiting_card_listed_run_ids``) but is not prompted.
    The one filter for the awaiting list, the batch press and the "Waiting for card import" line."""

    return item.get("state") == "acquired" and item.get("own_post_scan_failed") is not True


def awaiting_card_run_ids(runs: list[dict]) -> list[str]:
    """Run ids the page prompts for card import (Q11 filter applied), in Run order."""

    return [item["run_id"] for item in runs if import_prompted(item)]


def runs_to_process(runs: list[dict]) -> list[str]:
    """Run ids one batch press should (re)process, in Run order: Runs still awaiting
    their card (Q11: not those whose own post-scan failed), plus imported Runs whose QC
    passed but that are not yet accepted and are not merely staged waiting for their
    partner (so one press retries a Run an earlier press refused, e.g. for order or
    block reasons)."""

    selected = []
    for item in runs:
        state = item.get("state")
        if state == "acquired":
            if import_prompted(item):
                selected.append(item["run_id"])
        elif (
            state == "imported"
            and str(item.get("attempt_status") or "").upper() == "QC_PASSED"
            and not item.get("pair_staged_awaiting_partner")
        ):
            selected.append(item["run_id"])
    return selected


def _own_scan_failed(boundary_base_dir, item: dict) -> Optional[bool]:
    if boundary_base_dir is None:
        return None
    try:
        history = boundary_contact.find_block_history_for_run(
            boundary_base_dir,
            run_id=str(item.get("run_id") or ""),
            attempt_id=item.get("attempt_id"),
            scientific_purpose="MAIN_EXPERIMENT",
        )
    except boundary_contact.BoundaryContactStateError:
        return None
    return history is not None


def _staged_run_numbers(registry: Any) -> set[int]:
    try:
        pending = registry.provenance.accepted_index().get("pending_pair_acceptance") or {}
    except Exception:  # noqa: BLE001 - a state read must never break the page
        return set()
    numbers = set()
    for entry in pending.values():
        try:
            numbers.add(int(entry["formal_run_number"]))
        except (KeyError, TypeError, ValueError):
            continue
    return numbers


# ------------------------------------------------- acceptance outcomes (G10, F1)


def _expected_acceptance_slot(registry: Any) -> Optional[int]:
    """The Main authority's own next acceptance slot (``ResearchProvenanceStore._expected_acceptance_run``,
    bounded by the recorded planned count), read-only. ``None`` when it cannot be read: the caller then
    asks the authority as before."""

    provenance = getattr(registry, "provenance", None)
    if provenance is None:
        return None
    try:
        return provenance._expected_acceptance_run(
            provenance.accepted_index(), provenance._recorded_planned_run_count()
        )
    except Exception:  # noqa: BLE001 - a pre-check only; the authority still decides
        return None


def acceptance_slot_wait(run_number: Optional[int], expected: Optional[int], staged: set[int]) -> Optional[dict]:
    """F1: why a QC-passed Run cannot be accepted yet under the existing slot order, or ``None``.

    Mirrors the order check the Main authority applies (``research_provenance`` accept: "not the
    authoritative current pair-acceptance slot"); a Run already staged is left to the authority (its
    idempotent replay). Changes no rule: it only names the wait instead of hiding an exception."""

    if run_number is None or expected is None or run_number in staged or run_number <= expected:
        return None
    if run_number % 2 == 0 and expected == run_number - 1:
        return {
            "reason_code": WAITING_FOR_PAIR_PARTNER,
            "reason": (
                f"QC passed. Run {run_number} is waiting for its pair partner, Run {expected}, to be "
                f"accepted first; Run {run_number} is checked again after that."
            ),
            "next_action": "import_pair_partner_first",
            "waiting_for_run": expected,
            "waiting_for_pair": (expected + 1) // 2,
        }
    pair = (expected + 1) // 2
    return {
        "reason_code": WAITING_FOR_EARLIER_PAIR,
        "reason": (
            f"QC passed. Run {run_number} is waiting for pair {pair} (Run {expected}) to be accepted first; "
            f"Run {run_number} is checked again after that."
        ),
        "next_action": "complete_earlier_pair_first",
        "waiting_for_run": expected,
        "waiting_for_pair": pair,
    }


def acceptance_outcomes_path(registry: Any) -> Optional[Path]:
    provenance = getattr(registry, "provenance", None)
    root = getattr(provenance, "root", None)
    if root is None:
        return None
    return Path(root) / "main" / ACCEPTANCE_OUTCOMES_FILENAME


def read_acceptance_outcomes(path: Optional[Path]) -> list[dict]:
    """Every saved outcome row, oldest first; a torn last line is skipped (same reader as the QC fault file)."""

    if path is None:
        return []
    return _software_faults(Path(path))


def last_acceptance_outcomes(registry: Any) -> dict:
    """The last saved outcome per (run id, attempt id)."""

    last: dict = {}
    try:
        rows = read_acceptance_outcomes(acceptance_outcomes_path(registry))
    except OSError:
        return last
    for row in rows:
        last[(row.get("run_id"), row.get("attempt_id"))] = row
    return last


def _outcome_row(result: dict, *, operator_identity: str, state: dict) -> dict:
    acceptance = dict(result.get("acceptance") or {})
    acceptance.pop("pair_recovery", None)  # a live snapshot, not part of the outcome
    acceptance.pop("auto_accept", None)
    return {
        "schema_version": ACCEPTANCE_OUTCOME_SCHEMA,
        "recorded_at": datetime.now(timezone.utc).isoformat(),
        "run_id": result.get("run_id"),
        "run_number": pair_recovery._run_number(result.get("run_id")),
        "attempt_id": result.get("attempt_id"),
        "reversal_pair_id": state.get("reversal_pair_id"),
        "pair_generation": state.get("pair_generation"),
        "status": result.get("status"),
        "import_outcome": (result.get("import") or {}).get("outcome"),
        "import_reason_code": (result.get("import") or {}).get("reason_code"),
        "import_reason": (result.get("import") or {}).get("reason"),
        "import_rerecord_offered": bool((result.get("import") or {}).get("rerecord_offered")),
        "import_rerecord_suggested_reason_code": (result.get("import") or {}).get("rerecord_suggested_reason_code"),
        "import_rerecord_reason_text": (result.get("import") or {}).get("rerecord_reason_text"),
        # Bytes set aside at the card file's end (a stamp cut by the v3.1.2 close): never silent.
        "import_note": (result.get("import") or {}).get("note"),
        "import_terminal_partial_stamp": ((result.get("import") or {}).get("evidence") or {}).get(
            "terminal_partial_stamp"
        ),
        "qc_overall_status": (result.get("qc") or {}).get("overall_status"),
        "acceptance": acceptance,
        "operator_identity": operator_identity,
    }


def record_acceptance_outcome(registry: Any, result: dict, *, operator_identity: str, state: dict) -> Optional[str]:
    """Append the outcome row and log its reason. Returns an error text when the row could not be written
    (the log line still carries the reason); never raises."""

    row = _outcome_row(result, operator_identity=operator_identity, state=state)
    acceptance = row["acceptance"]
    text = acceptance.get("reason") or row.get("import_reason") or ""
    post = acceptance.get("post_stage_error") or {}
    imported = result.get("import") or {}
    card = imported.get("filename") or imported.get("expected_filename")
    message = (
        f"Main card import {row['run_id']} ({row['attempt_id']}): {row['status']}; "
        f"acceptance {acceptance.get('reason_code')}: {text}"
        + (f"; card file {card}" if card else "")
        + (f"; drop-zone folder {imported['dropzone_dir']}" if imported.get("dropzone_dir") else "")
        + (f"; Run folder {imported['run_dir']}" if imported.get("run_dir") else "")
        + (f"; drop-zone files {', '.join(imported['dropzone_files'])}" if imported.get("dropzone_files") else "")
        + (f"; {imported['note']}" if imported.get("note") else "")
        + (f"; error after staging: {post.get('exception_type')}: {post.get('text')}" if post else "")
    )
    if row["status"] in {"accepted", "already_accepted"} and not post:
        logger.info(message)
    else:
        logger.warning(message)
    path = acceptance_outcomes_path(registry)
    if path is None:
        return "no provenance root"
    try:
        append_jsonl(path, row)
    except (OSError, TypeError, ValueError) as exc:
        logger.error("Main card import outcome for %s could not be saved: %s", row["run_id"], exc)
        return f"{type(exc).__name__}: {exc}"
    return None


def campaign_run_states(
    registry: Any, *, boundary_base_dir=None, attempt_ledger=None, analysis_guard=None, sd_fault_for=None
) -> dict:
    """Per-Run state for every PLANNED slot (M-055: Runs 1..planned count, ``pair_recovery.
    main_final_run_number``; 24 only when the planned count cannot be read), from the attempt registry.

    With ``attempt_ledger`` each Run also carries ``pair_attempts`` (every re-record of its pair with
    its reason) and ``sd_rerecord_offered`` (the button shows only for a Run awaiting its card, until
    the analysis has started). B: with ``sd_fault_for`` (``run_id -> bool``, True when the Run's card file
    is rejected or missing, i.e. does not import) the button is offered only for such a Run; a Run whose card
    file is linked or imports now is never offered.
    """

    history = registry.slot_attempt_history()
    pair_states = registry.provenance.accepted_index()["pair_states"]
    staged = _staged_run_numbers(registry)
    expected_slot = _expected_acceptance_slot(registry)
    outcomes = last_acceptance_outcomes(registry)
    runs = []
    planned = pair_recovery.main_final_run_number(registry)
    all_attempts = (
        pair_rerecord.collect_pair_attempts(
            Path(attempt_ledger.path).parent, SCOPE_MAIN, pair_states=pair_states
        )
        if attempt_ledger is not None
        else []
    )
    for number in range(1, planned + 1):
        slot = f"experiment1.v1-run-{number:02d}"
        attempts = list((history.get(slot) or {}).get("main_experiment_attempts") or [])
        entry = {
            "run_number": number,
            "run_slot_id": slot,
            "run_id": f"run_{number:03d}",
            "state": "not_started",
            "attempt_id": None,
            "attempt_status": None,
            "qc_overall_status": None,
            "own_post_scan_failed": None,
            "pair_staged_awaiting_partner": False,
            "attempt_count": len(attempts),
            "superseded_attempt_ids": [],
            "last_acceptance_outcome": None,
            "qc": None,
            "acceptance_retry_possible": False,
            "acceptance_waiting_for_run": None,
        }
        active = []
        for item in attempts:
            if run_state_for_attempt(item, pair_states, registry) == "superseded":
                entry["superseded_attempt_ids"].append(item.get("attempt_id"))
            else:
                active.append(item)
        chosen = (active or attempts or [None])[-1]
        if chosen is not None:
            entry["state"] = run_state_for_attempt(chosen, pair_states, registry)
            entry.update(
                attempt_id=chosen.get("attempt_id"),
                attempt_status=chosen.get("status"),
                qc_overall_status=chosen.get("qc_overall_status"),
                own_post_scan_failed=_own_scan_failed(boundary_base_dir, chosen),
                pair_staged_awaiting_partner=(
                    number in staged and entry["state"] != "accepted"
                ),
            )
            entry["last_acceptance_outcome"] = _outcome_view(outcomes.get((entry["run_id"], entry["attempt_id"])))
            entry["qc"] = _attempt_qc_view(registry, chosen)
            if (
                entry["state"] == "imported"
                and str(entry["attempt_status"] or "").upper() == "QC_PASSED"
                and not entry["pair_staged_awaiting_partner"]
                and entry["own_post_scan_failed"] is not True
            ):
                wait = acceptance_slot_wait(number, expected_slot, staged)
                # R4: "Import and check" retries acceptance only where a retry can change the result.
                entry["acceptance_retry_possible"] = wait is None
                entry["acceptance_waiting_for_run"] = (wait or {}).get("waiting_for_run")
        if attempt_ledger is not None:
            entry["sd_rerecord_offered"] = entry["state"] == "acquired" and not (
                analysis_guard is not None and analysis_guard.started()
            )
            if entry["sd_rerecord_offered"] and sd_fault_for is not None:
                try:
                    entry["sd_rerecord_offered"] = bool(sd_fault_for(entry["run_id"]))
                except Exception:  # noqa: BLE001 - fail OPEN (as the TV list): the press re-checks and refuses a linked Run
                    entry["sd_rerecord_offered"] = True
                # Review S3: the poll checks names only (Q13); a press that found this attempt's file present but
                # unusable (unreadable, full, unidentified, markers lost) is saved, and its offer stands, also
                # after a reload. The button press re-checks with the matcher and refuses a file that now imports.
                last = entry.get("last_acceptance_outcome") or {}
                if not entry["sd_rerecord_offered"] and last.get("rerecord_offered"):
                    entry["sd_rerecord_offered"] = True
            pair_id = _pair_id_of(chosen)
            # Every re-record of the pair, whatever its reason class (SD button, QC, boundary scan ...).
            entry["pair_attempts"] = [r for r in all_attempts if r["pair_id"] == pair_id] if pair_id else []
        runs.append(entry)
    return {
        "schema_version": STATUS_SCHEMA_VERSION,
        "runs": runs,
        "runs_to_process": runs_to_process(runs),
        "retry_acceptance_run_ids": [item["run_id"] for item in runs if item["acceptance_retry_possible"]],
        "planned_run_count": planned,
        "analysis_started": bool(analysis_guard is not None and analysis_guard.started()),
    }


def _outcome_view(row: Optional[dict]) -> Optional[dict]:
    """The saved outcome as the status shows it (plain fields; the full row stays in the file)."""

    if not row:
        return None
    acceptance = row.get("acceptance") or {}
    return {
        "recorded_at": row.get("recorded_at"),
        "status": row.get("status"),
        "reason_code": acceptance.get("reason_code") or row.get("import_reason_code"),
        "reason": acceptance.get("reason") or row.get("import_reason"),
        "next_action": acceptance.get("next_action"),
        "exception_type": acceptance.get("exception_type"),
        "waiting_for_run": acceptance.get("waiting_for_run"),
        "waiting_for_pair": acceptance.get("waiting_for_pair"),
        "post_stage_error": acceptance.get("post_stage_error"),
        "qc_overall_status": row.get("qc_overall_status"),
        "rerecord_offered": bool(row.get("import_rerecord_offered")),
        "rerecord_suggested_reason_code": row.get("import_rerecord_suggested_reason_code"),
        "rerecord_reason_text": row.get("import_rerecord_reason_text"),
    }


def _pair_id_of(item: Optional[dict]) -> Optional[str]:
    return str((item or {}).get("reversal_pair_id") or "") or None


def _run_entry(registry: Any, run_id: str, boundary_base_dir) -> dict:
    number = int(run_id.rsplit("_", 1)[1])
    return campaign_run_states(registry, boundary_base_dir=boundary_base_dir)["runs"][number - 1]


# -------------------------------------------------------------------- QC view


def _check_rows(qc: dict) -> list[dict]:
    rows = []
    for kind, key in (("hard_invariant", "hard_invariant_checks"), ("threshold", "threshold_checks")):
        for name, value in sorted((qc.get(key) or {}).items()):
            value = value if isinstance(value, dict) else {"status": value}
            row = {"name": name, "kind": kind, "status": str(value.get("status") or "unknown")}
            for extra in ("reason", "observed", "threshold"):
                if value.get(extra) is not None:
                    row[extra] = value[extra]
            rows.append(row)
    return rows


def _software_faults(fault_path: Path) -> list[dict]:
    if not fault_path.is_file():
        return []
    faults = []
    for line in fault_path.read_text(encoding="utf-8").splitlines():
        try:
            item = json.loads(line)
        except ValueError:
            continue
        if isinstance(item, dict):
            faults.append(item)
    return faults


def read_qc_view(qc_path: Path) -> dict:
    """The Run's QC outcome as the panel shows it, read from its durable ``qc.json``.

    With no ``qc.json`` but a recorded Main QC software fault beside it the view says so: ``overall_status`` is ``qc_software_fault`` (never
    ``not_evaluable``, which is a verdict about the recording), with the plain message first and
    the reason code after.
    """

    if not Path(qc_path).is_file():
        faults = _software_faults(Path(qc_path).parent / QC_SOFTWARE_FAULT_FILENAME)
        if faults:
            last = faults[-1]
            return {
                "published": False,
                "overall_status": "qc_software_fault",
                "reason_code": QC_SOFTWARE_FAULT_REASON_CODE,
                "message": f"{QC_SOFTWARE_FAULT_MESSAGE} (reason code: {QC_SOFTWARE_FAULT_REASON_CODE})",
                "fault_count": len(faults),
                "first_fault_at": faults[0].get("recorded_at"),
                "last_fault_at": last.get("recorded_at"),
                "last_fault_error_type": last.get("error_type"),
                "checks": [],
                "blocking_failures": [],
                "warnings": [],
                "policy": None,
                "qc_publication_path": None,
            }
        return {
            "published": False,
            "overall_status": "not_evaluable",
            "checks": [],
            "blocking_failures": [],
            "warnings": [],
            "policy": None,
            "qc_publication_path": None,
        }
    qc = json.loads(Path(qc_path).read_text(encoding="utf-8"))
    result = qc.get("operational_result") or {}
    return {
        "published": True,
        "overall_status": qc.get("overall_status"),
        "checks": _check_rows(qc),
        "blocking_failures": list(qc.get("errors") or qc.get("exclusion_reasons") or []),
        "warnings": list(qc.get("warnings") or []),
        "policy": {
            "evaluator": qc.get("evaluator_version"),
            "policy_id": result.get("policy_id"),
            "threshold_authority": result.get("threshold_authority"),
            "phantom_contact_policy": result.get("phantom_contact_policy"),
            "required_authorities": qc.get("required_authorities"),
        },
        "evaluated_at": qc.get("evaluated_at"),
        "qc_publication_path": str(qc_path),
    }


_QC_VIEW_CACHE: dict = {}


def cached_qc_view(qc_path: Path) -> Optional[dict]:
    """:func:`read_qc_view` for the status poll: re-read only when ``qc.json`` (or the software-fault note
    beside it) changes. None when neither file exists: no quality check has left anything for this attempt.
    No card file is opened."""

    path = Path(qc_path)
    signature = []
    for candidate in (path, path.parent / QC_SOFTWARE_FAULT_FILENAME):
        try:
            info = candidate.stat()
            signature.append((info.st_mtime_ns, info.st_size))
        except OSError:
            signature.append(None)
    if signature == [None, None]:
        return None
    key = str(path)
    hit = _QC_VIEW_CACHE.get(key)
    if hit is None or hit[0] != signature:
        view = read_qc_view(path)
        if len(_QC_VIEW_CACHE) > 256:
            _QC_VIEW_CACHE.clear()
        hit = _QC_VIEW_CACHE[key] = (signature, view)
    return copy.deepcopy(hit[1])


def _attempt_qc_view(registry: Any, item: dict) -> Optional[dict]:
    try:
        return cached_qc_view(Path(registry.find_attempt_dir(item["attempt_key"])) / "qc.json")
    except Exception:  # noqa: BLE001 - a state read must never break the page
        logger.warning("QC view for %s could not be read", item.get("attempt_key"), exc_info=True)
        return None


# ------------------------------------------------------------------ the stage


def _import_refusal(match: dict, dropzone_dir: Path, *, main_run_id: Optional[str] = None) -> dict:
    files = (
        sorted(path.name for path in Path(dropzone_dir).iterdir() if path.is_file())
        if Path(dropzone_dir).is_dir()
        else []
    )
    outcome = str(match.get("outcome") or "")
    expected = match.get("expected_filename")
    # The matcher read the folder before this listing: a file that finished copying in between must not be
    # reported "not found" by the matcher's older reason; the text then follows this fresh listing.
    name_now_present = outcome == "no_match" and bool(expected) and str(expected).casefold() in {name.casefold() for name in files}
    loss = match.get("sd_marker_loss") if outcome == "no_match" else None
    if isinstance(loss, dict):
        # pm115: the file IS this Run's (identified by its markers) but markers are lost: say how many and
        # which rule, never "its markers do not identify this Run".
        code = "markers_lost_within_tolerance" if loss.get("attachable") else "markers_lost_beyond_tolerance"
    elif outcome == "no_match":
        if not files:
            code = "no_file_in_drop_zone"
        elif expected and str(expected).casefold() not in {name.casefold() for name in files}:
            code = "filename_mismatch"
        else:
            code = "marker_mismatch"
    elif outcome == "ambiguous":
        code = "ambiguous_match"
    elif match.get("reason_code") == "sd_decode_failed":
        code = "sd_file_unreadable"
    elif match.get("reason_code") == "card_file_full":
        code = "sd_file_full"
    else:
        code = "match_refused"
    # Item B3: the FULL folder the server looked in (its data/ is cwd-relative: in Main test mode it is
    # the test root's data/sd_dropzone, not the repository's data/sd_dropzone).
    folder = str(Path(dropzone_dir).resolve())
    refusal = {
        "outcome": outcome or "refused",
        "reason_code": code,
        "reason": (
            marker_loss_text(loss, expected, main_run_id=main_run_id) if isinstance(loss, dict)
            else (None if name_now_present else match.get("reason")) or _REASONS[code].format(expected=expected, folder=folder)
        ),
        "expected_filename": expected,
        "dropzone_dir": folder,
        "dropzone_files": files,
        "candidates": match.get("candidates"),
        "match_reason_code": match.get("reason_code"),
    }
    if code in SD_BUTTON_REFUSAL_CODES:
        # W4c: an honest message for a missing, unreadable, full or unidentifiable file, routed to the button.
        refusal["rerecord_offered"] = True
        refusal["rerecord_suggested_reason_code"] = SD_BUTTON_REFUSAL_CODES[code]
        refusal["rerecord_reason_text"] = _rerecord_reason_text(code, loss, expected)
    return refusal


def _rerecord_reason_text(code: str, loss: Any, expected: Optional[str]) -> str:
    """The short, pre-filled reason the operator confirms ("1 of 96 onset markers lost (OBCI_EB)"). Read from
    the import's own answer (the matcher's D-103 assessment or the refusal code); nothing is re-derived."""

    name = f" ({expected})" if expected else ""
    if isinstance(loss, dict):
        lost = int(loss.get("lost_condition_onset_count") or 0)
        total = loss.get("expected_condition_onset_count")
        return f"{lost} of {total} onset markers lost{name}" if total else f"{lost} onset markers lost{name}"
    label = pair_rerecord.REASON_LABELS.get(SD_BUTTON_REFUSAL_CODES.get(code, ""), "The card file could not be used")
    return f"{label}{name}"


def rerecord_reason_for(match: dict, dropzone_dir: Path) -> tuple[str, str]:
    """``(reason_code, reason_text)`` for a Run's re-record, from the same import answer the page showed.

    The reason CODE comes from ``sd_problem.compute_problem`` (the one diagnosis technical validation also
    uses: it covers a full card recorded in a ``_rejected`` file and ``no_board_reported_filename`` as well);
    the TEXT stays the short operator form built on the code. ``sd_other`` only when it cannot tell."""

    from eeg import sd_problem  # lazy: sd_problem imports this module

    dropzone_dir = Path(dropzone_dir)
    refusal = _import_refusal(match, dropzone_dir)
    problem = sd_problem.compute_problem(match, dropzone_dir)
    if problem is None:
        code = "sd_other"
    else:
        code = problem["reason_code"]
    text = refusal.get("rerecord_reason_text") if SD_BUTTON_REFUSAL_CODES.get(str(refusal.get("reason_code"))) == code else None
    if not text and problem is not None:
        expected = (match or {}).get("expected_filename")
        text = f"{problem['label']} ({expected})" if expected else str(problem["label"])
    if not text:  # not one of the card-file refusals: say what the import said
        text = str(refusal.get("reason") or pair_rerecord.REASON_LABELS.get(code, "The card file could not be used"))
    return code, str(text)[:500]


# Refusal codes after which the "SD file missing or unusable" button is the way forward, with the
# reason the button should suggest. A file that is present but wrong is "unidentified"; the match
# state is shown, never a bare "markers do not match".
SD_BUTTON_REFUSAL_CODES = {
    "no_file_in_drop_zone": "sd_file_missing",
    "filename_mismatch": "sd_file_missing",
    "marker_mismatch": "sd_file_unidentified",
    "ambiguous_match": "sd_file_unidentified",
    "sd_file_unreadable": "sd_file_unreadable",
    "sd_file_full": "sd_file_full",
    # pm115: identified, but more markers lost than D-103 (1) allows.
    "markers_lost_beyond_tolerance": "sd_markers_over_cap",
    # Main's morning-after import takes only a complete file (unchanged); the button stays offered there as
    # before, with an honest reason. Technical validation never reaches this (its matcher links such a file).
    "markers_lost_within_tolerance": "sd_other",
}
SD_BUTTON_NEXT_ACTION = "copy_card_files_then_import_or_press_sd_file_unusable"

#: review S5: the attacher refused because the Run's campaign (or Main collection) is ended, or its
#: state cannot be read (``eeg.protocols.sd_campaign_closure``). Pressing the button again changes nothing,
#: so this is not ``review_import_error_then_retry``.
CAMPAIGN_CLOSED_ATTACH_STATUS = "campaign_closed"
NOT_ATTACHABLE_CAMPAIGN_CLOSED = "not_attachable_campaign_closed"


def campaign_closed_attach_status(exc: Any) -> dict:
    """The attacher's result for a ``CampaignClosedError`` (nothing was written)."""

    closure = exc.closure.to_dict()
    return {
        "status": CAMPAIGN_CLOSED_ATTACH_STATUS,
        "reason_code": exc.reason_code,
        "reason": str(exc),
        "campaign_closure": closure,
    }

_REASONS = {
    "sd_file_unreadable": (
        "A file with the board-reported name ({expected}) is in the drop zone but the software could not "
        "read it. If the file cannot be repaired, press \"SD file missing or unusable\": both Runs of the "
        "pair are recorded again."
    ),
    "sd_file_full": (
        "The card file {expected} is full (it reached the card's capacity or carries the board's end-of-file "
        "summary), so it is not used. Press \"SD file missing or unusable\": both Runs of the pair are "
        "recorded again."
    ),
    "no_file_in_drop_zone": (
        "No card file is in the drop-zone folder {folder}. Copy the card's files into that folder, then try again."
    ),
    "filename_mismatch": (
        "No file in the drop-zone folder {folder} has the filename the board reported for this Run ({expected}). "
        "Nothing was imported."
    ),
    "marker_mismatch": (
        "A file with the board-reported name ({expected}) is present, but it cannot be tied to this Run "
        "(its markers do not identify this Run). Nothing was imported. If it is the wrong file or cannot "
        "be fixed, press \"SD file missing or unusable\"."
    ),
    "ambiguous_match": "More than one drop-zone file matches this Run. Nothing was imported.",
    "match_refused": "The drop-zone match was refused. Nothing was imported.",
}


_D103_RULE_TEXT = (
    "the rule: at most {max} condition onsets may be lost, never the first or the last, and the Run-end "
    "marker must be present"
)


def _main_lost_onset_text(loss: dict, expected: Optional[str], run_id: str) -> str:
    """Main's words for a card file with a lost condition onset (D-134: in Main any lost onset fails
    quality control, so the pair is recorded again). Display text only; the counts are the matcher's."""

    lost = int(loss.get("lost_condition_onset_count") or 0)
    total = loss.get("expected_condition_onset_count")
    of = f" of {total}" if total else ""
    name = f" ({expected})" if expected else ""
    # Display only: a run_id that does not end in digits names no Run numbers (never an error here).
    tail = str(run_id).rsplit("_", 1)[-1]
    if tail.isdigit() and int(tail) > 0:
        first = (int(tail) + 1) // 2 * 2 - 1
        who = f"Runs {first} and {first + 1}"
    else:
        who = "both Runs of this pair"
    return (
        f"{lost}{of} condition-onset markers lost{name}. In Main any lost onset marker fails quality control, "
        f"so {who} are recorded again. Nothing was imported. "
        "Press \"SD file missing or unusable\": both Runs of the pair are recorded again."
    )


def marker_loss_text(loss: dict, expected: Optional[str], *, main_run_id: Optional[str] = None) -> str:
    """Plain text for a card file identified as the Run's whose markers are lost (pm115).

    Reads the D-103 assessment the matcher already made (``sd_marker_loss``: counts, ``attachable``,
    ``refusal``); nothing is re-derived here."""

    if main_run_id and loss.get("attachable"):
        return _main_lost_onset_text(loss, expected, main_run_id)
    name = expected or "The card file"
    lost = int(loss.get("lost_condition_onset_count") or 0)
    total = loss.get("expected_condition_onset_count")
    cap = int(loss.get("max_lost_condition_onsets") or 3)
    rule = _D103_RULE_TEXT.format(max=cap)
    head = f"{name} is identified as this Run's card file by its markers, but"
    if loss.get("attachable"):
        of = f" of {total}" if total else ""
        return (
            f"{head} {lost}{of} condition-onset marker(s) lost, within the {cap} allowed ({rule}). "
            "This import takes only a complete card file, so nothing was imported here."
        )
    refusal = str(loss.get("refusal") or "")
    if refusal == "first_onset_lost":
        why = f"{lost} marker(s) lost, including the first condition onset, which may never be lost"
    elif refusal == "last_onset_lost":
        why = f"{lost} marker(s) lost, including the last condition onset, which may never be lost"
    elif refusal == "run_end_missing":
        why = "its Run-end marker is missing" + (f" and {lost} marker(s) lost" if lost else "")
    else:
        why = f"{lost} marker(s) lost; more than the {cap} allowed"
    return (
        f"{head} {why} ({rule}). Nothing was imported. Press \"SD file missing or unusable\": both Runs of "
        "the pair are recorded again."
    )


def terminal_partial_stamp_note(cut: Optional[dict]) -> Optional[str]:
    """Plain note for a card file whose final stamp the board cut off when it closed the file.

    Reads the matcher's evidence (``terminal_partial_stamp``); nothing is re-derived here."""

    if not cut:
        return None
    count = int(cut.get("trimmed_byte_count") or 0)
    text = str(cut.get("trimmed_text") or "").replace("\n", " ").strip()
    return (
        f"Note: the card file ends with {count} byte(s) of an unfinished start/stop time stamp "
        f"(\"{text}\") that the board cut off when it closed the file. They were set aside and are not "
        "used as a time; every sample row before them was imported."
    )


def _acceptance_not_offered(reason_code: str, reason: str, next_action: str, **extra) -> dict:
    return {
        "offered": False,
        "reason_code": reason_code,
        "reason": reason,
        "next_action": next_action,
        **extra,
    }


def _attach_mismatch(attach: dict, run_dir: Path, evidence: Optional[dict]) -> Optional[str]:
    """Defence in depth: the attacher must report the Run and file that were matched."""

    reported_dir = (attach.get("match") or {}).get("run_dir")
    if reported_dir and Path(str(reported_dir)).resolve() != Path(run_dir).resolve():
        return f"The attach result names Run directory {reported_dir}, not the matched Run directory {run_dir}."
    expected_sha = (evidence or {}).get("source_sha256")
    reported_sha = attach.get("source_digest")
    if expected_sha and reported_sha and str(expected_sha) != str(reported_sha):
        return "The attached file's SHA-256 differs from the matched drop-zone file's SHA-256."
    return None


@always_full_rehash
def import_and_check_card(
    *,
    run_id: str,
    operator_identity: str,
    registry: Any,
    progression: Any,
    base_dir: Path,
    dropzone_dir: Path,
    matcher: Callable[[Path, Path], dict],
    attacher: Callable[..., dict],
    qc_publisher: Callable[[dict], dict],
    pair_recovery_provider: Optional[Callable[[], dict]] = None,
    progress: Optional[Callable[[str], None]] = None,
    set_aside_phase: Optional[Callable[[], str]] = None,
) -> dict:
    """Import the card for ``run_id``, run its QC, and accept it if eligible.

    ``set_aside_phase()`` (item B4): the collection phase that decides what happens next to a set-aside
    pair (:func:`set_aside_next_step`); absent, the next step names no promise.

    E1: ``progress(step)`` is called as each step starts (``IMPORT_STEPS``), then ``done``; a failing
    callback never stops the import."""

    def step(name: str) -> None:
        if progress is None:
            return
        try:
            progress(name)
        except Exception:  # noqa: BLE001 - progress is display only
            logger.debug("morning-after progress callback failed", exc_info=True)

    try:
        state = registry.main_experiment_attempt_state(run_id)
    except Exception as exc:  # noqa: BLE001 - registry raises a mix of types for unknown ids
        raise MorningAfterError(
            f"Main Run {run_id!r} was not found: {exc}", reason_code="run_not_found", status_code=404
        ) from exc
    status = str(state.get("status") or "").upper()
    attempt_id = state.get("attempt_id")
    base = {
        "schema_version": SCHEMA_VERSION,
        "run_id": run_id,
        "attempt_id": attempt_id,
        "import": None,
        "qc": None,
        "acceptance": None,
    }

    def finish(outcome_status: str, **parts) -> dict:
        result = {**base, **parts, "status": outcome_status}
        # G10: saved (append-only) and logged before anything else can fail, so the text is never lost.
        error = record_acceptance_outcome(registry, result, operator_identity=operator_identity, state=state)
        if error:
            result["outcome_record_error"] = error
        result["run_state"] = _run_entry(registry, run_id, base_dir)
        step("done")
        return result

    if status == "ACCEPTED":
        return finish(
            "already_accepted",
            **{"import": {"outcome": "already_imported"}},
            acceptance={"offered": False, "reason_code": "already_accepted", "mode": None},
            qc=read_qc_view(Path(registry.find_attempt_dir(run_id)) / "qc.json"),
        )

    run_dir = Path(registry.find_attempt_dir(run_id))
    qc_path = run_dir / "qc.json"

    if status in _PENDING_SD:
        step("matching")
        match = matcher(run_dir, dropzone_dir)
        if match.get("outcome") != "matched":
            refusal = _import_refusal(match, dropzone_dir, main_run_id=run_id)
            return finish(
                "not_imported",
                **{"import": refusal},
                acceptance=_acceptance_not_offered(
                    "card_not_imported",
                    "The card has not been imported, so there is nothing to accept yet.",
                    SD_BUTTON_NEXT_ACTION
                    if refusal.get("rerecord_offered")
                    else "copy_card_files_to_drop_zone_then_import",
                ),
            )
        filename = Path(str(match["matched_path"])).name
        step("attaching")
        attach = attacher(filename=filename, run_id=run_id, operator_identity=operator_identity)
        if attach.get("status") == CAMPAIGN_CLOSED_ATTACH_STATUS:
            return finish(
                "import_failed",
                **{"import": {"outcome": "campaign_closed", "reason_code": attach.get("reason_code"),
                              "filename": filename, "reason": str(attach.get("reason") or ""),
                              "campaign_closure": attach.get("campaign_closure"), "attach": attach}},
                acceptance=_acceptance_not_offered(
                    "card_not_imported",
                    "This Run belongs to a campaign that has ended (or whose state cannot be read), so no "
                    "card file is attached to it and there is nothing to accept.",
                    NOT_ATTACHABLE_CAMPAIGN_CLOSED,
                ),
            )
        if attach.get("status") != "complete":
            return finish(
                "import_failed",
                **{"import": {"outcome": "attach_failed", "reason_code": "attach_failed", "filename": filename,
                              "reason": str(attach.get("reason") or "attach did not complete"), "attach": attach}},
                acceptance=_acceptance_not_offered(
                    "card_not_imported",
                    "The card file could not be attached, so there is nothing to accept yet.",
                    "review_import_error_then_retry",
                ),
            )
        mismatch = _attach_mismatch(attach, run_dir, match.get("evidence"))
        if mismatch:
            return finish(
                "import_failed",
                **{"import": {"outcome": "attach_failed", "reason_code": "attach_mismatch", "filename": filename,
                              "reason": mismatch, "attach": attach}},
                acceptance=_acceptance_not_offered(
                    "card_not_imported",
                    "The attach result did not match the matched Run and card file, so nothing is accepted.",
                    "review_import_error_then_retry",
                ),
            )
        import_view = {
            "outcome": "matched",
            "filename": filename,
            "dropzone_dir": str(Path(dropzone_dir).resolve()),
            "run_dir": str(run_dir.resolve()),
            "evidence": match.get("evidence"),
            "attach_status": attach.get("status"),
            "attach_phase": attach.get("phase"),
        }
        note = terminal_partial_stamp_note((match.get("evidence") or {}).get("terminal_partial_stamp"))
        if note:
            import_view["note"] = note
        step("quality_check")
        qc_result = qc_publisher(attach)
    elif status in _IMPORTED:
        import_view = {"outcome": "already_imported"}
        qc_result = None
        if status in _NOT_YET_QC:
            step("quality_check")
            qc_result = qc_publisher(
                {
                    "format": "simple_manifest",
                    "scientific_purpose": "MAIN_EXPERIMENT",
                    "run_id": run_id,
                    "run_manifest": str(run_dir / "run_manifest.json"),
                }
            )
    else:
        raise MorningAfterError(
            f"Run {run_id} is in state {status or 'UNKNOWN'}; only a Run awaiting its card can be imported.",
            reason_code="run_not_awaiting_card",
        )

    qc_view = read_qc_view(qc_path)
    if not qc_view["published"] and (
        qc_view.get("overall_status") == "qc_software_fault"
        or (qc_result or {}).get("reason_code") == QC_SOFTWARE_FAULT_REASON_CODE
    ):
        # Review finding Q-06 /: a software fault published nothing; say so, never
        # "not evaluable". The publisher's own reason code is carried through.
        qc_view = {
            **qc_view,
            "overall_status": "qc_software_fault",
            "reason_code": QC_SOFTWARE_FAULT_REASON_CODE,
            "message": qc_view.get("message")
            or f"{QC_SOFTWARE_FAULT_MESSAGE} (reason code: {QC_SOFTWARE_FAULT_REASON_CODE})",
        }
        return finish(
            "qc_software_fault",
            **{"import": import_view},
            qc=qc_view,
            acceptance=_acceptance_not_offered(
                QC_SOFTWARE_FAULT_REASON_CODE,
                qc_view["message"],
                "operator_review_required",
                publisher_reason=(qc_result or {}).get("reason"),
            ),
        )
    step("acceptance")
    after = registry.provenance.state(run_dir)  # the imported attempt, never a re-lookup by run_id
    after_status = str(after.get("status") or "").upper()
    superseded = registry._is_superseded_generation(
        registry._history_item(after), registry.provenance.accepted_index()["pair_states"]
    )
    acceptance, outcome_status = _decide_acceptance(
        registry=registry,
        progression=progression,
        base_dir=base_dir,
        run_id=run_id,
        attempt_id=attempt_id,
        after_status=after_status,
        superseded=superseded,
        qc_path=qc_path,
        qc_view=qc_view,
        pair_recovery_provider=pair_recovery_provider,
        pair_generation=after.get("pair_generation", state.get("pair_generation")),
    )
    if acceptance.get("reason_code") == "superseded_generation":
        context = set_aside_pair_context(
            registry, run_id, boundary_base_dir=base_dir, phase=_read_phase(set_aside_phase)
        )
        if context is not None:
            acceptance = {**acceptance, "pair_set_aside": context}
    return finish(outcome_status, **{"import": import_view}, qc=qc_view, acceptance=acceptance)


#: Item B4 / eeg-review F1: the collection phases that decide what happens next to a set-aside pair. The
#: caller (``eeg.routes_morning_after``) reads them from the same state the Campaign page's Start uses.
SET_ASIDE_PHASES = ("deferred", "paused", "ended", "analysis_started", "other")


def _read_phase(provider: Optional[Callable[[], str]]) -> str:
    if provider is None:
        return "other"
    try:
        phase = str(provider())
    except Exception:  # noqa: BLE001 - unreadable: no promise is made
        return "other"
    return phase if phase in SET_ASIDE_PHASES else "other"


def set_aside_next_step(run_number: int, phase: str) -> dict:
    """The next step for a Run of a set-aside pair, by collection phase (eeg-review F1), in the wording
    the pages already use:

    * ``deferred`` (all planned Runs recorded, cards awaited; ``routes_campaign.main_rerecord_offer``): Start
      offers "Record the pair again";
    * ``paused``: the pair is recorded next after the pre-run checks and Resume (static/index.html, the
      SD-file panel);
    * ``ended`` (End pressed): never recorded again; ``analysis_started``: no pair is recorded again
      (``ERROR_TEXT.analysis_already_started`` on the page);
    * ``other`` (state not known here): no promise; the Campaign page's Start shows what is recorded next.
    """

    odd = run_number if run_number % 2 == 1 else run_number - 1
    nothing = f"Nothing more to do for Run {run_number} here."
    if phase == "analysis_started":
        return {"next": f"The analysis has already started, so no pair can be recorded again. {nothing}",
                "rerecord_expected": False, "phase": phase}
    if phase == "ended":
        return {"next": f"The collection has ended, so this pair is not recorded again. {nothing}",
                "rerecord_expected": False, "phase": phase}
    if phase == "deferred":
        return {"next": (f"{nothing} Both Runs of the pair are recorded again in full, Run {odd} first: press "
                         "\"Record the pair again\" at Start on the Campaign page."),
                "rerecord_expected": True, "phase": phase}
    if phase == "paused":
        return {"next": (f"{nothing} The pair is recorded next, Run {odd} first, after you run the pre-run "
                         "checks and press Resume."),
                "rerecord_expected": True, "phase": phase}
    return {"next": f"{nothing} The Campaign page's Start shows what is recorded next.",
            "rerecord_expected": False, "phase": "other"}


def set_aside_pair_context(
    registry: Any, run_id: str, *, boundary_base_dir=None, phase: str = "other"
) -> Optional[dict]:
    """Item B4: why ``run_id`` cannot count when its pair generation is set aside (superseded), in plain
    words, with the next step for ``phase`` (:func:`set_aside_next_step`); ``None`` when its pair is not
    set aside (or the state cannot be read).

    What the code does with such a pair (stated, not decided, here): one technically invalid member
    supersedes the WHOLE pair generation (``AttemptRegistry._is_superseded_generation``); a superseded
    attempt is kept for ever and never accepted."""

    number = pair_recovery._run_number(run_id)
    if number is None:
        return None
    try:
        runs = {
            item["run_number"]: item
            for item in campaign_run_states(registry, boundary_base_dir=boundary_base_dir)["runs"]
        }
    except Exception:  # noqa: BLE001 - informational only; the caller keeps its own message
        logger.debug("set-aside pair context unreadable for %s", run_id, exc_info=True)
        return None
    own = runs.get(number)
    if not own or own.get("state") != "superseded":
        return None
    odd = number if number % 2 == 1 else number - 1
    even = odd + 1
    partner_number = even if number == odd else odd
    partner = runs.get(partner_number) or {}
    partner_failed = partner.get("state") == "superseded" and partner.get("qc_overall_status") == "failed"
    if partner_failed:
        why = (
            f"Run {partner_number} of its pair failed its quality checks, so the pair (Runs {odd} and {even}) "
            "does not count and both Runs are set aside."
        )
    else:
        why = f"Its pair (Runs {odd} and {even}) was set aside, so it does not count."
    return {
        "run_number": number,
        "partner_run_number": partner_number,
        "partner_failed_qc": partner_failed,
        "pair_run_numbers": [odd, even],
        "text": f"{why} Run {number}'s recording is kept on disk but is never accepted.",
        **set_aside_next_step(number, phase),
    }


@always_full_rehash
def report_sd_file_unusable(
    *,
    run_id: str,
    operator_identity: str,
    reason_code: Optional[str] = None,
    reason_text: Optional[str] = None,
    registry: Any,
    dropzone_dir: Path,
    matcher: Callable[[Path, Path], dict],
    ledger: "pair_rerecord.AttemptLedger",
    guard: "pair_rerecord.AnalysisStartGuard",
    in_sitting: bool,
) -> dict:
    """The "SD file missing or unusable" button for the current candidate attempt.

    Offered only for a Run still awaiting its card in the active pair generation. Re-checks the import at
    the moment of pressing and refuses if the file now imports (the press is irreversible). Re-records
    the pair immediately when ``in_sitting``, otherwise at the next sitting. No limit.
    """

    try:
        state = registry.main_experiment_attempt_state(run_id)
    except Exception as exc:  # noqa: BLE001
        raise MorningAfterError(
            f"Main Run {run_id!r} was not found: {exc}", reason_code="run_not_found", status_code=404
        ) from exc
    status = str(state.get("status") or "").upper()
    if card_file_linked(status):
        raise MorningAfterError(_LINKED_REFUSAL.format(run_id=run_id), reason_code="card_file_linked")
    if status not in _PENDING_SD:
        raise MorningAfterError(
            f"Run {run_id} is in state {status or 'UNKNOWN'}; the button is only for a Run awaiting its card.",
            reason_code="sd_button_not_offered",
        )
    provenance = getattr(registry, "provenance", None)
    if provenance is None:
        raise MorningAfterError("No research-provenance store is available.", reason_code="no_provenance_store")
    run_dir = Path(registry.find_attempt_dir(run_id))
    if card_file_linked(status, provenance, run_dir):
        raise MorningAfterError(_LINKED_REFUSAL.format(run_id=run_id), reason_code="card_file_linked")
    identity = provenance.pair_identity_for_attempt(run_dir)
    disposition = provenance.pair_generation_disposition(
        identity["reversal_pair_id"], identity["pair_generation"]
    )
    if disposition["state"] in {"superseded", "accepted"} or int(disposition["active_generation"]) != int(
        identity["pair_generation"]
    ):
        raise MorningAfterError(
            "This attempt is not in the pair's active generation, so the button is not offered for it.",
            reason_code="sd_button_not_offered",
        )
    try:
        guard.assert_rerecord_allowed()
    except pair_rerecord.RerecordError as exc:
        raise MorningAfterError(str(exc), reason_code=exc.reason_code, status_code=exc.status_code) from exc
    # Crash recovery: a supersession that committed without its ledger row gets its row back first.
    pair_rerecord.backfill_ledger(ledger, Path(provenance.root) / "main", SCOPE_MAIN)
    # the superseded pair is the NEXT thing recorded (the acquisition cursor is the lowest slot not
    # safely acquired, so a superseded pair, having the lowest numbers, comes before any new pair). A pair
    # already half recorded elsewhere is finished first, so it is never split. This holds whatever the
    # caller's idea of "in a sitting" is ("Run one slot" mode is idle between Runs, inside an open sitting).
    cursor = registry.provisional_acquisition_projection()["acquisition_cursor_slot"]
    if cursor is not None and int(cursor) % 2 == 0 and int(cursor) != int(identity["formal_run_number"]) + 1:
        raise MorningAfterError(
            f"Run {int(cursor) - 1} of another pair has been recorded and Run {int(cursor)} has not. "
            "Let that pair finish, then press the button; the pair you re-record is then recorded next.",
            reason_code="pair_in_flight",
        )
    match = matcher(run_dir, dropzone_dir)
    if match.get("outcome") == "matched":
        raise MorningAfterError(
            "The card file for this Run can be imported now. Use \"Import and check card data\" instead.",
            reason_code="file_now_imports",
        )
    listing = []
    if Path(dropzone_dir).is_dir():
        for path in sorted(Path(dropzone_dir).iterdir()):
            if path.is_file():
                listing.append(
                    {"filename": path.name, "size_bytes": path.stat().st_size, "sha256": file_sha256(path)}
                )
    observed = {
        "dropzone_files": listing,
        "import_outcome": match.get("outcome"),
        "import_reason_code": match.get("reason_code"),
        "import_reason": match.get("reason"),
    }
    # As the technical-validation button does: an absent reason is filled by the system from the import's own
    # answer (never from the client); the operator only confirms.
    # Like TV: a supplied code is kept; only what is blank is filled.
    auto_filled = not str(reason_code or "").strip() or not str(reason_text or "").strip()
    if auto_filled:
        code_in = str(reason_code or "").strip()
        text_in = str(reason_text or "").strip()
        auto_code, auto_text = rerecord_reason_for(match, Path(dropzone_dir))
        if not code_in:
            reason_code, reason_text = auto_code, (text_in or auto_text)
        else:
            reason_code = code_in
            reason_text = auto_text if auto_code == code_in else pair_rerecord.REASON_LABELS.get(code_in, code_in)
    try:
        result = pair_rerecord.request_rerecord(
            scope=SCOPE_MAIN,
            ledger=ledger,
            guard=guard,
            evidence_dir=Path(provenance.root) / "main" / "sd_rerecord_evidence",
            supersede=lambda ref, digest: provenance.supersede_pair_generation_for_sd_unusable(
                run_dir, technical_evidence_ref=ref, technical_evidence_digest=digest
            ),
            pair_id=identity["reversal_pair_id"],
            generation=identity["pair_generation"],
            attempt_key=identity["attempt_key"],
            run_id=run_id,
            reason_code=reason_code,
            reason_text=reason_text,
            operator=operator_identity,
            in_sitting=in_sitting,
            observed=observed,
            auto_filled=auto_filled,
        )
    except pair_rerecord.RerecordError as exc:
        raise MorningAfterError(str(exc), reason_code=exc.reason_code, status_code=exc.status_code) from exc
    result["pair_attempts"] = [
        r for r in pair_rerecord.collect_pair_attempts(
            Path(provenance.root) / "main", SCOPE_MAIN, pair_states=provenance.accepted_index()["pair_states"]
        )
        if r["pair_id"] == identity["reversal_pair_id"]
    ]
    result["message"] = (
        "Both Runs of the pair will be recorded again " + (
            "now, in this sitting." if in_sitting else "at the next sitting, before any Run not yet recorded."
        )
    )
    return result


def _decide_acceptance(
    *,
    registry,
    progression,
    base_dir,
    run_id,
    attempt_id,
    after_status,
    superseded,
    qc_path,
    qc_view,
    pair_recovery_provider,
    pair_generation=None,
) -> tuple[dict, str]:
    if after_status == "ACCEPTED":
        return {"offered": False, "reason_code": "already_accepted", "mode": None}, "already_accepted"
    if after_status != "QC_PASSED":
        failed = after_status == "QC_FAILED" or qc_view.get("overall_status") == "failed"
        return (
            _acceptance_not_offered(
                "qc_not_passed",
                f"Operational QC did not pass (Run state {after_status or 'UNKNOWN'}), so the Run is not offered for acceptance.",
                "review_failed_checks_then_repeat_run" if failed else next_action_for_qc_state(after_status),
            ),
            "qc_failed" if failed else "qc_not_evaluable",
        )
    if superseded:
        return (
            _acceptance_not_offered(
                "superseded_generation",
                "This attempt belongs to a superseded pair generation; it is never accepted. "
                "The pair is recollected together as a new generation.",
                "repeat_both_runs_of_reversal_pair",
            ),
            "acceptance_refused",
        )
    # a Run whose own post-scan ever
    # failed is never offered for acceptance, even if a fresh scan has since
    # cleared the block for the NEXT Run. Checked before, and independently
    # of, the automatic-accept call below.
    try:
        history = boundary_contact.find_block_history_for_run(
            base_dir, run_id=run_id, attempt_id=attempt_id, scientific_purpose="MAIN_EXPERIMENT"
        )
    except boundary_contact.BoundaryContactStateError as exc:
        return (
            _acceptance_not_offered(
                "boundary_state_unreadable",
                f"The saved boundary contact state could not be read ({exc}); the Run is not accepted.",
                "resolve_boundary_contact_scan_then_resume",
            ),
            "acceptance_refused",
        )
    if history is not None:
        pair = (history.get("reversal_pair") or {}).get("reversal_pair_id")
        extra = {"reversal_pair_id": pair}
        if pair_recovery_provider is not None:
            extra["pair_recovery"] = pair_recovery_provider()
        if post_scan_not_valid.is_not_valid_block(history):
            # A not-valid end-of-Run contact check is a board fault, not a contact
            # failure: the pair is recorded again from its odd Run (eeg.pair_recovery).
            own_scan_text = (
                post_scan_not_valid.block_text(history)
                + " This Run is never offered for acceptance."
            )
        else:
            own_scan_text = (
                "This Run's own boundary contact scan (after the Run) failed; it is never offered for acceptance. "
                "BOTH Runs of its reversal pair must be repeated."
            )
        return (
            _acceptance_not_offered(
                OWN_SCAN_REASON_CODE,
                own_scan_text,
                REPEAT_PAIR_NEXT_ACTION,
                **extra,
            ),
            "acceptance_refused",
        )
    # F1: the existing slot order, read before asking the authority, so a Run that waits for an earlier
    # pair is reported as waiting (with the pair it waits for), not as an exception "refused".
    wait = acceptance_slot_wait(
        pair_recovery._run_number(run_id), _expected_acceptance_slot(registry), _staged_run_numbers(registry)
    )
    if wait is not None:
        return (
            _acceptance_not_offered(
                wait["reason_code"],
                wait["reason"],
                wait["next_action"],
                waiting_for_run=wait["waiting_for_run"],
                waiting_for_pair=wait["waiting_for_pair"],
            ),
            QC_PASSED_WAITING_STATUS,
        )
    outcome = auto_accept_main_run(
        progression=progression,
        base_dir=base_dir,
        attempt={
            "run_id": run_id,
            "attempt_id": attempt_id,
            "status": "QC_PASSED",
            "qc_publication_ref": str(qc_path),
        },
    )
    if outcome.get("status") != "accepted":
        true_state = (
            _acceptance_state_after_error(
                registry, run_id, attempt_id=attempt_id, pair_generation=pair_generation
            )
            if outcome.get("reason_code") == "auto_accept_refused"
            else None
        )
        if true_state is not None:
            return _post_stage_error_outcome(run_id, true_state, outcome)
        return (
            _acceptance_not_offered(
                str(outcome.get("reason_code") or outcome.get("status")),
                str(outcome.get("reason") or ""),
                str(outcome.get("next_action") or "operator_review_required"),
                stop_status=outcome.get("status"),
                exception_type=outcome.get("exception_type"),
            ),
            "acceptance_refused",
        )
    accepted_count = int(outcome.get("accepted_count") or 0)
    staged = outcome.get("pair_acceptance_state") == "pending_partner"
    result = {
        "offered": True,
        "mode": ACCEPTANCE_MODE,
        "accepted_count": accepted_count,
        "pair_staged_awaiting_partner": staged,
        "auto_accept": outcome.get("auto_accept"),
    }
    if staged:
        result.update(_partner_wait_text(run_id))
    return result, "accepted_pending_partner" if staged else "accepted"


def _partner_wait_text(run_id: str) -> dict:
    number = pair_recovery._run_number(run_id)
    partner = f"Run {number + 1}" if number is not None else "its partner"
    return {
        "reason_code": "qc_passed_waiting_for_pair_partner",
        "reason": f"QC passed. This Run is waiting for its pair partner, {partner}; both are accepted together.",
        "next_action": "import_pair_partner",
    }


def _acceptance_state_after_error(
    registry: Any, run_id: str, *, attempt_id: Optional[str], pair_generation: Any
) -> Optional[str]:
    """Ruling Q12: after the authority raised, read what it actually recorded for THIS attempt:
    ``accepted``, ``pending_partner`` (staged) or ``None`` (nothing recorded: a real refusal).

    Review S1: an entry counts only when its run id, attempt id AND pair generation are this attempt's,
    so a refused attempt is never reported with another attempt's state. No attempt id: ``None``."""

    if not attempt_id:
        return None
    try:
        index = registry.provenance.accepted_index()
    except Exception:  # noqa: BLE001 - unreadable: report the refusal as it came
        return None

    def mine(entry: Any) -> bool:
        if not isinstance(entry, dict) or entry.get("run_id") != run_id:
            return False
        if str(entry.get("attempt_id") or "") != str(attempt_id):
            return False
        try:
            return int(entry.get("pair_generation")) == int(pair_generation)
        except (TypeError, ValueError):
            return False

    if mine((index.get("accepted") or {}).get(run_id)):
        return "accepted"
    if any(mine(entry) for entry in (index.get("pending_pair_acceptance") or {}).values()):
        return "pending_partner"
    return None


def _post_stage_error_outcome(run_id: str, true_state: str, outcome: dict) -> tuple[dict, str]:
    error = {
        "exception_type": outcome.get("exception_type"),
        "text": str(outcome.get("reason") or ""),
    }
    result = {
        "offered": True,
        "mode": ACCEPTANCE_MODE,
        "pair_staged_awaiting_partner": true_state == "pending_partner",
        "post_stage_error": error,
    }
    if true_state == "pending_partner":
        result.update(_partner_wait_text(run_id))
        result["reason_code"] = QC_PASSED_WAITING_FOR_PARTNER_AFTER_ERROR
        result["reason"] += " (A software error was reported after the Run was staged; it is saved with this result.)"
        return result, "accepted_pending_partner"
    result.update(
        reason_code="accepted_with_error_after",
        reason="QC passed and the Run is accepted. A software error was reported afterwards; it is saved with this result.",
        next_action="none",
    )
    return result, "accepted"


__all__ = [
    "MorningAfterError",
    "set_aside_next_step",
    "set_aside_pair_context",
    "SCHEMA_VERSION",
    "campaign_run_states",
    "import_and_check_card",
    "read_qc_view",
    "report_sd_file_unusable",
    "run_state_for_attempt",
]
