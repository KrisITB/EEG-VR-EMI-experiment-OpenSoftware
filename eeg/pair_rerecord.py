"""Shared pair re-record component (-(4)).

Campaign-agnostic building blocks for "this Run's SD file is missing or unusable, re-record the pair":

* ``AttemptLedger`` -- a durable record of every re-record of a pair, with count and reason. Keyed by
  ``scope`` (``"main"``, ``"technical_validation"``) so both campaigns can use one component.
* ``AnalysisStartGuard`` -- the immutable "the first statistical analysis run exists" record. After it
  exists no re-record is allowed; analysis may start only when all the planned Runs are accepted.
* ``request_rerecord`` -- the button's logic: validate the reason, refuse after analysis start, write
  content-addressed evidence, call the caller's own ``supersede`` seam, record the attempt.

There is no limit on the number of re-records, for any cause. Nothing here decides a
threshold or a QC rule; the campaign wiring supplies the ``supersede`` callable.
"""

from __future__ import annotations

import hashlib
import json
import os
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Optional

LEDGER_SCHEMA = "pair_attempt_ledger.v1"
GUARD_SCHEMA = "analysis_started.v1"
EVIDENCE_SCHEMA = "pair_rerecord_evidence.v1"
ANALYSIS_STARTED_FILENAME = "analysis_started.json"
PAIR_ATTEMPTS_FILENAME = "pair_attempts.json"
SD_FILE_UNUSABLE_REASON = "sd_file_unusable"
MAIN_SCOPE = "main"
TECHNICAL_VALIDATION_SCOPE = "technical_validation"
# Technical validation only: the operator re-records a pair on purpose to test the re-record flow.
DECLARED_TEST_REASON = "declared_test"
#: PM pm162: there is no default required count. Main passes its planned Run count (the count the
#: first Main booking recorded, :func:`main_analysis_gate`); a technical-validation campaign passes
#: its own planned count (``eeg.tv_rerecord.analysis_gate``).

# Operator-visible reasons for the SD button. Codes are names only; the free-text reason is always kept.
SD_REASON_CODES = frozenset(
    {
        "sd_file_missing",
        "sd_file_unreadable",
        "sd_file_unidentified",
        "sd_file_full",
        "sd_markers_over_cap",
        "sd_other",
    }
)

# Technical validation only: an operator-declared test of the re-record flow.
# Main never accepts it. Its record and report text is fixed.
DECLARED_TEST_REASON_CODE = "declared_test_of_rerecord_flow"
DECLARED_TEST_REASON_TEXT = "Declared test of the re-record flow; not an objective failure."
TV_ONLY_REASON_CODES = frozenset({DECLARED_TEST_REASON_CODE})

# the operator interruption rule for a reversal pair: an interruption of a pair's
# FIRST Run re-runs only that Run; any interruption from the end of the first Run to the end of the second Run
# (operator Stop, automatic stop, backend restart, or any pause, by the operator or automatic) re-runs the WHOLE
# pair, and the first Run is kept as a superseded attempt with the reason recorded. Main and technical validation
# alike. Recorded by the system only: deliberately NOT in ``SD_REASON_CODES`` or ``allowed_reason_codes``, so
# neither card-file button accepts or offers it. Separate from the card-file re-record above.
PAIR_INTERRUPTED_REASON = "pair_interrupted_restart"
PAIR_INTERRUPTED_TEXT = (
    "The pair was interrupted between the end of its first Run and the end of its second Run, so both Runs "
    "are recorded again; the first Run is kept as a superseded attempt."
)
SYSTEM_OPERATOR = "system (automatic)"
PAIR_RESTART_EVIDENCE_DIRNAME = "pair_restart_evidence"
SD_EVIDENCE_DIRNAME = "sd_rerecord_evidence"
PAIR_RESTART_EVIDENCE_SCHEMA = "pair_restart_evidence.v1"


def allowed_reason_codes(scope: str) -> frozenset:
    """The reason codes the button offers for a campaign scope (Main's set never includes the declared test)."""

    if scope == TECHNICAL_VALIDATION_SCOPE:
        return SD_REASON_CODES | TV_ONLY_REASON_CODES
    return SD_REASON_CODES


_LOCK = threading.RLock()


class RerecordError(RuntimeError):
    def __init__(self, message: str, *, reason_code: str, status_code: int = 409) -> None:
        super().__init__(message)
        self.reason_code = reason_code
        self.status_code = status_code


