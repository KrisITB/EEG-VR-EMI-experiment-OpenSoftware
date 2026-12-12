"""CLI wrappers for the same Diagnostic campaign service."""

from __future__ import annotations

import argparse
import asyncio
import json
from pathlib import Path

from .contracts import ClockMode, TestingWorkflowConfig
from .release_validation import build_release_validation_capsule
from .service import TestingCampaignService
from .storage import (
    audit_storage,
    create_storage_cleanup_plan,
    execute_storage_cleanup_plan,
    source_release_hygiene,
)
from .tiers import public_test_tier_catalog
from .workspace import TestingWorkspaceManager
from eeg.release_validation import verify_release_validation_capsule


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m eeg.testing")
    parser.add_argument(
        "--workspace-root", default=None, type=Path,
        help="default .w; a --release-candidate campaign defaults to its own throwaway "
        "workspace and refuses the live .w",
    )
    parser.add_argument("--production-data-root", default="data", type=Path)
    sub = parser.add_subparsers(dest="command", required=True)
    single = sub.add_parser("single", help="run one synthetic pipeline Run")
    single.add_argument("--clock", choices=[mode.value for mode in ClockMode], default="10x")
    single.add_argument("--run-slot", type=int, default=1)
    single.add_argument("--seed", type=int, default=20260716)
    single.add_argument("--workspace-id")
    single.add_argument(
        "--vr-spatial-profile", choices=["default", "fp1_fp2_only"], default="default",
        help="synthetic display channel pattern (Tier 4 small check, pm242): fp1_fp2_only puts "
        "the display effect on CH01/CH02 only; needs --workspace-id and runs in its own "
        "throwaway workspace, never the live .w",
    )
    campaign = sub.add_parser("campaign", help="run the full 24-Run synthetic campaign")
    campaign.add_argument("--clock", choices=[mode.value for mode in ClockMode], default="10x")
    campaign.add_argument("--seed", type=int, default=20260716)
    campaign.add_argument("--workspace-id")
    campaign.add_argument(
        "--release-candidate",
        action="store_true",
        help="mark this isolated synthetic campaign as software release-candidate validation only "
        "(runs in its own throwaway workspace, refuses the live .w, and requires "
        "--confirm-full-campaign because it starts ALL 24 Runs)",
    )
    campaign.add_argument(
        "--confirm-full-campaign",
        action="store_true",
        help="required with --release-candidate: explicit confirmation that this starts the "
        "full 24-Run campaign (needs about 11 GiB free); a bare --release-candidate refuses",
    )
    resume = sub.add_parser("resume", help="resume a paused or interrupted campaign")
    resume.add_argument("workspace_id")
    failure = sub.add_parser("failure", help="run deterministic synthetic failure scenarios")
    failure.add_argument("--scenario", action="append", dest="scenario_ids")
    failure.add_argument("--workspace-id")
    create_milestone = sub.add_parser(
        "create-milestone",
        help="create exact milestone evidence for a completed campaign",
    )
    create_milestone.add_argument("workspace_id")
    verify_milestone = sub.add_parser(
        "verify-milestone",
        help="verify existing milestone evidence without writing",
    )
    verify_milestone.add_argument("workspace_id")
    verify_milestone.add_argument(
        "--no-write",
        action="store_true",
        required=True,
        help="required acknowledgement that this command is read-only",
    )
    revalidate = sub.add_parser(
        "revalidate",
        help="check an EXISTING campaign workspace against a chosen analysis id "
        "(no re-collection; the campaign and analysis are not modified)",
    )
    revalidate.add_argument("--workspace", type=Path, required=True)
    revalidate.add_argument("--analysis-id", required=True)
    revalidate.add_argument(
        "--output", type=Path, default=None,
        help="where to write the new report (default: ./revalidation_reports/<workspace>.<analysis-id>...json, outside the workspace)",
    )
    sub.add_parser("tiers", help="print the documented test-tier commands")
    status = sub.add_parser("status", help="read one persisted campaign")
    status.add_argument("workspace_id")
    audit = sub.add_parser("storage-audit", help="read-only generated-storage inventory")
    audit.add_argument("--no-write", action="store_true", required=True)
    audit.add_argument("--exclude", action="append", default=[])
    plan = sub.add_parser("cleanup-plan", help="write an exact dry-run cleanup plan")
    plan.add_argument("--target", action="append", required=True)
    plan.add_argument("--exclude", action="append", default=[])
    plan.add_argument("--output", type=Path, required=True)
    plan.add_argument("--closeout-root", type=Path)
    execute = sub.add_parser("cleanup-execute", help="execute one sealed exact cleanup plan")
    execute.add_argument("--plan", type=Path, required=True)
    execute.add_argument("--output", type=Path, required=True)
    hygiene = sub.add_parser("source-release-hygiene", help="verify tracked source-release contents")
    hygiene.add_argument("--no-write", action="store_true", required=True)
    build_validation = sub.add_parser(
        "build-release-validation",
        help="build a compact portable internal software-validation capsule",
    )
    build_validation.add_argument("--workspace", type=Path, required=True)
    build_validation.add_argument("--authority", type=Path, required=True)
    build_validation.add_argument("--output", type=Path, required=True)
    build_validation.add_argument("--historical", action="store_true")
    build_validation.add_argument("--record-creation-commit", default="pending_migration_commit")
    build_validation.add_argument("--successor-capsule")
    verify_validation = sub.add_parser(
        "verify-release-validation",
        help="verify a compact software-validation capsule without writing",
    )
    verify_validation.add_argument("--capsule", type=Path, required=True)
    verify_validation.add_argument("--no-write", action="store_true", required=True)
    return parser


