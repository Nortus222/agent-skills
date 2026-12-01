#!/usr/bin/env python3
"""Command-line entry point for guarded mobile application releases."""

from __future__ import annotations

import argparse
import copy
import json
import shlex
import sys
from pathlib import Path
from typing import Any, Sequence, TextIO

from mobile_release_lib import (
    BatchStore,
    ReleaseError,
    ReleaseOperator,
    SubprocessRunner,
    approval_rows,
    load_inventory,
)


SKILL_ROOT = Path(__file__).resolve().parent.parent
INVENTORY_PATH = SKILL_ROOT / "references" / "apps.json"
DEFAULT_STATE_ROOT = Path("~/.local/state/deploy-mobile-apps").expanduser()
COMMAND_PREFIX = "python3 scripts/mobile_release.py"


def build_operator(
    state_root: Path | None = None, *, git_auth: str = "default"
) -> ReleaseOperator:
    """Build an operator from the files bundled with this skill."""
    inventory = load_inventory(INVENTORY_PATH)
    return ReleaseOperator(
        inventory,
        BatchStore(state_root or DEFAULT_STATE_ROOT),
        runner=SubprocessRunner(git_auth=git_auth),
    )


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)

    preflight = commands.add_parser("preflight", help="inspect and snapshot apps")
    preflight.add_argument(
        "--app",
        action="append",
        required=True,
        dest="apps",
        metavar="KEY",
        help="explicitly select an app; repeat for multiple apps",
    )
    preflight.add_argument("--repository", type=Path, help="explicit checkout for exactly one selected app; origin is verified")
    preflight.add_argument("--dry-run", action="store_true")
    preflight.add_argument("--json", action="store_true", dest="as_json")

    prepare = commands.add_parser("prepare", help="prepare a saved batch")
    prepare.add_argument("--batch", required=True)
    prepare.add_argument(
        "--staging-only",
        action="store_true",
        dest="staging_only",
        help="stop once staging carries the prepared commit; do not promote to release",
    )
    prepare.add_argument("--dry-run", action="store_true")
    prepare.add_argument("--json", action="store_true", dest="as_json")

    release = commands.add_parser("release", help="release an approved batch")
    release.add_argument("--batch", required=True)
    release.add_argument("--dry-run", action="store_true")
    release.add_argument("--json", action="store_true", dest="as_json")

    status = commands.add_parser("status", help="verify a saved batch read-only")
    status.add_argument("--batch", required=True)
    status.add_argument("--watch", action="store_true", help="show changes until the observed builds and publishing tasks finish")
    status.add_argument("--json", action="store_true", dest="as_json")
    for command in (preflight, prepare, release, status):
        command.add_argument(
            "--git-auth",
            choices=("default", "gh"),
            default="default",
            help="opt into gh HTTPS credentials for git subprocesses (default: current auth)",
        )
    return parser


def _next_command(batch: dict[str, Any]) -> str | None:
    batch_id = batch.get("batch_id")
    if not batch_id:
        return None
    state = batch.get("state")
    if any(
        record.get("staging_push") == "outcome-unverified" or record.get("staging_recovery") == "status-only"
        for record in batch.get("apps", {}).values()
    ):
        return f"{COMMAND_PREFIX} status --batch {batch_id}"
    if state in {
        "preflight-complete",
        "prepare-failed",
        "prepare-in-progress",
        "staging-complete",
    }:
        return f"{COMMAND_PREFIX} prepare --batch {batch_id}"
    if state == "dry-run-complete":
        return f"{COMMAND_PREFIX} prepare --batch {batch_id}"
    if state == "awaiting-approval":
        return f"{COMMAND_PREFIX} release --batch {batch_id}"
    if state in {"partial-release", "release-failed"}:
        return f"{COMMAND_PREFIX} release --batch {batch_id}"
    if state == "released-builds-unverified":
        return f"{COMMAND_PREFIX} status --batch {batch_id}"
    return None


def _batch_warnings(batch: dict[str, Any]) -> list[str]:
    warnings = []
    for app_key in batch.get("selected_apps", []):
        app = batch.get("apps", {}).get(app_key, {})
        if app.get("error"):
            warnings.append(f"{app_key}: {app['error']}")
        for field in ("worktree", "staging_worktree"):
            if app.get(field):
                warnings.append(f"{app_key}: preserved worktree {app[field]}")
    if batch.get("state") == "released-builds-unverified":
        warnings.append(
            "a release build has not been observed for every app; rerun status to refresh"
        )
    return warnings