class AnalysisStartedError(RerecordError):
    def __init__(self) -> None:
        super().__init__(
            "The statistical analysis has already started, so no pair can be re-recorded any more.",
            reason_code="analysis_already_started",
        )


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _atomic_write(path: Path, value: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(value, indent=2, sort_keys=True), encoding="utf-8")
    os.replace(tmp, path)


class AnalysisStartGuard:
    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)

    def started(self) -> bool:
        return self.path.is_file()

    def record(self) -> Optional[dict]:
        if not self.started():
            return None
        return json.loads(self.path.read_text(encoding="utf-8"))

    def assert_rerecord_allowed(self) -> None:
        if self.started():
            raise AnalysisStartedError()

    def assert_may_start(self, *, accepted_count: int, required: int) -> None:
        """``required`` is the planned Run count (Main: the recorded Main planned count)."""

        if int(accepted_count) != int(required):
            raise RerecordError(
                f"The analysis cannot start: planned {int(required)}, {int(accepted_count)} accepted; "
                "the analysis needs all planned Runs accepted.",
                reason_code="not_all_runs_accepted",
            )

    def mark_started(self, analysis_id: str) -> dict:
        """Write the record at the first statistical analysis run. Immutable: the first write wins."""

        with _LOCK:
            existing = self.record()
            if existing is not None:
                return existing
            value = {"schema_version": GUARD_SCHEMA, "analysis_id": str(analysis_id), "started_at": _now()}
            _atomic_write(self.path, value)
            return value


def main_analysis_gate(data_root: str | Path, dataset_manifest: dict) -> AnalysisStartGuard:
    """The Main analysis-start gate (PM pm162): refuse unless the dataset's planned Run count is
    the one the study state recorded at the first Main booking and all those planned Runs are
    accepted; return the guard to mark at the first statistical analysis run.

    Reads only durable records: the study state (via ``eeg.run_count.main_planned_run_count``),
    the dataset manifest's ``run_count`` and the accepted-attempt index. Raises ``RerecordError``.
    """

    from eeg.research_provenance import ResearchProvenanceStore  # lazy: it imports this module
    from eeg.run_count import main_planned_run_count, run_count_of

    try:
        planned = main_planned_run_count(data_root)
    except Exception as exc:  # noqa: BLE001 -- refused by code, never raised raw
        raise RerecordError(
            f"The Main planned Run count cannot be read from the study state ({exc}).",
            reason_code=getattr(exc, "code", None) or "main_planned_run_count_unavailable",
        ) from exc
    try:
        recorded_in_dataset = run_count_of(dataset_manifest)
    except ValueError as exc:
        raise RerecordError(str(exc), reason_code="scientific_scope_invalid") from exc
    if recorded_in_dataset != planned:
        raise RerecordError(
            f"The analysis cannot start: the dataset records {recorded_in_dataset} planned Runs, but the "
            f"study state recorded {planned} at the first Main booking.",
            reason_code="main_planned_run_count_mismatch",
        )
    guard = AnalysisStartGuard(Path(data_root) / "experiment1" / MAIN_SCOPE / ANALYSIS_STARTED_FILENAME)
    guard.assert_may_start(accepted_count=ResearchProvenanceStore(data_root).accepted_run_count(), required=planned)
    return guard


class AttemptLedger:
    """Durable per-pair record of every re-record: generation, reason, operator, evidence."""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)

    def _read(self) -> dict:
        if not self.path.is_file():
            return {"schema_version": LEDGER_SCHEMA, "rows": []}
        value = json.loads(self.path.read_text(encoding="utf-8"))
        if value.get("schema_version") != LEDGER_SCHEMA:
            raise RerecordError("Pair attempt ledger has an unsupported schema.", reason_code="ledger_unreadable")
        return value

    def record_attempt(self, row: dict) -> dict:
        with _LOCK:
            data = self._read()
            for existing in data["rows"]:
                if (existing["scope"], existing["pair_id"], existing["generation"]) == (
                    row["scope"], row["pair_id"], row["generation"]
                ):
                    if existing.get("redo_when") == "recovered" and row.get("redo_when") != "recovered":
                        # A status read rebuilt this row after a crash window; the press's own write is the
                        # authoritative one (it carries the real redo label), so it replaces the back-fill.
                        data["rows"][data["rows"].index(existing)] = row
                        _atomic_write(self.path, data)
                        return row
                    return existing  # idempotent: one record per failed generation
            data["rows"].append(row)
            _atomic_write(self.path, data)
            return row

    def attempts(self, scope: str, pair_id: str) -> list[dict]:
        rows = [r for r in self._read()["rows"] if r["scope"] == scope and r["pair_id"] == pair_id]
        return sorted(rows, key=lambda r: r["generation"])

    def count(self, scope: str, pair_id: str) -> int:
        return len(self.attempts(scope, pair_id))

    def all_rows(self, scope: Optional[str] = None) -> list[dict]:
        rows = self._read()["rows"]
        return [r for r in rows if scope is None or r["scope"] == scope]


