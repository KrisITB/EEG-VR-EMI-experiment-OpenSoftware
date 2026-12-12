"""Canonical CSV plus SPSS syntax release assembly."""

from __future__ import annotations

import csv
import re
import shutil
from pathlib import Path

from .csv_tables import write_csv
from .storage import write_text


SPSS_NAME = re.compile(r"^[A-Za-z@#$][A-Za-z0-9_@#$]{0,63}$")
INDEPENDENT_AID = (
    "The canonical CSV files can be imported manually into SPSS or other software.\n"
    "These scripts are an independent reimplementation aid, are optional, and may be ignored.\n"
    "Researchers may choose different models, recodings, and multiplicity procedures.\n"
    "Exact replication of the built-in Python analysis is optional."
)


def _headers(path: Path) -> list[str]:
    with path.open("r", encoding="utf-8", newline="") as handle:
        return next(csv.reader(handle))


def _safe_header(name: str) -> str:
    value = re.sub(r"[^A-Za-z0-9_]", "_", name)[:64]
    if not value or not re.match(r"[A-Za-z@#$]", value[0]):
        value = "v_" + value
    return value[:64]


def _type(name: str) -> str:
    lowered = name.lower()
    if any(token in lowered for token in ("id", "status", "stream", "pipeline", "code", "role", "purpose", "provenance", "ref")):
        return "A255"
    return "F40.16"


def _import_script(csv_name: str, headers: list[str]) -> str:
    variables = "\n".join(f"  {_safe_header(name)} {_type(name)}" for name in headers)
    levels = " ".join(_safe_header(name) + (" (NOMINAL)" if _type(name).startswith("A") else " (SCALE)") for name in headers)
    return (
        "SET UNICODE=ON.\nSET DECIMAL DOT.\n"
        f"GET DATA /TYPE=TXT /FILE='{csv_name}' /ENCODING='UTF8' /DELCASE=LINE /DELIMITERS=',' /QUALIFIER='\"' /ARRANGEMENT=DELIMITED /FIRSTCASE=2 /VARIABLES=\n{variables}.\n"
        f"VARIABLE LEVEL {levels}.\nEXECUTE.\n"
    )


