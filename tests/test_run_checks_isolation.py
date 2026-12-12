"""Each run-check module imports only ``eeg.run_checks.contract`` and the one
existing domain module it wraps -- never another check module, the registry
or the controller (redesign B). Checked by parsing the imports, not by
importing the modules."""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

pytestmark = pytest.mark.tier1

CHECKS_DIR = Path(__file__).resolve().parents[1] / "eeg" / "run_checks" / "checks"
CONTRACT = "eeg.run_checks.contract"
MODULES = sorted(p for p in CHECKS_DIR.glob("*.py") if p.name != "__init__.py")


def _imported_modules(path: Path) -> list[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    found: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            found.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                found.append("." * node.level + (node.module or ""))
            else:
                found.append(node.module or "")
    return found


def test_there_are_check_modules():
    assert MODULES


@pytest.mark.parametrize("path", MODULES, ids=lambda p: p.stem)
def test_module_imports_only_contract_and_one_domain_module(path):
    imports = [name for name in _imported_modules(path) if name != "__future__"]

    assert not [name for name in imports if name.startswith(".")], "no relative imports"
    run_checks = [name for name in imports if name.startswith("eeg.run_checks")]
    assert set(run_checks) <= {CONTRACT}, f"{path.name} imports {run_checks}"
    domain = {name for name in imports if name.startswith(("eeg.", "vr.", "emulators."))} - {CONTRACT}
    assert len(domain) <= 1, f"{path.name} wraps more than one domain module: {sorted(domain)}"
    assert CONTRACT in imports


@pytest.mark.parametrize("path", MODULES, ids=lambda p: p.stem)
def test_module_does_not_name_a_stream_or_sd_action(path):
    source = path.read_text(encoding="utf-8")
    for action in ("stop_stream", "start_stream", "config_board", "prepare_physical", "send_stopped_cyton_command"):
        assert action not in source, f"{path.name} names {action}"


def _declares_stopped(source: str) -> bool:
    return "StreamNeed.STOPPED" in source


def test_there_is_a_stopped_check_module():
    assert [p.stem for p in MODULES if _declares_stopped(p.read_text(encoding="utf-8"))] == [
        "register_readback"
    ]


@pytest.mark.parametrize("path", MODULES, ids=lambda p: p.stem)
def test_only_a_stopped_module_touches_the_stopped_board_port(path):
    """The stopped-board port exists only inside the board's stop window, and
    only a STOPPED check is run there (redesign B, phase 2)."""

    source = path.read_text(encoding="utf-8")
    if _declares_stopped(source):
        assert "stopped_board" in source, f"{path.name} is STOPPED but never uses the port"
        assert "ctx.board." not in source, f"{path.name} is STOPPED but uses the live board port"
    else:
        assert "stopped_board" not in source, f"{path.name} is not STOPPED but names the stopped port"