async def _run(args: argparse.Namespace) -> dict:
    if args.command == "build-release-validation":
        return build_release_validation_capsule(
            args.workspace,
            args.authority,
            args.output,
            historical=args.historical,
            record_creation_commit=args.record_creation_commit,
            successor_capsule=args.successor_capsule,
            repository_root=Path.cwd(),
        )
    if args.command == "verify-release-validation":
        return verify_release_validation_capsule(
            args.capsule,
            repository_root=Path.cwd(),
        )
    if args.command in {
        "storage-audit", "cleanup-plan", "cleanup-execute", "source-release-hygiene"
    }:
        manager = TestingWorkspaceManager(
            args.workspace_root, production_data_root=args.production_data_root
        )
        repository_root = Path.cwd()
        if args.command == "storage-audit":
            return audit_storage(
                manager,
                repository_root=repository_root,
                excluded_paths=args.exclude,
            )
        if args.command == "source-release-hygiene":
            return source_release_hygiene(repository_root)
        if args.command == "cleanup-plan":
            audit = audit_storage(
                manager,
                repository_root=repository_root,
                excluded_paths=args.exclude,
            )
            plan = create_storage_cleanup_plan(
                audit,
                output_path=args.output,
                target_ids=args.target,
                closeout_root=args.closeout_root,
            )
            return {"plan": plan, "plan_path": str(args.output)}
        result = execute_storage_cleanup_plan(
            manager,
            repository_root=repository_root,
            plan_path=args.plan,
            output_path=args.output,
        )
        return {"execution": result, "execution_path": str(args.output)}
    service = TestingCampaignService(
        workspace_root=args.workspace_root,
        production_data_root=args.production_data_root,
        recover_interrupted=args.command not in {"status", "verify-milestone"},
    )
    if args.command == "status":
        return service.status(args.workspace_id)
    if args.command == "tiers":
        return {"schema_version": "experiment1_test_tier_catalog.v1", "tiers": public_test_tier_catalog()}
    if args.command == "verify-milestone":
        return service.verify_milestone(args.workspace_id)
    if args.command == "create-milestone":
        return await service.create_milestone(args.workspace_id)
    if args.command == "resume":
        state = await service.resume_full_campaign(args.workspace_id)
    elif args.command == "failure":
        state = await service.start_failure_scenarios(
            args.scenario_ids or ["all"],
            workspace_id=args.workspace_id,
        )
    elif args.command == "campaign":
        state = await service.start_full_campaign(
            TestingWorkflowConfig(
                profile_id="synthetic_full_campaign.v1",
                clock_mode=ClockMode(args.clock),
                seed=args.seed,
                workspace_id=args.workspace_id,
                validation_scope=(
                    "software release-candidate validation only"
                    if args.release_candidate else None
                ),
            )
        )
    else:
        state = await service.start_single_run(
            TestingWorkflowConfig(
                clock_mode=ClockMode(args.clock),
                run_slot=args.run_slot,
                seed=args.seed,
                workspace_id=args.workspace_id,
                vr_spatial_profile=args.vr_spatial_profile,
            )
        )
    workspace_id = state["workspace_id"]
    task = service._tasks.get(workspace_id)
    if task is not None:  # a start refused before launch (e.g. storage preflight) has no task
        await task
    return service.status(workspace_id)


