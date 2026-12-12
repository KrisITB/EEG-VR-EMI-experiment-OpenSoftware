"""Current investigator-approved Experiment 1 scientific-analysis policy.

Current = v4
six confirmatory families (H1, H2a.1-.3, H2b.2-.3), the raw data
form decides, the slice-dependence table is descriptive. v3 (below) and
v2 are kept unchanged as the historical record.

part 2(a)
the confirmatory decision rule changes from "both
rails must agree" to "supported on the SD rail (250 sps, direct from the
converter) after within-family Holm correction; the wireless rail (125 sps,
Daisy-averaged) is computed and reported beside it, with its modelled
attenuation, but never gates the decision" -- the wireless rail cannot
resolve 120 Hz, so the old both-rails rule let the instrument, not the
effect, decide that component.

This module keeps the frozen v2 policy (``scientific_analysis_policy_v2``,
``SCIENTIFIC_ANALYSIS_POLICY_ID_V2``) exactly as it was for the historical
record -- (validators over approvals) still applies to config/report
gates, but a scientific-method version that already shipped is not deleted,
per CLAUDE.md §5's "legacy or orphaned code is deleted only when it is
actually orphaned" and this task's own instruction to keep v2 for the
record. ``scientific_analysis_policy`` (unversioned) and
``SCIENTIFIC_ANALYSIS_POLICY_ID`` (unversioned) now point at the current
policy, v3, matching this module's existing convention where "the
unversioned name is the current one" (``ordinary_scientific_analysis_policy``
already worked this way, projecting whatever ``scientific_analysis_policy``
currently returns).
"""

from __future__ import annotations

from copy import deepcopy

from eeg.contracts.canonical_json import canonical_json_sha256
from eeg.contracts.study_state import (
    METHODOLOGY_DIGEST_V0_10,
    METHODOLOGY_FILE,
    METHODOLOGY_FILE_V0_10,
    METHODOLOGY_VERSION,
    METHODOLOGY_VERSION_V0_10,
)
from .run_order_dependence import (
    D36_CONFIRMATORY_RAIL,
    D36_POLICY_ID,
    D36_POLICY_ID_HISTORY,
)


SCIENTIFIC_ANALYSIS_POLICY_ID_V2 = "experiment1_run_level_primary_analysis.v2"
SCIENTIFIC_ANALYSIS_POLICY_ID_V3 = "experiment1_run_level_primary_analysis.v3"
SCIENTIFIC_ANALYSIS_POLICY_ID_V4 = "experiment1_run_level_primary_analysis.v4"
SCIENTIFIC_ANALYSIS_POLICY_ID_V5 = "experiment1_run_level_primary_analysis.v5"
SCIENTIFIC_ANALYSIS_POLICY_ID_V6 = "experiment1_run_level_primary_analysis.v6"
SCIENTIFIC_ANALYSIS_POLICY_ID_V7 = "experiment1_run_level_primary_analysis.v7"
SCIENTIFIC_ANALYSIS_POLICY_ID_V8 = "experiment1_run_level_primary_analysis.v8"
# Unversioned name = the current policy (v6 = v5 plus the ANOVA/Friedman policy
# ids (commit f523d4e9) that moved the v5 digest while its id stayed; no number
# moves. Interim digest sha256:62f9c0fe...8aff = "v5 id, v6 content (f523d4e9 only)".
SCIENTIFIC_ANALYSIS_POLICY_ID = SCIENTIFIC_ANALYSIS_POLICY_ID_V8
PRIMARY_RUN_LEVEL_POLICY_ID = "experiment1_run_level_one_sample_t.v1"
PRIMARY_RESULT_STATE_POLICY_ID = "experiment1_run_level_result_states.v2"
LMM_CODING_POLICY_ID = "experiment1_lmm_treatment_72_reference.v1"
LMM_SENSITIVITY_POLICY_ID = "experiment1_nested_lmm_sensitivity.v2"
WILCOXON_POLICY_ID = "experiment1_wilcoxon_pratt_exact_dp.v1"
# HISTORICAL: frozen v0.10 id (and v3/v4): described the interval as test
# inversion, which is not what the code computes.  Kept for the v2-v4 builders.
HODGES_LEHMANN_POLICY_ID_V1_HISTORICAL = "experiment1_hodges_lehmann_exact_inversion.v1"
# Current (v5): the classical exact interval, order statistics of the Walsh averages.
HODGES_LEHMANN_POLICY_ID = "experiment1_hodges_lehmann_classical_exact.v2"
ROBUSTNESS_SCOPE_POLICY_ID = "experiment1_wilcoxon_hl_h1_h3_robustness.v2"
# HISTORICAL: the retired 2 x 4 (Stream x Condition) ANOVA of checkpoint v0.10.
# The frozen v0.10 policy (scientific_analysis_policy_v2) and the v0.10 authority
# manifest keep this id.
ANOVA_POLICY_ID_2X4_HISTORICAL = "experiment1_rm_anova_2x4.v1"
ANOVA_POLICY_ID = ANOVA_POLICY_ID_2X4_HISTORICAL  # kept name: the v0.10 (v2) policy builder
# Lane C: the live one-way (refresh rate only) per-recording ANOVA.
# v2 because the rows now switch to the 12 reversal-pair means, so the
# content differs from v1; v1 stays as the historical id.
ANOVA_REFRESH_POLICY_ID_V1_HISTORICAL = "experiment1_rm_anova_refresh_one_way.v1"
ANOVA_REFRESH_POLICY_ID = "experiment1_rm_anova_refresh_one_way.v2"
#: B follow-on: the per-epoch heatmap leaves the not-evaluable SD epoch out of
#: its Run's slot and is drawn with at least 12 of the 24 Runs (policy v6, in place).
EPOCH_FREQUENCY_HEATMAP_POLICY_ID = "experiment1_epoch_frequency_heatmap.v2"
HEATMAP_MINIMUM_CONTRIBUTING_RUNS = 12


def heatmap_minimum_contributing_runs(run_count: int) -> int:
    """The heatmap's contributing-Run minimum for a planned count: half the planned Runs
    (PM pm162, S6). 12 at the registered 24 (``HEATMAP_MINIMUM_CONTRIBUTING_RUNS``, which the
    policy keeps, so its digest does not move); the report caption already states "at least
    {pairs} Runs" for any count. A saved heatmap descriptor records the value it applied when
    the count is not 24."""

    from eeg.run_count import validate_run_count  # lazy: keeps this module's import graph as is

    return validate_run_count(run_count) // 2
