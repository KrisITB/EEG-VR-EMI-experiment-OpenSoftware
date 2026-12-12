"""Policy v5: the Hodges-Lehmann interval and the leave-one-out diagnostic are
described as the code actually computes them.  Wording-only: no number moves.
The frozen v0.10 policy (v2) keeps the historical ids."""
from __future__ import annotations

import numpy as np
import pytest

from eeg.analysis import scientific_policy as sp
from eeg.analysis import scientific_stats
from eeg.contracts.study_state import (
    METHODOLOGY_DIGEST_V0_10,
    METHODOLOGY_FILE,
    METHODOLOGY_VERSION,
)

pytestmark = pytest.mark.tier1


def test_v7_is_current_and_v6_supersedes_v5_which_is_frozen() -> None:
    # D-149 (option C): v7 superseded v6; D-178/D-179: v8 is current and supersedes v7; v6 keeps
    # its content and digest.
    assert sp.SCIENTIFIC_ANALYSIS_POLICY_ID == sp.SCIENTIFIC_ANALYSIS_POLICY_ID_V8
    assert sp.SCIENTIFIC_ANALYSIS_POLICY_ID_V6 == "experiment1_run_level_primary_analysis.v6"
    assert sp.scientific_analysis_policy()["supersedes"] == sp.SCIENTIFIC_ANALYSIS_POLICY_ID_V7
    assert sp.scientific_analysis_policy_v7()["supersedes"] == sp.SCIENTIFIC_ANALYSIS_POLICY_ID_V6
    value = sp.scientific_analysis_policy_v6()
    assert value["analysis_policy_id"] == sp.SCIENTIFIC_ANALYSIS_POLICY_ID_V6
    assert value["supersedes"] == sp.SCIENTIFIC_ANALYSIS_POLICY_ID_V5
    assert value["schema_version"] == "experiment1_scientific_analysis_policy.v6"
    # v5 keeps its id and the digest it had before PR #480 changed the content.
    v5 = sp.scientific_analysis_policy_v5()
    assert v5["analysis_policy_id"] == sp.SCIENTIFIC_ANALYSIS_POLICY_ID_V5
    assert v5["policy_digest"] == (
        "sha256:d2fbf0d02a1ac2acf70f2edb43eb1fc577062af41ef580d07bc316bc3c224b08"
    )
    assert v5["policy_digest"] != value["policy_digest"]
    # The only content differences are the id, the supersedes link, the two D-83 ids
    # , (D-94) the exploratory mixed model's optimiser name and (D-133) the maps'
    # pointwise id and Greenhouse-Geisser estimator fields, and (D-96: B follow-on) the
    # per-epoch heatmap's contributing-Run rule, and (Q-08 re-pin) the methodology it
    # cites: v5 stays on v0.10, v6 names v1.0 by file and version, with no text
    # digest (pm154: the preregistration text never moves a policy digest).
    a = {k: v for k, v in v5.items() if k not in ("policy_digest", "analysis_policy_id", "supersedes")}
    b = {k: v for k, v in value.items() if k not in ("policy_digest", "analysis_policy_id", "supersedes")}
    diff = {k for k in a if a[k] != b[k]}
    assert diff == {
        "anova", "friedman", "lmm_sensitivity", "maps", "report_visualizations",
        "methodology_authority",
    }
    assert a["methodology_authority"]["file"] == "preregistration_experiment1_checkpoint_v0_10.md"
    assert a["methodology_authority"]["byte_digest"] == METHODOLOGY_DIGEST_V0_10
    assert b["methodology_authority"] == {
        "file": METHODOLOGY_FILE,
        "version": METHODOLOGY_VERSION,
        "status": "active_pre_freeze",
        "text_digest": "not_bound_recorded_in_freeze_record",
    }
    heatmap_keys = {
        "policy_id", "run_rule", "sd_d96_not_evaluable_epoch",
        "minimum_contributing_runs", "contributing_run_count_shown",
    }
    a_heatmap = a["report_visualizations"]["epoch_frequency_heatmap"]
    b_heatmap = b["report_visualizations"]["epoch_frequency_heatmap"]
    assert {k: v for k, v in a_heatmap.items() if k not in heatmap_keys} == {
        k: v for k, v in b_heatmap.items() if k not in heatmap_keys
    }
    assert b_heatmap["minimum_contributing_runs"] == 12
    d133_keys = {
        "pointwise_policy_id",
        "pointwise_greenhouse_geisser_estimator",
        "pointwise_corrected_p_reference",
    }
    assert {k: v for k, v in a["maps"].items() if k not in d133_keys} == {
        k: v for k, v in b["maps"].items() if k not in d133_keys
    }
    assert a["maps"]["pointwise_policy_id"] == sp.POINTWISE_POLICY_ID_V1_HISTORICAL
    assert b["maps"]["pointwise_policy_id"] == sp.POINTWISE_POLICY_ID
    assert a["lmm_sensitivity"]["optimizer"]["method"] == "lbfgs"
    assert b["lmm_sensitivity"]["optimizer"]["method"] == "bfgs"
    assert {k: v for k, v in a["lmm_sensitivity"].items() if k != "optimizer"} == {
        k: v for k, v in b["lmm_sensitivity"].items() if k != "optimizer"
    }
    assert a["anova"]["policy_id"] == sp.ANOVA_REFRESH_POLICY_ID_V1_HISTORICAL
    assert b["anova"]["policy_id"] == sp.ANOVA_REFRESH_POLICY_ID
    for key in ("anova", "friedman"):
        assert {k: v for k, v in a[key].items() if k != "policy_id"} == {
            k: v for k, v in b[key].items() if k != "policy_id"
        }


