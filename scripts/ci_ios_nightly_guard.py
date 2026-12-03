#!/usr/bin/env python3
"""Linux priority guard and self-preemption watcher for ios-nightly.yml.

Ensures the full 4-shard iOS nightly never competes with master backstops,
release pipelines, release mirroring, TestFlight builds, or PR iOS gating runs:

- ``check``: verifies paginated GitHub Actions state before allocating Mac
  runners. Any active/queued blocker, incomplete pagination, or unreadable API
  response yields (``proceed=false``) with zero Mac allocations. For scheduled
  runs, also enforces at most one completed full nightly per nightly window.
- ``watch``: polls during the Mac phases and cancels **only** this trusted
  ``ios-nightly.yml`` master run if a higher-priority candidate/release arrives.
"""

from __future__ import annotations

import argparse
import http.client
import os
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

try:
    from scripts import ci_release_backstop as backstop
except ImportError:  # run as `python3 scripts/ci_ios_nightly_guard.py`
    import ci_release_backstop as backstop

NIGHTLY_WORKFLOW_PATH = ".github/workflows/ios-nightly.yml"
LINT_WORKFLOW_PATH = ".github/workflows/lint.yml"
PRIORITY_WORKFLOW_PATHS = frozenset({
    ".github/workflows/release_ai.yml",
    ".github/workflows/desktop-release.yml",
    ".github/workflows/publish.yml",
    ".github/workflows/release-mirror.yml",
    ".github/workflows/ios-testflight.yml",
})
ACTIVE_RUN_STATUSES = ("queued", "in_progress", "waiting", "requested", "pending")
NIGHTLY_SHARD_JOBS = frozenset(f"nightly-shard ({index})" for index in range(4))
DEFAULT_WINDOW_HOURS = 12