def request_rerecord(
    *,
    scope: str,
    ledger: AttemptLedger,
    guard: AnalysisStartGuard,
    evidence_dir: str | Path,
    supersede: Callable[[str, str], Any],
    pair_id: str,
    generation: int,
    attempt_key: str,
    run_id: str,
    reason_code: str,
    reason_text: str,
    operator: str,
    in_sitting: bool,
    observed: Optional[dict] = None,
    auto_filled: bool = False,
    precheck: Optional[Callable[[], None]] = None,
    supersede_refusals: tuple = (),
) -> dict:
    """Re-record a pair because a Run's SD file is missing or unusable.

    ``supersede(evidence_ref, evidence_digest)`` is the campaign's own supersession seam.

    A refused press writes nothing: ``precheck()`` (the campaign's own refusals, raising) runs before the
    evidence file is written. If ``supersede`` then raises one of ``supersede_refusals`` -- exception types
    the caller guarantees mean "refused, nothing changed" -- the evidence file THIS call created is removed
    (never a file that already existed). Any other exception keeps the file: the supersession may have
    committed and cite it.
    """

    if reason_code not in allowed_reason_codes(scope):
        raise RerecordError("The reason code is not one the button offers.", reason_code="unknown_reason_code", status_code=422)
    reason = str(reason_text or "").strip()
    if reason_code == DECLARED_TEST_REASON_CODE:
        if reason and reason != DECLARED_TEST_REASON_TEXT:  # the page's own placeholder is not a note
            observed = {**(observed or {}), "operator_note": reason}
        reason = DECLARED_TEST_REASON_TEXT  # fixed record/report text; no free text needed
    if not reason:
        raise RerecordError("A reason is required.", reason_code="reason_required", status_code=422)
    if not str(operator or "").strip():
        raise RerecordError("An operator identity is required.", reason_code="operator_required", status_code=422)
    guard.assert_rerecord_allowed()
    if precheck is not None:
        precheck()

    evidence = {
        "schema_version": EVIDENCE_SCHEMA,
        "scope": scope,
        "pair_id": pair_id,
        "generation": int(generation),
        "attempt_key": attempt_key,
        "run_id": run_id,
        "reason_code": reason_code,
        "reason_text": reason,
        "operator": operator,
        "observed": observed or {},
        "recorded_at": _now(),
    }
    if auto_filled:
        evidence["auto_filled"] = True  # the system supplied the reason; absent for an operator-chosen one
    body = json.dumps(evidence, indent=2, sort_keys=True).encode("utf-8")
    digest = hashlib.sha256(body).hexdigest()
    ref = f"sd_rerecord_{digest[:16]}.json"
    directory = Path(evidence_dir)
    directory.mkdir(parents=True, exist_ok=True)
    target = directory / ref
    created = not target.exists()
    target.write_bytes(body)

    try:
        finality = supersede(ref, f"sha256:{digest}")
    except BaseException as exc:
        if created and supersede_refusals and isinstance(exc, tuple(supersede_refusals)):
            # Refused, nothing changed: nothing cites this file, and this call wrote it.
            try:
                target.unlink()
            except OSError:
                pass
        raise
    redo_when = "immediately" if in_sitting else "at_next_sitting"
    row = ledger.record_attempt(
        {
            "scope": scope,
            "pair_id": pair_id,
            "generation": int(generation),
            "attempt_key": attempt_key,
            "run_id": run_id,
            "reason_code": reason_code,
            "reason_text": reason,
            "operator": operator,
            "redo_when": redo_when,
            "evidence_ref": ref,
            "evidence_digest": f"sha256:{digest}",
            "recorded_at": evidence["recorded_at"],
            **({"auto_filled": True} if auto_filled else {}),
        }
    )
    return {
        "performed": True,
        "scope": scope,
        "pair_id": pair_id,
        "superseded_generation": int(generation),
        "redo_when": redo_when,
        "attempt": row,
        "attempts_so_far": ledger.count(scope, pair_id),
        "final_technical_invalidity": finality,
    }