# HISTORICAL: frozen v0.10 (and v3/v4) Friedman id; the frozen policy builders keep it.
FRIEDMAN_POLICY_ID_V1_HISTORICAL = "experiment1_friedman_four_condition.v1"
# Current: v2, rows may be the 12 reversal-pair means.
FRIEDMAN_POLICY_ID = "experiment1_friedman_four_condition.v2"
# HISTORICAL: frozen v0.10 id (and v3/v4): "24 omissions" on 23 retained Runs.
INFLUENCE_POLICY_ID_V2_HISTORICAL = "experiment1_leave_one_run_out_run_level.v2"
# Current (v5): one unit omitted per recording on that recording's own primary
# basis (24 Runs, or 12 reversal pairs when the primary test is on pair means).
INFLUENCE_POLICY_ID = "experiment1_leave_one_unit_out_per_recording.v3"
MAP_POLICY_ID = "experiment1_mne_rm_f_cluster_maps.v1"
# HISTORICAL: frozen v0.10 (and v2-v5) pointwise id; the frozen policy builders keep it.
POINTWISE_POLICY_ID_V1_HISTORICAL = "experiment1_pointwise_gg_bh_maps.v1"
# Current: v2: epsilon from residual covariance, corrected p checked
# against an independent covariance reference (not MNE 1.12.1's uncentred form).
POINTWISE_POLICY_ID = "experiment1_pointwise_gg_bh_maps.v2"

CONDITIONS = (72, 80, 90, 120)
STREAMS = ("sd", "wireless")
# the raw form decides. v2/v3 below keep their historical
# literal ("scipy_standard_clean") so their frozen digests do not move.
PRIMARY_PIPELINE = "raw"
PRIMARY_PIPELINE_INDEX = 0
HISTORICAL_V2_V3_PRIMARY_PIPELINE = "scipy_standard_clean"
PERMUTATION_COUNT = 10_000
PERMUTATION_SEED = 913_682_553
MNE_VERSION = "1.12.1"

ELECTRODES = (
    "Fp1", "Fp2", "F7", "F3", "Fz", "F4", "F8", "T3",
    "C3", "Cz", "C4", "T4", "P3", "P4", "O1", "O2",
)

# Frozen from MNE 1.12.1 Delaunay adjacency on the declared standard_1020
# coordinates. Runtime analysis consumes this edge list and never recomputes it.
SENSOR_EDGES = (
    ("Fp1", "Fp2"), ("Fp1", "F7"), ("Fp1", "F3"), ("Fp1", "Fz"),
    ("Fp2", "Fz"), ("Fp2", "F4"), ("Fp2", "F8"), ("F7", "F3"),
    ("F7", "T3"), ("F7", "C3"), ("F3", "Fz"), ("F3", "C3"),
    ("F3", "Cz"), ("Fz", "F4"), ("Fz", "Cz"), ("F4", "F8"),
    ("F4", "Cz"), ("F4", "C4"), ("F8", "C4"), ("F8", "T4"),
    ("T3", "C3"), ("T3", "P3"), ("T3", "O1"), ("C3", "Cz"),
    ("C3", "P3"), ("Cz", "C4"), ("Cz", "P3"), ("Cz", "P4"),
    ("C4", "T4"), ("C4", "P4"), ("T4", "P4"), ("T4", "O2"),
    ("P3", "P4"), ("P3", "O1"), ("P3", "O2"), ("P4", "O2"),
    ("O1", "O2"),
)