def test_v5_hodges_lehmann_is_the_classical_exact_interval() -> None:
    block = sp.scientific_analysis_policy()["hodges_lehmann"]
    assert block["policy_id"] == sp.HODGES_LEHMANN_POLICY_ID
    assert block["policy_id"] != sp.HODGES_LEHMANN_POLICY_ID_V1_HISTORICAL
    assert "inversion" not in block["interval"]
    assert block["interval"] == "classical_exact_signed_rank_walsh_order_statistic"
    assert block["n_by_basis"] == {"24_run": 24, "reversal_pair_means": 12}
    assert block["bootstrap_allowed"] is False


def test_v5_influence_omits_one_unit_on_the_primary_basis() -> None:
    block = sp.scientific_analysis_policy()["influence"]
    assert block["policy_id"] == sp.INFLUENCE_POLICY_ID
    assert block["policy_id"] != sp.INFLUENCE_POLICY_ID_V2_HISTORICAL
    assert "omissions_per_component" not in block
    assert block["omissions_per_component_per_recording"] == {
        "24_run": 24, "reversal_pair_means": 12,
    }
    assert block["retained_units_per_omission"] == {
        "24_run": 23, "reversal_pair_means": 11,
    }
    assert block["omission_unit"] == {
        "24_run": "Run", "reversal_pair_means": "reversal_pair_mean",
    }
    assert block["estimator"] == "same_run_level_one_sample_t_on_the_retained_units"
    assert block["run_exclusion_allowed"] is False


def test_ordinary_policy_projects_current_and_digest_is_self_consistent() -> None:
    from eeg.contracts.canonical_json import canonical_json_sha256

    for value in (sp.scientific_analysis_policy(), sp.ordinary_scientific_analysis_policy()):
        digest = value.pop("policy_digest")
        assert canonical_json_sha256(value) == digest
        assert value["analysis_policy_id"] == sp.SCIENTIFIC_ANALYSIS_POLICY_ID_V8  # D-178/D-179


def test_frozen_v0_10_policy_keeps_the_historical_ids() -> None:
    v2 = sp.scientific_analysis_policy_v2()
    assert v2["hodges_lehmann"]["policy_id"] == "experiment1_hodges_lehmann_exact_inversion.v1"
    assert v2["influence"]["policy_id"] == "experiment1_leave_one_run_out_run_level.v2"
    # v3 and v4 are historical records and stay as they were.
    v4 = sp.scientific_analysis_policy_v4()
    assert v4["analysis_policy_id"] == sp.SCIENTIFIC_ANALYSIS_POLICY_ID_V4
    assert v4["hodges_lehmann"]["policy_id"] == "experiment1_hodges_lehmann_exact_inversion.v1"


def test_hl_record_carries_the_new_id_and_numbers_are_the_classical_interval() -> None:
    values = np.array([0.5, 1.2, -0.3, 0.9, 1.1, 0.7, 0.2, 1.5, 0.8, 0.6, 1.0, 0.4] * 2) + np.arange(24) * 0.01
    record = scientific_stats.wilcoxon_hodges_lehmann(values)
    assert record["hodges_lehmann_policy_id"] == sp.HODGES_LEHMANN_POLICY_ID
    assert record["interval_method"] == "classical_exact_signed_rank_walsh_order_statistic"
    walsh = np.array(record["walsh_averages_db"])
    lo, hi = record["interval_indices_zero_based"]
    assert record["confidence_interval_db"] == [walsh[lo], walsh[hi]]


def test_contracts_default_literal_matches_current_policy_id() -> None:
    from eeg.analysis.contracts import AnalysisConfig  # noqa: F401  (import-cycle literal)
    import dataclasses
    from eeg.analysis import contracts

    defaults = {
        field.name: field.default
        for cls in vars(contracts).values()
        if dataclasses.is_dataclass(cls)
        for field in dataclasses.fields(cls)
        if field.name == "analysis_policy_id"
    }
    assert defaults and set(defaults.values()) == {sp.SCIENTIFIC_ANALYSIS_POLICY_ID}
