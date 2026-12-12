"""Command-line entry point for ordinary render-only reports."""

from __future__ import annotations

import argparse
import json

from .contracts import ORDINARY_REPORT_CONFIG_ID, ORDINARY_REPORT_RENDERER_ID, OrdinaryReportConfig
from .ordinary import generate_ordinary_report, get_ordinary_report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m eeg.reports")
    parser.add_argument("--analysis-id", required=True)
    parser.add_argument("--report-config-id", default=ORDINARY_REPORT_CONFIG_ID)
    parser.add_argument("--renderer-id", default=ORDINARY_REPORT_RENDERER_ID)
    parser.add_argument("--repeats-report-id")
    parser.add_argument("--data-root", default="data")
    parser.add_argument("--pdf", action="store_true")
    args = parser.parse_args(argv)
    result = generate_ordinary_report(
        args.analysis_id,
        OrdinaryReportConfig(
            args.data_root,
            args.report_config_id,
            args.renderer_id,
            args.repeats_report_id,
            args.pdf,
        ),
    )
    response = get_ordinary_report(args.data_root, result.report_id) | {
        "outcome": result.outcome
    }
    print(json.dumps(response, sort_keys=True, separators=(",", ":")))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