def scientific_analysis_policy_v2() -> dict:
    """Frozen v2 policy (pre-, "both rails must agree"), kept for the
    historical record. Never used for a live run's policy gate; use
    ``scientific_analysis_policy`` (v3, current) for that."""

    value = {
        "schema_version": "experiment1_scientific_analysis_policy.v3",
        "analysis_policy_id": SCIENTIFIC_ANALYSIS_POLICY_ID_V2,
        "status": "frozen_pre_main_experiment",
        # v2 (and v3-v5, built from it) cite v0.10 as
        # literal values, so their frozen digests do not move (pm154: there is no pin; the current text is never cited by digest).
        "methodology_authority": {
            "file": METHODOLOGY_FILE_V0_10,
            "version": METHODOLOGY_VERSION_V0_10,
            "byte_digest": METHODOLOGY_DIGEST_V0_10,
            "status": "active_pre_technical_validation_checkpoint",
        },
        "input_authority": {
            "schema_version": "run_feature_manifest.v2",
            "exact_seal_required": True,
            "complete_run_count": 24,
            "dataset_scope": "complete_24_run_set",
            "technical_validation_allowed": False,
            "historical_v1_rewritten": False,
        },
        "targeted_components": {
            "harmonics": [1, 2, 3],
            "conditions_hz": list(CONDITIONS),
            "controls": "sealed_component_control_registry_equal_weights",
            "pipeline": HISTORICAL_V2_V3_PRIMARY_PIPELINE,
        },
        "primary_run_level": {
            "policy_id": PRIMARY_RUN_LEVEL_POLICY_ID,
            "result_state_policy_id": PRIMARY_RESULT_STATE_POLICY_ID,
            "independent_unit": "Run",
            "n_runs": 24,
            "estimand": "active_Run_cell_minus_equal_weight_collision_safe_control_Run_cell",
            "pathway_test": "one_sample_t_greater",
            "degrees_of_freedom": 23,
            "alpha": 0.05,
            "confidence_interval": "ordinary_two_sided_95_percent_t_mean_effect",
            "exact_zero_variance_rule": {
                "positive_mean_p": 0.0,
                "zero_mean_p": 1.0,
                "negative_mean_p": 1.0,
                "collapsed_confidence_interval": True,
                "epsilon_or_variance_floor_allowed": False,
            },
            "joint_pathway_rule": "maximum_one_sided_pathway_p_value",
            "primary_decision_source": True,
        },
        "lmm_sensitivity": {
            "sensitivity_policy_id": LMM_SENSITIVITY_POLICY_ID,
            "policy_id": LMM_CODING_POLICY_ID,
            "formula": (
                "Power_dB ~ Stream * Condition + TimeWithinRun_centered_min "
                "+ (1 | Run) + (1 | Run:Epoch)"
            ),
            "stream_levels": list(STREAMS),
            "stream_reference": "sd",
            "condition_levels_hz": list(CONDITIONS),
            "condition_reference_hz": 72,
            "contrast_construction": (
                "named_active_design_row_minus_equal_mean_named_control_design_rows"
            ),
            "fixed_covariance": "complete",
            "contrast_reference_distribution": "standard_normal_z",
            "contrast_tail": "greater",
            "scientific_role": "epoch_level_time_adjusted_sensitivity_only",
            "may_rescue_or_invalidate_primary": False,
            "optimizer": {
                "method": "lbfgs",
                "reml": True,
                "attempts": 1,
                "fallback_allowed": False,
                "result_dependent_model_selection": False,
            },
        },
        "multiplicity": {
            "method": "holm_step_down",
            "tie_order": "raw_p_then_component_id",
            "families": [
                "h1_primary_run_level_four_components",
                "h2_primary_run_level_four_components",
                "h3_primary_run_level_four_components",
                "h1_wilcoxon_robustness_four_components",
                "h2_wilcoxon_robustness_four_components",
                "h3_wilcoxon_robustness_four_components",
                "h1_lmm_sensitivity_four_components",
                "h2_lmm_sensitivity_four_components",
                "h3_lmm_sensitivity_four_components",
                "h1_anova_condition",
                "h1_anova_stream_condition",
                "h1_friedman_wireless",
                "h1_friedman_sd",
            ],
            "joint_pathway_rule": "maximum_one_sided_component_p_value",
            "primary_cross_harmonic_adjustment": False,
            "incomplete_primary_family": "family_not_evaluable_no_subset_adjustment",
        },
        "anova": {
            "policy_id": ANOVA_POLICY_ID,
            "harmonics": [1],
            "scientific_role": "supporting_omnibus_h1_only",
            "design": "2x4_fully_within_run",
            "stream_levels": list(STREAMS),
            "condition_levels_hz": list(CONDITIONS),
            "greenhouse_geisser_for_condition_effects": True,
            "planned_contrasts_gated_by_omnibus": False,
        },
        "wilcoxon": {
            "policy_id": WILCOXON_POLICY_ID,
            "scope_policy_id": ROBUSTNESS_SCOPE_POLICY_ID,
            "harmonics": [1, 2, 3],
            "scientific_role": "robustness_only_no_primary_decisions",
            "n": 24,
            "alternative": "greater",
            "zero_method": "pratt",
            "tie_method": "average_ranks",
            "p_value": "exact_conditional_dynamic_programming",
            "rank_scale": 2,
            "monte_carlo_allowed": False,
            "library_auto_allowed": False,
        },
        "hodges_lehmann": {
            "policy_id": HODGES_LEHMANN_POLICY_ID_V1_HISTORICAL,
            "estimate": "median_all_walsh_averages_i_le_j",
            "confidence_level": 0.95,
            "interval": "deterministic_inversion_same_signed_rank_procedure",
            "bootstrap_allowed": False,
        },
        "friedman": {
            "policy_id": FRIEDMAN_POLICY_ID_V1_HISTORICAL,
            "harmonics": [1],
            "scientific_role": "supporting_omnibus_h1_only",
            "condition_levels_hz": list(CONDITIONS),
            "separate_by_stream": True,
            "post_hoc_all_pairs": False,
            "omnibus_is_gatekeeper": False,
        },
        "influence": {
            "policy_id": INFLUENCE_POLICY_ID_V2_HISTORICAL,
            "harmonics": [1, 2, 3],
            "omissions_per_component": 24,
            "estimator": "same_run_level_one_sample_t_on_23_retained_runs",
            "refit_lmm": False,
            "run_exclusion_allowed": False,
            "fallback_allowed": False,
        },
        "maps": {
            "scientific_role": "supporting_exploratory_no_primary_decisions",
            "cluster_policy_id": MAP_POLICY_ID,
            "pointwise_policy_id": POINTWISE_POLICY_ID_V1_HISTORICAL,
            "mne_version": MNE_VERSION,
            "mne_observed_function": "mne.stats.f_mway_rm",
            "map_ids": [
                "wireless_condition",
                "sd_condition",
                "stream_condition_difference",
            ],
            "frequency_ranges_hz": {
                "wireless_condition": [1.0, 62.5],
                "sd_condition": [1.0, 125.0],
                "stream_condition_difference": [1.0, 62.5],
            },
            "cluster_forming_p": 0.05,
            "cluster_threshold_df": [3, 69],
            "tail": 1,
            "cluster_mass": "sum_observed_f",
            "cluster_familywise_alpha": 0.05,
            "n_permutations": PERMUTATION_COUNT,
            "permutation_seed": PERMUTATION_SEED,
            "seed_derivation": (
                "frozen_before_v0_10_from_first_32_bits_of_v0_9_"
                "methodology_sha256_not_rederived"
            ),
            "permutation_generator": "numpy_PCG64_argsort_uniform_v1",
            "exchangeability": (
                "independent_condition_label_permutation_within_each_run_"
                "shared_across_all_channel_frequency_points"
            ),
            "electrodes": list(ELECTRODES),
            "sensor_edges": [list(edge) for edge in SENSOR_EDGES],
            "sensor_edge_source": (
                "frozen_MNE_1.12.1_standard_1020_Delaunay_declared_montage"
            ),
            "frequency_adjacency": "immediate_bins",
            "fdr_method": "benjamini_hochberg",
            "fdr_q": 0.05,
            "fdr_family_scope": "separate_within_each_of_three_maps",
            "pairwise_fdr_maps": False,
        },
        "report_visualizations": {
            "epoch_frequency_heatmap": {
                "policy_id": "experiment1_epoch_frequency_heatmap.v1",
                "status": "render_ready_saved_analysis_artifact",
                "source_pipeline": HISTORICAL_V2_V3_PRIMARY_PIPELINE,
                "stream_order": list(STREAMS),
                "epoch_axis": "within_run_sequence_position_1_through_96",
                "frequency_centers_hz": list(range(66)),
                "frequency_bin_rule": "arithmetic_mean_linear_psd_for_frozen_0_25hz_centers_within_plus_or_minus_0_5hz",
                "spatial_rule": "arithmetic_mean_linear_psd_across_16_channels",
                "run_rule": "arithmetic_mean_linear_psd_across_24_runs_at_matching_epoch_position",
                "display_transform": "10_log10_after_linear_aggregation",
                "wireless_available_centers_hz": [0, 62],
                "sd_available_centers_hz": [0, 65],
                "report_layer_calculation": False,
            }
        },
        "prohibited": {
            "tost": True,
            "w_tost": True,
            "result_dependent_fallback": True,
            "result_dependent_model_selection": True,
            "method_voting": True,
            "supporting_method_substitution_for_primary": True,
            "report_layer_calculation": True,
        },
    }
    value["policy_digest"] = canonical_json_sha256(value)
    return value