def _format_checks(checks: Any) -> str:
    if not isinstance(checks, list) or not checks:
        return "-"
    values = []
    for check in checks:
        if not isinstance(check, dict):
            values.append(str(check))
            continue
        name = check.get("name", "unknown")
        outcome = (
            check.get("conclusion")
            or check.get("state")
            or check.get("status")
            or "unknown"
        )
        values.append(f"{name}={outcome}")
    return ",".join(values)


def _summary_document(
    batch: dict[str, Any],
    extra_warnings: Sequence[str] = (),
    next_command_override: str | None = None,
) -> dict[str, Any]:
    document = copy.deepcopy(batch)
    document["rows"] = approval_rows(batch)
    document["warnings"] = [*extra_warnings, *_batch_warnings(batch)]
    document["next_command"] = next_command_override or _next_command(batch)
    return document


def _watch_complete(batch: dict[str, Any]) -> bool:
    for app_key in batch["selected_apps"]:
        app = batch["apps"][app_key]
        if app.get("tag_commit_sha"):
            phase = "codemagic"
        elif app.get("staging_sha"):
            phase = "staging"
        else:
            continue
        if app.get(f"{phase}_missing_checks"):
            return False
        if any(
            check["status"] != "completed"
            for check in app.get(f"{phase}_checks", {}).values()
        ):
            return False
        for details in app.get(f"{phase}_diagnosis", {}).values():
            if any(
                task["status"] in {"pending", "processing"}
                for task in details.get("publishing", [])
            ):
                return False
    return True


def _watch_status(operator: ReleaseOperator, batch_id: str, *, as_json: bool) -> None:
    previous = None
    while True:
        batch = operator.status(batch_id)
        if batch != previous:
            _print_result(batch, as_json=as_json)
            sys.stdout.flush()
            previous = batch
        if _watch_complete(batch):
            return
        operator.clock.sleep(operator.poll_policy.interval_seconds)


def _print_builds(record: dict[str, Any], phase: str, stream: TextIO) -> None:
    label = "Staging" if phase == "staging" else "Production"
    diagnosis = record.get(f"{phase}_diagnosis", {})
    for name, check in record.get(f"{phase}_checks", {}).items():
        state = check.get("build_status") or check.get("conclusion") or check["status"]
        step = f" | {check['active_step']}" if check.get("active_step") else ""
        source = " (GitHub commit check)" if check.get("source") == "github" else ""
        print(
            f"    {label} | {name} | {state}{step}{source} | {check['details_url']}",
            file=stream,
        )
        details = diagnosis.get(name, {})
        if details.get("failed_steps"):
            print(f"      Failed steps: {', '.join(details['failed_steps'])}", file=stream)
        for line in details.get("log_tail", []):
            print(f"      {line}", file=stream)
        for task in details.get("publishing", []):
            error = f" | {task['error']}" if task.get("error") else ""
            print(f"      {task['name']} | {task['status']}{error}", file=stream)
            for line in task.get("log_tail", []):
                print(f"        {line}", file=stream)
            if task.get("log_error"):
                print(f"        {task['log_error']}", file=stream)
        if error := details.get("log_error") or details.get("error"):
            print(f"      {error}", file=stream)
    if missing := record.get(f"{phase}_missing_checks"):
        print(f"    {label} | not observed: {', '.join(missing)}", file=stream)
    for build in diagnosis.get("missing", {}).get("unverified_builds", []):
        print(
            f"    {label} | commit unverified | {build['workflow']} | "
            f"{build['status']} | {build['details_url']}",
            file=stream,
        )
    if note := diagnosis.get("missing", {}).get("note"):
        print(f"    {label} | {note}", file=stream)
    for field in ("unavailable", "github_error"):
        if diagnosis.get(field):
            print(f"    {label} | {diagnosis[field]}", file=stream)


def _print_human(
    batch: dict[str, Any],
    extra_warnings: Sequence[str] = (),
    *,
    next_command_override: str | None = None,
    stream: TextIO | None = None,
) -> None:
    stream = stream or sys.stdout
    document = _summary_document(batch, extra_warnings, next_command_override)
    print(f"Batch: {document.get('batch_id', '<unknown>')}", file=stream)
    print(f"State: {document.get('state', '<unknown>')}", file=stream)
    print("Apps:", file=stream)
    for row in document["rows"]:
        fields = [
            row["app"],
            f"version={row.get('version') or '-'}",
            f"pr={row.get('url') or row.get('pr_number') or '-'}",
            f"checks={_format_checks(row.get('checks'))}",
            f"head={row.get('head_sha') or '-'}",
            f"staging={row.get('staging_sha') or '-'}",
            "staging-checks=" + _format_checks([
                {"name": name, **check}
                for name, check in row.get("staging_checks", {}).items()
            ]),
            "staging-missing=" + (",".join(row.get("staging_missing_checks", [])) or "-"),
            f"branches={' → '.join(row.get('branches', [])) or '-'}",
            f"submodule={row.get('submodule_sha') or '-'}",
            f"result={row.get('result') or '-'}",
        ]
        print("  " + " | ".join(fields), file=stream)
        record = document["apps"][row["app"]]
        _print_builds(record, "staging", stream)
        _print_builds(record, "codemagic", stream)
    if document.get("planned_release_merges"):
        print("Planned Release Please merges:", file=stream)
        for plan in document["planned_release_merges"]:
            print(
                "  "
                + f"{plan['repository']} PR #{plan['pull_request_number']} "
                + f"at {plan['head_sha']}: {shlex.join(plan['command'])}",
                file=stream,
            )
    print("Warnings:", file=stream)
    if document["warnings"]:
        for warning in document["warnings"]:
            print(f"  - {warning}", file=stream)
    else:
        print("  - none", file=stream)
    print(f"Next command: {document['next_command'] or 'none'}", file=stream)


