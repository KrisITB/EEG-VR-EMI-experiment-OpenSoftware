"""Command-line entry point for ordinary Experiment 1 analysis."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from .contracts import AnalysisConfig, AnalysisError
from .scientific_policy import SCIENTIFIC_ANALYSIS_POLICY_ID
from .scientific_service import analyze_ordinary_experiment


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m eeg.analysis")
    parser.add_argument("--dataset-id", required=True)
    parser.add_argument(
        "--analysis-config-id",
        default="experiment1_run_level_scientific_analysis_v2",
    )
    parser.add_argument("--feature-config-id", default="experiment1_continuous_full_10s_features_v3")
    parser.add_argument("--repeats-analysis-id")
    parser.add_argument(
        "--analysis-policy-id",
        default=SCIENTIFIC_ANALYSIS_POLICY_ID,
    )
    parser.add_argument("--data-root", type=Path, default=Path("data"))
    parser.add_argument(
        "--no-d100-sensitivity",
        action="store_true",
        help="Do not save the D-100 repaired-window sensitivity recompute (on by default; for tests)",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        result = analyze_ordinary_experiment(
            args.dataset_id,
            AnalysisConfig(
                data_root=args.data_root,
                analysis_policy_id=args.analysis_policy_id,
            ),
            analysis_config_id=args.analysis_config_id,
            feature_config_id=args.feature_config_id,
            repeats_analysis_id=args.repeats_analysis_id,
            **({"sd_repaired_row_sensitivity": False} if args.no_d100_sensitivity else {}),
        ).to_dict()
    except AnalysisError as exc:
        print(json.dumps(exc.to_dict(), sort_keys=True))
        return 2
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
