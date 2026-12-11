"""Inventory and on-disk state helpers for mobile release batches."""

from __future__ import annotations

import base64
import binascii
import json
import os
import re
import shlex
import subprocess
import tempfile
import time
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Mapping, Protocol, Sequence
from urllib.parse import urlsplit

import codemagic


_PROMOTED_COMMIT_LIMIT = 20
_LOCKFILE = "pubspec.lock"
_CHECKS_NOT_PASSING = "release pull request checks are not passing"
_CARRIED_SUBJECT_LIMIT = 20
# Captures the type and summary while dropping any breaking marker, so a bump
# commit rendered from these can never read as a breaking change.
_CONVENTIONAL_SUBJECT = re.compile(
    r"(?P<type>feat|fix)(?:\([^)]*\))?!?:\s*(?P<summary>.+)"
)

PACKAGES_REPOSITORY = "MarketplaceSoftware/packages"
_LOG_TAIL_LINES = 15
_NO_BUILD_NOTE = (
    "If the workflow stays unobserved, check Codemagic configuration validation "
    "and webhook delivery for the trigger."
)
_FAILING_CONCLUSIONS = {"failure", "cancelled", "timed_out"}
_CODEMAGIC_CONCLUSIONS = {
    "finished": "success",
    "failed": "failure",
    "canceled": "cancelled",
    "timeout": "timed_out",
    "skipped": "skipped",
}


class ReleaseError(RuntimeError):
    """Report a release guard failure without exposing process credentials."""

    def __init__(
        self,
        message: str,
        *,
        recovery_batch: dict[str, Any] | None = None,
        recovery: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.recovery_batch = recovery_batch
        self.recovery = recovery


@dataclass(frozen=True)
class CommandResult:
    returncode: int
    stdout: str
    stderr: str


class Runner(Protocol):
    def run(
        self,
        args: Sequence[str],
        *,
        cwd: Path | None = None,
        mutates: bool = False,
    ) -> CommandResult: ...


class Clock(Protocol):
    def monotonic(self) -> float: ...

    def sleep(self, seconds: float) -> None: ...


class SystemClock:
    def monotonic(self) -> float:
        return time.monotonic()

    def sleep(self, seconds: float) -> None:
        time.sleep(seconds)


@dataclass(frozen=True)
class PollPolicy:
    interval_seconds: float = 5.0
    timeout_seconds: float = 300.0
    # Preparation checks include the staging builds, which run for tens of
    # minutes; poll them gently and without a deadline, as `--watch` did.
    checks_interval_seconds: float = 30.0


class SubprocessRunner:
    def __init__(self, *, git_auth: str = "default") -> None:
        self.git_auth = git_auth

    def run(
        self,
        args: Sequence[str],
        *,
        cwd: Path | None = None,
        mutates: bool = False,
    ) -> CommandResult:
        options = {}
        if args[0] == "git" and self.git_auth == "gh":
            environ = dict(os.environ)
            count = int(environ.get("GIT_CONFIG_COUNT", "0"))
            config = (
                ("url.https://github.com/.insteadOf", "git@github.com:"),
                ("credential.https://github.com.helper", ""),
                ("credential.https://github.com.helper", "!gh auth git-credential"),
            )
            for offset, (key, value) in enumerate(config, start=count):
                environ[f"GIT_CONFIG_KEY_{offset}"] = key
                environ[f"GIT_CONFIG_VALUE_{offset}"] = value
            environ["GIT_CONFIG_COUNT"] = str(count + len(config))
            options["env"] = environ
        completed = subprocess.run(
            list(args), cwd=cwd, text=True, capture_output=True, check=False, **options
        )
        return CommandResult(completed.returncode, completed.stdout, completed.stderr)


@dataclass(frozen=True)
class AppConfig:
    key: str
    display_name: str
    repository: str
    directory: str
    dev_branch: str
    staging_branch: str
    release_branch: str
    submodule_path: str
    submodule_branch: str
    release_label: str
    release_manifest: str
    staging_checks: tuple[str, ...] | None = None
    codemagic_checks: tuple[str, ...] | None = None
    runbook: str | None = None
    staging_fast_forward_only: bool = False


@dataclass(frozen=True)
class Inventory:
    workspace_root_env: str
    default_workspace_root: str
    codemagic_checks: tuple[str, ...]
    staging_checks: tuple[str, ...]
    apps: dict[str, AppConfig]


class BatchStore:
    """Persist release batches as private, atomically replaced JSON files."""

    def __init__(self, root: Path) -> None:
        self.root = root

    def save(self, batch: dict[str, Any]) -> Path:
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        batch_id = batch["batch_id"]
        destination = self._path_for(batch_id)

        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=self.root, prefix=f".{batch_id}.", suffix=".tmp", delete=False
        ) as temporary:
            json.dump(batch, temporary, indent=2, sort_keys=True)
            temporary.write("\n")
            temporary_path = Path(temporary.name)

        try:
            os.chmod(temporary_path, 0o600)
            os.replace(temporary_path, destination)
        finally:
            if temporary_path.exists():
                temporary_path.unlink()

        return destination

    def load(self, batch_id: str) -> dict[str, Any]:
        with self._path_for(batch_id).open(encoding="utf-8") as source:
            return json.load(source)

    def _path_for(self, batch_id: str) -> Path:
        if not batch_id or Path(batch_id).name != batch_id:
            raise ValueError("batch_id must be a filename, not a path")
        return self.root / f"{batch_id}.json"


def load_inventory(path: Path) -> Inventory:
    with path.open(encoding="utf-8") as source:
        data = json.load(source)

    defaults = data["defaults"]
    apps = {
        key: AppConfig(key=key, **{**defaults, **app})
        for key, app in data["apps"].items()
    }
    return Inventory(
        workspace_root_env=data["workspace_root_env"],
        default_workspace_root=data["default_workspace_root"],
        codemagic_checks=tuple(data["codemagic_checks"]),
        staging_checks=tuple(data["staging_checks"]),
        apps=apps,
    )


def new_batch(selected_apps: Sequence[str], now: str | None = None) -> dict[str, Any]:
    """Create a pending batch with independent pending records for each app."""
    app_keys = list(selected_apps)
    return {
        "schema_version": 1,
        "batch_id": uuid.uuid4().hex,
        "state": "pending",
        "created_at": now or datetime.now(UTC).isoformat().replace("+00:00", "Z"),
        "selected_apps": app_keys,
        "apps": {app_key: {"state": "pending"} for app_key in app_keys},
    }