# Astra HS5-03 modelled wireless
# (Daisy-averaged, 125 sps) attenuation at the two H1 components the
# wireless rail is weakest at. Recorded in verbatim; cited here as the
# frozen provenance number, not recomputed -- the full per-component,
# per-rail table is computed separately in
# :mod:`eeg.analysis.sensitivity_table` from Astra's own transfer-model
# functions (:mod:`eeg.analysis.components`), which reproduce these two
# numbers exactly (see that module's ``test_matches_astra_hs5_03_headline_numbers``).
WIRELESS_MODELLED_ATTENUATION_DB_HS5_03 = {
    "90_hz": -13.0,
    "120_hz": -35.0,
    "source": "Astra HS5-03 (independent review, hardware session 5)",
}


def scientific_analysis_policy_v3() -> dict:
    """Current policy: the SD-rail-confirmatory, wireless-reported rule.

    Recorded decision (operator). Supersedes v2's ``primary_run_level.joint_pathway_rule``
    ("maximum_one_sided_pathway_p_value", i.e. both rails must agree) and
    ``multiplicity.joint_pathway_rule`` for the *primary* family only --
    the robustness/sensitivity combination rule (Wilcoxon, LMM
    sensitivity, leave-one-run-out) was likewise SD-rail-decisive in v3. That
    helper (``sd_rail_robustness_result``) has since been removed; v4 replaces
    it with per-recording robustness checks.

    Built as a targeted transform of :func:`scientific_analysis_policy_v2`
    rather than a second copy of the whole dict, so every field does
    not touch (Welch, LMM sensitivity formula, ANOVA, Wilcoxon, Friedman,
    influence, maps, permutation schedule, prohibited list...) cannot
    silently drift between the two versions.
    """

    value = deepcopy(scientific_analysis_policy_v2())
    value.pop("policy_digest", None)
    value["schema_version"] = "experiment1_scientific_analysis_policy.v4"
    value["analysis_policy_id"] = SCIENTIFIC_ANALYSIS_POLICY_ID_V3
    value["supersedes"] = SCIENTIFIC_ANALYSIS_POLICY_ID_V2

    value["confirmatory_decision"] = {
        "decision": "D-42",
        "decided_by": "human_researcher",
        "decision_date": "2026-09-20",
        "rule": "supported_on_sd_rail_after_within_family_holm_correction",
        "confirmatory_rail": "sd",
        "non_confirmatory_rail": "wireless",
        "non_confirmatory_rail_role": "computed_and_reported_never_gates",
        "supersedes": "both_rails_conjunction_v2_maximum_one_sided_pathway_p_value",
        "rationale": (
            "The wireless rail (125 sps, Daisy-averaged) cannot resolve 120 Hz; "
            "the prior both-rails-must-agree rule therefore let the instrument, "
            "not the effect, decide that component."
        ),
        "wireless_modelled_attenuation_db": dict(
            WIRELESS_MODELLED_ATTENUATION_DB_HS5_03
        ),
        # v3 is frozen byte-identical: it keeps the run-order policy id.
        "run_order_dependence_policy_id": D36_POLICY_ID_HISTORY[0],
        "run_order_dependence_gating_rail": D36_CONFIRMATORY_RAIL,
        "run_order_dependence_non_gating_rail": "wireless",
    }

    primary = value["primary_run_level"]
    primary.pop("joint_pathway_rule", None)
    primary["decision_source_rule"] = "sd_rail_confirmatory_result"
    primary["confirmatory_rail"] = "sd"
    primary["non_confirmatory_rail_reported"] = "wireless"

    multiplicity = value["multiplicity"]
    multiplicity.pop("joint_pathway_rule", None)
    multiplicity["primary_family_p_value_source"] = "sd_rail_confirmatory_only"
    # robustness checks take the SD rail's own p-value (the "larger of
    # the two rails" rule is retired); wireless is descriptive only.
    multiplicity["robustness_pathway_rule"] = (
        "sd_rail_decisive_wireless_descriptive"
    )

    value["policy_digest"] = canonical_json_sha256(value)
    return value


