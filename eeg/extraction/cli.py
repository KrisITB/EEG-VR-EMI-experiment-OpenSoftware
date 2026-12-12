"""Command-line entry point for ordinary Experiment 1 extraction."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from .contracts import RunExtractionConfig
from .dataset import create_experiment_dataset
from .ordinary import extract_ordinary_run


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m eeg.extraction")
    commands = parser.add_subparsers(dest="command", required=True)
    run = commands.add_parser("run")
    run.add_argument("--data-root", type=Path, default=Path("data"))
    run.add_argument("--run-id", required=True)
    run.add_argument("--attempt-id", required=True)
    run.add_argument("--extraction-config-id", default="experiment1_continuous_primary_v2")
    run.add_argument("--regenerate", action="store_true")
    dataset = commands.add_parser("dataset")
    dataset.add_argument("--data-root", type=Path, default=Path("data"))
    dataset.add_argument("--dataset-config-id", default="experiment1_accepted_main_v1")
    dataset.add_argument("--extraction-config-id", default="experiment1_continuous_primary_v2")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    if args.command == "run":
        result = extract_ordinary_run(
            args.run_id,
            args.attempt_id,
            RunExtractionConfig(
                data_root=args.data_root,
                extraction_config_id=args.extraction_config_id,
            ),
            regenerate=args.regenerate,
        )
    else:
        result = create_experiment_dataset(
            args.data_root,
            dataset_config_id=args.dataset_config_id,
            extraction_config_id=args.extraction_config_id,
        )
    print(json.dumps(result.to_dict(), sort_keys=True))
    return 0
