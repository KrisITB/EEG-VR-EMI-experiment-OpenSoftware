"""slice-level dependence table, descriptive only.

Recorded decision (operator)
component, report the lag-1 autocorrelation of slices within a Run, the
intraclass correlation (the share of variation between Runs), and the
effective number of independent slices. No decision uses it; it explains why
the confirmatory tests count Runs (24), not slices (2,304).

Definitions (descriptive; recorded here so the methods text can match)

* Input: the saved per-slice whole-head target power (dB) of the deciding
  data form, per component and recording (``observations`` of the analysis
  inputs), 96 slices per Run in protocol order.
* Lag-1 autocorrelation: slices are first centred on their own Run x
  condition mean (so the refresh-rate pattern and Run level cannot create
  spurious correlation), then the Pearson correlation of consecutive slices
  within each Run is pooled over all Runs (95 pairs per Run, never across a
  Run boundary).
* ICC: one-way random-effects ICC(1) with Runs as groups, on slices centred
  on the campaign-wide condition mean: (MSB - MSW) / (MSB + (m - 1) MSW),
  m = 96. Reported as estimated (it may be slightly negative).
* Effective independent slices per Run: m (1 - r1) / (1 + r1) with r1
  clipped to [0, 1) (AR(1) approximation), never more than m.
* Effective independent slices in total: N_runs x m_eff / (1 + (m_eff - 1)
  x max(ICC, 0)) (design effect for clustering by Run).
"""

from __future__ import annotations

from collections import defaultdict

import numpy as np


SLICE_DEPENDENCE_SCHEMA = "experiment1_d80_slice_dependence.v1"


def _sequence_index(row: dict) -> int:
    if row.get("sequence_index_design_metadata") is not None:
        return int(row["sequence_index_design_metadata"])
    return int(str(row["run_epoch_id"]).rsplit(":", 1)[-1])


def _rows_by_run(rows: list[dict], stream: str) -> dict[str, list[dict]]:
    grouped: dict[str, list[dict]] = defaultdict(list)
    for row in rows:
        if row.get("stream") == stream:
            grouped[str(row["run_id"])].append(row)
    for run_rows in grouped.values():
        run_rows.sort(key=_sequence_index)
    return dict(grouped)


def _one(rows: list[dict], stream: str) -> dict:
    grouped = _rows_by_run(rows, stream)
    runs = sorted(grouped)
    if len(runs) < 2:
        return {"status": "not_evaluable", "reason_code": "fewer_than_two_runs"}
    lengths = {len(grouped[run]) for run in runs}
    if len(lengths) != 1:
        return {"status": "not_evaluable", "reason_code": "unequal_slices_per_run"}
    m = lengths.pop()
    values = np.asarray(
        [[float(row["Power_dB"]) for row in grouped[run]] for run in runs], dtype=float
    )
    conditions = np.asarray(
        [[int(row["condition_hz"]) for row in grouped[run]] for run in runs], dtype=int
    )
    if not np.isfinite(values).all():
        return {"status": "not_evaluable", "reason_code": "nonfinite_slice_power"}

    within = values.copy()
    campaign = values.copy()
    for condition in np.unique(conditions):
        mask = conditions == condition
        campaign[mask] = values[mask] - float(np.mean(values[mask]))
        for run_index in range(len(runs)):
            run_mask = mask[run_index]
            within[run_index, run_mask] = (
                values[run_index, run_mask] - float(np.mean(values[run_index, run_mask]))
            )
    lagged = within[:, :-1].reshape(-1)
    current = within[:, 1:].reshape(-1)
    if float(np.std(lagged)) == 0.0 or float(np.std(current)) == 0.0:
        r1 = None
    else:
        r1 = float(np.corrcoef(lagged, current)[0, 1])

    n_runs = len(runs)
    run_means = np.mean(campaign, axis=1)
    grand = float(np.mean(campaign))
    msb = float(m * np.sum((run_means - grand) ** 2) / (n_runs - 1))
    msw = float(np.sum((campaign - run_means[:, None]) ** 2) / (n_runs * (m - 1)))
    denominator = msb + (m - 1) * msw
    icc = float((msb - msw) / denominator) if denominator > 0 else None

    rho = 0.0 if r1 is None else min(max(r1, 0.0), 1.0 - 1e-12)
    m_eff = float(min(m, m * (1.0 - rho) / (1.0 + rho)))
    icc_plus = 0.0 if icc is None else max(icc, 0.0)
    total = float(n_runs * m_eff / (1.0 + (m_eff - 1.0) * icc_plus))
    return {
        "status": "complete",
        "n_runs": n_runs,
        "slices_per_run": m,
        "lag1_autocorrelation": r1,
        "lag1_definition": "pooled_within_run_consecutive_slices_after_run_condition_centring",
        "icc_between_runs": icc,
        "icc_definition": "one_way_icc1_runs_as_groups_after_campaign_condition_centring",
        "effective_independent_slices_per_run": m_eff,
        "effective_independent_slices_total": max(1.0, total),
        "nominal_slices_total": n_runs * m,
        "independent_units_used_by_tests": n_runs,
    }


def slice_dependence_summary(
    observations: dict[str, list[dict]],
    *,
    streams: tuple[str, ...] = ("sd", "wireless"),
    form_id: str = "raw",
) -> dict:
    components = {
        component_id: {stream: _one(rows, stream) for stream in streams}
        for component_id, rows in observations.items()
    }
    return {
        "schema_version": SLICE_DEPENDENCE_SCHEMA,
        "decision": "D-80",
        "scientific_role": "descriptive_only_no_decision_uses_it",
        "decisions_issued": False,
        "form_id": form_id,
        "components": components,
        "why_runs_not_slices": (
            "Slices within a Run share the Run's level and drift, so they are not "
            "independent; counting all slices would overstate the evidence. The "
            "effective number of independent slices shows how much information "
            "slice counting could have added; the preregistered tests count Runs."
        ),
    }


__all__ = ["SLICE_DEPENDENCE_SCHEMA", "slice_dependence_summary"]