class PairRestartRecordIncompleteError(RuntimeError):
    """The pair was superseded (the restart has taken effect) but its ledger row could not be written.

    ``backfill_ledger`` rebuilds the row from the content-addressed evidence the supersession cites; the Main
    registry runs it before the next restart."""

    reason_code = "pair_restart_record_incomplete"


def record_pair_restart(
    *,
    scope: str,
    ledger: AttemptLedger,
    guard: AnalysisStartGuard,
    evidence_dir: str | Path,
    supersede: Callable[[str, str], Any],
    pair_id: str,
    generation: int,
    attempt_key: str,
    run_id: str,
    observed: Optional[dict] = None,
) -> dict:
    """Record that a pair was interrupted after its first Run ended and supersede it (system-recorded).

    No operator and no free text: the reason is fixed (``PAIR_INTERRUPTED_REASON``) and what interrupted
    the pair is kept in ``observed``. Refused (``AnalysisStartedError``) once the analysis has started, like
    every supersession. ``supersede(evidence_ref, evidence_digest)`` is the campaign's own seam; ``attempt_key``
    and ``run_id`` name the FIRST Run's attempt, which is the one kept as superseded.
    """

    guard.assert_rerecord_allowed()
    evidence = {
        "schema_version": PAIR_RESTART_EVIDENCE_SCHEMA,
        "scope": scope,
        "pair_id": pair_id,
        "generation": int(generation),
        "attempt_key": attempt_key,
        "run_id": run_id,
        "reason_code": PAIR_INTERRUPTED_REASON,
        "reason_text": PAIR_INTERRUPTED_TEXT,
        "operator": SYSTEM_OPERATOR,
        "observed": observed or {},
        "recorded_at": _now(),
    }
    body = json.dumps(evidence, indent=2, sort_keys=True).encode("utf-8")
    digest = hashlib.sha256(body).hexdigest()
    ref = f"pair_restart_{digest[:16]}.json"
    directory = Path(evidence_dir)
    directory.mkdir(parents=True, exist_ok=True)
    (directory / ref).write_bytes(body)
    finality = supersede(ref, f"sha256:{digest}")
    try:
        row = ledger.record_attempt(
            {
                "scope": scope, "pair_id": pair_id, "generation": int(generation), "attempt_key": attempt_key,
                "run_id": run_id, "reason_code": PAIR_INTERRUPTED_REASON, "reason_text": PAIR_INTERRUPTED_TEXT,
                "operator": SYSTEM_OPERATOR, "redo_when": "immediately", "evidence_ref": ref,
                "evidence_digest": f"sha256:{digest}", "recorded_at": evidence["recorded_at"],
            }
        )
    except Exception as exc:  # noqa: BLE001 -- the supersession has committed; only its ledger row is missing
        raise PairRestartRecordIncompleteError(f"{type(exc).__name__}: {exc}") from exc
    return {
        "performed": True, "scope": scope, "pair_id": pair_id, "superseded_generation": int(generation),
        "attempt": row, "final_technical_invalidity": finality,
    }


#: Plain-English labels for the report ("Kind of failure"). The machine code stays in the data and records;
#: only the DISPLAY uses these. Public so every report (Main, technical validation, pair_attempts.md) agrees.
REASON_LABELS = {
    "qc_failed": "Quality check failed",
    "boundary_contact_scan_failed": "Contact scan failed",
    "stream_loss_detected": "Live stream lost",
    "required_technical_evidence_irrecoverable": "Required evidence could not be recovered",
    "frozen_preregistration_technical_rejection": "Rejected by a frozen technical criterion",
    SD_FILE_UNUSABLE_REASON: "SD file missing or unusable",
    PAIR_INTERRUPTED_REASON: "Pair interrupted after its first Run; both Runs recorded again",
    "sd_file_missing": "SD file missing",
    "sd_file_unreadable": "SD file cannot be read",
    "sd_file_unidentified": "SD file cannot be tied to its Run",
    "sd_file_full": "SD file is full",
    "sd_markers_over_cap": "Too many markers lost",
    "sd_other": "SD file problem (other)",
    DECLARED_TEST_REASON: "Declared test of the re-record flow",
    DECLARED_TEST_REASON_CODE: "Declared test of the re-record flow",
}