def scientific_analysis_policy_v4() -> dict:
    """policy (superseded by v5) six confirmatory families, data forms.

    Recorded design decisions (see ``docs/reports/REPORT_REVIEW_PLAN_2026-10-29.md``).
    Supersedes v3 ("the card decides") and the card-only run-order
    basis. Built as a targeted transform of v3 so every field these decisions
    do not touch (Welch, maps, permutation schedule, prohibited list) cannot
    drift. The robustness fields (LMM sensitivity formula and fit unit,
    Wilcoxon, ANOVA, Friedman, influence) are changed by to run
    per recording; see the overrides below.
    v3 and v2 stay in this module unchanged as the historical record.
    """

    # Historical: the six D-78 families exactly as v4 recorded them (all confirmatory).
    from .confirmatory_families import DATA_FORMS, LOWPASS_HZ
    from .confirmatory_families import HISTORICAL_D78_FAMILIES as CONFIRMATORY_FAMILIES

    value = deepcopy(scientific_analysis_policy_v3())
    value.pop("policy_digest", None)
    value["schema_version"] = "experiment1_scientific_analysis_policy.v5"
    value["analysis_policy_id"] = SCIENTIFIC_ANALYSIS_POLICY_ID_V4
    value["supersedes"] = SCIENTIFIC_ANALYSIS_POLICY_ID_V3
    value.pop("confirmatory_decision", None)
    value["confirmatory_decision"] = {
        "decision": "D-78",
        "decided_by": "human_researcher",
        "decision_date": "2026-10-29",
        "superseded_decisions": ["D-42", "D-53 card-only run-order basis"],
        "families": [
            {
                key: row[key]
                for key in (
                    "family_id", "recording", "harmonic", "what_it_tests",
                    "member_component_ids", "alpha", "multiplicity",
                    "error_rate_scope",
                )
            }
            for row in CONFIRMATORY_FAMILIES
        ],
        "test_count": 24,
        "estimand": "active_minus_equal_weight_collision_safe_controls_same_recording",
        # Historical (v4-v6 stay byte-identical): the nominal-rate path-screened registry.
        # The current policy (v7) names the declared-rate registry (F, pm256).
        "control_registry_id": "experiment1_h1_h3_path_screened_controls.v2",
        "control_screening": "tested_recording_only",
        "independent_unit": "Run",
        "test": "one_sample_t_greater",
        "run_order_basis": "each_recordings_own_check",
        # (amends) only a positive lag-1 correlation
        # above +0.3 or a trend p below 0.05 moves a recording to the pairs.
        "run_order_trip_rule": "d81_positive_lag1_above_0_3_or_trend_p_below_0_05",
        "run_order_trip_rule_decision": "D-81",
        "run_order_dependence_policy_id": D36_POLICY_ID,
        "run_order_fallback": "twelve_reversal_pair_means_df_11",
        "multiplicity": "holm_within_each_family_of_four",
        "familywise_error_rate_per_family": 0.05,
        "across_family_error_rate_statement": (
            "each_family_keeps_its_own_5_percent_rate_across_all_six_the_chance_"
            "of_at_least_one_false_positive_is_higher"
        ),
        "h2_tested_regardless_of_h1": True,
        "control_screening_decision": "D-82(a)",
        "data_failure_in_family": "family_not_evaluable_no_subset_adjustment",
    }
    value["supporting_difference_of_differences"] = {
        "decision": "D-78",
        "confirmatory": False,
        "beside_families": ["H2a.1", "H2a.2", "H2a.3"],
        "estimand": "live_rise_minus_card_rise_at_live_fold_position",
        "rise": "active_minus_safe_rates_each_within_own_recording",
        "applies_only_where": "card_screened_clean_at_that_position",
        "test": "one_sample_t_greater_same_run_order_rule",
        "multiplicity_adjustment": "none_supporting_only",
    }
    value["data_forms"] = {
        "decision": "D-79",
        "deciding_form": "raw",
        "forms": [dict(row) for row in DATA_FORMS],
        "lowpass_hz": LOWPASS_HZ,
        "targets_above_lowpass": "not_applicable_for_lowpass_form",
        "deleted_variants": ["scipy_no_notch", "brainflow_standard_clean"],
    }
    value["slice_dependence"] = {
        "decision": "D-80",
        "scientific_role": "descriptive_only",
        "decisions_use_it": False,
        "statistics": [
            "lag1_autocorrelation_within_run",
            "icc_between_runs",
            "effective_independent_slices",
        ],
    }
    value["targeted_components"]["pipeline"] = PRIMARY_PIPELINE
    value["targeted_components"]["controls"] = "path_screened_component_control_registry_equal_weights"
    value["report_visualizations"]["epoch_frequency_heatmap"]["source_pipeline"] = PRIMARY_PIPELINE

    primary = value["primary_run_level"]
    for key in ("confirmatory_rail", "non_confirmatory_rail_reported", "decision_source_rule"):
        primary.pop(key, None)
    primary["estimand"] = "active_Run_cell_minus_equal_weight_collision_safe_control_Run_cell_same_recording"
    primary["decision_source_rule"] = "d78_six_families_raw_form"

    multiplicity = value["multiplicity"]
    multiplicity.pop("primary_family_p_value_source", None)
    multiplicity["primary_families"] = [row["family_id"] for row in CONFIRMATORY_FAMILIES]
    multiplicity["families"] = [
        family for family in multiplicity["families"]
        if not family.endswith("_primary_run_level_four_components")
    ]
    multiplicity["robustness_pathway_rule"] = "per_recording_reported_by_family_no_decisions"
    multiplicity["primary_cross_family_adjustment"] = False
    # (applies is
    # superseded) every robustness check runs on each test's own recording
    # and is Holm-adjusted inside the same six families.
    robustness_kinds = (
        "wilcoxon_robustness", "lmm_sensitivity", "anova_refresh", "friedman",
    )
    multiplicity["families"] = [
        family for family in multiplicity["families"]
        if not (
            family.endswith("_four_components")
            or family.startswith(("h1_anova", "h1_friedman"))
        )
    ] + [
        f"{row['family_id']}_{kind}"
        for kind in robustness_kinds
        for row in CONFIRMATORY_FAMILIES
    ]
    value["anova"] = {
        "policy_id": ANOVA_REFRESH_POLICY_ID_V1_HISTORICAL,
        "harmonics": [1, 2, 3],
        "scientific_role": "supporting_robustness_per_recording",
        "design": "one_way_refresh_per_recording",
        "factor": "refresh_rate",
        "removed_terms": ["Stream", "Stream x Condition"],
        "condition_levels_hz": list(CONDITIONS),
        "greenhouse_geisser_for_condition_effects": True,
        "planned_contrasts_gated_by_omnibus": False,
    }
    value["friedman"]["harmonics"] = [1, 2, 3]
    value["friedman"]["scientific_role"] = "supporting_robustness_per_recording"
    value["lmm_sensitivity"]["formula"] = (
        "Power_dB ~ Condition + TimeWithinRun_centered_min + (1 | Run), "
        "fitted on each recording separately"
    )
    value["lmm_sensitivity"]["fit_unit"] = "one_recording"
    value["lmm_sensitivity"]["scientific_role"] = "exploratory_additional_no_decisions"
    value["influence"]["scope"] = "every_test_on_its_own_recording"

    value["policy_digest"] = canonical_json_sha256(value)
    return value


