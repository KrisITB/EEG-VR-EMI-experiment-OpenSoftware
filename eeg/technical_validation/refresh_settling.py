"""Identity strings of the refresh-settling method (retired Workflow 5).

P6 (pre-freeze batch, inventory cluster 5) the empirical refresh-settling
measurement (its collector, evaluator, report writer and Diagnostics workflow)
is deleted. Main and technical-validation settling come only from the signed
headset-response-check line (Pre-run step 4, recorded by the Protocol
signature at step 5).

These three constants stay, with their strings unchanged: live code stamps them
on every Run and Main attempt (``eeg/acquisition/main_experiment.py``,
``eeg/protocol_start_service.py``, ``eeg/protocols/run_manager.py``,
``eeg/protocol_execution/scheduler.py`` and ``conductor.py``), so the recorded
settling-method identity of existing and future records does not change.
"""

from __future__ import annotations


METHOD_ID = "technical_validation_refresh_settling_method.v3"
POLICY_ID = METHOD_ID
RESULT_SCHEMA = "technical_validation_refresh_settling_result.v3"


__all__ = ["METHOD_ID", "POLICY_ID", "RESULT_SCHEMA"]
