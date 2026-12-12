"""(operator) a technical-validation campaign may continue
across a software update.

The currency rule (:func:`eeg.runtime_fingerprint.runtime_currency_matches`) is
unchanged. This module adds ONE scoped exemption on top of it, for exactly one case:
re-arming (and re-signing) a PAUSED hardware-system-test campaign. Inside that
scope, a record whose runtime fingerprint is one the paused campaign has itself run on
(its original runtime, or a later one it was carried to) is not rejected for the runtime
mismatch alone. Nothing else about the record is relaxed: its numbers, digest, device
identity, study-config binding and every other check are exactly as before, and the
record itself is never rewritten.

Outside the scope (Main, a normal new start, any read that is not the paused campaign's
re-arm) the rule is exact. The scope is a context variable, set only by
:func:`paused_campaign_carryover`; it is empty by default, so nothing carries over unless a
caller asked for it explicitly with the paused campaign's own runtimes.
"""

from __future__ import annotations

import contextvars
from contextlib import contextmanager
from typing import Any, Iterable, Iterator, Optional

from eeg.runtime_fingerprint import is_known_fingerprint, runtime_currency_matches

_CARRIED: contextvars.ContextVar[frozenset] = contextvars.ContextVar(
    "d87_paused_campaign_runtimes", default=frozenset()
)


@contextmanager
def paused_campaign_carryover(fingerprints: Optional[Iterable[Any]]) -> Iterator[frozenset]:
    """Within this block, records made on one of ``fingerprints`` (the paused
    hardware-system-test campaign's own runtimes) are current despite a runtime change.

    An empty/None ``fingerprints`` sets an empty scope (exact)."""

    accepted = frozenset(fp for fp in (fingerprints or ()) if is_known_fingerprint(fp))
    token = _CARRIED.set(accepted)
    try:
        yield accepted
    finally:
        _CARRIED.reset(token)


def set_carried_runtimes(fingerprints: Optional[Iterable[Any]]) -> None:
    """Set the scope for the CURRENT context permanently (used only inside a fresh
    copied context, e.g. the one a carried campaign's own task runs in)."""

    _CARRIED.set(frozenset(fp for fp in (fingerprints or ()) if is_known_fingerprint(fp)))


def carried_over_runtimes() -> frozenset:
    """The runtimes the current scope carries over (empty outside a scope)."""

    return _CARRIED.get()


def record_runtime_current(stored: Any, live: Any, *, extra: Optional[Iterable[Any]] = None) -> bool:
    """currency, plus the scoped exemption.

    True when the rule holds; otherwise True only when the live runtime is known, the
    stored one is known, and the stored one is one of the paused campaign's runtimes in
    the current scope (or in ``extra``, a caller-supplied set from the same source). An
    unknown live runtime or a legacy record without a fingerprint never matches."""

    if runtime_currency_matches(stored, live):
        return True
    if not is_known_fingerprint(live) or not is_known_fingerprint(stored):
        return False
    accepted = set(_CARRIED.get())
    if extra:
        accepted.update(fp for fp in extra if is_known_fingerprint(fp))
    return stored in accepted


__all__ = ["carried_over_runtimes", "set_carried_runtimes", "paused_campaign_carryover", "record_runtime_current"]