def scientific_analysis_policy_v5() -> dict:
    """Historical v5 (superseded by v6) v4 with the Hodges-Lehmann interval and the leave-one-out
    diagnostic described as the code computes them. Wording only: the numbers
    are unchanged (same estimators, same 10,000-permutation schedule).

    * Hodges-Lehmann: the classical exact interval, the order statistics
      [W_(c+1), W_(M-c)] of the sorted Walsh averages (M = n(n+1)/2) with c the
      largest integer such that P(T+ <= c) <= alpha/2 under the exact untied
      signed-rank null (``wilcoxon_hodges_lehmann``) -- not test inversion.
    * Leave-one-out: per recording, on that recording's own primary basis; one
      Run is omitted (24 omissions, 23 retained) or, when the primary test is
      on the 12 reversal-pair means, one pair (12 omissions, 11 retained)
      (``_compute_component_statistics``).
    v4, v3 and v2 stay unchanged as the historical record. This builder keeps the
    v5 content as it was before commit f523d4e9 / (ANOVA/Friedman ids.v1), so the digest a
    v5 pin recorded still reproduces; v6 adds the ids.
    """

    value = deepcopy(scientific_analysis_policy_v4())
    value.pop("policy_digest", None)
    value["schema_version"] = "experiment1_scientific_analysis_policy.v6"
    value["analysis_policy_id"] = SCIENTIFIC_ANALYSIS_POLICY_ID_V5
    value["supersedes"] = SCIENTIFIC_ANALYSIS_POLICY_ID_V4
    value["anova"]["policy_id"] = ANOVA_REFRESH_POLICY_ID_V1_HISTORICAL
    value["friedman"]["policy_id"] = FRIEDMAN_POLICY_ID_V1_HISTORICAL
    value["hodges_lehmann"] = {
        "policy_id": HODGES_LEHMANN_POLICY_ID,
        "estimate": "median_all_walsh_averages_i_le_j",
        "confidence_level": 0.95,
        "interval": "classical_exact_signed_rank_walsh_order_statistic",
        "interval_rule": (
            "sorted_walsh_averages_W(c+1)_to_W(M-c)_M_n(n+1)/2_c_largest_integer_"
            "with_P(T+<=c)_le_alpha/2_under_exact_untied_signed_rank_null"
        ),
        "n_by_basis": {"24_run": 24, "reversal_pair_means": 12},
        "bootstrap_allowed": False,
    }
    influence = value["influence"]
    influence.pop("omissions_per_component", None)
    influence["policy_id"] = INFLUENCE_POLICY_ID
    influence["omissions_per_component_per_recording"] = {
        "24_run": 24, "reversal_pair_means": 12,
    }
    influence["retained_units_per_omission"] = {
        "24_run": 23, "reversal_pair_means": 11,
    }
    influence["omission_unit"] = {
        "24_run": "Run", "reversal_pair_means": "reversal_pair_mean",
    }
    influence["basis"] = "each_recordings_own_primary_basis"
    influence["estimator"] = "same_run_level_one_sample_t_on_the_retained_units"

    value["policy_digest"] = canonical_json_sha256(value)
    return value


def scientific_analysis_policy_v6() -> dict:
    """Current policy: v5 with the supporting ANOVA and Friedman rows allowed to be
    the 12 reversal-pair means: their policy ids move to.v2.
    also sets the exploratory mixed model's optimiser to BFGS.
    Every estimator, threshold and number of the Run-level primary analysis is the
    same as v5. The id stays v6 (pre-freeze), so v6 has two digests:
    sha256:1424f1cc2241838dfe5833198948d58fed823384c17d3fa0c052d1eb76eb4b13 (L-BFGS,
    the digest v6 had when the Hardware Session 16 item-2 analyses ran; those
    analyses record the policy id, not the digest) and
    sha256:1efed557ab3f44d47d5f6cf78e758269861a98355ad4c6d991cd35fd1a61a134 (BFGS,
    BFGS). The ordinary policy digest moves too: sha256:9a575e9da9411a19...
    (L-BFGS) -> sha256:eaad9d12ae7f6cc9... (BFGS).
    sets the maps' pointwise id to.v2 and names its
    Greenhouse-Geisser estimator and corrected-p reference, in place (pre-freeze)
    v6 sha256:1efed557... (BFGS) ->
    sha256:ea2a0317d9284725c1ea315ba1d054d2100e7c4c8a78be49feca0c3cf52f951f;
    ordinary sha256:eaad9d12... ->
    sha256:c35d6b260f87f2e003b7e4340783f30d05adb207585c47a0d6c7e8f276cdfacb.
    B follow-on adds the per-epoch heatmap's contributing-Run rule
    (heatmap policy id.v2), in place (pre-freeze) v6 sha256:ea2a0317... ->
    sha256:8f5bcec681f6eb82175565e9f0c9c71a12081d70d116805876045948cae4a6b3;
    ordinary sha256:c35d6b26... ->
    sha256:a3458081e186ca46a47673570b2817eba58d7da49659958899ec1081c099d1c5.
    Until pm154 the v6 and ordinary digests followed the pinned methodology text:
    v6 sha256:8fdfae7c90d9f8814357232a904362d49c21153eb930c0680b5bcb3c773689f4;
    ordinary sha256:cbf0cc64b7350f7f673623247b443dd186b2f42ff4911c1445d24a0c6a554f5c.
    Sixth re-pin (2026-11-22, white-check region sentence on line 508; text sha 876c4060... -> 1dbcfca9...) moves
    both again, in place (pre-freeze): v6 sha256:8fdfae7c... ->
    sha256:1fc20524b1a3b4551246344b26b0486ce8df5310d3d326da69263ab9001780ee;
    ordinary sha256:cbf0cc64... ->
    sha256:b66ae6398dcbc19e5979f706518ad7d8f95a89504f055088e741d31d097436e4.
    pm154 decoupling (2026-11-24): the text digest leaves the policy (file and
    version stay), in place (pre-freeze), so the preregistration text no longer
    moves either digest: v6 sha256:1fc20524... ->
    sha256:96b50ffc54588e8e1717a62f6f865c002966875e97b596bc0ff0102ec44efd1a (current);
    ordinary sha256:b66ae639... ->
    sha256:ba7cd12be382659d29e5399d092f7631df5a285965c996e696d8230245c79f80 (current).
    v2-v5 are unchanged (they cite v0.10 as literals)."""

    value = deepcopy(scientific_analysis_policy_v5())
    value.pop("policy_digest", None)
    value["analysis_policy_id"] = SCIENTIFIC_ANALYSIS_POLICY_ID_V6
    value["supersedes"] = SCIENTIFIC_ANALYSIS_POLICY_ID_V5
    value["anova"]["policy_id"] = ANOVA_REFRESH_POLICY_ID
    value["friedman"]["policy_id"] = FRIEDMAN_POLICY_ID
    # the exploratory mixed model is fitted with BFGS. Earlier
    # versions keep their byte-identical content (and digest) as the record of what
    # they declared; the current version declares what the code now does.
    value["lmm_sensitivity"]["optimizer"]["method"] = "bfgs"
    # pointwise id.v2 and the
    # estimator it names; in place, pre-freeze.
    value["maps"]["pointwise_policy_id"] = POINTWISE_POLICY_ID
    value["maps"]["pointwise_greenhouse_geisser_estimator"] = (
        "residual_covariance_run_and_condition_means_removed"
    )
    value["maps"]["pointwise_corrected_p_reference"] = (
        "independent_orthonormal_contrast_sample_covariance"
    )
    # B follow-on ("as above"; display rule 's)
    # the per-epoch heatmap's SD slot leaves each Run's not-evaluable epoch out and
    # averages the Runs that have it, shows that count, and is drawn with at least 12 of
    # 24 Runs. In place, pre-freeze, as; earlier versions keep their content.
    heatmap = value["report_visualizations"]["epoch_frequency_heatmap"]
    heatmap["policy_id"] = EPOCH_FREQUENCY_HEATMAP_POLICY_ID
    heatmap["run_rule"] = (
        "arithmetic_mean_linear_psd_across_contributing_runs_at_matching_epoch_position"
    )
    heatmap["sd_d96_not_evaluable_epoch"] = "left_out_of_its_run_slot"
    heatmap["minimum_contributing_runs"] = HEATMAP_MINIMUM_CONTRIBUTING_RUNS
    heatmap["contributing_run_count_shown"] = True
    # The current policy names the preregistration (v1.0) by file and version
    # only, in place, pre-freeze; v2-v5 keep v0.10. pm154: no text digest, so an
    # edit to the preregistration text never moves this policy's digest; the
    # text's sha256 is recorded, for information, in the freeze record.
    value["methodology_authority"] = {
        "file": METHODOLOGY_FILE,
        "version": METHODOLOGY_VERSION,
        "status": "active_pre_freeze",
        "text_digest": "not_bound_recorded_in_freeze_record",
    }
    value["policy_digest"] = canonical_json_sha256(value)
    return value


