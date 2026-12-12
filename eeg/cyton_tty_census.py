"""Who holds the Cyton dongle's tty? (amendment to brief.)

Evidence only, never a decision. Counts the file descriptors in THIS process
whose ``/proc/self/fd`` link equals the port path, and lists other processes
whose ``/proc/<pid>/fd`` is readable and holds it. Processes whose fd table
cannot be read (other users, root daemons) are counted as unreadable rather
than guessed. Two in-process descriptors would mean a second native session on
the port (the two-readers theory of the session 13 SD close failures).

Reads ``/proc`` only: it never opens, configures or writes the device.
"""

from __future__ import annotations

import os
from pathlib import Path


def _targets(port: str) -> set[str]:
    targets = {str(port)}
    try:
        targets.add(os.path.realpath(port))
    except OSError:
        pass
    return targets


def _matching_fds(fd_dir: Path, targets: set[str]) -> list[int]:
    found: list[int] = []
    for entry in fd_dir.iterdir():
        try:
            link = os.readlink(entry)
        except OSError:
            continue  # closed between listing and reading
        if link in targets:
            try:
                found.append(int(entry.name))
            except ValueError:
                continue
    return sorted(found)


def _cmdline(pid_dir: Path) -> str:
    try:
        raw = (pid_dir / "cmdline").read_bytes()
    except OSError:
        return ""
    return raw.replace(b"\x00", b" ").decode("utf-8", "replace").strip()[:200]


def tty_holder_census(
    port: str | None,
    *,
    proc_root: str | os.PathLike = "/proc",
    self_pid: int | None = None,
) -> dict:
    """Return the holder census for ``port`` (see module docstring)."""

    result: dict = {
        "port": port,
        "method": "proc_fd_scan",
        "self_pid": None,
        "in_process_fd_count": None,
        "in_process_fds": [],
        "other_processes": [],
        "unreadable_process_count": 0,
        "error": None,
    }
    if not port:
        result["error"] = "port not known"
        return result
    root = Path(proc_root)
    pid = int(self_pid if self_pid is not None else os.getpid())
    result["self_pid"] = pid
    targets = _targets(port)
    try:
        own = _matching_fds(root / str(pid) / "fd", targets)
    except OSError as exc:
        result["error"] = f"own fd table unreadable: {type(exc).__name__}: {exc}"
        return result
    result["in_process_fds"] = own
    result["in_process_fd_count"] = len(own)
    try:
        entries = list(root.iterdir())
    except OSError as exc:
        result["error"] = f"process list unreadable: {type(exc).__name__}: {exc}"
        return result
    for pid_dir in entries:
        if not pid_dir.name.isdigit() or int(pid_dir.name) == pid:
            continue
        try:
            fds = _matching_fds(pid_dir / "fd", targets)
        except PermissionError:
            result["unreadable_process_count"] += 1
            continue
        except OSError:
            continue  # the process exited
        if fds:
            result["other_processes"].append(
                {"pid": int(pid_dir.name), "fds": fds, "cmdline": _cmdline(pid_dir)}
            )
    return result


__all__ = ["tty_holder_census"]