#: The footnote under the report table (shared). A re-record is NOT always an objective measurement.
REPORT_NOTE = (
    "Each row is one attempt of a reversal pair that was recorded again; the pair is recorded in new "
    "recording rounds until it is accepted. A re-record is triggered by a failed quality check, a failed "
    "contact scan, a lost stream, an SD file that is missing or unusable, or an interruption between the end of "
    "a pair's first Run and the end of its second Run (the system records that one itself). In technical validation, a "
    "re-record may also be a declared test of the re-record flow; such rows say so. There is no limit on "
    "re-records. The attempt that followed the last row for a pair is the one kept for analysis (it is in the "
    "\"Accepted Run and reversal-pair ledger\" table); the attempts listed here were superseded: set aside "
    "and kept, never deleted."
)

#: Reason classes recorded by the system itself rather than typed by a person.
_AUTOMATIC_CLASSES = frozenset(
    {"qc_failed", "boundary_contact_scan_failed", "stream_loss_detected",
     "required_technical_evidence_irrecoverable", "frozen_preregistration_technical_rejection",
     PAIR_INTERRUPTED_REASON}
)


def reason_label(code: Optional[str]) -> str:
    """Plain label for a reason code or class; never a raw code (unknown codes are spelled out in words)."""

    text = str(code or "").strip()
    if text in REASON_LABELS:
        return REASON_LABELS[text]
    return (text.replace("_", " ").strip().capitalize() or "Reason not recorded")


def row_kind(row: dict) -> str:
    """The most specific plain label for a row: the operator's SD reason when there is one, else the class."""

    code = row.get("reason_code")
    if row.get("reason_class") in (SD_FILE_UNUSABLE_REASON, None) and code in REASON_LABELS:
        return REASON_LABELS[code]
    return reason_label(row.get("reason_class") or code)


def display_pair(pair_id: Optional[str]) -> str:
    """Pair name only (a technical-validation key ``<campaign>/<pair>`` shows just the pair)."""

    return str(pair_id or "").split("/")[-1]


def display_operator(row: dict) -> str:
    if row.get("operator"):
        return str(row["operator"])
    return "automatic check" if row.get("reason_class") in _AUTOMATIC_CLASSES else "not recorded"


def display_time(value: Optional[str]) -> str:
    """``2026-11-05T01:00:00+00:00`` -> `` 01:00 UTC`` (anything else is shown as it is)."""

    text = str(value or "")
    try:
        moment = datetime.fromisoformat(text)
    except ValueError:
        return text
    if moment.tzinfo is not None:
        moment = moment.astimezone(timezone.utc)
    return moment.strftime("%Y-%m-%d %H:%M UTC")


def report_rows(rows: list[dict]) -> list[list]:
    """Display rows for the report table, ordered by pair then recording round:
    pair, recording round that failed, failed attempt, kind of failure, reason, who, when (UTC), and how many
    times this pair was recorded again."""

    ordered = sorted(rows, key=lambda r: (str(r.get("pair_id")), int(r.get("generation") or 0)))
    counts: dict = {}
    for r in ordered:
        counts[r.get("pair_id")] = counts.get(r.get("pair_id"), 0) + 1
    return [
        [display_pair(r.get("pair_id")), r.get("generation"), r.get("attempt_key") or "", row_kind(r),
         r.get("reason_text") or "", display_operator(r), display_time(r.get("recorded_at")),
         counts[r.get("pair_id")]]
        for r in ordered
    ]


REPORT_COLUMNS = [
    "Pair", "Recording round that failed", "Failed attempt", "Kind of failure", "Reason", "Who",
    "Recorded (UTC)", "Re-records of this pair",
]


def _markdown_table(rows: list[dict]) -> str:
    lines = ["| " + " | ".join(REPORT_COLUMNS) + " |", "|" + "---|" * len(REPORT_COLUMNS)]
    for cells in report_rows(rows):
        lines.append("| " + " | ".join(str(c) for c in cells) + " |")
    return "\n".join(lines) + "\n"