def scientific_analysis_policy_v7() -> dict:
    """Current policy (D-149, option C): v6 with each of the six confirmatory families grown
    from four tests to eight, one per refresh rate and region (the whole head, CH01-CH16,
    unchanged; and Fp1+Fp2, the equal-weight linear mean of the two channel powers), with
    Holm over all eight and neither region gating the other. 48 tests in all. The run-order
    check is made per recording, component and region. Both regions are analysed in every
    data form. The rank check, ANOVA and Friedman follow the eight-test families; the mixed
    model stays on the whole head with Holm sets of four, and the difference of differences
    stays on the whole head, uncorrected. v2-v6 stay unchanged as the historical record.
    """

    # Historical (v7 stays byte-identical): the six D-149 families of eight, 48 tests.
    from .confirmatory_families import HISTORICAL_D78_FAMILIES as CONFIRMATORY_FAMILIES
    from .confirmatory_families import TESTS_PER_FAMILY

    CONFIRMATORY_TEST_COUNT = TESTS_PER_FAMILY * len(CONFIRMATORY_FAMILIES)
    from .regions import REGION_POLICY_ID, REGIONS

    value = deepcopy(scientific_analysis_policy_v6())
    value.pop("policy_digest", None)
    value["analysis_policy_id"] = SCIENTIFIC_ANALYSIS_POLICY_ID_V7
    value["supersedes"] = SCIENTIFIC_ANALYSIS_POLICY_ID_V6
    decision = value["confirmatory_decision"]
    # F (pm256): controls are screened at the declared display rates with the 1.1 Hz guard.
    from .components import PATH_SCREENED_REGISTRY_ID

    decision["control_registry_id"] = PATH_SCREENED_REGISTRY_ID
    decision["region_decision"] = "D-149"
    decision["region_policy_id"] = REGION_POLICY_ID
    decision["regions"] = [
        {
            "region_id": row["region_id"],
            "channels": list(row["channels"]),
            "channel_indices": list(row["channel_indices"]),
            "electrodes": list(row["electrodes"]),
            "aggregate": row["aggregate"],
            "chosen_by": row["chosen_by"],
        }
        for row in REGIONS
    ]
    decision["families"] = [
        {
            key: row[key]
            for key in (
                "family_id", "recording", "harmonic", "what_it_tests",
                "member_component_ids", "regions", "member_test_ids", "test_count",
                "alpha", "multiplicity", "error_rate_scope", "region_gates_other_region",
            )
        }
        for row in CONFIRMATORY_FAMILIES
    ]
    decision["tests_per_family"] = TESTS_PER_FAMILY
    decision["test_count"] = CONFIRMATORY_TEST_COUNT
    decision["test_id_rule"] = "component_id@region_id"
    decision["estimand"] = "active_minus_equal_weight_collision_safe_controls_same_recording_same_region"
    decision["control_set_rule"] = "same_collision_safe_control_set_for_both_regions"
    decision["region_aggregation"] = (
        "same_epochs_exclusions_integration_and_db_conversion_only_the_channel_mean_differs"
    )
    decision["run_order_basis"] = "each_recording_component_and_regions_own_check"
    decision["multiplicity"] = "holm_within_each_family_of_eight_four_rates_by_two_regions"
    decision["region_gates_other_region"] = False
    decision["data_failure_in_family"] = "family_not_evaluable_no_subset_adjustment_any_of_the_eight_tests"
    value["data_forms"]["regions"] = "both_regions_in_every_data_form"
    value["supporting_difference_of_differences"]["region"] = "whole_head_only"
    value["supporting_difference_of_differences"]["multiplicity_adjustment"] = "none_supporting_only"
    value["lmm_sensitivity"]["region"] = "whole_head_only"
    value["lmm_sensitivity"]["holm_set_size"] = 4
    value["robustness_family_size"] = {
        "wilcoxon_robustness": TESTS_PER_FAMILY,
        "anova_refresh": TESTS_PER_FAMILY,
        "friedman": TESTS_PER_FAMILY,
        "lmm_sensitivity": 4,
        "unit": "per_component_and_region_except_the_whole_head_mixed_model",
    }
    value["policy_digest"] = canonical_json_sha256(value)
    return value