@dataclass(frozen=True)
class Blocker:
    run_id: int
    workflow_path: str
    event: str
    status: str
    reason: str
    job_ids: tuple[int, ...] = ()

    def describe(self) -> str:
        jobs = f" jobs={list(self.job_ids)}" if self.job_ids else ""
        return (
            f"run={self.run_id} workflow={self.workflow_path} event={self.event} "
            f"status={self.status}{jobs} ({self.reason})"
        )


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _parse_iso(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else None


def _active_runs(api: backstop.GitHubApi) -> list[dict[str, Any]]:
    by_id: dict[int, dict[str, Any]] = {}
    for status in ACTIVE_RUN_STATUSES:
        for run in backstop._paged(api, "actions/runs", query={"status": status}):
            run_id = run.get("id")
            if type(run_id) is not int:
                raise backstop.ReleaseBackstopError("GitHub returned a workflow run without an integer id")
            by_id[run_id] = run
    return [by_id[run_id] for run_id in sorted(by_id)]


def _pr_ios_blocker_jobs(api: backstop.GitHubApi, run_id: int) -> tuple[bool, tuple[int, ...], str]:
    """Return whether an active PR lint run holds or may still expand an iOS gate job."""
    jobs = backstop._paged(api, f"actions/runs/{run_id}/jobs", query={"filter": "latest"})
    if not jobs:
        return True, (), "PR lint run has not expanded jobs yet"

    changes_jobs = [job for job in jobs if job.get("name") == "changes"]
    if not changes_jobs or any(job.get("status") != "completed" for job in changes_jobs):
        ids = tuple(job["id"] for job in changes_jobs if type(job.get("id")) is int)
        return True, ids, "PR lint changes classifier still pending"

    ios_jobs = [
        job
        for job in jobs
        if isinstance(job.get("name"), str)
        and (
            job["name"] == "ios-shell"
            or job["name"].startswith("ios-shell / ")
            or job["name"] == "advisory-ios"
            or job["name"].startswith("advisory-ios / ")
        )
    ]
    active_ios = [job for job in ios_jobs if job.get("status") != "completed"]
    if active_ios:
        ids = tuple(job["id"] for job in active_ios if type(job.get("id")) is int)
        return True, ids, "PR iOS gating job active or queued"
    if ios_jobs:
        return False, (), ""

    # changes completed, but ios-shell may still be expanding if sensitive-proof is active.
    sensitive = [job for job in jobs if job.get("name") == "sensitive-proof"]
    if any(job.get("status") != "completed" for job in sensitive):
        ids = tuple(job["id"] for job in sensitive if type(job.get("id")) is int)
        return True, ids, "PR sensitive-proof active before ios-shell job expansion"
    return False, (), ""


def find_blockers(api: backstop.GitHubApi, *, current_run_id: int | None = None) -> list[Blocker]:
    """Return every active higher-priority run/job that requires nightly to yield."""
    blockers: list[Blocker] = []
    for run in _active_runs(api):
        run_id = run["id"]
        if current_run_id is not None and run_id == current_run_id:
            continue
        path = run.get("path")
        event = str(run.get("event") or "")
        status = str(run.get("status") or "")
        branch = str(run.get("head_branch") or "")
        if not isinstance(path, str) or not path:
            raise backstop.ReleaseBackstopError(f"Workflow run {run_id} is missing its workflow path")
        if path in PRIORITY_WORKFLOW_PATHS:
            blockers.append(
                Blocker(
                    run_id=run_id,
                    workflow_path=path,
                    event=event,
                    status=status,
                    reason="release, mirror, or TestFlight workflow active",
                )
            )
            continue
        if path == LINT_WORKFLOW_PATH:
            if branch == backstop.MASTER_BRANCH and event in {"push", "workflow_dispatch"}:
                blockers.append(
                    Blocker(
                        run_id=run_id,
                        workflow_path=path,
                        event=event,
                        status=status,
                        reason="master lint backstop active",
                    )
                )
            elif event == "pull_request":
                blocked, job_ids, reason = _pr_ios_blocker_jobs(api, run_id)
                if blocked:
                    blockers.append(
                        Blocker(
                            run_id=run_id,
                            workflow_path=path,
                            event=event,
                            status=status,
                            reason=reason,
                            job_ids=job_ids,
                        )
                    )
    return blockers


def completed_full_in_window(
    api: backstop.GitHubApi,
    *,
    now: datetime,
    window_hours: int = DEFAULT_WINDOW_HOURS,
    current_run_id: int | None = None,
) -> int | None:
    """Return a prior run ID if a full nightly verdict already completed in this window."""
    cutoff = now - timedelta(hours=window_hours)
    runs = backstop._paged(
        api,
        "actions/workflows/ios-nightly.yml/runs",
        query={"branch": backstop.MASTER_BRANCH},
    )
    for run in runs:
        run_id = run.get("id")
        if type(run_id) is not int or (current_run_id is not None and run_id == current_run_id):
            continue
        if run.get("path") != NIGHTLY_WORKFLOW_PATH or run.get("status") != "completed":
            continue
        # Preempted/cancelled runs never consume the nightly window even if a downstream
        # job recorded a failure before cancellation settled; the next slot retries.
        if run.get("conclusion") not in {"success", "failure"}:
            continue
        created = _parse_iso(run.get("created_at"))
        if created is None:
            raise backstop.ReleaseBackstopError(f"Nightly run {run_id} has invalid created_at")
        if created < cutoff:
            continue
        # Only a run whose nightly-verdict actually ran to success/failure counts as completed full.
        # Yielded runs skip nightly-verdict; preempted runs cancel it.
        jobs = backstop._paged(api, f"actions/runs/{run_id}/jobs", query={"filter": "latest"})
        verdicts = [job for job in jobs if job.get("name") == "nightly-verdict"]
        if any(
            job.get("status") == "completed" and job.get("conclusion") in {"success", "failure"}
            for job in verdicts
        ):
            return run_id
    return None


def cancel_own_nightly_run(api: backstop.GitHubApi, *, run_id: int) -> None:
    """Cancel ONLY this verified master ios-nightly.yml run; refuse any other run."""
    run = api.get(f"actions/runs/{run_id}")
    if (
        not isinstance(run, dict)
        or run.get("id") != run_id
        or run.get("path") != NIGHTLY_WORKFLOW_PATH
        or run.get("head_branch") != backstop.MASTER_BRANCH
    ):
        raise backstop.ReleaseBackstopError(
            f"Refusing to cancel run {run_id}: not verified as master {NIGHTLY_WORKFLOW_PATH}"
        )
    url = f"{api.api_root}/repos/{api.repository}/actions/runs/{run_id}/cancel"
    request = urllib.request.Request(
        url,
        data=b"",
        method="POST",
        headers={
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {api.token}",
            "User-Agent": "avibe-ios-nightly-guard/1",
            "X-GitHub-Api-Version": "2022-11-28",
        },
    )
    for delay in (1, 2, 4, 0):
        try:
            with api.opener(request, timeout=30) as response:
                response.read()
            return
        except urllib.error.HTTPError as exc:
            exc.close()
            if exc.code in {202, 409}:  # 202 Accepted; 409 already completed/cancelling.
                return
            if not delay or not 500 <= exc.code < 600:
                raise backstop.ReleaseBackstopError(f"GitHub cancel request failed (HTTP {exc.code})") from None
        except (OSError, http.client.IncompleteRead) as exc:
            if not delay:
                raise backstop.ReleaseBackstopError(f"GitHub cancel request failed ({type(exc).__name__})") from None
        time.sleep(delay)


def mac_phase_finished(api: backstop.GitHubApi, *, run_id: int, run_attempt: int) -> bool:
    """Return True once this attempt has no remaining Mac build or shard work."""
    jobs = backstop._paged(api, f"actions/runs/{run_id}/attempts/{run_attempt}/jobs", query={})
    by_name = {job["name"]: job for job in jobs if isinstance(job.get("name"), str)}
    build = by_name.get("nightly-build")
    if build is not None and build.get("status") == "completed" and build.get("conclusion") != "success":
        return True
    guard_shards = by_name.get("guard-shards")
    shards = [by_name[name] for name in NIGHTLY_SHARD_JOBS if name in by_name]
    if (
        guard_shards is not None
        and guard_shards.get("status") == "completed"
        and guard_shards.get("conclusion") != "success"
    ):
        return True
    unexpanded_shard = by_name.get("nightly-shard")
    if unexpanded_shard is not None and unexpanded_shard.get("status") == "completed":
        return True
    verdict = by_name.get("nightly-verdict")
    if verdict is not None and verdict.get("status") == "completed":
        return True
    if len(shards) == len(NIGHTLY_SHARD_JOBS) and all(job.get("status") == "completed" for job in shards):
        return True
    return False


def _record(status: str, proceed: bool, message: str) -> None:
    print(message, flush=True)
    if output := os.environ.get("GITHUB_OUTPUT"):
        with Path(output).open("a", encoding="utf-8") as handle:
            handle.write(f"proceed={'true' if proceed else 'false'}\nstatus={status}\n")
    if summary := os.environ.get("GITHUB_STEP_SUMMARY"):
        with Path(summary).open("a", encoding="utf-8") as handle:
            handle.write(f"- iOS nightly guard ({status}): {message}\n")


def run_check(
    api: backstop.GitHubApi,
    *,
    stage: str,
    event_name: str,
    current_run_id: int | None,
    window_hours: int,
    now_fn=None,
) -> tuple[str, bool, str]:
    now = (now_fn or _utc_now)()
    stamp = now.isoformat()
    try:
        if stage == "build" and event_name == "schedule":
            prior = completed_full_in_window(
                api, now=now, window_hours=window_hours, current_run_id=current_run_id
            )
            if prior is not None:
                return (
                    "already_completed",
                    False,
                    f"[{stamp}] stage={stage}: full nightly already completed in window (run {prior}); skipping.",
                )
        blockers = find_blockers(api, current_run_id=current_run_id)
    except backstop.ReleaseBackstopError as exc:
        return (
            "unknown",
            False,
            f"[{stamp}] stage={stage}: GitHub Actions state unknown ({exc}); refusing to allocate Mac runners.",
        )
    if blockers:
        details = "; ".join(blocker.describe() for blocker in blockers)
        return (
            "yielded",
            False,
            f"[{stamp}] stage={stage}: yielded to higher-priority work: {details}",
        )
    return ("idle", True, f"[{stamp}] stage={stage}: idle; proceeding to Mac allocation.")


def run_watch(
    api: backstop.GitHubApi,
    *,
    run_id: int,
    run_attempt: int,
    interval: float = 60.0,
    max_seconds: float | None = None,
    max_polls: int | None = None,
    sleep_fn=time.sleep,
    monotonic_fn=time.monotonic,
    now_fn=None,
) -> str:
    """Poll until Mac phases finish, a priority blocker arrives, or deadline expires."""
    polls = 0
    consecutive_errors = 0
    deadline = monotonic_fn() + max_seconds if max_seconds is not None else None
    while max_polls is None or polls < max_polls:
        polls += 1
        stamp = (now_fn or _utc_now)().isoformat()
        try:
            if mac_phase_finished(api, run_id=run_id, run_attempt=run_attempt):
                print(f"[{stamp}] watcher: Mac build/shard phases completed; stopping.", flush=True)
                return "completed"
            blockers = find_blockers(api, current_run_id=run_id)
            consecutive_errors = 0
        except backstop.ReleaseBackstopError as exc:
            consecutive_errors += 1
            print(f"[{stamp}] watcher: API error ({consecutive_errors}/3): {exc}", file=sys.stderr, flush=True)
            if consecutive_errors >= 3:
                print(
                    f"[{stamp}] watcher: state unreadable for 3 consecutive polls; preempting own nightly run {run_id}.",
                    flush=True,
                )
                cancel_own_nightly_run(api, run_id=run_id)
                return "preempted_unknown"
        else:
            if blockers:
                details = "; ".join(blocker.describe() for blocker in blockers)
                print(
                    f"[{stamp}] watcher: preempting own nightly run {run_id} for blocker(s): {details}",
                    flush=True,
                )
                cancel_own_nightly_run(api, run_id=run_id)
                return "preempted"
        if deadline is not None and monotonic_fn() >= deadline:
            print(
                f"[{stamp}] watcher: monitoring deadline reached while Mac phases remain active; "
                f"preempting own nightly run {run_id}.",
                flush=True,
            )
            cancel_own_nightly_run(api, run_id=run_id)
            return "preempted_deadline"
        if max_polls is None or polls < max_polls:
            wait = interval
            if deadline is not None:
                wait = max(0.0, min(interval, deadline - monotonic_fn()))
            sleep_fn(wait)
    return "max_polls"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repository", default=os.environ.get("GITHUB_REPOSITORY", ""))
    parser.add_argument("--token", default=os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN", ""))
    sub = parser.add_subparsers(dest="command", required=True)
    check = sub.add_parser("check")
    check.add_argument("--stage", choices=("build", "shards"), required=True)
    check.add_argument("--event", default=os.environ.get("GITHUB_EVENT_NAME", ""))
    check.add_argument("--run-id", type=int, default=int(os.environ.get("GITHUB_RUN_ID", "0")) or None)
    check.add_argument("--window-hours", type=int, default=DEFAULT_WINDOW_HOURS)
    watch = sub.add_parser("watch")
    watch.add_argument("--run-id", type=int, default=int(os.environ.get("GITHUB_RUN_ID", "0")))
    watch.add_argument("--run-attempt", type=int, default=int(os.environ.get("GITHUB_RUN_ATTEMPT", "1")))
    watch.add_argument("--interval", type=float, default=60.0)
    watch.add_argument("--max-seconds", type=float, default=None)
    args = parser.parse_args(argv)

    try:
        api = backstop.GitHubApi(args.repository, args.token)
    except backstop.ReleaseBackstopError as exc:
        if args.command == "check":
            _record("unknown", False, f"GitHub API client unavailable ({exc}); refusing to allocate Mac runners.")
            return 0
        print(f"::error::{exc}", file=sys.stderr)
        return 1

    if args.command == "check":
        status, proceed, message = run_check(
            api,
            stage=args.stage,
            event_name=args.event,
            current_run_id=args.run_id,
            window_hours=args.window_hours,
        )
        _record(status, proceed, message)
        return 0

    if args.run_id < 1 or args.run_attempt < 1:
        print("::error::watch requires positive GITHUB_RUN_ID and GITHUB_RUN_ATTEMPT", file=sys.stderr)
        return 1
    try:
        run_watch(
            api,
            run_id=args.run_id,
            run_attempt=args.run_attempt,
            interval=args.interval,
            max_seconds=args.max_seconds,
        )
    except backstop.ReleaseBackstopError as exc:
        print(f"::error::{exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