def _resolve_workspace_root(args: argparse.Namespace) -> Path:
    """Item 4: a Tier 4 (``campaign --release-candidate``) run uses its own
    throwaway workspace, never the live ``.w``; every other command keeps the
    historical ``.w`` default."""

    from .synthetic_harness import is_live_workspace_root, throwaway_workspace_root

    release_candidate = args.command == "campaign" and getattr(args, "release_candidate", False)
    if args.command == "single" and getattr(args, "vr_spatial_profile", "default") != "default":
        # The non-default display pattern never runs in the live .w or data/.
        if args.workspace_root is None:
            if not args.workspace_id:
                raise ValueError("--vr-spatial-profile needs --workspace-id (a fresh identity)")
            return throwaway_workspace_root(args.workspace_id)
        if is_live_workspace_root(args.workspace_root):
            raise ValueError("--vr-spatial-profile refuses the live .w workspace")
        return args.workspace_root
    if not release_candidate:
        return args.workspace_root if args.workspace_root is not None else Path(".w")
    if not getattr(args, "confirm_full_campaign", False):
        raise ValueError(
            "--release-candidate starts the full 24-Run campaign; add --confirm-full-campaign "
            "to confirm that is intended"
        )
    if args.workspace_root is None:
        if not args.workspace_id:
            raise ValueError("--release-candidate needs --workspace-id (a fresh identity)")
        return throwaway_workspace_root(args.workspace_id)
    if is_live_workspace_root(args.workspace_root):
        raise ValueError(
            "--release-candidate refuses the live .w workspace; omit --workspace-root "
            "to use its own throwaway workspace"
        )
    return args.workspace_root


_CAMPAIGN_COMMANDS = frozenset({"campaign", "resume", "single"})


def main(argv: list[str] | None = None) -> int:
    parser = _parser()
    args = parser.parse_args(argv)
    try:
        args.workspace_root = _resolve_workspace_root(args)
    except ValueError as exc:
        parser.error(str(exc))
    if args.command == "revalidate":
        from .revalidate import RevalidationError, format_check_table, revalidate_workspace

        try:
            result = revalidate_workspace(args.workspace, args.analysis_id, output=args.output)
        except RevalidationError as exc:
            parser.error(str(exc))
        print(format_check_table(result))
        return 0 if result["status"] == "pass" else 1
    result = asyncio.run(_run(args))
    print(json.dumps(result, sort_keys=True))
    # Fail closed: a wrapper trusting the exit code must not read a failed,
    # cancelled, paused or interrupted campaign as success.
    status = result.get("status") if isinstance(result, dict) else None
    if args.command in _CAMPAIGN_COMMANDS:
        return 0 if status == "complete" else 1
    if args.command == "verify-milestone":
        return 0 if status == "pass" else 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