def _print_result(
    batch: dict[str, Any],
    *,
    as_json: bool,
    warnings: Sequence[str] = (),
    next_command_override: str | None = None,
) -> None:
    if as_json:
        print(
            json.dumps(
                _summary_document(batch, warnings, next_command_override),
                sort_keys=True,
            )
        )
    else:
        _print_human(batch, warnings, next_command_override=next_command_override)


def _preflight_command(args: argparse.Namespace, *, preserve_dry_run: bool = False) -> str:
    """Retain explicit selection and authentication options in preflight recovery."""
    command = [*shlex.split(COMMAND_PREFIX), "preflight"]
    for key in args.apps or []:
        command += ["--app", key]
    if args.repository is not None:
        command += ["--repository", str(args.repository)]
    if args.git_auth != "default":
        command += ["--git-auth", args.git_auth]
    if preserve_dry_run and args.dry_run:
        command += ["--dry-run"]
    return shlex.join([*command, "--json"])


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    operator = build_operator(git_auth=args.git_auth)
    recovery_batch = getattr(args, "batch", None)
    warnings: list[str] = []
    next_command_override = None

    try:
        if args.command == "preflight":
            selected_apps = args.apps
            if len(selected_apps) < len(operator.inventory.apps):
                warning = "partial batch: fewer than all configured apps are selected"
                warnings.append(warning)
                print(f"Warning: {warning}", file=sys.stderr, flush=True)
            options = {}
            if args.repository is not None:
                options["repository_path"] = args.repository
            batch = operator.preflight(selected_apps, dry_run=args.dry_run, **options)
            if args.dry_run:
                warnings.append("dry-run preflight was not saved")
                next_command_override = _preflight_command(args)
        elif args.command == "prepare":
            if args.staging_only:
                warnings.append(
                    "staging-only: prepare pushes prepared dev to staging, starts configured "
                    "staging builds, and stops before promotion to release"
                )
            else:
                warnings.append(
                    "prepare pushes prepared dev to staging and starts configured "
                    "staging builds before promotion to release"
                )
            if args.dry_run:
                warnings.append(
                    "dry run only plans staging and promotion; staging CI, branch protection, "
                    "and webhooks must be ready before a real prepare"
                )
            batch = operator.prepare(
                args.batch, dry_run=args.dry_run, staging_only=args.staging_only
            )
        elif args.command == "release":
            if args.dry_run:
                warnings.append(
                    "dry run: approval was revalidated and no release merge ran"
                )
            batch = operator.release(args.batch, dry_run=args.dry_run)
        elif args.watch:
            _watch_status(operator, args.batch, as_json=args.as_json)
            return 0
        else:
            batch = operator.status(args.batch)
        _print_result(
            batch,
            as_json=args.as_json,
            warnings=warnings,
            next_command_override=next_command_override,
        )
        return 0
    except ReleaseError as error:
        saved = error.recovery_batch
        if saved is None and recovery_batch:
            try:
                saved = operator.store.load(recovery_batch)
            except (OSError, ValueError, ReleaseError):
                saved = None
        retry = (
            _preflight_command(args, preserve_dry_run=True)
            if saved is None and args.command == "preflight" else None
        )
        if args.as_json:
            recovery = _summary_document(saved) if saved is not None else None
            if error.recovery:
                recovery = {**(recovery or {}), **error.recovery}
            if retry:
                recovery = {**(recovery or {}), "next_command": retry}
            print(json.dumps({"error": str(error), "recovery": recovery}, sort_keys=True))
        else:
            print(f"Release failed: {error}", file=sys.stderr)
            if saved is not None:
                _print_human(saved, stream=sys.stderr)
            elif retry:
                print(f"Next command: {retry}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
