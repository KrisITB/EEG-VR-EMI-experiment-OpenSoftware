"""Lane C 4b: where the rank check's Holm verdict disagrees with the primary verdict.

Descriptive data for the report, built only from results already computed: the
saved confirmatory decisions (raw form) and the Holm-adjusted
Wilcoxon / Hodges-Lehmann family results. Both are judged at the same family
alpha. Nothing is re-derived and no decision uses it. An empty list means no
test disagrees.

D-149 (option C): both sides are keyed by TEST ID (``component@region``), eight per family, 48
in all. A family whose rank-check test ids are not exactly the confirmatory decisions' test ids
(the same set; a partial overlap counts as a mismatch) is listed in
``families_not_compared`` with the reason; it is never silently counted as "no disagreement".

D-178: the exploratory third-harmonic families issue no primary verdict, so they are not compared
and are named in ``exploratory_families_without_primary_verdict`` (32 tests compared, not 48).
"""

from __future__ import annotations

from typing import Any

from .contracts import AnalysisError
from .regions import split_test_id

RANK_CHECK_DISAGREEMENT_SCHEMA = "experiment1_rank_check_disagreement.v2"
_VERDICTS = {"reject_h0", "fail_to_reject_h0"}


def _component_and_region(test_id: str) -> tuple[str, str | None]:
    try:
        return split_test_id(test_id)
    except AnalysisError:
        return str(test_id), None


def rank_check_disagreements(confirmatory_form: dict, wilcoxon_by_family: dict) -> dict:
    families = (confirmatory_form or {}).get("families") or {}
    disagreements: list[dict[str, Any]] = []
    not_compared: list[dict[str, Any]] = []
    compared = 0
    alpha = 0.05
    exploratory: list[str] = []
    for family_id, holm in (wilcoxon_by_family or {}).items():
        if (families.get(family_id) or {}).get("analysis_role") == "exploratory":
            # D-178: an exploratory family issues no primary verdict to disagree with.
            exploratory.append(family_id)
            continue
        adjusted = (holm or {}).get("adjusted_p_values")
        decisions = (families.get(family_id) or {}).get("decisions") or {}
        if (holm or {}).get("status") != "complete" or not isinstance(adjusted, dict):
            not_compared.append({"family_id": family_id, "reason": (holm or {}).get("status", "missing")})
            continue
        # stats-review F7: compared only when the two sides hold exactly the same test ids; any
        # mismatch, even a partial one, is listed as not compared.
        if set(decisions) != set(adjusted):
            not_compared.append(
                {"family_id": family_id, "reason": "test_ids_do_not_match_confirmatory_decisions"}
            )
            continue
        alpha = float(holm.get("alpha", alpha))
        for test_id, p_adj in adjusted.items():
            primary = decisions.get(test_id)
            if primary not in _VERDICTS:
                continue
            compared += 1
            rank_verdict = "reject_h0" if float(p_adj) <= alpha else "fail_to_reject_h0"
            if rank_verdict != primary:
                component_id, region_id = _component_and_region(test_id)
                disagreements.append(
                    {
                        "family_id": family_id,
                        "test_id": test_id,
                        "component_id": component_id,
                        "region_id": region_id,
                        "recording": holm.get("recording"),
                        "primary_verdict": primary,
                        "rank_check_verdict": rank_verdict,
                        "rank_check_holm_adjusted_p": float(p_adj),
                    }
                )
    return {
        "schema_version": RANK_CHECK_DISAGREEMENT_SCHEMA,
        "alpha": alpha,
        "scientific_role": "robustness_only_no_decisions",
        "compared_test_count": compared,
        "disagreements": disagreements,
        "families_not_compared": not_compared,
        **({"exploratory_families_without_primary_verdict": exploratory} if exploratory else {}),
    }
