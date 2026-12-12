"""The freeze guard (``./start.sh --allow-freeze``; ``EEG_ALLOW_FREEZE=1``), off by default.

The human researcher's ruling (issue #588, pm224, category 1). The preregistration freeze
is one-way, so it is pressed only on a server started with ``--allow-freeze``. Without it
the press refuses and writes nothing, by every route, in every mode (Main test mode
included); the freeze preview still shows everything and lists this refusal.

This module is the ONLY place ``EEG_ALLOW_FREEZE`` is read (:mod:`eeg.boot_flag`).
"""

from __future__ import annotations

from eeg.boot_flag import BootFlag

ENV = "EEG_ALLOW_FREEZE"
OPTION = "--allow-freeze"
REASON_CODE = "freeze_not_enabled_this_session"
MESSAGE = "Start the server with --allow-freeze to freeze."

_FLAG = BootFlag(ENV, OPTION)
boot = _FLAG.boot
enabled = _FLAG.enabled
override_for_tests = _FLAG.override_for_tests
