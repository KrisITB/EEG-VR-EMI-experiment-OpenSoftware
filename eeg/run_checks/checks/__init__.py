"""One module per run check. A module imports only ``eeg.run_checks.contract``
and the existing domain function it wraps, never another check module
(``tests/test_run_checks_isolation.py``)."""