def report_markdown(ledger: AttemptLedger, scope: str) -> str:
    """Every re-record of every pair with its failure reason, for the report (plain labels)."""

    rows = ledger.all_rows(scope)
    if not rows:
        return "No pair was re-recorded.\n"
    return _markdown_table(rows) + "\n" + REPORT_NOTE + "\n"


# ---------------------------------------------------------------- the full history of a pair (W5)

#: Plain wording for a re-record whose reason is not typed by a person (QC, boundary scan, stream loss ...).
REASON_CLASS_TEXT = {
    "qc_failed": "The Run failed an operational quality check.",
    "boundary_contact_scan_failed": "The contact scan after the Run failed.",
    "stream_loss_detected": "The live stream was lost during a Run.",
    "required_technical_evidence_irrecoverable": "Required technical evidence could not be recovered.",
    "frozen_preregistration_technical_rejection": "The Run was rejected by a frozen technical criterion.",
    SD_FILE_UNUSABLE_REASON: "The Run's SD file was missing or unusable.",
    PAIR_INTERRUPTED_REASON: PAIR_INTERRUPTED_TEXT,
    DECLARED_TEST_REASON: DECLARED_TEST_REASON_TEXT,
    DECLARED_TEST_REASON_CODE: DECLARED_TEST_REASON_TEXT,
}


#: Where the content-addressed evidence of each evidence-backed reason class lives (under the Main root).
_EVIDENCE_DIRNAMES = {
    SD_FILE_UNUSABLE_REASON: SD_EVIDENCE_DIRNAME,
    PAIR_INTERRUPTED_REASON: PAIR_RESTART_EVIDENCE_DIRNAME,
}


def _read_json(path: Path) -> Optional[dict]:
    try:
        value = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return value if isinstance(value, dict) else None


def _qc_reason(main_root: Path, ref: str) -> str:
    qc = _read_json(Path(main_root) / ref) if ref else None
    if not qc:
        return ""
    reasons = [str(item) for item in (qc.get("errors") or qc.get("exclusion_reasons") or [])][:3]
    return "; ".join(reasons)


def attempts_from_pair_states(
    pair_states: dict, *, main_root: str | Path, ledger_rows: Optional[list] = None, scope: str = "main"
) -> list[dict]:
    """Every superseded generation of every pair, for ANY reason class, with the reason it failed.

    Built from the durable finality records (``pair_states``) so a re-record is never missing because a
    ledger write was lost; the operator's own wording (SD button) is joined from the ledger or, if the
    ledger row is missing, from the content-addressed evidence the finality cites (digest checked).
    """

    main_root = Path(main_root)
    ledger_rows = ledger_rows or []
    rows: list[dict] = []
    for pair_id, state in sorted((pair_states or {}).items()):
        generations = (state or {}).get("generations") or {}
        for generation_key in sorted(generations, key=lambda value: int(value)):
            generation = generations[generation_key]
            if generation.get("state") != "superseded":
                continue
            finality = generation.get("final_technical_invalidity") or {}
            reason_class = str(finality.get("reason_class") or "unknown")
            number = int(generation_key)
            ledger_row = next(
                (r for r in ledger_rows if r.get("scope") == scope and r.get("pair_id") == pair_id
                 and int(r.get("generation")) == number),
                None,
            )
            row = {
                "scope": scope,
                "pair_id": pair_id,
                "generation": number,
                "attempt_key": finality.get("affected_attempt_key"),
                "run_id": None,
                "reason_class": reason_class,
                "reason_code": reason_class,
                "reason_text": "",
                "operator": "",
                "redo_when": None,
                "recorded_at": finality.get("committed_at"),
                "evidence_ref": finality.get("technical_evidence_ref"),
                "evidence_digest": finality.get("technical_evidence_digest"),
                "source": "finality",
            }
            if ledger_row is not None:
                row.update(
                    {k: ledger_row.get(k) for k in ("run_id", "reason_code", "reason_text", "operator", "redo_when")},
                    source="ledger",
                )
            elif reason_class in _EVIDENCE_DIRNAMES:
                path = main_root / _EVIDENCE_DIRNAMES[reason_class] / Path(str(row["evidence_ref"] or "")).name
                try:
                    body = path.read_bytes()
                except OSError:
                    body = b""
                evidence = None
                if body and f"sha256:{hashlib.sha256(body).hexdigest()}" == row["evidence_digest"]:
                    try:
                        evidence = json.loads(body.decode("utf-8"))
                    except ValueError:
                        evidence = None
                if evidence:
                    row.update(
                        run_id=evidence.get("run_id"), reason_code=evidence.get("reason_code"),
                        reason_text=evidence.get("reason_text"), operator=evidence.get("operator"),
                        source="evidence",
                    )
                else:
                    row["reason_text"] = "The recorded reason could not be read from its evidence file."
            if not row["reason_text"]:
                detail = _qc_reason(main_root, str(row["evidence_ref"] or "")) if reason_class == "qc_failed" else ""
                row["reason_text"] = REASON_CLASS_TEXT.get(reason_class, f"Re-recorded ({reason_class}).") + (
                    f" {detail}" if detail else ""
                )
            rows.append(row)
    return rows