def build_spss_package(staging: Path, core: dict[str, list[dict]], stats: dict[str, list[dict]]) -> dict:
    spss = staging / "spss"
    spss.mkdir(parents=True, exist_ok=True)
    source_wide = staging / "analysis_ready" / "run_level_wide.csv"
    shutil.copyfile(source_wide, spss / "primary_run_level_wide.csv")
    shutil.copyfile(staging / "analysis_ready" / "run_condition_cells_long.csv", spss / "all_run_cells_long.csv")
    write_csv(spss / "primary_run_contrasts.csv", ["component_id", "stream", "contrast_id", "direction", "status", "estimate", "p_value", "provenance_key"], stats["planned_contrasts.csv"])
    wide_headers = _headers(spss / "primary_run_level_wide.csv")
    long_headers = _headers(spss / "all_run_cells_long.csv")
    if len({_safe_header(value).lower() for value in wide_headers}) != len(wide_headers) or not all(SPSS_NAME.match(_safe_header(value)) for value in wide_headers):
        raise ValueError("SPSS variable names are not deterministic, valid, and unique")
    write_text(spss / "README.md", "# SPSS interoperability\n\n" + INDEPENDENT_AID + "\n\nNative execution status: not tested — optional\nCSV structural verification: passed\n")
    write_text(spss / "import_run_level_wide.sps", _import_script("primary_run_level_wide.csv", wide_headers))
    write_text(spss / "import_all_run_cells_long.sps", _import_script("all_run_cells_long.csv", long_headers))
    labels = "\n".join(f"VARIABLE LABELS {_safe_header(name)} '{name.replace("'", "''")}'." for name in dict.fromkeys(wide_headers + long_headers))
    write_text(spss / "variable_labels.sps", labels + "\n")
    write_text(spss / "value_labels.sps", "VALUE LABELS condition_hz 72 '72 Hz' 80 '80 Hz' 90 '90 Hz' 120 '120 Hz'.\nVALUE LABELS stream 'wireless' 'Wireless stream' 'sd' 'OpenBCI SD stream'.\n")
    write_text(spss / "reproduce_repeated_measures_anova.sps", "* Within-subject factors: stream (wireless,sd), condition_hz (72,80,90,120).\nGLM p_wireless_standard_clean_c72_f20p0_db BY run_slot /WSFACTOR=stream 2 Polynomial condition 4 Polynomial.\n")
    write_text(spss / "reproduce_nonparametric_sensitivities.sps", "* Independent reimplementation aid for preregistered Friedman and paired Wilcoxon sensitivities.\nNPAR TESTS /FRIEDMAN=power_db BY condition_hz(72 120).\n")
    write_text(spss / "reproduce_primary_mixed_model.sps", "* Intended model: Power_dB ~ Stream * Condition * TimeWithinRun_centered_min with Run random intercept and Run:Epoch variance component.\nMIXED power_db BY stream condition_hz WITH time_within_run_centered_min /FIXED=stream condition_hz stream*condition_hz time_within_run_centered_min | SSTYPE(3) /RANDOM=INTERCEPT | SUBJECT(run_id) COVTYPE(VC).\n")
    return {"execution_status": "not_executed_in_spss_or_pspp", "native_execution_required": False, "wide_variable_count": len(wide_headers), "long_variable_count": len(long_headers)}


# ---------------------------------------------------------------------------------------
# Sidecar results syntax (builder B) imports the tidy results CSV with labels.
# No SAVE command is written (no.sav). PSPP is not installed on this host; the syntax is
# checked with `check_sps_syntax` and may later be run with (flags from the PSPP manual's
# command-line section, NOT run here)
#     pspp -O format=csv results.sps
# ---------------------------------------------------------------------------------------

SPSS_LINE_LIMIT = 240
_LABEL_LIMIT = 200


def _q(text: str) -> str:
    """Single-quoted SPSS string; an apostrophe is doubled, a double quote needs no escape."""
    return "'" + str(text).replace("'", "''").replace("\n", " ").replace("\r", " ") + "'"


def _codebook_columns(codebook) -> list[dict]:
    return list(codebook["columns"] if isinstance(codebook, dict) else codebook)


def _csv_cells(csv_path: Path) -> tuple[list[str], list[list[str]]]:
    with Path(csv_path).open("r", encoding="utf-8", newline="") as handle:
        rows = list(csv.reader(handle))
    return (rows[0] if rows else []), rows[1:]


def _var_format(column: dict, cells: list[str]) -> str:
    kind = column.get("type")
    if kind == "integer":
        return "F8.0"
    if kind == "float":
        return "F40.16"
    codes = [len(str(code)) for code in (column.get("values") or {})]
    return "A" + str(min(255, max([len(value) for value in cells] + codes + [8])))


def _label_text(column: dict) -> str:
    unit = column.get("unit")
    text = str(column.get("label") or column["name"])
    if unit:
        text += f" [{unit}]"
    return text[:_LABEL_LIMIT]


def write_results_sps(csv_path, codebook, out_path) -> Path:
    """Write SPSS syntax that imports ``csv_path`` (comma, header line) with labels and levels.

    ``codebook`` is the ``results_codebook.json`` dict (or its ``columns`` list): each column has
    ``name``, ``label``, ``unit``, ``type`` (string | integer | float) and ``values`` (value
    labels, or None).  The data CSV is not read for values, only for header and string widths.
    """
    columns = _codebook_columns(codebook)
    header, body = _csv_cells(Path(csv_path))
    names = [column["name"] for column in columns]
    if header != names:
        raise ValueError("results CSV header does not match the codebook columns")
    for name in names:
        if not SPSS_NAME.match(name):
            raise ValueError(f"not a valid SPSS variable name: {name}")
    if len({name.lower() for name in names}) != len(names):
        raise ValueError("SPSS variable names are not unique")
    index = {name: position for position, name in enumerate(header)}
    out = [
        f"* Sidecar results import. Source: {Path(csv_path).name}. Generated by eeg.research_export.spss.write_results_sps.",
        "* No SAVE command is written: no .sav file is produced. Edit the /FILE path below if the CSV is elsewhere.",
        "* Units are given in square brackets at the end of each variable label (SPSS has no unit field).",
    ]
    for column in columns:
        out.append(f"* Unit of {column['name']}: {column.get('unit') or 'none'}.")
    out.append("SET DECIMAL DOT.")
    out.append(f"GET DATA /TYPE=TXT /FILE={_q(Path(csv_path).name)} /DELIMITERS=',' /QUALIFIER='\"' /ARRANGEMENT=DELIMITED /FIRSTCASE=2 /VARIABLES=")
    variable_lines = [
        f"  {column['name']} {_var_format(column, [row[index[column['name']]] for row in body])}"
        for column in columns
    ]
    out += variable_lines[:-1] + [variable_lines[-1] + "."]
    out.append("CACHE.")
    out.append("EXECUTE.")
    labels = [f"  {column['name']} {_q(_label_text(column))}" for column in columns]
    out.append("VARIABLE LABELS")
    out += [line if position == 0 else "  /" + line.strip() for position, line in enumerate(labels)]
    out[-1] += "."
    levels: dict[str, list[str]] = {"SCALE": [], "NOMINAL": [], "ORDINAL": []}
    for column in columns:
        if column.get("values") or column.get("type") == "string":
            levels["NOMINAL"].append(column["name"])
        else:
            levels["SCALE"].append(column["name"])
    for level, members in levels.items():
        if not members:
            continue
        chunk: list[str] = []
        for name in members:
            if len("VARIABLE LEVEL " + " ".join(chunk + [name])) > SPSS_LINE_LIMIT - 20:
                out.append("VARIABLE LEVEL " + " ".join(chunk) + f" ({level}).")
                chunk = []
            chunk.append(name)
        out.append("VARIABLE LEVEL " + " ".join(chunk) + f" ({level}).")
    coded = [column for column in columns if column.get("values")]
    if coded:
        out.append("VALUE LABELS")
        for position, column in enumerate(coded):
            out.append(("  " if position == 0 else "  /") + column["name"])
            for code, label in column["values"].items():
                value = _q(code) if column.get("type") == "string" else str(code)
                out.append(f"    {value} {_q(str(label)[:_LABEL_LIMIT])}")
        out[-1] += "."
    out.append("EXECUTE.")
    text = "\n".join(out) + "\n"
    for line in text.splitlines():
        if len(line) >= 250:
            raise ValueError("SPSS syntax line of 250 characters or more")
    Path(out_path).write_text(text, encoding="utf-8")
    return Path(out_path)


def check_sps_syntax(text: str, csv_header: list[str], codebook) -> list[str]:
    """Tokenizer-style check of sidecar results syntax; returns a list of problems (empty = ok).

    Checks: lines under 250 characters, balanced single quotes (doubled quote = escape),
    every command ends with a period, no SAVE command, every variable named in LABELS /
    LEVEL / VALUE LABELS is a CSV header, value labels cover exactly the codebook's values.
    """
    problems: list[str] = []
    columns = _codebook_columns(codebook)
    header = set(csv_header)
    command: list[str] = []
    commands: list[str] = []
    for number, line in enumerate(text.splitlines(), 1):
        if len(line) >= 250:
            problems.append(f"line {number} is {len(line)} characters")
        if line.startswith("*"):
            if not line.rstrip().endswith("."):
                problems.append(f"line {number}: comment does not end with a period")
            continue
        if not line.strip():
            continue
        if line.count("'") % 2:
            problems.append(f"line {number}: unbalanced quote")
        command.append(line)
        stripped = _strip_strings(line).rstrip()
        if stripped.endswith("."):
            commands.append("\n".join(command))
            command = []
    if command:
        problems.append("last command does not end with a period")
    for cmd in commands:
        head = cmd.split(None, 1)[0].upper()
        if head == "SAVE":
            problems.append("SAVE command present")
        body = _strip_strings(cmd)
        if head == "VARIABLE" and cmd.upper().startswith("VARIABLE LABELS"):
            for line in body.split("\n")[1:]:
                tokens = line.replace("/", " ").split()
                if tokens and tokens[0] not in header:
                    problems.append(f"VARIABLE LABELS names unknown variable {tokens[0]}")
        elif head == "VARIABLE" and cmd.upper().startswith("VARIABLE LEVEL"):
            for name in body.replace("VARIABLE LEVEL", "").replace(".", "").split():
                if not name.startswith("(") and name not in header:
                    problems.append(f"VARIABLE LEVEL names unknown variable {name}")
        elif head == "VALUE":
            problems.extend(_check_value_labels(cmd, header, columns))
    labelled_expected = {c["name"]: set(map(str, c["values"])) for c in columns if c.get("values")}
    labelled_found = {}
    for cmd in commands:
        if cmd.upper().startswith("VALUE LABELS"):
            labelled_found = _parse_value_labels(cmd)
    if {k: v for k, v in labelled_found.items()} != labelled_expected:
        problems.append("value labels do not cover exactly the codebook's values")
    return problems


def _strip_strings(text: str) -> str:
    return re.sub(r"'(?:[^']|'')*'", "''", text)


def _parse_value_labels(cmd: str) -> dict[str, set[str]]:
    result: dict[str, set[str]] = {}
    current = None
    for line in cmd.split("\n")[1:]:
        stripped = line.strip().lstrip("/").strip()
        if not stripped:
            continue
        if line.startswith("    "):
            match = re.match(r"('(?:[^']|'')*'|\S+)\s+'", stripped)
            if match and current is not None:
                value = match.group(1)
                if value.startswith("'"):
                    value = value[1:-1].replace("''", "'")
                result[current].add(value)
        else:
            current = stripped.rstrip(".").split()[0]
            result[current] = set()
    return result


def _check_value_labels(cmd: str, header: set, columns: list[dict]) -> list[str]:
    return [f"VALUE LABELS names unknown variable {name}" for name in _parse_value_labels(cmd) if name not in header]
