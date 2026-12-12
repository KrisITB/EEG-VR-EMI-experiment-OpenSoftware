"""S10: the Hodges-Lehmann 95% interval is the classical exact order-statistic
interval [W_(c+1), W_(M-c)] of the sorted Walsh averages, M = n(n+1)/2, where c is
the largest integer with P(T+ <= c) <= 0.025 under the exact signed-rank null.

Published check: Wilcoxon signed-rank critical values, two-sided alpha = 0.05
(Wilcoxon 1964 / Zar, Biostatistical Analysis, Table B.12): n=12 -> 13, n=24 -> 81
(reject when T <= critical value).
"""

from __future__ import annotations

import itertools

import numpy as np
import pytest
from scipy import stats

from eeg.analysis.scientific_stats import wilcoxon_hodges_lehmann

PUBLISHED_CRITICAL = {12: 13, 24: 81}
PUBLISHED_COVERAGE = {12: 0.9575, 24: 0.9509}


def _null_counts(n: int) -> list[int]:
    """Independent polynomial-product null distribution of T+ for ranks 1..n."""
    poly = np.zeros(n * (n + 1) // 2 + 1, dtype=object)
    poly[0] = 1
    for k in range(1, n + 1):
        shifted = np.zeros_like(poly)
        shifted[k:] = poly[: len(poly) - k]
        poly = poly + shifted
    return [int(v) for v in poly]


def _critical_c(n: int) -> int:
    counts = _null_counts(n)
    total = 2**n
    cum = 0
    c = -1
    for t, count in enumerate(counts):
        cum += count
        if 2 * cum <= 0.05 * total:
            c = t
        else:
            break
    return c


def _coverage(n: int) -> float:
    counts = _null_counts(n)
    c = _critical_c(n)
    return 1.0 - 2.0 * sum(counts[: c + 1]) / 2**n


@pytest.mark.parametrize("n", [12, 24])
def test_critical_value_matches_published_table(n):
    assert _critical_c(n) == PUBLISHED_CRITICAL[n]


@pytest.mark.parametrize("n", [12, 24])
def test_critical_value_matches_scipy_exact(n):
    c = PUBLISHED_CRITICAL[n]

    def data_with_t(target: int) -> np.ndarray:
        # positive set of ranks 1..n summing to target (greedy, descending)
        chosen, rest = set(), target
        for rank in range(n, 0, -1):
            if rank <= rest:
                chosen.add(rank)
                rest -= rank
        assert rest == 0
        return np.array([r if r in chosen else -r for r in range(1, n + 1)], float)

    p_at_c = stats.wilcoxon(data_with_t(c), method="exact", alternative="two-sided").pvalue
    p_next = stats.wilcoxon(data_with_t(c + 1), method="exact", alternative="two-sided").pvalue
    assert p_at_c <= 0.05 < p_next


@pytest.mark.parametrize("n", [12, 24])
def test_interval_is_classical_order_statistic_interval(n):
    rng = np.random.default_rng(1000 + n)
    values = rng.normal(0.3, 1.0, n)
    out = wilcoxon_hodges_lehmann(values)
    c = PUBLISHED_CRITICAL[n]
    walsh = np.sort([(values[i] + values[j]) / 2 for i in range(n) for j in range(i, n)])
    m = n * (n + 1) // 2
    assert out["walsh_average_count"] == m
    assert out["interval_indices_zero_based"] == [c, m - 1 - c]
    assert out["confidence_interval_db"] == [float(walsh[c]), float(walsh[m - 1 - c])]


def test_n12_uses_14th_walsh_average_from_each_end():
    values = np.linspace(-0.4, 1.3, 12)
    out = wilcoxon_hodges_lehmann(values)
    walsh = np.sort([(values[i] + values[j]) / 2 for i in range(12) for j in range(i, 12)])
    assert out["confidence_interval_db"][0] == walsh[13]  # 14th smallest
    assert out["confidence_interval_db"][1] == walsh[-14]  # 14th largest
    assert out["interval_indices_zero_based"] == [13, 64]


@pytest.mark.parametrize("n", [12, 24])
def test_exact_coverage_published_and_at_least_95(n):
    cov = _coverage(n)
    assert cov >= 0.95
    assert round(cov, 4) == PUBLISHED_COVERAGE[n]


def test_n12_coverage_by_brute_force_enumeration_of_all_sign_patterns():
    n = 12
    magnitudes = np.arange(1, n + 1, dtype=float)
    covered = 0
    for signs in itertools.product((-1.0, 1.0), repeat=n):
        lo, hi = wilcoxon_hodges_lehmann(np.array(signs) * magnitudes)[
            "confidence_interval_db"
        ]
        covered += lo <= 0.0 <= hi
    assert covered / 2**n == pytest.approx(_coverage(n), abs=0.0)
    assert covered / 2**n >= 0.95


@pytest.mark.parametrize("n", [12, 24])
def test_degenerate_and_tied_inputs(n):
    zeros = wilcoxon_hodges_lehmann(np.zeros(n))
    assert zeros["confidence_interval_db"] == [0.0, 0.0]
    const = wilcoxon_hodges_lehmann(np.full(n, 0.5))
    assert const["confidence_interval_db"] == [0.5, 0.5]
    tied = wilcoxon_hodges_lehmann(np.round(np.linspace(-1, 2, n)))
    lo, hi = tied["confidence_interval_db"]
    assert lo <= tied["hodges_lehmann_pseudomedian_db"] <= hi
    assert tied["interval_indices_zero_based"] == [
        PUBLISHED_CRITICAL[n],
        n * (n + 1) // 2 - 1 - PUBLISHED_CRITICAL[n],
    ]


def test_identity_and_schema_strings():
    out = wilcoxon_hodges_lehmann(np.linspace(-1, 2, 12))
    assert out["schema_version"] == "experiment1_wilcoxon_hodges_lehmann.v2"
    assert out["algorithm_identity"].endswith("classical_exact_walsh_order_statistic_interval.v2")
    assert out["interval_method"] == "classical_exact_signed_rank_walsh_order_statistic"
    assert out["interval_critical_count"] == out["interval_indices_zero_based"][0]
    assert "interval_inversion" not in out