def collect_pair_attempts(
    main_root: str | Path, scope: str = "main", *, pair_states: Optional[dict] = None
) -> list[dict]:
    """Every re-record, from the pair states and the ledger under ``main_root``.

    Pass ``pair_states`` from the store's validated ``accepted_index()`` where a store is at hand (the report
    does); without it the raw ``accepted_attempts.json`` is read (this module may not import the store).
    """

    main_root = Path(main_root)
    index = {"pair_states": pair_states} if pair_states is not None else (_read_json(main_root / "accepted_attempts.json") or {})
    ledger_path = main_root / PAIR_ATTEMPTS_FILENAME
    try:
        ledger_rows = AttemptLedger(ledger_path).all_rows(scope) if ledger_path.is_file() else []
    except RerecordError:
        ledger_rows = []
    return attempts_from_pair_states(
        index.get("pair_states") or {}, main_root=main_root, ledger_rows=ledger_rows, scope=scope
    )


def backfill_ledger(ledger: AttemptLedger, main_root: str | Path, scope: str = "main") -> int:
    """Write the ledger row of any SD-button re-record whose supersession committed but whose row was lost
    (a crash between the two writes). Idempotent. Returns the number of rows written."""

    written = 0
    for row in collect_pair_attempts(main_root, scope):
        if row["reason_class"] in _EVIDENCE_DIRNAMES and row["source"] == "evidence":
            ledger.record_attempt(
                {
                    "scope": scope, "pair_id": row["pair_id"], "generation": row["generation"],
                    "attempt_key": row["attempt_key"], "run_id": row["run_id"], "reason_code": row["reason_code"],
                    "reason_text": row["reason_text"], "operator": row["operator"], "redo_when": "recovered",
                    "evidence_ref": row["evidence_ref"], "evidence_digest": row["evidence_digest"],
                    "recorded_at": row["recorded_at"],
                }
            )
            written += 1
    return written


def rows_markdown(rows: list[dict]) -> str:
    if not rows:
        return "No pair was re-recorded.\n"
    return _markdown_table(rows) + "\n" + REPORT_NOTE + "\n"


__all__ = [
    "PAIR_INTERRUPTED_REASON",
    "PAIR_INTERRUPTED_TEXT",
    "PAIR_RESTART_EVIDENCE_DIRNAME",
    "SYSTEM_OPERATOR",
    "record_pair_restart",
    "PairRestartRecordIncompleteError",
    "DECLARED_TEST_REASON",
    "REASON_LABELS",
    "REPORT_COLUMNS",
    "REPORT_NOTE",
    "display_operator",
    "display_pair",
    "display_time",
    "reason_label",
    "report_rows",
    "row_kind",
    "REASON_CLASS_TEXT",
    "attempts_from_pair_states",
    "backfill_ledger",
    "collect_pair_attempts",
    "rows_markdown",
    "ANALYSIS_STARTED_FILENAME",
    "PAIR_ATTEMPTS_FILENAME",
    "SD_FILE_UNUSABLE_REASON",
    "SD_REASON_CODES",
    "DECLARED_TEST_REASON_CODE",
    "DECLARED_TEST_REASON_TEXT",
    "TV_ONLY_REASON_CODES",
    "allowed_reason_codes",
    "AnalysisStartGuard",
    "AnalysisStartedError",
    "AttemptLedger",
    "RerecordError",
    "report_markdown",
    "request_rerecord",
]
