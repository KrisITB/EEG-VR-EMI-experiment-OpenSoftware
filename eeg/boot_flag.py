"""A server start option read ONCE, from one environment variable (pm224).

Shared mechanics for :mod:`eeg.tv_mode` and :mod:`eeg.allow_freeze`; each of those
modules is the ONLY place its own variable is read. The start scripts (``start.sh``,
``start.ps1``) set the variable to ``1`` when the option is given and to ``0`` when it
is not, so an inherited environment cannot switch it on.

* On only for the exact value ``1``; anything else (unset, ``0``, ``true``, ``yes``) is off.
* Read once: the first :meth:`BootFlag.enabled` (or :meth:`BootFlag.boot`, which
  ``main.py`` calls at import) fixes the value for the life of the process.
* Tests change the value only through :meth:`BootFlag.override_for_tests`, a context
  manager that restores the previous value. Nothing else sets it at runtime.

Neither option changes a tracked file or the study configuration.
"""

from __future__ import annotations

import contextlib
import os
import threading
from typing import Iterator, Mapping


class BootFlag:
    def __init__(self, env_name: str, option: str) -> None:
        self.env_name = env_name
        self.option = option
        self._lock = threading.Lock()
        self._value: bool | None = None

    @staticmethod
    def parse(value: str | None) -> bool:
        """On only for the exact string ``1``."""

        return value == "1"

    def boot(self, environ: Mapping[str, str] | None = None) -> bool:
        """Read the variable once for this process (``main.py`` calls this at import).
        A later call returns the value read first."""

        env = os.environ if environ is None else environ
        with self._lock:
            if self._value is None:
                self._value = self.parse(env.get(self.env_name))
            return self._value

    def enabled(self) -> bool:
        """The boot value (read now, once, if nothing booted it yet)."""

        value = self._value
        return value if value is not None else self.boot()

    @contextlib.contextmanager
    def override_for_tests(self, value: bool) -> Iterator[None]:
        """TEST-ONLY: run a block with the option set to ``value``; restored afterwards."""

        with self._lock:
            previous = self._value
            self._value = bool(value)
        try:
            yield
        finally:
            with self._lock:
                self._value = previous