class ReleaseOperator:
    """Guard phase-oriented mobile release reads and writes."""

    def __init__(
        self,
        inventory: Inventory,
        store: BatchStore,
        *,
        runner: Runner | None = None,
        environ: Mapping[str, str] | None = None,
        clock: Clock | None = None,
        poll_policy: PollPolicy | None = None,
    ) -> None:
        self.inventory = inventory
        self.store = store
        self.runner = runner or SubprocessRunner()
        self.environ = dict(os.environ if environ is None else environ)
        self.clock = clock or SystemClock()
        self.poll_policy = poll_policy or PollPolicy()
        self._codemagic_app_ids: dict[str, str] = {}
        self._codemagic_failure_logs: dict[tuple[str, str, str], list[str]] = {}

    def preflight(
        self, app_keys: Sequence[str], dry_run: bool = False, *,
        repository_path: Path | None = None,
    ) -> dict[str, Any]:
        selected_apps = list(app_keys)
        self._validate_selection(selected_apps)
        if repository_path is not None and len(selected_apps) != 1:
            raise ReleaseError("--repository requires exactly one explicitly selected app")
        self._run(
            ["gh", "auth", "status", "--hostname", "github.com"],
            repository="GitHub",
        )

        if repository_path is None:
            repositories = self._discover_repositories(self._workspace_root(), selected_apps)
        else:
            path = repository_path.expanduser().resolve()
            if not path.is_dir() or not (path / ".git").exists():
                raise ReleaseError("--repository must name a Git checkout or worktree")
            self._verify_repository_origin(self.inventory.apps[selected_apps[0]], path)
            repositories = {selected_apps[0]: path}

        for app_key in selected_apps:
            self._verify_repository_permission(self.inventory.apps[app_key])
        for app_key in selected_apps:
            self._reject_conflicting_deployment_worktrees(
                self.inventory.apps[app_key], repositories[app_key]
            )
        batch = new_batch(selected_apps)
        batch["workflow"] = "managed-release"

        for app_key in selected_apps:
            app = self.inventory.apps[app_key]
            repository_path = repositories[app_key]
            app_record = self._preflight_app(app, repository_path)
            if app_record["packages_pointer_sha"] != app_record["packages_sha"]:
                self._verify_deployment_worktree_is_ignored(app, repository_path)
            batch["apps"][app_key] = app_record
            app_record["routing"] = self._routing_snapshot(app)

        batch["state"] = "preflight-complete"
        if not dry_run:
            self.store.save(batch)
        return batch

    def prepare(
        self,
        batch_id: str,
        dry_run: bool = False,
        staging_only: bool = False,
    ) -> dict[str, Any]:
        """Update development pointers and merge each exact promotion PR.

        With [staging_only] the batch stops once staging carries the prepared
        commit, so a staging build can be proven before anything reaches the
        release branch. Resuming the same batch with a plain prepare promotes
        it; the bump is not repeated, because the completed preparation is
        still current.
        """
        batch = self.store.load(batch_id)
        self._validate_batch(batch)
        if batch.get("state") not in {
            "preflight-complete",
            "prepare-in-progress",
            "prepare-failed",
            "prepare-complete",
            "staging-complete",
        }:
            raise ReleaseError(f"batch {batch_id}: prepare is not allowed from its current state")

        batch["state"] = "prepare-in-progress"
        for app_key in batch["selected_apps"]:
            app = self.inventory.apps[app_key]
            app_record = batch["apps"][app_key]
            self._initialize_preparation_record(app_record)
            try:
                if app_record.get("staging_sha"):
                    self._staging_checkout(app, app_record)
                if self._completed_preparation_is_current(app, app_record):
                    if not dry_run:
                        self._refresh_staging(app, app_record)
                    continue
                staging_recorded = app_record.get("staging_push_attempted") or (
                    app_record.get("staging_push") in {"pushed", "unchanged"} and app_record.get("staging_sha")
                )
                if not staging_recorded:
                    self._prepare_development_pointer(batch, app, app_record, dry_run=dry_run)
                self._publish_staging(batch, app, app_record, dry_run=dry_run)
                if staging_only:
                    if not dry_run:
                        self._verify_staging(batch, app, app_record)
                    continue
                if not dry_run:
                    self._check_staging_before_promotion(batch, app, app_record)
                self._promote_development(
                    batch,
                    app,
                    app_record,
                    dry_run=dry_run,
                )
            except ReleaseError as error:
                app_record["status"] = "failed"
                app_record["state"] = "prepare-failed"
                app_record["error"] = str(error)
                batch["state"] = "prepare-failed"
                if not dry_run:
                    self.store.save(batch)
                error.recovery_batch = batch
                raise

        if dry_run:
            batch["state"] = "dry-run-complete"
            return batch
        if staging_only:
            batch["state"] = "staging-complete"
            self.store.save(batch)
            return batch
        batch["state"] = "prepare-complete"
        self.store.save(batch)
        return self.discover_versions(batch)

    def discover_versions(self, batch: dict[str, Any]) -> dict[str, Any]:
        """Snapshot Release Please proposals for one human approval decision."""
        if batch.get("state") not in {"prepare-complete", "awaiting-approval"}:
            raise ReleaseError(
                f"batch {batch.get('batch_id', '<unknown>')}: version discovery is not allowed "
                "from its current state"
            )

        for app_key in batch["selected_apps"]:
            app = self.inventory.apps[app_key]
            app_record = batch["apps"][app_key]
            if app_record.get("skip_reason"):
                continue
            if app_record.get("status") != "prepared":
                raise ReleaseError(
                    f"repository {app.repository}: preparation is incomplete"
                )

            self._wait_for_release_workflow(app, app_record["release_sha"])
            pull_requests = self._list_release_pull_requests(app)
            if not pull_requests:
                app_record.update(
                    {
                        "state": "awaiting-approval",
                        "status": "skipped",
                        "skip_reason": "no releasable changes",
                        "result": "no releasable changes",
                        "unreleased_commits": self._promoted_commit_subjects(
                            app, app_record
                        ),
                    }
                )
                self.store.save(batch)
                continue

            pull_request = pull_requests[0]
            head_sha = pull_request.get("headRefOid")
            if not _is_sha(head_sha or ""):
                raise ReleaseError(
                    f"repository {app.repository}: invalid Release Please pull request head"
                )
            version = self._manifest_version_at_head(app, head_sha)
            app_record.update(
                {
                    "state": "awaiting-approval",
                    "status": "prepared",
                    "version": version,
                    "release_pr_number": pull_request["number"],
                    "release_pr_url": pull_request["url"],
                    "release_pr_base": pull_request["baseRefName"],
                    "release_pr_labels": _release_label_names(
                        pull_request["labels"]
                    ),
                    "release_pr_checks": pull_request.get("statusCheckRollup", []),
                    "release_pr_head_sha": head_sha,
                    "submodule_sha": app_record["packages_sha"],
                    "result": "ready for approval",
                }
            )
            self.store.save(batch)

        batch["state"] = "awaiting-approval"
        self.store.save(batch)
        return batch

    def release(self, batch_id: str, dry_run: bool = False) -> dict[str, Any]:
        """Merge an unchanged approval snapshot and verify release build startup."""
        batch = self.store.load(batch_id)
        self._validate_batch(batch)
        allowed_states = {
            "awaiting-approval",
            "partial-release",
            "release-failed",
            "released-builds-unverified",
        }
        if batch.get("state") not in allowed_states:
            raise ReleaseError(
                f"batch {batch_id}: release is not allowed from its current state"
            )

        for app_key in batch["selected_apps"]:
            self._refresh_staging(self.inventory.apps[app_key], batch["apps"][app_key])

        included = [
            app_key
            for app_key in batch["selected_apps"]
            if not batch["apps"][app_key].get("skip_reason")
        ]
        unfinished = []
        approval_changed = False
        checks_blocked = False
        for app_key in included:
            app = self.inventory.apps[app_key]
            app_record = batch["apps"][app_key]
            release_merge = app_record.get("release_merge")
            if release_merge in {"merged", "merge-unverified"}:
                merge_sha = self._confirm_recorded_release_merge(
                    app,
                    app_record,
                    require_recorded_sha=release_merge == "merged",
                )
                if release_merge == "merge-unverified":
                    app_record.update(
                        {
                            "release_merge": "merged",
                            "release_merge_sha": merge_sha,
                            "state": "release-merged",
                            "status": "released",
                            "error": None,
                            "result": "Release Please pull request merged",
                        }
                    )
                    if not dry_run:
                        self.store.save(batch)
                continue

            snapshot = self._current_release_snapshot(app, app_record)
            if self._merged_snapshot_matches_approval(app, app_record, snapshot):
                app_record.update(
                    {
                        "release_merge": "merged",
                        "release_merge_sha": snapshot["release_pr_merge_sha"],
                        "state": "release-merged",
                        "status": "released",
                        "error": None,
                        "result": "Release Please pull request merged",
                    }
                )
                if not dry_run:
                    self.store.save(batch)
                continue
            if not self._approval_snapshot_matches(app, app_record, snapshot):
                self._replace_approval_snapshot(app_record, snapshot)
                approval_changed = True
            elif not _release_checks_allow_merge(snapshot):
                self._replace_approval_snapshot(
                    app_record, snapshot, result=_CHECKS_NOT_PASSING
                )
                checks_blocked = True
            unfinished.append((app, app_record))

        if approval_changed or checks_blocked:
            batch["state"] = "awaiting-approval"
            if not dry_run:
                self.store.save(batch)
            raise ReleaseError(
                f"batch {batch_id}: approval snapshot changed; review and approve again"
                if approval_changed
                else f"batch {batch_id}: {_CHECKS_NOT_PASSING}",
                recovery_batch=batch,
            )

        if dry_run:
            batch["planned_release_merges"] = [
                {
                    "repository": app.repository,
                    "pull_request_number": app_record["release_pr_number"],
                    "head_sha": app_record["release_pr_head_sha"],
                    "command": _guarded_merge_command(
                        app.repository,
                        str(app_record["release_pr_number"]),
                        app_record["release_pr_head_sha"],
                    ),
                }
                for app, app_record in unfinished
            ]
            return batch

        for app, app_record in unfinished:
            number = str(app_record["release_pr_number"])
            merge_command = _guarded_merge_command(
                app.repository,
                number,
                app_record["release_pr_head_sha"],
            )
            merge_result = self.runner.run(merge_command, mutates=True)
            if merge_result.returncode != 0:
                self._record_release_failure(
                    batch,
                    app_record,
                    self._command_error(app.repository, merge_command, merge_result),
                )

            app_record.update(
                {
                    "release_merge": "merge-unverified",
                    "state": "release-merge-unverified",
                    "status": "pending",
                    "result": "Release Please merge confirmation pending",
                }
            )
            self.store.save(batch)
            try:
                merged_pull_request = self._read_release_pull_request(app, number)
                merge_sha = self._merged_pull_request_sha(app, merged_pull_request)
            except ReleaseError as error:
                app_record["error"] = str(error)
                batch["state"] = "partial-release"
                self.store.save(batch)
                raise ReleaseError(
                    f"batch {batch_id}: partial release: {error}"
                ) from error

            app_record.update(
                {
                    "release_merge": "merged",
                    "release_merge_sha": merge_sha,
                    "state": "release-merged",
                    "status": "released",
                    "error": None,
                    "result": "Release Please pull request merged",
                }
            )
            self.store.save(batch)

        builds_unverified = False
        for app_key in included:
            app = self.inventory.apps[app_key]
            app_record = batch["apps"][app_key]
            try:
                verified = self._verify_release(batch, app, app_record)
            except ReleaseError as error:
                app_record.update(
                    {
                        "state": "release-failed",
                        "status": "failed",
                        "error": str(error),
                    }
                )
                batch["state"] = "release-failed"
                self.store.save(batch)
                raise
            builds_unverified = builds_unverified or not verified
            self.store.save(batch)

        batch["state"] = (
            "released-builds-unverified" if builds_unverified else "released"
        )
        self.store.save(batch)
        return batch

    def status(self, batch_id: str) -> dict[str, Any]:
        """Refresh build observations without saving or changing remote state."""
        batch = self.store.load(batch_id)
        self._validate_batch(batch)
        all_observed = True
        for app_key in batch["selected_apps"]:
            app = self.inventory.apps[app_key]
            record = batch["apps"][app_key]
            self._refresh_staging(app, record)
            if record.get("skip_reason"):
                continue
            if record.get("tag") and record.get("tag_commit_sha"):
                observed = self._refresh_release_builds(app, record)
                all_observed = all_observed and observed
            else:
                all_observed = False
        if batch["state"] == "released-builds-unverified" and all_observed:
            batch["state"] = "released"
        return batch

    def _current_release_snapshot(
        self, app: AppConfig, app_record: dict[str, Any]
    ) -> dict[str, Any]:
        pull_request = self._read_release_pull_request(
            app, str(app_record["release_pr_number"])
        )
        head_sha = pull_request.get("headRefOid")
        version = None
        if isinstance(head_sha, str) and _is_sha(head_sha):
            version = self._manifest_version_at_head(app, head_sha)
        return {
            "repository": app.repository,
            "release_pr_number": pull_request.get("number"),
            "release_pr_url": pull_request.get("url"),
            "release_pr_state": pull_request.get("state"),
            "release_pr_base": pull_request.get("baseRefName"),
            "release_pr_labels": _release_label_names(
                pull_request.get("labels", [])
            ),
            "release_pr_checks": pull_request.get("statusCheckRollup", []),
            "release_pr_mergeable": pull_request.get("mergeable"),
            "release_pr_head_sha": head_sha,
            "release_pr_merge_sha": (
                pull_request["mergeCommit"].get("oid")
                if isinstance(pull_request.get("mergeCommit"), dict)
                else None
            ),
            "version": version,
        }

    def _read_release_pull_request(
        self, app: AppConfig, number: str
    ) -> dict[str, Any]:
        response = self._load_json(
            self._run(
                [
                    "gh",
                    "pr",
                    "view",
                    number,
                    "--repo",
                    app.repository,
                    "--json",
                    "number,url,state,headRefOid,baseRefName,labels,statusCheckRollup,mergeable,mergeCommit",
                ],
                repository=app.repository,
            ).stdout,
            repository=app.repository,
            subject="Release Please pull request response",
        )
        if not isinstance(response, dict):
            raise ReleaseError(
                f"repository {app.repository}: invalid Release Please pull request response"
            )
        return response

    @staticmethod
    def _approval_snapshot_matches(
        app: AppConfig,
        app_record: dict[str, Any],
        snapshot: dict[str, Any],
    ) -> bool:
        labels = snapshot["release_pr_labels"]
        checks = snapshot["release_pr_checks"]
        return (
            app_record.get("repository") == app.repository
            and snapshot["release_pr_number"] == app_record.get("release_pr_number")
            and snapshot["release_pr_state"] == "OPEN"
            and snapshot["release_pr_base"] == app_record.get("release_pr_base")
            and labels == app_record.get("release_pr_labels")
            and snapshot["release_pr_base"] == app.release_branch
            and isinstance(labels, list)
            and app.release_label in labels
            and snapshot["version"] == app_record.get("version")
            and snapshot["release_pr_head_sha"]
            == app_record.get("release_pr_head_sha")
            and checks == app_record.get("release_pr_checks")
        )

    @staticmethod
    def _merged_snapshot_matches_approval(
        app: AppConfig,
        app_record: dict[str, Any],
        snapshot: dict[str, Any],
    ) -> bool:
        merge_sha = snapshot["release_pr_merge_sha"]
        return (
            snapshot["release_pr_state"] == "MERGED"
            and app_record.get("repository") == app.repository
            and snapshot["release_pr_number"] == app_record.get("release_pr_number")
            and snapshot["release_pr_base"] == app_record.get("release_pr_base")
            and snapshot["release_pr_base"] == app.release_branch
            and snapshot["release_pr_head_sha"]
            == app_record.get("release_pr_head_sha")
            and snapshot["version"] == app_record.get("version")
            and isinstance(merge_sha, str)
            and _is_sha(merge_sha)
        )

    @staticmethod
    def _replace_approval_snapshot(
        app_record: dict[str, Any],
        snapshot: dict[str, Any],
        result: str = "approval snapshot changed",
    ) -> None:
        app_record.update(snapshot)
        app_record.update(
            {
                "state": "awaiting-approval",
                "status": "prepared",
                "result": result,
            }
        )

    def _confirm_recorded_release_merge(
        self,
        app: AppConfig,
        app_record: dict[str, Any],
        *,
        require_recorded_sha: bool = True,
    ) -> str:
        pull_request = self._read_release_pull_request(
            app, str(app_record["release_pr_number"])
        )
        merge_sha = self._merged_pull_request_sha(app, pull_request)
        if require_recorded_sha and merge_sha != app_record.get("release_merge_sha"):
            raise ReleaseError(
                f"repository {app.repository}: recorded release merge changed"
            )
        return merge_sha

    @staticmethod
    def _merged_pull_request_sha(
        app: AppConfig, pull_request: dict[str, Any]
    ) -> str:
        merge_commit = pull_request.get("mergeCommit")
        merge_sha = merge_commit.get("oid") if isinstance(merge_commit, dict) else None
        if pull_request.get("state") != "MERGED" or not isinstance(
            merge_sha, str
        ) or not _is_sha(merge_sha):
            raise ReleaseError(
                f"repository {app.repository}: Release Please merge was not confirmed"
            )
        return merge_sha

    def _record_release_failure(
        self,
        batch: dict[str, Any],
        app_record: dict[str, Any],
        error: str,
    ) -> None:
        app_record.update(
            {
                "release_merge": "failed",
                "state": "release-failed",
                "status": "failed",
                "error": error,
            }
        )
        partial = any(
            record.get("release_merge") == "merged"
            for record in batch["apps"].values()
        )
        batch["state"] = "partial-release" if partial else "release-failed"
        self.store.save(batch)
        description = "partial release" if partial else "release failed"
        raise ReleaseError(f"batch {batch['batch_id']}: {description}: {error}")

    def _verify_release(
        self,
        batch: dict[str, Any],
        app: AppConfig,
        app_record: dict[str, Any],
    ) -> bool:
        version = app_record["version"]
        tag = f"v{version}"
        merge_sha = app_record["release_merge_sha"]
        tag_commit_sha = self._resolve_tag_commit(app, tag)
        if tag_commit_sha != merge_sha:
            raise ReleaseError(
                f"repository {app.repository}: tag does not match release merge"
            )

        release_result = self.runner.run(
            [
                "gh",
                "release",
                "view",
                tag,
                "--repo",
                app.repository,
                "--json",
                "tagName,url",
            ],
            mutates=False,
        )
        if release_result.returncode != 0:
            raise ReleaseError(
                f"repository {app.repository}: matching GitHub release is unavailable"
            )
        release = self._load_json(
            release_result.stdout,
            repository=app.repository,
            subject="GitHub release response",
        )
        if (
            not isinstance(release, dict)
            or release.get("tagName") != tag
            or not isinstance(release.get("url"), str)
        ):
            raise ReleaseError(
                f"repository {app.repository}: invalid matching GitHub release"
            )

        app_record.update(
            {
                "tag": tag,
                "tag_commit_sha": tag_commit_sha,
                "tag_url": release["url"],
                "commit_url": f"https://github.com/{app.repository}/commit/{tag_commit_sha}",
            }
        )
        self.store.save(batch)
        return self._refresh_release_builds(app, app_record, record_result=True)

    def _refresh_release_builds(
        self, app: AppConfig, app_record: dict[str, Any], *, record_result: bool = False
    ) -> bool:
        wanted = self._checks(app)
        checks, missing, diagnosis = self._observe_codemagic(
            app, app_record["tag_commit_sha"], wanted, tag=app_record["tag"]
        )
        app_record.update(
            codemagic_checks=checks,
            codemagic_missing_checks=missing,
            codemagic_diagnosis=diagnosis,
        )
        if checks:
            app_record["build_verification"] = "started" if missing else "verified"
        if record_result and not checks:
            app_record["build_verification"] = "unverified"
        if record_result or (app_record.get("state") == "released-builds-unverified" and checks):
            app_record.update(
                state="released" if checks else "released-builds-unverified",
                status="released",
                error=None,
                result=(
                    "released; Codemagic builds observed"
                    if checks else "released; no Codemagic build observed yet"
                ),
            )
        return bool(checks)

    def _verify_staging(
        self,
        batch: dict[str, Any],
        app: AppConfig,
        app_record: dict[str, Any],
    ) -> bool:
        """Observe the staging builds the fast-forward push started."""
        if not app_record.get("staging_sha"):
            return False
        self._refresh_staging(app, app_record)
        checks = app_record["staging_checks"]
        missing = app_record["staging_missing_checks"]
        failed = app_record["staging_failed_checks"]
        diagnosis = app_record["staging_diagnosis"]
        app_record.update(
            {
                "state": "staging-complete",
                "status": "staged",
                "error": None,
                "result": _staging_result(checks, missing, failed, diagnosis),
            }
        )
        self.store.save(batch)
        return bool(checks) and not missing and not failed

    def _refresh_staging(
        self, app: AppConfig, app_record: dict[str, Any]
    ) -> None:
        """Replace check observations for the saved staging SHA, preserving lifecycle state."""
        staging_sha = app_record.get("staging_sha")
        if not staging_sha:
            return
        checks, missing, diagnosis = self._observe_codemagic(
            app, staging_sha, self._checks(app, staging=True)
        )
        failed = sorted(
            name
            for name, check in checks.items()
            if check.get("conclusion") in _FAILING_CONCLUSIONS
        )
        app_record.update(
            {
                "staging_checks": checks,
                "staging_missing_checks": missing,
                "staging_failed_checks": failed,
                "staging_diagnosis": diagnosis,
            }
        )
        if app_record.get("status") == "staged":
            app_record["result"] = _staging_result(checks, missing, failed, diagnosis)

    def _check_staging_before_promotion(
        self, batch: dict[str, Any], app: AppConfig, app_record: dict[str, Any]
    ) -> None:
        """Save current staging observations and refuse an observed failure."""
        self._refresh_staging(app, app_record)
        self.store.save(batch)
        if app_record.get("staging_failed_checks"):
            raise ReleaseError(
                f"repository {app.repository}: staging checks failed: "
                + ", ".join(app_record["staging_failed_checks"])
            )
        if error := app_record.get("staging_diagnosis", {}).get("github_error"):
            raise ReleaseError(error)

    def _observe_codemagic(
        self,
        app: AppConfig,
        commit_sha: str,
        wanted: Sequence[str],
        *,
        tag: str | None = None,
    ) -> tuple[dict[str, dict[str, Any]], list[str], dict[str, Any]]:
        checks: dict[str, dict[str, Any]] = {}
        diagnosis: dict[str, Any] = {}
        unverified: list[dict[str, Any]] = []
        client = self._codemagic_client()
        app_id = None
        if client is not None:
            try:
                app_id = self._codemagic_app_id(client, app)
                if app_id is None:
                    diagnosis["unavailable"] = "no Codemagic application matched"
                else:
                    for build in client.builds_for_ref(app_id, app.staging_branch, tag=tag):
                        config = build.get("config")
                        name = config.get("name") if isinstance(config, dict) else None
                        build_id, status = build.get("_id"), build.get("status")
                        if not isinstance(build_id, str) or not isinstance(status, str):
                            continue
                        commit = build.get("commit")
                        sha = commit.get("hash") if isinstance(commit, dict) else None
                        if name not in wanted or sha != commit_sha:
                            if not sha and (name is None or name in wanted) and status in {
                                "initializing", "queued", "waiting"
                            }:
                                unverified.append({
                                    "workflow": name or build.get("fileWorkflowId"),
                                    "status": status,
                                    "details_url": f"https://codemagic.io/app/{app_id}/build/{build_id}",
                                })
                            continue
                        if name in checks:
                            continue
                        checks[name], details = self._codemagic_build_feedback(
                            client, app_id, build_id, build
                        )
                        if details:
                            diagnosis[name] = details
                        if len(checks) == len(wanted):
                            break
            except codemagic.CodemagicError as error:
                diagnosis["unavailable"] = str(error)

        if len(checks) < len(wanted):
            try:
                github = self._github_codemagic_checks(
                    app, commit_sha, set(wanted) - checks.keys()
                )
            except ReleaseError as error:
                diagnosis["github_error"] = str(error)
                github = {}
            for name, check in github.items():
                reference = codemagic.build_reference(check.get("details_url"))
                if client and reference:
                    if app_id and reference.app_id != app_id:
                        continue
                    try:
                        build = client.build(reference.build_id)
                    except codemagic.CodemagicError as error:
                        diagnosis[name] = {"error": str(error)}
                    else:
                        if tag:
                            ref_matches = build.get("tag") == tag
                        else:
                            ref_matches = build.get("branch") == app.staging_branch and not build.get("tag")
                        commit = build.get("commit")
                        if (
                            not ref_matches
                            or not isinstance(commit, dict)
                            or commit.get("hash") != commit_sha
                        ):
                            continue
                        check, details = self._codemagic_build_feedback(
                            client, reference.app_id, reference.build_id, build
                        )
                        if details:
                            diagnosis[name] = details
                checks[name] = check

        missing = [name for name in wanted if name not in checks]
        if missing:
            diagnosis["missing"] = {"workflows": missing}
            if unverified:
                diagnosis["missing"]["unverified_builds"] = unverified
            else:
                diagnosis["missing"]["note"] = _NO_BUILD_NOTE
        if client is None:
            diagnosis["unavailable"] = (
                "no Codemagic API token; set CODEMAGIC_API_TOKEN or use the "
                "login keychain entry of the same name"
            )
        return checks, missing, diagnosis

    def _codemagic_build_feedback(
        self, client: codemagic.CodemagicClient, app_id: str, build_id: str,
        build: dict[str, Any],
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        state = build["status"]
        conclusion = _CODEMAGIC_CONCLUSIONS.get(state)
        check = {
            "status": "completed" if conclusion else state,
            "conclusion": conclusion,
            "details_url": f"https://codemagic.io/app/{app_id}/build/{build_id}",
            "build_status": state,
            "source": "codemagic",
        }
        for action in build.get("buildActions") or []:
            if action.get("status") in {"running", "in_progress"}:
                check["active_step"] = action.get("name")
        diagnosis: dict[str, Any] = {}
        publishing = []
        for task in build.get("appStoreConnectTasks") or []:
            entry = {
                "name": task.get("name"),
                "status": task.get("status"),
                "error": self._codemagic_log_text(client, task.get("errorMessage") or "") or None,
            }
            if task.get("status") == "failed" and (task_id := task.get("_id")):
                entry.update(self._codemagic_log_tail(client, build_id, "task", task_id))
            publishing.append(entry)
        if publishing:
            diagnosis["publishing"] = publishing
        if conclusion not in _FAILING_CONCLUSIONS:
            return check, diagnosis

        steps = codemagic.failed_steps(build)
        diagnosis.update(
            build_status=state,
            version=build.get("version"),
            failed_steps=[step.get("name") for step in steps],
        )
        if steps and (step_id := steps[-1].get("_id")):
            diagnosis.update(self._codemagic_log_tail(client, build_id, "step", step_id))
        return check, diagnosis

    def _codemagic_log_tail(
        self, client: codemagic.CodemagicClient, build_id: str, kind: str, item_id: str
    ) -> dict[str, Any]:
        key = (build_id, kind, item_id)
        try:
            if key not in self._codemagic_failure_logs:
                log = client.build_log(build_id, kind, item_id)
                self._codemagic_failure_logs[key] = _log_tail(
                    self._codemagic_log_text(client, log)
                )
        except codemagic.CodemagicError as error:
            return {"log_error": str(error)}
        return {"log_tail": self._codemagic_failure_logs[key]}

    def _codemagic_log_text(self, client: codemagic.CodemagicClient, text: str) -> str:
        return self._redact(text.replace(client.token, "<redacted>"))

    def _codemagic_app_id(
        self, client: codemagic.CodemagicClient, app: AppConfig
    ) -> str | None:
        if app.repository in self._codemagic_app_ids:
            return self._codemagic_app_ids[app.repository]
        app_id = client.application_for_repository(app.repository)
        if app_id:
            self._codemagic_app_ids[app.repository] = app_id
        return app_id

    def _codemagic_client(self) -> "codemagic.CodemagicClient | None":
        """The diagnostics client, or None when no token is configured."""
        if not hasattr(self, "_codemagic_cached"):
            token = codemagic.resolve_token(dict(self.environ))
            self._codemagic_cached = (
                codemagic.CodemagicClient(token) if token else None
            )
        return self._codemagic_cached

    def _resolve_tag_commit(self, app: AppConfig, tag: str) -> str:
        command = ["gh", "api", f"repos/{app.repository}/git/ref/tags/{tag}"]
        deadline = self.clock.monotonic() + self.poll_policy.timeout_seconds
        while True:
            # Release Please tags after its pull request merges, so the tag is
            # absent for a moment rather than wrong.
            result = self.runner.run(command)
            if result.returncode == 0:
                break
            if self.clock.monotonic() >= deadline:
                raise ReleaseError(
                    self._command_error(app.repository, command, result)
                )
            self.clock.sleep(self.poll_policy.interval_seconds)
        reference = self._load_json(
            result.stdout,
            repository=app.repository,
            subject="tag reference response",
        )
        if not isinstance(reference, dict) or not isinstance(
            reference.get("object"), dict
        ):
            raise ReleaseError(f"repository {app.repository}: invalid tag reference")
        target = reference["object"]
        seen = set()
        while target.get("type") == "tag":
            tag_sha = target.get("sha")
            if not isinstance(tag_sha, str) or not _is_sha(tag_sha) or tag_sha in seen:
                raise ReleaseError(f"repository {app.repository}: invalid annotated tag")
            seen.add(tag_sha)
            tag_object = self._load_json(
                self._run(
                    ["gh", "api", f"repos/{app.repository}/git/tags/{tag_sha}"],
                    repository=app.repository,
                ).stdout,
                repository=app.repository,
                subject="annotated tag response",
            )
            if not isinstance(tag_object, dict) or not isinstance(
                tag_object.get("object"), dict
            ):
                raise ReleaseError(
                    f"repository {app.repository}: invalid annotated tag"
                )
            target = tag_object["object"]
        commit_sha = target.get("sha")
        if target.get("type") != "commit" or not isinstance(
            commit_sha, str
        ) or not _is_sha(commit_sha):
            raise ReleaseError(f"repository {app.repository}: tag does not resolve to a commit")
        return commit_sha

    def _github_codemagic_checks(
        self, app: AppConfig, commit_sha: str, expected: set[str]
    ) -> dict[str, dict[str, Any]]:
        command = ["gh", "api", f"repos/{app.repository}/commits/{commit_sha}/check-runs"]
        response = self._load_json(
            self._run(command, repository=app.repository).stdout,
            repository=app.repository,
            subject="commit check run response",
        )
        if not isinstance(response, dict) or not isinstance(response.get("check_runs"), list):
            raise ReleaseError(
                f"repository {app.repository}: invalid commit check run response"
            )
        found: dict[str, dict[str, Any]] = {}
        for check in response["check_runs"]:
            if not isinstance(check, dict):
                raise ReleaseError(
                    f"repository {app.repository}: invalid commit check run response"
                )
            check_app, name = check.get("app"), check.get("name")
            if (
                not isinstance(check_app, dict)
                or check_app.get("name") != "Codemagic CI/CD"
                or name not in expected
            ):
                continue
            status, conclusion, details_url = (
                check.get("status"), check.get("conclusion"), check.get("details_url")
            )
            if (
                not isinstance(status, str)
                or conclusion is not None and not isinstance(conclusion, str)
                or not isinstance(details_url, str)
            ):
                raise ReleaseError(
                    f"repository {app.repository}: invalid Codemagic check run"
                )
            found.setdefault(name, {
                "status": status,
                "conclusion": conclusion,
                "details_url": details_url,
                "source": "github",
            })
        return found

    def _command_error(
        self,
        repository: str,
        args: Sequence[str],
        result: CommandResult,
    ) -> str:
        command = self._redact(shlex.join(args))
        stderr = self._redact(result.stderr.strip()) or "no stderr"
        message = (
            f"repository {repository}: command `{command}` failed with exit code "
            f"{result.returncode}: {stderr}"
        )
        recovery = self._git_auth_recovery(args, result)
        if recovery:
            message += " Git authentication recovery: " + " ".join(recovery["git_auth"])
        return message

    @staticmethod
    def _git_auth_recovery(
        args: Sequence[str], result: CommandResult
    ) -> dict[str, Any] | None:
        if args[0] != "git":
            return None
        stderr = result.stderr.lower()
        if not any(
            marker in stderr
            for marker in (
                "permission denied (publickey",
                "authentication failed",
                "could not read username",
                "could not read password",
            )
        ):
            return None
        return {
            "git_auth": [
                "Load the intended SSH key into the agent with `ssh-add /path/to/key` "
                "and retry the same command.",
                "Or verify the intended GitHub account with `gh auth status --hostname "
                "github.com`, then retry with `--git-auth gh` to opt into HTTPS using "
                "the gh login. Release merges use admin privileges; the gh account "
                "may differ from the SSH identity.",
            ]
        }

    def _wait_for_release_workflow(self, app: AppConfig, release_sha: str) -> None:
        deadline = self.clock.monotonic() + self.poll_policy.timeout_seconds
        command = [
            "gh",
            "run",
            "list",
            "--repo",
            app.repository,
            "--commit",
            release_sha,
            "--workflow",
            "release-please",
            "--limit",
            "1",
            "--json",
            "databaseId,status,conclusion,headSha,url",
        ]
        while True:
            runs = self._load_json(
                self._run(command, repository=app.repository).stdout,
                repository=app.repository,
                subject="Release Please workflow response",
            )
            if not isinstance(runs, list) or len(runs) > 1 or not all(
                isinstance(run, dict) for run in runs
            ):
                raise ReleaseError(
                    f"repository {app.repository}: invalid Release Please workflow response"
                )
            if runs:
                run = runs[0]
                if run.get("headSha") != release_sha:
                    raise ReleaseError(
                        f"repository {app.repository}: unexpected Release Please workflow commit"
                    )
                if run.get("status") == "completed":
                    if run.get("conclusion") != "success":
                        raise ReleaseError(
                            f"repository {app.repository}: Release Please workflow failed"
                        )
                    return
            if self.clock.monotonic() >= deadline:
                raise ReleaseError(
                    f"repository {app.repository}: timed out waiting for Release Please workflow"
                )
            self.clock.sleep(self.poll_policy.interval_seconds)

    def _list_release_pull_requests(self, app: AppConfig) -> list[dict[str, Any]]:
        pull_requests = self._load_json(
            self._run(
                [
                    "gh",
                    "pr",
                    "list",
                    "--repo",
                    app.repository,
                    "--state",
                    "open",
                    "--base",
                    app.release_branch,
                    "--label",
                    app.release_label,
                    "--json",
                    "number,url,headRefOid,baseRefName,labels,statusCheckRollup",
                ],
                repository=app.repository,
            ).stdout,
            repository=app.repository,
            subject="Release Please pull request response",
        )
        if not isinstance(pull_requests, list) or not all(
            isinstance(item, dict) for item in pull_requests
        ):
            raise ReleaseError(
                f"repository {app.repository}: invalid Release Please pull request response"
            )
        if len(pull_requests) > 1:
            raise ReleaseError(
                f"repository {app.repository}: duplicate Release Please pull requests"
            )
        if pull_requests:
            pull_request = pull_requests[0]
            labels = pull_request.get("labels")
            if (
                not isinstance(pull_request.get("number"), int)
                or not isinstance(pull_request.get("url"), str)
                or pull_request.get("baseRefName") != app.release_branch
                or not isinstance(labels, list)
                or not all(
                    isinstance(label, dict)
                    and isinstance(label.get("name"), str)
                    for label in labels
                )
                or app.release_label
                not in _release_label_names(labels)
                or not isinstance(pull_request.get("statusCheckRollup", []), list)
            ):
                raise ReleaseError(
                    f"repository {app.repository}: unexpected Release Please pull request"
                )
        return pull_requests

    def _manifest_version_at_head(self, app: AppConfig, head_sha: str) -> str:
        response = self._load_json(
            self._run(
                [
                    "gh",
                    "api",
                    f"repos/{app.repository}/contents/{app.release_manifest}?ref={head_sha}",
                ],
                repository=app.repository,
            ).stdout,
            repository=app.repository,
            subject="release manifest response",
        )
        if (
            not isinstance(response, dict)
            or response.get("type") != "file"
            or response.get("encoding") != "base64"
            or not isinstance(response.get("content"), str)
        ):
            raise ReleaseError(f"repository {app.repository}: invalid release manifest response")
        try:
            encoded = "".join(response["content"].split())
            content = base64.b64decode(encoded, validate=True).decode("utf-8")
        except (binascii.Error, UnicodeDecodeError) as error:
            raise ReleaseError(
                f"repository {app.repository}: invalid release manifest content"
            ) from error
        manifest = self._load_json(
            content,
            repository=app.repository,
            subject="release manifest content",
        )
        if not isinstance(manifest, dict) or not isinstance(manifest.get("."), str):
            raise ReleaseError(f"repository {app.repository}: missing release manifest version")
        return manifest["."]

    @staticmethod
    def _initialize_preparation_record(app_record: dict[str, Any]) -> None:
        app_record.setdefault("worktree", None)
        app_record.setdefault("submodule_before", app_record["packages_pointer_sha"])
        app_record.setdefault("submodule_after", app_record["packages_sha"])
        app_record.setdefault("dev_push", "pending")
        app_record.setdefault("preparation_pr", app_record.get("staging_to_release_pr"))
        app_record.setdefault("release_sha", app_record["release_sha"])
        app_record.setdefault("release_sha_before", app_record["release_sha"])
        app_record.setdefault("status", "pending")
        app_record.setdefault("error", None)
        app_record.setdefault("planned_commands", [])

    def _completed_preparation_is_current(
        self,
        app: AppConfig,
        app_record: dict[str, Any],
    ) -> bool:
        preparation_pr = app_record.get("preparation_pr") or {}
        if preparation_pr.get("status") != "merged" or not preparation_pr.get("number"):
            return False

        preparation_was_complete = app_record.get("status") == "prepared"

        pull_request = self._load_json(
            self._run(
                [
                    "gh",
                    "pr",
                    "view",
                    str(preparation_pr["number"]),
                    "--repo",
                    app.repository,
                    "--json",
                    "number,url,state,mergedAt,mergeable,mergeStateStatus,headRefName,headRefOid,baseRefName",
                ],
                repository=app.repository,
            ).stdout,
            repository=app.repository,
            subject="preparation pull request response",
        )
        if not isinstance(pull_request, dict):
            raise ReleaseError(
                f"repository {app.repository}: invalid preparation pull request response"
            )
        if (
            pull_request.get("state") != "MERGED"
            or pull_request.get("headRefName") != app.staging_branch
            or pull_request.get("headRefOid") != app_record.get("staging_sha")
            or pull_request.get("baseRefName") != app.release_branch
        ):
            raise ReleaseError(
                f"repository {app.repository}: recorded preparation merge is no longer current"
            )
        release_sha = self._remote_branch_sha(
            app,
            app.release_branch,
            Path(app_record["repository_path"]),
        )
        if preparation_was_complete and release_sha != app_record.get("release_sha"):
            raise ReleaseError(
                f"repository {app.repository}: release changed after preparation merge"
            )
        app_record["release_sha"] = release_sha
        app_record["error"] = None
        app_record["status"] = "prepared"
        app_record["state"] = "prepare-complete"
        return True

    def _tracks_lockfile(
        self, app: AppConfig, app_record: dict[str, Any], repository_path: Path
    ) -> bool:
        """Whether the dev commit being bumped commits a Pub lockfile."""
        listing = self._run(
            ["git", "ls-tree", "--name-only", app_record["dev_sha"], "--", _LOCKFILE],
            cwd=repository_path,
            repository=app.repository,
        )
        return bool(listing.stdout.strip())

    def _prepare_development_pointer(
        self,
        batch: dict[str, Any],
        app: AppConfig,
        app_record: dict[str, Any],
        *,
        dry_run: bool,
    ) -> None:
        repository_path = Path(app_record["repository_path"])
        self._verify_repository_origin(app, repository_path)
        current_dev = self._remote_branch_sha(app, app.dev_branch, repository_path)
        if app_record["dev_push"] == "pushed":
            if current_dev != app_record["dev_sha"]:
                raise ReleaseError(
                    f"repository {app.repository}: origin/dev changed after recorded push"
                )
            return
        if current_dev != app_record["dev_sha"]:
            raise ReleaseError(f"repository {app.repository}: origin/dev changed after preflight")

        if app_record["submodule_before"] == app_record["submodule_after"]:
            app_record["dev_push"] = "unchanged"
            return

        worktree_path = (
            repository_path
            / ".claude"
            / "worktrees"
            / f"{batch['batch_id']}-{app.key}"
        )
        branch = f"deploy-mobile-apps/{batch['batch_id']}/{app.key}"
        app_record["worktree"] = str(worktree_path)
        bump_message = self._submodule_bump_message(app, app_record, repository_path)
        worktree_command = [
            "git", "worktree", "add", "-b", branch, str(worktree_path), app_record["dev_sha"]
        ]
        bump_commands = [
            ["git", "submodule", "update", "--init", "--", app.submodule_path],
            [
                "git",
                "-C",
                app.submodule_path,
                "checkout",
                "--detach",
                app_record["submodule_after"],
            ],
            ["git", "add", "--", app.submodule_path],
        ]
        # An app that commits its lockfile resolves path dependencies inside the
        # submodule, so the lockfile must move with the pointer or CI rejects dev.
        tracks_lockfile = self._tracks_lockfile(app, app_record, repository_path)
        if tracks_lockfile:
            bump_commands += [["flutter", "pub", "get"], ["git", "add", "--", _LOCKFILE]]
        commit_command = ["git", "commit", "-m", bump_message]
        push_command = ["git", "push", "origin", f"HEAD:{app.dev_branch}"]
        mutation_commands = [worktree_command, *bump_commands, commit_command, push_command]
        self._verify_deployment_worktree_is_ignored(app, repository_path)
        if dry_run:
            app_record["planned_commands"].extend(mutation_commands)
            app_record["dev_push"] = "planned"
            return

        self._run(
            worktree_command,
            cwd=repository_path,
            repository=app.repository,
            mutates=True,
        )
        for command in bump_commands:
            self._run(
                command,
                cwd=worktree_path,
                repository=app.repository,
                mutates=True,
            )

        staged_paths = self._run(
            ["git", "diff", "--cached", "--name-only"],
            cwd=worktree_path,
            repository=app.repository,
        ).stdout.splitlines()
        allowed_staged = [[], [app.submodule_path]]
        if tracks_lockfile:
            allowed_staged.append(sorted([app.submodule_path, _LOCKFILE]))
        if sorted(staged_paths) not in allowed_staged:
            expected = f"{app.submodule_path} and {_LOCKFILE}" if tracks_lockfile else app.submodule_path
            raise ReleaseError(
                f"repository {app.repository}: preparation staged paths other than {expected}"
            )
        if staged_paths:
            self._run(
                commit_command,
                cwd=worktree_path,
                repository=app.repository,
                mutates=True,
            )
            prepared_dev_sha = self._run(
                ["git", "rev-parse", "HEAD^{commit}"],
                cwd=worktree_path,
                repository=app.repository,
            ).stdout.strip()
            if not _is_sha(prepared_dev_sha):
                raise ReleaseError(
                    f"repository {app.repository}: invalid prepared development commit"
                )
            current_dev = self._remote_branch_sha(app, app.dev_branch, repository_path)
            if current_dev != app_record["dev_sha"]:
                raise ReleaseError(f"repository {app.repository}: origin/dev changed before push")
            self._verify_repository_origin(app, worktree_path)
            push = self.runner.run(push_command, cwd=worktree_path, mutates=True)
            if push.returncode != 0:
                stderr = self._redact(push.stderr.strip()) or "no stderr"
                raise ReleaseError(f"repository {app.repository}: dev push rejected: {stderr}")
            app_record["dev_sha"] = prepared_dev_sha
            app_record["dev_push"] = "pushed"
            app_record["state"] = "dev-prepared"
            self.store.save(batch)
        else:
            app_record["dev_push"] = "unchanged"

        worktree_status = self._run(
            ["git", "status", "--porcelain"],
            cwd=worktree_path,
            repository=app.repository,
        ).stdout
        if not worktree_status.strip():
            self._run(
                # Git refuses to remove a worktree holding an initialised submodule;
                # the clean status checked above is what makes forcing safe here.
                ["git", "worktree", "remove", "--force", str(worktree_path)],
                cwd=repository_path,
                repository=app.repository,
                mutates=True,
            )
            self._run(
                ["git", "branch", "-D", branch],
                cwd=repository_path,
                repository=app.repository,
                mutates=True,
            )
            app_record["worktree"] = None

    def _staging_checkout(self, app: AppConfig, app_record: dict[str, Any]) -> Path:
        """Preserve observation-only recovery when a staged checkout disappears."""
        path = Path(app_record["repository_path"])
        if path.is_dir():
            app_record.pop("staging_recovery", None)
            return path
        if app_record.get("staging_sha"):
            app_record["staging_recovery"] = "status-only"
            self._refresh_staging(app, app_record)
            raise ReleaseError(
                f"repository {app.repository}: saved checkout is unavailable; "
                "observe the saved staging candidate with status only; restore the checkout before preparation or promotion"
            )
        raise ReleaseError(f"repository {app.repository}: saved checkout is unavailable; restore it before preparation")

    def _publish_staging(
        self,
        batch: dict[str, Any],
        app: AppConfig,
        app_record: dict[str, Any],
        *,
        dry_run: bool,
    ) -> None:
        """Publish an exact prepared tree while preserving existing staging history."""
        path = self._staging_checkout(app, app_record)
        self._verify_repository_origin(app, path)
        dev_ref = f"refs/remotes/origin/{app.dev_branch}"
        staging_ref = f"refs/remotes/origin/{app.staging_branch}"
        fetch = [
            "git",
            "fetch",
            "origin",
            _remote_tracking_refspec(app.dev_branch),
            _remote_tracking_refspec(app.staging_branch),
        ]
        ancestry_command = ["git", "merge-base", "--is-ancestor", staging_ref, dev_ref]
        app_record["branches"] = [
            app.dev_branch,
            app.staging_branch,
            app.release_branch,
        ]
        command = [
            "git",
            "ls-remote",
            "--exit-code",
            "origin",
            f"refs/heads/{app.staging_branch}",
        ]
        remote = self.runner.run(command, cwd=path, mutates=False)
        if remote.returncode == 2:
            raise ReleaseError(
                f"repository {app.repository}: missing prerequisite origin/{app.staging_branch}; "
                "land staging CI, create the branch, and configure protection rules and webhooks first"
            )
        if remote.returncode != 0:
            raise ReleaseError(self._command_error(app.repository, command, remote))
        self._run(fetch, cwd=path, repository=app.repository)
        stage = self._run(
            ["git", "rev-parse", f"{staging_ref}^{{commit}}"],
            cwd=path,
            repository=app.repository,
        ).stdout.strip()
        source = app_record["dev_sha"]
        candidate = app_record.get("staging_candidate_sha")

        if dry_run:
            current_source = self._run(
                ["git", "rev-parse", f"{dev_ref}^{{commit}}"],
                cwd=path,
                repository=app.repository,
            ).stdout.strip()
            if current_source != source:
                raise ReleaseError(
                    f"repository {app.repository}: origin/{app.dev_branch} changed before staging push"
                )
            recorded = (
                candidate
                if app_record.get("staging_push_attempted")
                else (
                    app_record.get("staging_sha")
                    if app_record.get("staging_push") in {"pushed", "unchanged"}
                    else None
                )
            )
            if recorded:
                if stage != recorded:
                    raise ReleaseError(
                        f"repository {app.repository}: staging push outcome is unverified or staging advanced; observe the saved candidate with status"
                    )
                app_record.update(planned_staging_sha=recorded, staging_plan="existing")
                return
            if candidate:
                if (
                    stage != app_record["staging_before_sha"]
                    or source != app_record["staging_source_sha"]
                ):
                    raise ReleaseError(
                        f"repository {app.repository}: source or staging changed before staging push"
                    )
                app_record["planned_staging_sha"] = candidate
                app_record["planned_commands"].append(
                    [
                        "git",
                        "push",
                        "origin",
                        f"{candidate}:refs/heads/{app.staging_branch}",
                    ]
                )
                return
            kind = self._staging_promotion_kind(
                app, path, stage, source, ancestry_command
            )
            prepared_source = (
                "<prepared-dev-sha>" if app_record["dev_push"] == "planned" else source
            )
            if kind == "existing" and app_record["dev_push"] == "planned":
                kind = "merge"
            app_record["planned_commands"].extend([fetch, ancestry_command])
            planned_sha = stage if kind == "existing" else prepared_source
            if kind == "merge":
                worktree = (
                    path
                    / ".claude"
                    / "worktrees"
                    / f"{batch['batch_id']}-{app.key}-staging"
                )
                branch = f"deploy-mobile-apps/{batch['batch_id']}/{app.key}-staging"
                self._verify_deployment_worktree_is_ignored(app, path)
                app_record["planned_commands"].extend(
                    [
                        ["git", "worktree", "add", "-b", branch, str(worktree), stage],
                        [
                            "git",
                            "merge",
                            "--no-ff",
                            prepared_source,
                            "-m",
                            "Promote prepared development to staging",
                        ],
                    ]
                )
                planned_sha = "<staging-promotion-sha>"
            app_record.update(
                planned_staging_sha=planned_sha,
                staging_push="planned",
                staging_plan=kind,
            )
            if planned_sha != stage:
                app_record["planned_commands"].append(
                    [
                        "git",
                        "push",
                        "origin",
                        f"{planned_sha}:refs/heads/{app.staging_branch}",
                    ]
                )
            return

        if app_record.get("staging_push_attempted"):
            app_record["staging_sha"] = candidate
            if stage == candidate or self._is_ancestor(app, path, candidate, stage):
                app_record["staging_push"] = "pushed"
                self.store.save(batch)
                return
            app_record["staging_push"] = "outcome-unverified"
            self.store.save(batch)
            self._refresh_staging(app, app_record)
            raise ReleaseError(
                f"repository {app.repository}: staging push outcome is unverified; "
                "observe the saved candidate with status; this batch will not push again"
            )
        if app_record.get("staging_push") in {"pushed", "unchanged"} and app_record.get(
            "staging_sha"
        ):
            return

        current_source = self._run(
            ["git", "rev-parse", f"{dev_ref}^{{commit}}"],
            cwd=path,
            repository=app.repository,
        ).stdout.strip()
        if current_source != source:
            raise ReleaseError(
                f"repository {app.repository}: origin/{app.dev_branch} changed before staging push"
            )
        if app_record.get("staging_before_sha"):
            if (
                stage != app_record["staging_before_sha"]
                or source != app_record["staging_source_sha"]
            ):
                raise ReleaseError(
                    f"repository {app.repository}: source or staging changed before staging push"
                )
        else:
            app_record.update(staging_before_sha=stage, staging_source_sha=source)
        if not candidate:
            kind = self._staging_promotion_kind(
                app, path, stage, source, ancestry_command
            )
            if kind == "fast-forward":
                candidate = source
            elif kind == "existing":
                candidate = stage
            else:
                self._verify_deployment_worktree_is_ignored(app, path)
                worktree = (
                    path
                    / ".claude"
                    / "worktrees"
                    / f"{batch['batch_id']}-{app.key}-staging"
                )
                branch = f"deploy-mobile-apps/{batch['batch_id']}/{app.key}-staging"
                app_record.update(
                    staging_worktree=str(worktree), staging_promotion_branch=branch
                )
                self.store.save(batch)
                self._run(
                    ["git", "worktree", "add", "-b", branch, str(worktree), stage],
                    cwd=path,
                    repository=app.repository,
                    mutates=True,
                )
                self._run(
                    [
                        "git",
                        "merge",
                        "--no-ff",
                        source,
                        "-m",
                        "Promote prepared development to staging",
                    ],
                    cwd=worktree,
                    repository=app.repository,
                    mutates=True,
                )
                candidate = self._run(
                    ["git", "rev-parse", "HEAD^{commit}"],
                    cwd=worktree,
                    repository=app.repository,
                ).stdout.strip()
                if self._run(
                    ["git", "status", "--porcelain"],
                    cwd=worktree,
                    repository=app.repository,
                ).stdout.strip():
                    raise ReleaseError(
                        f"repository {app.repository}: staging promotion worktree is dirty; inspect it before continuing"
                    )
            app_record["staging_candidate_sha"] = candidate
            self.store.save(batch)

        if self._commit_tree(app, path, candidate) != self._commit_tree(
            app, path, source
        ):
            raise ReleaseError(
                f"repository {app.repository}: staging candidate tree differs from prepared dev"
            )
        pointer = self._run(
            ["git", "ls-tree", candidate, "--", app.submodule_path],
            cwd=path,
            repository=app.repository,
        ).stdout.strip()
        if (
            pointer
            != f"160000 commit {app_record['submodule_after']}\t{app.submodule_path}"
        ):
            raise ReleaseError(
                f"repository {app.repository}: staging candidate packages pointer differs from prepared packages"
            )
        if not self._is_ancestor(
            app, path, app_record["staging_before_sha"], candidate
        ):
            raise ReleaseError(
                f"repository {app.repository}: staging candidate does not preserve previous staging history"
            )
        if not self._is_ancestor(app, path, source, candidate):
            raise ReleaseError(
                f"repository {app.repository}: staging candidate does not preserve prepared development history"
            )
        self._verify_repository_origin(app, path)
        if self._remote_branch_sha(app, app.dev_branch, path) != source:
            raise ReleaseError(
                f"repository {app.repository}: origin/{app.dev_branch} changed before staging push"
            )
        if (
            self._remote_branch_sha(app, app.staging_branch, path)
            != app_record["staging_before_sha"]
        ):
            raise ReleaseError(
                f"repository {app.repository}: origin/{app.staging_branch} changed before staging push"
            )
        app_record["staging_sha"] = candidate
        if candidate == stage:
            app_record["staging_push"] = "unchanged"
            self.store.save(batch)
            return
        app_record.update(staging_push_attempted=True, staging_push="in-progress")
        self.store.save(batch)
        self._run(
            ["git", "push", "origin", f"{candidate}:refs/heads/{app.staging_branch}"],
            cwd=path,
            repository=app.repository,
            mutates=True,
        )
        app_record["staging_push"] = "pushed"
        self.store.save(batch)

    def _staging_promotion_kind(
        self,
        app: AppConfig,
        path: Path,
        stage: str,
        source: str,
        ancestry_command: Sequence[str],
    ) -> str:
        ancestry = self.runner.run(ancestry_command, cwd=path, mutates=False)
        if ancestry.returncode not in {0, 1}:
            raise ReleaseError(
                self._command_error(app.repository, ancestry_command, ancestry)
            )
        if ancestry.returncode == 0:
            return "fast-forward"
        if app.staging_fast_forward_only:
            raise ReleaseError(
                f"repository {app.repository}: origin/{app.staging_branch} has diverged from "
                f"origin/{app.dev_branch}; this app requires fast-forward-only staging, so "
                "investigate the direct push to staging instead of merging it"
            )
        base = self._run(
            ["git", "merge-base", stage, source], cwd=path, repository=app.repository
        ).stdout.strip()
        stage_tree = self._commit_tree(app, path, stage)
        if stage_tree != self._commit_tree(app, path, base):
            raise ReleaseError(
                f"repository {app.repository}: origin/{app.staging_branch} has diverged "
                "with staging-only content; inspect the saved source and target before a new batch"
            )
        if self._is_ancestor(
            app, path, source, stage
        ) and stage_tree == self._commit_tree(app, path, source):
            return "existing"
        return "merge"

    def _commit_tree(self, app: AppConfig, path: Path, sha: str) -> str:
        return self._run(
            ["git", "rev-parse", f"{sha}^{{tree}}"], cwd=path, repository=app.repository
        ).stdout.strip()

    def _is_ancestor(
        self, app: AppConfig, path: Path, ancestor: str, descendant: str
    ) -> bool:
        command = ["git", "merge-base", "--is-ancestor", ancestor, descendant]
        result = self.runner.run(command, cwd=path, mutates=False)
        if result.returncode not in {0, 1}:
            raise ReleaseError(self._command_error(app.repository, command, result))
        return result.returncode == 0

    def _promote_development(
        self,
        batch: dict[str, Any],
        app: AppConfig,
        app_record: dict[str, Any],
        *,
        dry_run: bool,
    ) -> None:
        repository_path = Path(app_record["repository_path"])
        if dry_run:
            app_record["planned_commands"].extend([
                self._preparation_pr_create_command(app),
                _guarded_merge_command(
                    app.repository, "<preparation-pr-number>",
                    app_record["planned_staging_sha"],
                ),
            ])
            app_record["status"] = "planned"
            return
        self._verify_repository_origin(app, repository_path)
        if self._remote_branch_sha(app, app.dev_branch, repository_path) != app_record["dev_sha"]:
            raise ReleaseError(f"repository {app.repository}: origin/{app.dev_branch} changed before production promotion")
        staging_ref = f"refs/remotes/origin/{app.staging_branch}"
        release_ref = f"refs/remotes/origin/{app.release_branch}"
        self._run(
            [
                "git",
                "fetch",
                "origin",
                _remote_tracking_refspec(app.staging_branch),
                _remote_tracking_refspec(app.release_branch),
            ],
            cwd=repository_path,
            repository=app.repository,
        )
        branch_shas = self._run(
            ["git", "rev-parse", f"{staging_ref}^{{commit}}", f"{release_ref}^{{commit}}"],
            cwd=repository_path,
            repository=app.repository,
        ).stdout.splitlines()
        if len(branch_shas) != 2 or not all(_is_sha(value) for value in branch_shas):
            raise ReleaseError(
                f"repository {app.repository}: invalid fetched staging or release branch"
            )
        staging_sha, release_sha = branch_shas
        if staging_sha != app_record["staging_sha"]:
            raise ReleaseError(
                f"repository {app.repository}: origin/staging changed before promotion"
            )
        ancestry_command = ["git", "merge-base", "--is-ancestor", staging_ref, release_ref]
        ancestry = self.runner.run(ancestry_command, cwd=repository_path, mutates=False)
        if ancestry.returncode not in {0, 1}:
            command = self._redact(shlex.join(ancestry_command))
            stderr = self._redact(ancestry.stderr.strip()) or "no stderr"
            raise ReleaseError(
                f"repository {app.repository}: command `{command}` failed with exit code "
                f"{ancestry.returncode}: {stderr}"
            )
        if ancestry.returncode == 0:
            app_record["status"] = "skipped"
            app_record["state"] = "prepare-complete"
            app_record["release_sha"] = release_sha
            app_record["skip_reason"] = "no staging to release changes"
            return

        pull_requests = self._list_preparation_pull_requests(app)
        if len(pull_requests) > 1:
            raise ReleaseError(
                f"repository {app.repository}: duplicate preparation pull requests"
            )

        if pull_requests:
            pull_request = self._validate_exact_preparation_pr(
                app, pull_requests[0], staging_sha
            )
            pull_request["status"] = "open"
        else:
            created = self._run(
                self._preparation_pr_create_command(app),
                repository=app.repository,
                mutates=True,
            ).stdout.strip()
            match = re.fullmatch(r"https://github\.com/[^/]+/[^/]+/pull/(\d+)", created)
            if match is None:
                raise ReleaseError(
                    f"repository {app.repository}: invalid preparation pull request URL"
                )
            pull_request = {
                "number": int(match.group(1)),
                "url": created,
                "headRefName": app.staging_branch,
                "headRefOid": staging_sha,
                "baseRefName": app.release_branch,
                "status": "open",
            }
            app_record["preparation_pr"] = pull_request
            self.store.save(batch)

        app_record["preparation_pr"] = pull_request
        number = str(pull_request["number"])
        checks_command = [
            "gh",
            "pr",
            "checks",
            number,
            "--repo",
            app.repository,
            "--json",
            "name,state,bucket",
        ]
        checks_result = self.runner.run(checks_command, mutates=False)
        no_checks_reported = "no checks" in checks_result.stderr.lower()
        if no_checks_reported and not checks_result.stdout.strip():
            checks = []
        else:
            checks = self._load_json(
                checks_result.stdout,
                repository=app.repository,
                subject="preparation check response",
            )
        if not isinstance(checks, list):
            raise ReleaseError(f"repository {app.repository}: invalid preparation check response")
        # `gh pr checks --watch` refuses `--json`, so wait by polling, and stop
        # as soon as a check fails, as `--fail-fast` would.
        while checks and all(
            isinstance(check, dict)
            and check.get("bucket") in {"pass", "pending", "skipping"}
            for check in checks
        ) and any(check.get("bucket") == "pending" for check in checks):
            self.clock.sleep(self.poll_policy.checks_interval_seconds)
            checks_result = self.runner.run(checks_command, mutates=False)
            checks = self._load_json(
                checks_result.stdout,
                repository=app.repository,
                subject="preparation check response",
            )
            no_checks_reported = False
            if not isinstance(checks, list):
                raise ReleaseError(
                    f"repository {app.repository}: invalid preparation check response"
                )
        if any(
            not isinstance(check, dict)
            or check.get("bucket") not in {"pass", "skipping"}
            for check in checks
        ):
            raise ReleaseError(f"repository {app.repository}: preparation checks failed")
        if checks_result.returncode != 0 and not (not checks and no_checks_reported):
            command = self._redact(shlex.join(checks_command))
            stderr = self._redact(checks_result.stderr.strip()) or "no stderr"
            raise ReleaseError(
                f"repository {app.repository}: command `{command}` failed with exit code "
                f"{checks_result.returncode}: {stderr}"
            )
        pull_request_state = self._load_json(
            self._run(
                [
                    "gh",
                    "pr",
                    "view",
                    number,
                    "--repo",
                    app.repository,
                    "--json",
                    "number,url,state,mergedAt,mergeable,mergeStateStatus,headRefName,headRefOid,baseRefName",
                ],
                repository=app.repository,
            ).stdout,
            repository=app.repository,
            subject="preparation pull request response",
        )
        if not isinstance(pull_request_state, dict):
            raise ReleaseError(
                f"repository {app.repository}: invalid preparation pull request response"
            )
        pull_request_state = self._await_known_mergeability(
            app, number, pull_request_state
        )
        self._validate_exact_preparation_pr(app, pull_request_state, staging_sha)
        if (
            pull_request_state.get("state") != "OPEN"
            or pull_request_state.get("mergeable") != "MERGEABLE"
            or pull_request_state.get("mergeStateStatus") == "DIRTY"
        ):
            raise ReleaseError(
                f"repository {app.repository}: preparation pull request is not mergeable "
                f"({pull_request_state.get('mergeable')}/"
                f"{pull_request_state.get('mergeStateStatus')})"
            )

        # PR checks may have waited for the staging builds to finish.
        self._check_staging_before_promotion(batch, app, app_record)
        if self._remote_branch_sha(app, app.dev_branch, repository_path) != app_record["dev_sha"]:
            raise ReleaseError(f"repository {app.repository}: origin/{app.dev_branch} changed before production promotion")
        if self._remote_branch_sha(app, app.staging_branch, repository_path) != staging_sha:
            raise ReleaseError(f"repository {app.repository}: origin/{app.staging_branch} changed before production promotion")
        self._run(
            _guarded_merge_command(
                app.repository,
                number,
                staging_sha,
            ),
            repository=app.repository,
            mutates=True,
        )
        pull_request.update({"status": "merged", "checks": checks})
        app_record["preparation_pr"] = pull_request
        self.store.save(batch)

        app_record["release_sha"] = self._remote_branch_sha(
            app, app.release_branch, repository_path
        )
        app_record["status"] = "prepared"
        app_record["state"] = "prepare-complete"
        app_record["error"] = None

    def _await_known_mergeability(
        self, app: AppConfig, number: str, pull_request: dict[str, Any]
    ) -> dict[str, Any]:
        """GitHub computes mergeability asynchronously; not yet known is not a refusal."""
        deadline = self.clock.monotonic() + self.poll_policy.timeout_seconds
        while pull_request.get("mergeable") == "UNKNOWN":
            if self.clock.monotonic() >= deadline:
                return pull_request
            self.clock.sleep(self.poll_policy.interval_seconds)
            refreshed = self._load_json(
                self._run(
                    [
                        "gh",
                        "pr",
                        "view",
                        number,
                        "--repo",
                        app.repository,
                        "--json",
                        "number,url,state,mergedAt,mergeable,mergeStateStatus,"
                        "headRefName,headRefOid,baseRefName",
                    ],
                    repository=app.repository,
                ).stdout,
                repository=app.repository,
                subject="preparation pull request response",
            )
            if not isinstance(refreshed, dict):
                return pull_request
            pull_request = refreshed
        return pull_request

    def _list_preparation_pull_requests(self, app: AppConfig) -> list[dict[str, Any]]:
        response = self._load_json(
            self._run(
                [
                    "gh",
                    "pr",
                    "list",
                    "--repo",
                    app.repository,
                    "--state",
                    "open",
                    "--base",
                    app.release_branch,
                    "--head",
                    app.staging_branch,
                    "--json",
                    "number,url,headRefName,headRefOid,baseRefName",
                ],
                repository=app.repository,
            ).stdout,
            repository=app.repository,
            subject="preparation pull request response",
        )
        if not isinstance(response, list) or not all(isinstance(item, dict) for item in response):
            raise ReleaseError(
                f"repository {app.repository}: invalid preparation pull request response"
            )
        return response

    @staticmethod
    def _preparation_pr_create_command(app: AppConfig) -> list[str]:
        return [
            "gh",
            "pr",
            "create",
            "--repo",
            app.repository,
            "--base",
            app.release_branch,
            "--head",
            app.staging_branch,
            "--title",
            "chore: promote staging to release",
            "--body",
            "Promote the prepared staging branch to release.",
        ]

    @staticmethod
    def _validate_exact_preparation_pr(
        app: AppConfig,
        pull_request: dict[str, Any],
        expected_head_sha: str,
    ) -> dict[str, Any]:
        if (
            not isinstance(pull_request.get("number"), int)
            or not isinstance(pull_request.get("url"), str)
            or pull_request.get("headRefName") != app.staging_branch
            or pull_request.get("headRefOid") != expected_head_sha
            or pull_request.get("baseRefName") != app.release_branch
        ):
            raise ReleaseError(
                f"repository {app.repository}: unexpected preparation pull request"
            )
        return dict(pull_request)

    def _remote_branch_sha(
        self, app: AppConfig, branch: str, repository_path: Path
    ) -> str:
        ref = f"refs/heads/{branch}"
        output = self._run(
            ["git", "ls-remote", "--exit-code", "origin", ref],
            cwd=repository_path,
            repository=app.repository,
        ).stdout.splitlines()
        if len(output) != 1:
            raise ReleaseError(f"repository {app.repository}: ambiguous remote branch {branch}")
        fields = output[0].split()
        if len(fields) != 2 or not _is_sha(fields[0]) or fields[1] != ref:
            raise ReleaseError(f"repository {app.repository}: invalid remote branch {branch}")
        return fields[0]

    def _verify_repository_origin(self, app: AppConfig, repository_path: Path) -> None:
        """Require the configured repository for both fetching and publication."""
        origins = self._run(
            ["git", "remote", "get-url", "--all", "origin"],
            cwd=repository_path, repository=app.repository,
        ).stdout.splitlines()
        expected = _normalize_repository(app.repository)
        if len(origins) != 1 or _normalize_repository(origins[0]) != expected:
            raise ReleaseError(f"repository {app.repository}: origin does not match the configured repository")
        push_urls = self._run(
            ["git", "remote", "get-url", "--push", "--all", "origin"],
            cwd=repository_path, repository=app.repository,
        ).stdout.splitlines()
        if len(push_urls) != 1:
            raise ReleaseError(f"repository {app.repository}: origin requires exactly one effective push destination")
        if _normalize_repository(push_urls[0]) != expected:
            raise ReleaseError(f"repository {app.repository}: origin push destination does not match the configured repository")

    def _checks(self, app: AppConfig, *, staging: bool = False) -> Sequence[str]:
        override = app.staging_checks if staging else app.codemagic_checks
        return override if override is not None else (
            self.inventory.staging_checks if staging else self.inventory.codemagic_checks
        )

    def _routing_snapshot(self, app: AppConfig) -> dict[str, Any]:
        # Retain the routing signature accepted by existing managed receipts.
        return {
            "repository": app.repository, "workflow": "managed-release",
            "dev_branch": app.dev_branch, "staging_branch": app.staging_branch,
            "release_branch": app.release_branch, "submodule_path": app.submodule_path,
            "submodule_branch": app.submodule_branch, "release_label": app.release_label,
            "release_manifest": app.release_manifest, "release_notes_file": None,
            "staging_checks": list(self._checks(app, staging=True)),
            "codemagic_checks": list(self._checks(app)),
        }

    def _validate_batch(self, batch: dict[str, Any]) -> None:
        try:
            self._validate_selection(batch["selected_apps"])
        except ReleaseError as error:
            raise ReleaseError(f"saved batch configuration is invalid: {error}") from error
        saved = batch.get("workflow", "managed-release")
        if saved != "managed-release":
            raise ReleaseError(f"saved {saved} workflow is unsupported; create a new explicit-app batch")
        for key in batch["selected_apps"]:
            record = batch['apps'][key]
            repository = record.get('repository')
            if repository is not None and repository != self.inventory.apps[key].repository:
                raise ReleaseError("approval snapshot changed: saved batch repository differs from inventory; create a new batch")
            routing = record.get('routing')
            if routing is not None and routing != self._routing_snapshot(self.inventory.apps[key]):
                raise ReleaseError("saved batch routing differs from inventory; create a new batch")

    def _validate_selection(self, app_keys: list[str]) -> None:
        if not app_keys:
            raise ReleaseError("preflight requires at least one application")
        if len(set(app_keys)) != len(app_keys):
            raise ReleaseError("preflight application selection contains duplicates")
        unknown = [app_key for app_key in app_keys if app_key not in self.inventory.apps]
        if unknown:
            raise ReleaseError(f"unknown application: {', '.join(unknown)}")

    def _workspace_root(self) -> Path:
        configured = self.environ.get(
            self.inventory.workspace_root_env,
            self.inventory.default_workspace_root,
        )
        root = Path(configured).expanduser().resolve()
        if not root.is_dir():
            raise ReleaseError("configured mobile workspace root is not a directory")
        return root

    def _discover_repositories(
        self, workspace_root: Path, app_keys: Sequence[str]
    ) -> dict[str, Path]:
        wanted = {
            _normalize_repository(self.inventory.apps[app_key].repository): app_key
            for app_key in app_keys
        }
        matches = {app_key: [] for app_key in app_keys}

        for candidate in sorted(workspace_root.iterdir()):
            if not candidate.is_dir() or not (candidate / ".git").exists():
                continue
            result = self.runner.run(
                ["git", "remote", "get-url", "origin"],
                cwd=candidate,
                mutates=False,
            )
            if result.returncode != 0:
                continue
            app_key = wanted.get(_normalize_repository(result.stdout))
            if app_key is not None:
                matches[app_key].append(candidate)

        discovered = {}
        for app_key, paths in matches.items():
            repository = self.inventory.apps[app_key].repository
            if not paths:
                raise ReleaseError(f"repository {repository}: no matching local repository")
            if len(paths) > 1:
                raise ReleaseError(f"repository {repository}: ambiguous repository match")
            discovered[app_key] = paths[0]
        return discovered

    def _reject_unusable_codemagic(
        self, app: AppConfig, branch: str, content: str
    ) -> None:
        """Refuse a configuration Codemagic would reject at validation."""
        unusable = _unusable_codemagic_values(content)
        if unusable:
            raise ReleaseError(
                f"repository {app.repository}: codemagic.yaml on {branch} has values "
                f"Codemagic rejects at validation: {', '.join(unusable)}; a rejected "
                "configuration starts no build and reports no failure"
            )

    def _preflight_app(self, app: AppConfig, repository_path: Path) -> dict[str, Any]:
        self._verify_repository_origin(app, repository_path)
        self._run(
            [
                "git",
                "fetch",
                "origin",
                _remote_tracking_refspec(app.dev_branch),
                _remote_tracking_refspec(app.release_branch),
            ],
            cwd=repository_path,
            repository=app.repository,
        )
        branches = self._run(
            [
                "git",
                "rev-parse",
                f"refs/remotes/origin/{app.dev_branch}^{{commit}}",
                f"refs/remotes/origin/{app.release_branch}^{{commit}}",
            ],
            cwd=repository_path,
            repository=app.repository,
        ).stdout.splitlines()
        if len(branches) != 2 or not all(_is_sha(value) for value in branches):
            raise ReleaseError(f"repository {app.repository}: missing configured branches")
        dev_sha, release_sha = branches

        submodule = self._run(
            ["git", "ls-tree", dev_sha, "--", app.submodule_path],
            cwd=repository_path,
            repository=app.repository,
        ).stdout.strip()
        match = re.fullmatch(
            rf"160000 commit (\S{{40}})\t{re.escape(app.submodule_path)}",
            submodule,
        )
        if match is None:
            raise ReleaseError(
                f"repository {app.repository}: missing configured submodule {app.submodule_path}"
            )

        submodule_path = repository_path / app.submodule_path
        if not submodule_path.is_dir():
            raise ReleaseError(
                f"repository {app.repository}: submodule checkout {app.submodule_path} is unavailable"
            )
        submodule_origins = [
            value.strip()
            for value in self._run(
                ["git", "remote", "get-url", "--all", "origin"],
                cwd=submodule_path,
                repository=app.repository,
            ).stdout.splitlines()
            if value.strip()
        ]
        if len(submodule_origins) != 1:
            raise ReleaseError(
                f"repository {app.repository}: ambiguous packages origin configuration"
            )
        if _normalize_repository(submodule_origins[0]) != _normalize_repository(
            PACKAGES_REPOSITORY
        ):
            raise ReleaseError(
                f"repository {app.repository}: packages origin does not match "
                f"{PACKAGES_REPOSITORY}"
            )
        self._run(
            ["git", "fetch", "origin", _remote_tracking_refspec(app.submodule_branch)],
            cwd=submodule_path,
            repository=app.repository,
        )
        packages_sha = self._run(
            [
                "git",
                "rev-parse",
                "--verify",
                f"refs/remotes/origin/{app.submodule_branch}^{{commit}}",
            ],
            cwd=submodule_path,
            repository=app.repository,
        ).stdout.strip()
        if not _is_sha(packages_sha):
            raise ReleaseError(
                f"repository {app.repository}: missing configured submodule branch {app.submodule_branch}"
            )

        manifest = self._load_json(
            self._run(
                ["git", "show", f"{dev_sha}:{app.release_manifest}"],
                cwd=repository_path,
                repository=app.repository,
            ).stdout,
            repository=app.repository,
            subject="incoming release manifest",
        )
        if (
            not isinstance(manifest, dict)
            or not isinstance(manifest.get("."), str)
            or not manifest["."].strip()
        ):
            raise ReleaseError(
                f"repository {app.repository}: incoming release manifest requires a root package version"
            )
        release_config = self._load_json(
            self._run(
                ["git", "show", f"{dev_sha}:release-please-config.json"],
                cwd=repository_path,
                repository=app.repository,
            ).stdout,
            repository=app.repository,
            subject="incoming Release Please configuration",
        )
        packages = (
            release_config.get("packages") if isinstance(release_config, dict) else None
        )
        root_package = packages.get(".") if isinstance(packages, dict) else None
        release_type = (
            root_package.get("release-type", release_config.get("release-type"))
            if isinstance(root_package, dict)
            else None
        )
        if (
            not isinstance(root_package, dict)
            or not isinstance(release_type, str)
            or not release_type.strip()
        ):
            raise ReleaseError(
                f"repository {app.repository}: incoming Release Please configuration requires a root package and release type"
            )
        incoming_codemagic = self._run(
            ["git", "show", f"{dev_sha}:codemagic.yaml"],
            cwd=repository_path,
            repository=app.repository,
        ).stdout
        self._reject_unusable_codemagic(app, app.dev_branch, incoming_codemagic)
        workflow_names = _codemagic_workflow_names(incoming_codemagic)
        for channel, names in (
            ("production", self._checks(app)),
            ("staging", self._checks(app, staging=True)),
        ):
            missing = [name for name in names if name not in workflow_names]
            if missing:
                raise ReleaseError(
                    f"repository {app.repository}: missing {channel} workflow names on "
                    f"{app.dev_branch}: {', '.join(missing)}"
                )

        pull_requests = self._load_json(
            self._run(
                [
                    "gh",
                    "pr",
                    "list",
                    "--repo",
                    app.repository,
                    "--state",
                    "open",
                    "--base",
                    app.release_branch,
                    "--head",
                    app.staging_branch,
                    "--json",
                    "number,url,headRefName,baseRefName",
                ],
                repository=app.repository,
            ).stdout,
            repository=app.repository,
            subject="pull request response",
        )
        if not isinstance(pull_requests, list):
            raise ReleaseError(f"repository {app.repository}: invalid pull request response")
        if len(pull_requests) > 1:
            raise ReleaseError(
                f"repository {app.repository}: duplicate staging to release pull requests"
            )

        return {
            "state": "preflight-complete",
            "repository": app.repository,
            "repository_path": str(repository_path),
            "branches": [app.dev_branch, app.staging_branch, app.release_branch],
            "dev_sha": dev_sha,
            "configuration_source_sha": dev_sha,
            "release_sha": release_sha,
            "packages_pointer_sha": match.group(1),
            "packages_sha": packages_sha,
            "staging_to_release_pr": pull_requests[0] if pull_requests else None,
        }

    def _promoted_commit_subjects(
        self, app: AppConfig, app_record: dict[str, Any]
    ) -> list[str]:
        """Commits this batch promoted, so an operator can spot work typed as a chore.

        Reporting only: a comparison this cannot read leaves the skip unexplained
        rather than failing the batch.
        """
        before = app_record.get("release_sha_before")
        after = app_record.get("release_sha")
        if not before or not after or before == after:
            return []
        result = self.runner.run(
            [
                "gh",
                "api",
                f"repos/{app.repository}/compare/{before}...{after}",
                "--jq",
                '[.commits[].commit.message | split("\n")[0]]',
            ]
        )
        if result.returncode != 0:
            return []
        try:
            subjects = json.loads(result.stdout)
        except json.JSONDecodeError:
            return []
        if not isinstance(subjects, list):
            return []
        return [str(subject) for subject in subjects][:_PROMOTED_COMMIT_LIMIT]

    def _verify_repository_permission(self, app: AppConfig) -> None:
        response = self._load_json(
            self._run(
                [
                    "gh",
                    "repo",
                    "view",
                    app.repository,
                    "--json",
                    "viewerPermission",
                ],
                repository=app.repository,
            ).stdout,
            repository=app.repository,
            subject="repository permission response",
        )
        if (
            not isinstance(response, dict)
            or response.get("viewerPermission") not in {"WRITE", "MAINTAIN", "ADMIN"}
        ):
            raise ReleaseError(
                f"repository {app.repository}: authenticated user lacks write or merge permission"
            )

    def _reject_conflicting_deployment_worktrees(
        self, app: AppConfig, repository_path: Path
    ) -> None:
        output = self._run(
            ["git", "worktree", "list", "--porcelain"],
            cwd=repository_path,
            repository=app.repository,
        ).stdout
        for record in output.strip().split("\n\n"):
            fields = dict(
                line.split(" ", 1)
                for line in record.splitlines()
                if " " in line
            )
            if fields.get("branch", "").startswith(
                "refs/heads/deploy-mobile-apps/"
            ):
                path = fields.get("worktree", "<unknown>")
                raise ReleaseError(
                    f"repository {app.repository}: conflicting deployment worktree {path}"
                )

    def _submodule_bump_message(
        self, app: AppConfig, app_record: dict[str, Any], repository_path: Path
    ) -> str:
        """Type the bump by the work it carries, so a shared fix still cuts a release.

        A bump is never breaking. Whether a change breaks the package says nothing
        about whether it breaks the app, and no automated commit should cut a major.
        """
        result = self.runner.run(
            [
                "git",
                "log",
                "--format=%s",
                f"{app_record['submodule_before']}..{app_record['submodule_after']}",
            ],
            cwd=repository_path / app.submodule_path,
        )
        if result.returncode != 0:
            return "chore: update shared packages"

        carried = []
        kind = "chore"
        for subject in result.stdout.splitlines():
            match = _CONVENTIONAL_SUBJECT.match(subject.strip())
            if match is None:
                continue
            if match.group("type") == "feat":
                kind = "feat"
            elif kind != "feat":
                kind = "fix"
            carried.append(f"{match.group('type')}: {match.group('summary')}")

        summary = f"{kind}: update shared packages"
        if not carried:
            return summary
        shown = carried[:_CARRIED_SUBJECT_LIMIT]
        remainder = len(carried) - len(shown)
        lines = [summary, "", f"Carried from {app_record['submodule_after'][:7]}:", ""]
        lines.extend(f"- {subject}" for subject in shown)
        if remainder:
            lines.append(f"- and {remainder} more")
        return "\n".join(lines)

    def _verify_deployment_worktree_is_ignored(
        self, app: AppConfig, repository_path: Path
    ) -> None:
        """Preparation adds .claude/worktrees inside the checkout; it must stay untracked."""
        result = self.runner.run(
            ["git", "check-ignore", "-q", ".claude/worktrees/"], cwd=repository_path
        )
        if result.returncode != 0:
            raise ReleaseError(
                f"repository {app.repository}: .claude/worktrees is not ignored; "
                "add `.claude/worktrees` to .gitignore before preparing"
            )

    def _run(
        self,
        args: Sequence[str],
        *,
        repository: str,
        cwd: Path | None = None,
        mutates: bool = False,
    ) -> CommandResult:
        result = self.runner.run(args, cwd=cwd, mutates=mutates)
        if result.returncode == 0:
            return result
        raise ReleaseError(
            self._command_error(repository, args, result),
            recovery=self._git_auth_recovery(args, result),
        )

    def _redact(self, text: str) -> str:
        values = sorted(
            {
                value
                for name, value in self.environ.items()
                if value and _carries_a_secret(name, value)
            },
            key=len,
            reverse=True,
        )
        if not values:
            return text
        return re.sub("|".join(re.escape(value) for value in values), "<redacted>", text)

    @staticmethod
    def _load_json(value: str, *, repository: str, subject: str) -> Any:
        try:
            return json.loads(value)
        except json.JSONDecodeError as error:
            raise ReleaseError(f"repository {repository}: invalid {subject}") from error


def approval_rows(batch: dict[str, Any]) -> list[dict[str, Any]]:
    """Return plain approval data suitable for JSON or human formatting."""
    rows = []
    for app_key in batch["selected_apps"]:
        app = batch["apps"][app_key]
        rows.append(
            {
                "app": app_key,
                "version": app.get("version"),
                "pr_number": app.get("release_pr_number"),
                "url": app.get("release_pr_url"),
                "checks": app.get("release_pr_checks", [{"name": name, **check} for name, check in app.get("codemagic_checks", {}).items()]),
                "base": app.get("release_pr_base"),
                "labels": app.get("release_pr_labels", []),
                "head_sha": app.get("release_pr_head_sha"),
                "staging_sha": app.get("staging_sha"),
                "staging_checks": app.get("staging_checks", {}),
                "staging_missing_checks": app.get("staging_missing_checks", []),
                "branches": app.get("branches", []),
                "submodule_sha": app.get("submodule_sha", app.get("packages_sha")),
                "result": app.get("result", app.get("skip_reason")),
                "unreleased_commits": app.get("unreleased_commits", []),
            }
        )
    return rows


def _log_tail(log: str) -> list[str]:
    """The last few non-blank log lines, which is where the reason lives."""
    lines = [line.rstrip() for line in log.splitlines() if line.strip()]
    return lines[-_LOG_TAIL_LINES:]


def _staging_result(
    checks: dict[str, dict[str, Any]],
    missing: Sequence[str],
    failed: Sequence[str],
    diagnosis: dict[str, Any],
) -> str:
    if not checks:
        return "staged; no CodeMagic build observed yet"
    if failed:
        return f"staged; CodeMagic builds failed: {', '.join(failed)}"
    publishing = [
        task["status"]
        for check in checks
        for task in diagnosis.get(check, {}).get("publishing", [])
    ]
    if "failed" in publishing:
        return "staged; Codemagic publishing task failed"
    if missing:
        return f"staged; builds not yet observed: {', '.join(missing)}"
    if any(check.get("status") != "completed" for check in checks.values()):
        return "staged; CodeMagic staging builds in progress"
    if any(check.get("conclusion") != "success" for check in checks.values()):
        return "staged; CodeMagic staging builds did not all pass"
    if any(status in {"pending", "processing"} for status in publishing):
        return "staged; Codemagic publishing in progress"
    return "staged; CodeMagic staging builds passed"


def _normalize_repository(value: str) -> str:
    remote = value.strip().rstrip("/")
    if remote.endswith(".git"):
        remote = remote[:-4]
    scp_match = re.fullmatch(r"(?:[^@]+@)?([^:]+):(.+)", remote)
    if scp_match and "://" not in remote:
        host, path = scp_match.groups()
        return f"{host}/{path}".lower()
    if "://" in remote:
        parsed = urlsplit(remote)
        return f"{parsed.hostname or ''}/{parsed.path.lstrip('/')}".lower()
    if remote.count("/") == 1:
        return f"github.com/{remote}".lower()
    return remote.lower()


def _is_sha(value: str) -> bool:
    return re.fullmatch(r"[0-9a-fA-F]{40}", value) is not None


def _release_label_names(labels: Any) -> list[str] | None:
    if not isinstance(labels, list) or not all(
        isinstance(label, dict) and isinstance(label.get("name"), str)
        for label in labels
    ):
        return None
    return sorted({label["name"] for label in labels})


def _release_checks_allow_merge(snapshot: dict[str, Any]) -> bool:
    """A pull request with no checks is only mergeable if GitHub says so itself."""
    checks = snapshot.get("release_pr_checks")
    if _release_checks_pass(checks):
        return True
    return not checks and snapshot.get("release_pr_mergeable") == "MERGEABLE"


def _release_checks_pass(checks: Any) -> bool:
    return (
        isinstance(checks, list)
        and bool(checks)
        and all(
            isinstance(check, dict)
            and str(check.get("conclusion", "")).upper()
            in {"SUCCESS", "NEUTRAL", "SKIPPED"}
            for check in checks
        )
    )


def _remote_tracking_refspec(branch: str) -> str:
    return f"+refs/heads/{branch}:refs/remotes/origin/{branch}"


_SECRET_ENVIRONMENT_NAME = re.compile(
    r"TOKEN|SECRET|KEY|PASSWORD|PASSPHRASE|CREDENTIAL", re.IGNORECASE
)
_OPAQUE_VALUE_LENGTH = 8


def _carries_a_secret(name: str, value: str) -> bool:
    """Short mundane values such as 1 or 0 corrupt the shas and ids they appear inside."""
    return bool(_SECRET_ENVIRONMENT_NAME.search(name)) or len(value) >= _OPAQUE_VALUE_LENGTH


def _guarded_merge_command(
    repository: str,
    pull_request_number: str,
    head_sha: str,
) -> list[str]:
    return [
        "gh",
        "pr",
        "merge",
        pull_request_number,
        "--repo",
        repository,
        "--merge",
        # release branches require an approving review the release account cannot
        # give itself, so the guarded merge carries administrator privileges.
        "--admin",
        "--match-head-commit",
        head_sha,
    ]


_MAPPING_KEY = re.compile(r"^(?P<indent> *)(?P<key>[A-Za-z_][\w.-]*):(?P<rest>.*)$")


def _unusable_codemagic_values(content: str) -> list[str]:
    """Keys whose value Codemagic will not accept, in the order they appear.

    Codemagic requires a value to be a non-empty string, int, float or bool. An
    empty or absent one fails validation for the whole file, and a file that
    fails validation starts no build: the webhook is accepted and nothing is
    created, so no build, check run or log ever reports the problem.

    Scanning is not limited to `vars:` blocks. The defect this guards against
    lived in a `definitions:` anchor merged into vars with `<<:`, which a
    vars-scoped scan would not have seen.
    """
    lines = content.splitlines()

    def next_meaningful(start: int) -> tuple[int, str] | None:
        for line in lines[start:]:
            stripped = line.strip()
            if not stripped or stripped.startswith("#"):
                continue
            return len(line) - len(line.lstrip(" ")), stripped
        return None

    offending: list[str] = []
    for index, line in enumerate(lines):
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        match = _MAPPING_KEY.match(line)
        if match is None:
            continue
        rest = match.group("rest").strip()
        if rest in ('""', "''"):
            offending.append(match.group("key"))
            continue
        if rest:
            continue
        # No inline value: a block header if something more deeply indented
        # follows, otherwise the key carries nothing at all.
        following = next_meaningful(index + 1)
        indent = len(match.group("indent"))
        if following is not None:
            following_indent, following_text = following
            if following_indent > indent or (
                following_text.startswith("-") and following_indent >= indent
            ):
                continue
        offending.append(match.group("key"))

    seen: set[str] = set()
    return [key for key in offending if not (key in seen or seen.add(key))]


def _codemagic_workflow_names(content: str) -> set[str]:
    lines = content.splitlines()
    workflow_lines = []
    in_workflows = False
    for line in lines:
        stripped = line.strip()
        indentation = len(line) - len(line.lstrip(" "))
        if stripped and not stripped.startswith("#") and indentation == 0:
            if in_workflows:
                break
            in_workflows = stripped == "workflows:"
            continue
        if in_workflows and stripped and not stripped.startswith("#"):
            workflow_lines.append((indentation, stripped))

    indentation_levels = sorted({indentation for indentation, _ in workflow_lines})
    if len(indentation_levels) < 2:
        return set()
    property_indentation = indentation_levels[1]
    names = set()
    for indentation, stripped in workflow_lines:
        if indentation != property_indentation:
            continue
        match = re.fullmatch(r"name:\s*['\"]?(.+?)['\"]?", stripped)
        if match:
            names.add(match.group(1))
    return names