def scientific_analysis_policy_v8() -> dict:
    """Current policy (D-178 and D-179, the human researcher's category-1 decisions, PM pm397).

    v7 with: (D-178) H2a.3 and H2b.3 moved from the confirmatory families to exploratory analyses
    -- still computed and reported, labelled exploratory, in no confirmatory Holm family -- so four
    confirmatory families of eight tests remain (32); (D-179 item 4) two one-sided equivalence
    tests beside each of the 32 confirmatory tests, on the same Run-level contrast and the same
    unit, bounds -3 dB and +3 dB, each one-sided t at alpha 0.05, no multiplicity correction, a
    label per test, never altering a confirmatory verdict; (D-179 item 5) both forms of every test
    (one row per Run, and the reversal-pair means) reported side by side, the run-order check
    designating the form that decides, as registered. Everything else is v7 unchanged; v2-v7
    stay unchanged as the historical record.
    """

    from .confirmatory_families import (
        CONFIRMATORY_FAMILIES,
        CONFIRMATORY_TEST_COUNT,
        EQUIVALENCE_BOUND_DB,
        EXPLORATORY_FAMILIES,
        EXPLORATORY_TEST_COUNT,
        TESTS_PER_FAMILY,
    )
    from .scientific_stats import TOST_ALPHA

    value = deepcopy(scientific_analysis_policy_v7())
    value.pop("policy_digest", None)
    value["analysis_policy_id"] = SCIENTIFIC_ANALYSIS_POLICY_ID_V8
    value["supersedes"] = SCIENTIFIC_ANALYSIS_POLICY_ID_V7
    family_keys = (
        "family_id", "recording", "harmonic", "what_it_tests",
        "member_component_ids", "regions", "member_test_ids", "test_count",
        "alpha", "multiplicity", "error_rate_scope", "region_gates_other_region",
    )
    decision = value["confirmatory_decision"]
    decision["third_harmonic_decision"] = "D-178"
    decision["families"] = [{key: row[key] for key in family_keys} for row in CONFIRMATORY_FAMILIES]
    decision["tests_per_family"] = TESTS_PER_FAMILY
    decision["test_count"] = CONFIRMATORY_TEST_COUNT
    decision["across_family_error_rate_statement"] = (
        "each_family_keeps_its_own_5_percent_rate_across_all_four_the_chance_"
        "of_at_least_one_false_positive_is_higher"
    )
    # D-178 (stats-review S-F1): the primary (deciding) families are the four confirmatory ones; the
    # robustness families still cover all six D-78 families, robustness only, never deciding.
    value["primary_run_level"]["decision_source_rule"] = "d178_four_confirmatory_families_raw_form"
    value["multiplicity"]["primary_families"] = [row["family_id"] for row in CONFIRMATORY_FAMILIES]
    value["multiplicity"]["robustness_families_scope"] = "all_six_d78_families_robustness_only_no_decisions"
    value["exploratory_third_harmonic_families"] = {
        "decision": "D-178",
        "decided_by": "human_researcher",
        "families": [
            {key: row[key] for key in (*family_keys, "analysis_role")} for row in EXPLORATORY_FAMILIES
        ],
        "test_count": EXPLORATORY_TEST_COUNT,
        "computed_and_reported": True,
        "label": "exploratory",
        "in_confirmatory_holm_family": False,
        "decisions_issued": False,
        "same_test_as_confirmatory": "same_contrast_controls_run_order_rule_and_one_sided_t",
        "reasons": [
            "the_converter_sinc_filter_weakens_the_third_harmonics_by_40_to_83_db",
            "at_the_declared_rates_the_5th_harmonic_of_72_hz_lies_0_01_hz_from_the_3rd_harmonic_of_"
            "120_hz_outside_the_harmonic_1_to_4_control_screen",
        ],
        "control_note": "72_hz_is_not_a_clean_control_for_the_120_hz_third_harmonic",
    }
    value["equivalence_tests"] = {
        "decision": "D-179",
        "decided_by": "human_researcher",
        "tests": "each_of_the_32_confirmatory_tests",
        "method": "two_one_sided_t_tests",
        "contrast": "same_run_level_contrast_db_as_the_confirmatory_test",
        "unit": "same_unit_as_the_confirmatory_test_runs_or_pair_means",
        "bounds_db": [-EQUIVALENCE_BOUND_DB, EQUIVALENCE_BOUND_DB],
        "bound_rationale": "the_3_db_threshold_the_report_uses_for_its_sensitivity_statement",
        "alpha_each_one_sided": TOST_ALPHA,
        "equivalent_rule": "both_one_sided_p_at_or_below_alpha_equals_90_percent_ci_inside_bounds",
        "reported_per_test": ["p_value_lower", "p_value_upper", "confidence_interval_90_db", "label"],
        "labels": {
            "effect_detected": "confirmatory_test_significant_after_holm",
            "equivalent_within_3_db": "both_one_sided_tests_significant",
            "inconclusive": "neither",
        },
        "label_when_both": "effect_detected",
        "multiplicity_adjustment": "none_test_by_test",
        "family_level_negligibility_claim": False,
        "scientific_role": "secondary",
        "alters_confirmatory_verdict": False,
    }
    value["both_forms_reported"] = {
        "decision": "D-179",
        "forms": ["24_run", "reversal_pair_means"],
        "deciding_form": "the_form_designated_by_the_run_order_check",
        "rule": "as_registered_the_run_order_check_designates_the_form_and_the_verdict_follows_it",
        "reported_beside_each_test": [
            "both_forms_side_by_side", "run_order_trend_p_value", "run_order_lag1_correlation",
            "designated_form",
        ],
        "applies_to_equivalence_tests": True,
    }
    value["prohibited"]["tost"] = False  # D-179 adds it beside the confirmatory tests
    value["policy_digest"] = canonical_json_sha256(value)
    return value


# Unversioned name = the current policy.
scientific_analysis_policy = scientific_analysis_policy_v8


def ordinary_scientific_analysis_policy() -> dict:
    """Project the current calculations onto the ordinary input authority."""

    value = deepcopy(scientific_analysis_policy())
    # Pinned at ".v4" on purpose: no reader validates this schema_version, and
    # bumping it would move the ordinary policy digest (wording/label only).
    value["schema_version"] = "experiment1_scientific_analysis_policy.v4"
    value["input_authority"] = {
        "schema_version": "experiment1_continuous_run_features_manifest.v2",
        "exact_seal_required": False,
        "explicit_dataset_id_required": True,
        "accepted_attempt_binding_required": True,
        "complete_run_count": 24,
        "dataset_scope": "complete_24_run_set",
        "technical_validation_allowed": False,
        "historical_sealed_inputs_rewritten": False,
    }
    value.pop("policy_digest", None)
    value["policy_digest"] = canonical_json_sha256(value)
    return value
