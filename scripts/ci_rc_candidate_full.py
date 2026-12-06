#!/usr/bin/env python3
"""Idempotent RC master-candidate full-CI controller and workflow dedup verifier.

Only trusted release controllers (pinned in CODEOWNERS-protected
``.github/rc-candidate-controllers.json``) may dispatch an RC candidate
``lint.yml`` full run on ``refs/heads/master`` in its independent per-SHA
concurrency channel (``lint-rc-candidate-<sha>``).

Core invariants:
- ``sha`` must be a canonical 40-char lowercase commit SHA bound to GitHub's
  server-side ``refs/heads/master`` ref, ``run.head_sha``, and the actual git
  checkout. Head movement between selection and dispatch is rejected before any
  heavy job runs; neither a later tip nor an arbitrary ancestor is substituted.
- Per-SHA idempotency:
  1. Reuse an existing verified green full+``master-full-backstop`` run at the
     exact SHA (reporting confirmation latency separately from historical
     execution).
  2. Follow an existing actually-started full run at the exact SHA (determined
     from exact-attempt jobs, never from ``run.status`` or ``run_started_at``
     alone because concurrency-queued runs can report ``in_progress`` with zero
     jobs).
  3. Follow an already-dispatched same-SHA RC candidate run even before its
     first job appears.
  4. Refuse to re-dispatch when an existing full run at the exact SHA actually
     failed.
  5. Handle duplicate same-SHA requests, query/dispatch races, lost dispatch
     HTTP receipts, and waiting natural ``push`` runs that later wake up without
     running duplicate heavy matrices, without cancelling unrelated SHAs or
     already-executing natural work, and without producing a skipped-matrix
     green shell.
- Fail closed (explicit ``unverified`` verdict) on API pagination anomalies,
  ambiguous run identity, or missing dispatch receipts.
"""

from __future__ import annotations

import argparse
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
import http.client
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time
from typing import Any, Callable
import urllib.error
import urllib.parse
import urllib.request

try:
    from scripts import ci_release_backstop as backstop
except ImportError:  # run as `python3 scripts/ci_rc_candidate_full.py`
    import ci_release_backstop as backstop

ROOT = Path(__file__).resolve().parents[1]
CANONICAL_REPOSITORY = "avibe-bot/avibe"
CONTROLLERS_RELPATH = ".github/rc-candidate-controllers.json"
MASTER_REF = "refs/heads/master"
CANONICAL_SHA_RE = re.compile(r"^[0-9a-f]{40}$")
ACTUAL_RED_CONCLUSIONS = frozenset({"failure", "timed_out", "startup_failure", "action_required"})
NON_PRODUCER_JOBS = frozenset({"changes", backstop.DEDUP_CANCEL_JOB, "desktop-cache-maintenance"})


class CandidateGateError(RuntimeError):
    """Base error for RC candidate validation or controller refusal."""


class UnverifiedCandidateError(CandidateGateError):
    """Raised when API state, pagination, identity, or receipt cannot be verified."""


class ActualRedRunError(CandidateGateError):
    """Raised when an existing full run at the exact SHA actually failed."""


class DispatchUncertainError(CandidateGateError):
    """Raised when the dispatch POST outcome is unknown (possible lost receipt)."""


@dataclass(frozen=True)
class DedupDecision:
    suppress: bool
    reason: str = ""
    existing_run_id: int | None = None


@dataclass(frozen=True)
class CandidateRecord:
    schema_version: int
    repository: str
    sha: str
    selection_utc: str
    action: str
    mode: str
    run_id: int | None
    run_attempt: int | None
    run_event: str | None
    first_runner_acquired_utc: str | None
    verdict: str
    verdict_utc: str
    selection_to_verdict_seconds: float | None = None
    confirm_latency_seconds: float | None = None
    historical_run_created_utc: str | None = None
    historical_verdict_utc: str | None = None
    historical_execution_seconds: float | None = None
    historical_runner_wall_seconds: float | None = None
    master_head_sha: str | None = None
    handoff_from_run_id: int | None = None
    reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _format_utc(value: datetime | None) -> str | None:
    if value is None:
        return None
    return value.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_utc(value: Any, *, context: str) -> datetime:
    if not isinstance(value, str):
        raise UnverifiedCandidateError(f"GitHub returned an invalid {context}")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise UnverifiedCandidateError(f"GitHub returned an invalid {context}") from exc
    if parsed.tzinfo is None:
        raise UnverifiedCandidateError(f"GitHub returned an invalid {context}")
    return parsed.astimezone(timezone.utc)


def _elapsed_seconds(start: datetime | None, end: datetime | None) -> float | None:
    if start is None or end is None:
        return None
    return round((end - start).total_seconds(), 3)


def validate_candidate_sha(value: Any) -> str:
    """Require an exact canonical 40-character lowercase hex SHA with no padding."""
    if not isinstance(value, str) or CANONICAL_SHA_RE.fullmatch(value) is None:
        raise CandidateGateError(
            f"rc_candidate_sha must be an exact canonical 40-character lowercase hex SHA, got {value!r}"
        )
    return value


def expected_candidate_title(sha: str) -> str:
    return f"{backstop.RC_CANDIDATE_TITLE_PREFIX}{validate_candidate_sha(sha)}"


def expected_rejected_title(sha: str) -> str:
    return f"{backstop.RC_CANDIDATE_REJECTED_PREFIX}{validate_candidate_sha(sha)}"


def load_trusted_controllers(root: Path = ROOT) -> dict[str, int]:
    """Load the CODEOWNERS-protected map of trusted RC controller logins to GitHub user IDs."""
    path = root / CONTROLLERS_RELPATH
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise UnverifiedCandidateError(f"Could not read {CONTROLLERS_RELPATH}: {exc}") from None
    if not isinstance(raw, dict) or not raw:
        raise UnverifiedCandidateError(f"{CONTROLLERS_RELPATH} must be a non-empty JSON object")
    controllers: dict[str, int] = {}
    for login, user_id in raw.items():
        if (
            not isinstance(login, str)
            or not login
            or login.strip() != login
            or type(user_id) is not int
            or user_id <= 0
        ):
            raise UnverifiedCandidateError(f"Invalid controller entry in {CONTROLLERS_RELPATH}: {login!r}")
        controllers[login] = user_id
    return controllers


def is_trusted_actor(actor_obj: Any, controllers: dict[str, int]) -> bool:
    if not isinstance(actor_obj, dict):
        return False
    login = actor_obj.get("login")
    user_id = actor_obj.get("id")
    return (
        isinstance(login, str)
        and type(user_id) is int
        and login in controllers
        and controllers[login] == user_id
    )


def is_trusted_candidate_run(run: dict[str, Any], sha: str, controllers: dict[str, int]) -> bool:
    """True only for a server-authenticated trusted RC candidate dispatch for exact ``sha``."""
    if (
        run.get("event") != "workflow_dispatch"
        or run.get("head_branch") != backstop.MASTER_BRANCH
        or run.get("path") != backstop.WORKFLOW_PATH
    ):
        return False
    head_sha = run.get("head_sha")
    if not isinstance(head_sha, str) or head_sha.lower() != sha:
        return False
    if run.get("display_title") != expected_candidate_title(sha):
        return False
    if not is_trusted_actor(run.get("actor"), controllers):
        return False
    triggering = run.get("triggering_actor")
    if triggering is not None and not is_trusted_actor(triggering, controllers):
        return False
    return True


def is_rejected_candidate_dispatch(run: dict[str, Any]) -> bool:
    if run.get("event") != "workflow_dispatch":
        return False
    title = run.get("display_title")
    return isinstance(title, str) and title.startswith(backstop.RC_CANDIDATE_REJECTED_PREFIX)


def verify_trusted_controller_env(
    *,
    rc_candidate_sha: str,
    repository: str,
    event_name: str,
    ref: str,
    github_sha: str,
    actual_checkout_sha: str,
    actor: str,
    actor_id: str,
    triggering_actor: str,
    controllers: dict[str, int],
    event_payload: dict[str, Any] | None = None,
) -> str:
    """Validate an RC candidate workflow_dispatch inside GitHub Actions before any heavy job."""
    sha = validate_candidate_sha(rc_candidate_sha)
    if repository != CANONICAL_REPOSITORY:
        raise CandidateGateError(
            f"RC candidate channel is restricted to {CANONICAL_REPOSITORY}, got {repository!r}"
        )
    if event_name != "workflow_dispatch":
        raise CandidateGateError(
            f"RC candidate channel requires workflow_dispatch, got {event_name!r}"
        )
    if ref != MASTER_REF:
        raise CandidateGateError(
            f"RC candidate channel requires {MASTER_REF}, got {ref!r}"
        )
    if not isinstance(github_sha, str) or CANONICAL_SHA_RE.fullmatch(github_sha) is None:
        raise CandidateGateError(f"Invalid server GITHUB_SHA: {github_sha!r}")
    if github_sha != sha:
        raise CandidateGateError(
            f"Master head moved between selection and dispatch: expected {sha}, server head is {github_sha}"
        )
    if not isinstance(actual_checkout_sha, str) or actual_checkout_sha.lower() != sha:
        raise CandidateGateError(
            f"Actual git checkout HEAD {actual_checkout_sha!r} does not match expected RC candidate {sha}"
        )
    if actor not in controllers:
        raise CandidateGateError(f"Actor {actor!r} is not an authorized RC candidate controller")
    expected_id = str(controllers[actor])
    if actor_id != expected_id:
        raise CandidateGateError(
            f"Server actor_id {actor_id!r} does not match authorized controller {actor!r}"
        )
    if triggering_actor not in controllers:
        raise CandidateGateError(
            f"Triggering actor {triggering_actor!r} is not an authorized RC candidate controller"
        )
    if isinstance(event_payload, dict) and "sender" in event_payload:
        sender = event_payload.get("sender")
        if not is_trusted_actor(sender, controllers) or sender.get("login") != actor:
            raise CandidateGateError(
                "Workflow event sender does not match the authorized RC candidate controller"
            )
    return sha


def read_checkout_head(cwd: Path | None = None) -> str:
    try:
        result = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=cwd,
            capture_output=True,
            text=True,
            check=True,
            timeout=15,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise CandidateGateError(f"Could not read actual git checkout HEAD: {exc}") from None
    head = result.stdout.strip().lower()
    if CANONICAL_SHA_RE.fullmatch(head) is None:
        raise CandidateGateError(f"Unexpected git checkout HEAD: {head!r}")
    return head


def is_job_actually_started(job: dict[str, Any]) -> bool:
    """True only when a job actually ran on a runner (not queued/waiting/skipped)."""
    status = job.get("status")
    conclusion = job.get("conclusion")
    if conclusion == "skipped":
        return False
    if status == "completed":
        return True
    if status == "in_progress":
        # A real in_progress job has a runner or started_at timestamp.
        return bool(job.get("started_at")) or job.get("runner_id") is not None
    return False


def run_has_actually_started(jobs: list[dict[str, Any]]) -> bool:
    """True when an active run has real started/completed jobs (never zero-job fake in_progress)."""
    if backstop.has_executed_dedup_cancel(jobs):
        return False
    return any(is_job_actually_started(job) for job in jobs)


def run_has_created_non_waiting_job(jobs: list[dict[str, Any]]) -> bool:
    """True once a run has exited workflow concurrency and created a non-waiting job."""
    if backstop.has_executed_dedup_cancel(jobs):
        return False
    return any(
        job.get("status") in {"queued", "in_progress", "completed"}
        and job.get("conclusion") != "skipped"
        for job in jobs
    )


def candidate_run_has_committed_matrix(jobs: list[dict[str, Any]]) -> bool:
    """True only when a candidate run moved past `changes` into real matrix/producer jobs.

    A candidate run that yields via ``dedup_suppressed=true`` sets all producer
    jobs to ``skip`` and starts ``dedup-cancel``, so it can never satisfy this
    predicate. This guarantees zero mutual-yield deadlock between ``push`` and
    ``workflow_dispatch``.
    """
    if backstop.has_executed_dedup_cancel(jobs):
        return False
    return any(
        isinstance(job.get("name"), str)
        and job["name"] not in NON_PRODUCER_JOBS
        and job.get("conclusion") != "skipped"
        for job in jobs
    )


def first_runner_acquired_utc(jobs: list[dict[str, Any]]) -> datetime | None:
    earliest: datetime | None = None
    for job in jobs:
        if job.get("conclusion") == "skipped":
            continue
        if not is_job_actually_started(job):
            continue
        started = job.get("started_at")
        if not isinstance(started, str) or not started:
            continue
        parsed = _parse_utc(started, context=f"job {job.get('name')!r} started_at")
        if earliest is None or parsed < earliest:
            earliest = parsed
    return earliest


class DispatchGitHubApi(backstop.GitHubApi):
    """GitHub REST client adding authenticated caller lookup and non-retrying workflow dispatch."""

    def get_user(self) -> dict[str, Any]:
        url = f"{self.api_root}/user"
        request = urllib.request.Request(
            url,
            headers={
                "Accept": "application/vnd.github+json",
                "Authorization": f"Bearer {self.token}",
                "User-Agent": "avibe-rc-candidate-full/1",
                "X-GitHub-Api-Version": "2022-11-28",
            },
        )
        for delay in (1, 2, 4, 0):
            try:
                with self.opener(request, timeout=30) as response:
                    payload = json.load(response)
                    if not isinstance(payload, dict):
                        raise UnverifiedCandidateError("GitHub /user returned an invalid response")
                    return payload
            except urllib.error.HTTPError as exc:
                exc.close()
                if not delay or not 500 <= exc.code < 600:
                    raise UnverifiedCandidateError(f"GitHub /user request failed (HTTP {exc.code})") from None
            except (OSError, http.client.IncompleteRead) as exc:
                if not delay:
                    raise UnverifiedCandidateError(f"GitHub /user request failed ({type(exc).__name__})") from None
            except json.JSONDecodeError as exc:
                raise UnverifiedCandidateError(f"GitHub /user request failed ({type(exc).__name__})") from None
            time.sleep(delay)
        raise UnverifiedCandidateError("GitHub /user request failed")

    def post_dispatch(self, workflow: str, *, ref: str, inputs: dict[str, str]) -> None:
        """Dispatch a workflow once; never auto-retry ambiguous network/5xx outcomes."""
        path = f"actions/workflows/{urllib.parse.quote(workflow, safe='')}/dispatches"
        url = f"{self.api_root}/repos/{self.repository}/{path}"
        body = json.dumps({"ref": ref, "inputs": inputs}).encode("utf-8")
        request = urllib.request.Request(
            url,
            data=body,
            method="POST",
            headers={
                "Accept": "application/vnd.github+json",
                "Authorization": f"Bearer {self.token}",
                "Content-Type": "application/json",
                "User-Agent": "avibe-rc-candidate-full/1",
                "X-GitHub-Api-Version": "2022-11-28",
            },
        )
        try:
            with self.opener(request, timeout=30) as response:
                status = getattr(response, "status", 204)
                if status not in (200, 201, 202, 204):
                    raise DispatchUncertainError(f"Unexpected dispatch HTTP status {status}")
        except urllib.error.HTTPError as exc:
            exc.close()
            if 500 <= exc.code < 600:
                raise DispatchUncertainError(f"Dispatch HTTP {exc.code}; receipt uncertain") from None
            raise CandidateGateError(f"GitHub workflow dispatch refused (HTTP {exc.code})") from None
        except (OSError, http.client.IncompleteRead) as exc:
            raise DispatchUncertainError(f"Dispatch transport error ({type(exc).__name__}); receipt uncertain") from None


def _strict_run_id(run: dict[str, Any]) -> int:
    run_id = run.get("id")
    if type(run_id) is not int or run_id <= 0:
        raise UnverifiedCandidateError(f"GitHub returned an invalid workflow run id: {run_id!r}")
    return run_id


def _strict_run_attempt(run: dict[str, Any]) -> int:
    attempt = run.get("run_attempt")
    if type(attempt) is not int or attempt < 1:
        raise UnverifiedCandidateError(
            f"GitHub returned an invalid run_attempt={attempt!r} for run {run.get('id')!r}"
        )
    return attempt


def fetch_master_head_sha(api: backstop.GitHubApi) -> str:
    try:
        payload = api.get("git/ref/heads/master")
    except backstop.ReleaseBackstopError as exc:
        raise UnverifiedCandidateError(f"Could not read server master ref: {exc}") from None
    if not isinstance(payload, dict) or payload.get("ref") != MASTER_REF:
        raise UnverifiedCandidateError("GitHub returned an invalid master ref payload")
    obj = payload.get("object")
    if not isinstance(obj, dict) or obj.get("type") != "commit":
        raise UnverifiedCandidateError("GitHub master ref does not point to a commit")
    sha = obj.get("sha")
    if not isinstance(sha, str) or CANONICAL_SHA_RE.fullmatch(sha.lower()) is None:
        raise UnverifiedCandidateError(f"GitHub master ref returned invalid SHA: {sha!r}")
    return sha.lower()


def require_on_master(api: backstop.GitHubApi, sha: str) -> None:
    try:
        backstop._require_on_master(api, sha)
    except backstop.ReleaseBackstopError as exc:
        raise CandidateGateError(str(exc)) from None


def fetch_exact_sha_runs(
    api: backstop.GitHubApi,
    sha: str,
    *,
    events: tuple[str, ...] = ("push", "workflow_dispatch"),
) -> list[dict[str, Any]]:
    path = f"actions/workflows/{urllib.parse.quote(backstop.WORKFLOW, safe='')}/runs"
    runs: list[dict[str, Any]] = []
    seen_ids: set[int] = set()
    for event in events:
        try:
            page_runs = backstop._paged(
                api,
                path,
                query={
                    "event": event,
                    "branch": backstop.MASTER_BRANCH,
                    "head_sha": sha,
                },
            )
        except backstop.ReleaseBackstopError as exc:
            raise UnverifiedCandidateError(f"Could not read {event} runs for {sha}: {exc}") from None
        for run in page_runs:
            run_id = _strict_run_id(run)
            if run_id in seen_ids:
                raise UnverifiedCandidateError(f"Duplicate workflow run id {run_id} in GitHub response")
            seen_ids.add(run_id)
            if (
                run.get("event") == event
                and run.get("head_branch") == backstop.MASTER_BRANCH
                and run.get("path") == backstop.WORKFLOW_PATH
                and isinstance(run.get("head_sha"), str)
                and run["head_sha"].lower() == sha
            ):
                _strict_run_attempt(run)
                runs.append(run)
    return sorted(runs, key=lambda r: r["id"], reverse=True)


def fetch_recent_master_dispatches(api: backstop.GitHubApi) -> list[dict[str, Any]]:
    """Fetch page 1 of recent master workflow_dispatch runs (for head-move rejection detection)."""
    path = f"actions/workflows/{urllib.parse.quote(backstop.WORKFLOW, safe='')}/runs"
    try:
        payload = api.get(
            path,
            query={
                "event": "workflow_dispatch",
                "branch": backstop.MASTER_BRANCH,
                "per_page": 20,
                "page": 1,
            },
        )
    except backstop.ReleaseBackstopError as exc:
        raise UnverifiedCandidateError(f"Could not read recent master dispatches: {exc}") from None
    if not isinstance(payload, dict):
        raise UnverifiedCandidateError("GitHub returned an invalid workflow_runs payload")
    if "total_count" in payload:
        count = payload["total_count"]
        if type(count) is not int or count < 0:
            raise UnverifiedCandidateError("GitHub returned an invalid workflow_runs total_count")
    items = payload.get("workflow_runs")
    if not isinstance(items, list):
        raise UnverifiedCandidateError("GitHub returned an invalid workflow_runs payload")
    result: list[dict[str, Any]] = []
    for run in items:
        if (
            isinstance(run, dict)
            and run.get("event") == "workflow_dispatch"
            and run.get("head_branch") == backstop.MASTER_BRANCH
            and run.get("path") == backstop.WORKFLOW_PATH
        ):
            _strict_run_id(run)
            result.append(run)
    return result


def fetch_run_jobs(api: backstop.GitHubApi, run_id: int, run_attempt: int) -> list[dict[str, Any]]:
    try:
        return backstop._paged(api, f"actions/runs/{run_id}/attempts/{run_attempt}/jobs", query={})
    except backstop.ReleaseBackstopError as exc:
        raise UnverifiedCandidateError(
            f"Could not read exact-attempt jobs for run {run_id} attempt {run_attempt}: {exc}"
        ) from None


def fetch_single_run(api: backstop.GitHubApi, run_id: int) -> dict[str, Any]:
    try:
        payload = api.get(f"actions/runs/{run_id}")
    except backstop.ReleaseBackstopError as exc:
        raise UnverifiedCandidateError(f"Could not read workflow run {run_id}: {exc}") from None
    if not isinstance(payload, dict) or payload.get("id") != run_id:
        raise UnverifiedCandidateError(f"GitHub returned mismatched run payload for {run_id}")
    _strict_run_attempt(payload)
    return payload


@dataclass(frozen=True)
class ClassifiedRun:
    run: dict[str, Any]
    jobs: list[dict[str, Any]]
    state: str
    run_id: int
    run_attempt: int
    event: str
    terminal_job: dict[str, Any] | None = None


def classify_run(
    run: dict[str, Any],
    jobs: list[dict[str, Any]],
    *,
    sha: str,
    controllers: dict[str, int],
) -> ClassifiedRun:
    run_id = _strict_run_id(run)
    attempt = _strict_run_attempt(run)
    event = str(run.get("event"))
    status = run.get("status")
    conclusion = run.get("conclusion")

    if backstop.is_rejected_or_mismatched_candidate_run(run, sha):
        return ClassifiedRun(run, jobs, "rejected_candidate", run_id, attempt, event)

    if backstop.has_executed_dedup_cancel(jobs):
        return ClassifiedRun(run, jobs, "suppressed_or_cancelled", run_id, attempt, event)

    if status == "completed":
        if conclusion in {"cancelled", "skipped"}:
            return ClassifiedRun(run, jobs, "suppressed_or_cancelled", run_id, attempt, event)
        if conclusion == "success":
            try:
                terminal = backstop.verify_backstop_terminal_job(
                    jobs, run_id=run_id, run_attempt=attempt, source_sha=sha,
                )
            except backstop.ReleaseBackstopError as exc:
                raise UnverifiedCandidateError(str(exc)) from None
            if terminal is not None:
                return ClassifiedRun(run, jobs, "green_backstop", run_id, attempt, event, terminal_job=terminal)
            return ClassifiedRun(run, jobs, "shell_non_proof", run_id, attempt, event)
        if conclusion in ACTUAL_RED_CONCLUSIONS:
            # Ignore unauthorized workflow_dispatch rejections that never left `changes`.
            if (
                event == "workflow_dispatch"
                and run.get("actor") is not None
                and not is_trusted_actor(run.get("actor"), controllers)
                and not candidate_run_has_committed_matrix(jobs)
            ):
                return ClassifiedRun(run, jobs, "rejected_candidate", run_id, attempt, event)
            return ClassifiedRun(run, jobs, "actual_red", run_id, attempt, event)
        raise UnverifiedCandidateError(
            f"Run {run_id} attempt {attempt} ended with unrecognized conclusion {conclusion!r}"
        )

    if run_has_actually_started(jobs):
        return ClassifiedRun(run, jobs, "active_started", run_id, attempt, event)
    if is_trusted_candidate_run(run, sha, controllers):
        return ClassifiedRun(run, jobs, "active_candidate_pending", run_id, attempt, event)
    return ClassifiedRun(run, jobs, "pending_zero_job_natural", run_id, attempt, event)


def inspect_sha_runs(
    api: backstop.GitHubApi,
    sha: str,
    *,
    controllers: dict[str, int],
    exclude_run_id: int | None = None,
    events: tuple[str, ...] = ("push", "workflow_dispatch"),
) -> list[ClassifiedRun]:
    classified: list[ClassifiedRun] = []
    for run in fetch_exact_sha_runs(api, sha, events=events):
        run_id = _strict_run_id(run)
        if exclude_run_id is not None and run_id == exclude_run_id:
            continue
        attempt = _strict_run_attempt(run)
        jobs = fetch_run_jobs(api, run_id, attempt)
        classified.append(classify_run(run, jobs, sha=sha, controllers=controllers))
    return classified


def evaluate_workflow_dedup(
    api: backstop.GitHubApi,
    *,
    event_name: str,
    sha: str,
    current_run_id: int,
    controllers: dict[str, int],
    overlap_wait_seconds: float = 15.0,
    poll_interval: float = 3.0,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> DedupDecision:
    """Server-side same-SHA dedup decision executed inside ``lint.yml`` ``changes``."""
    if event_name == "workflow_dispatch":
        others = inspect_sha_runs(api, sha, controllers=controllers, exclude_run_id=current_run_id)
        for item in others:
            if item.state == "green_backstop":
                return DedupDecision(True, "already_green", item.run_id)
        for item in others:
            if item.state == "actual_red":
                raise ActualRedRunError(
                    f"Actual red full run {item.run_id} attempt {item.run_attempt} already exists for {sha}; "
                    "refusing to run a duplicate candidate hoping for green."
                )
        # Natural push wins ties as soon as it has any non-waiting job created.
        for item in others:
            if (
                item.event == "push"
                and item.run.get("status") != "completed"
                and run_has_created_non_waiting_job(item.jobs)
            ):
                return DedupDecision(True, "natural_push_started", item.run_id)
        # An earlier trusted candidate run for the exact same SHA keeps ownership.
        for item in others:
            if (
                item.run_id < current_run_id
                and item.run.get("status") != "completed"
                and is_trusted_candidate_run(item.run, sha, controllers)
                and not backstop.has_executed_dedup_cancel(item.jobs)
            ):
                return DedupDecision(True, "earlier_candidate_active", item.run_id)
        return DedupDecision(False)

    if event_name == "push":
        deadline = time.monotonic() + max(0.0, overlap_wait_seconds)
        while True:
            candidates = [
                item
                for item in inspect_sha_runs(
                    api, sha, controllers=controllers, exclude_run_id=current_run_id, events=("workflow_dispatch",),
                )
                if is_trusted_candidate_run(item.run, sha, controllers)
            ]
            for item in candidates:
                if item.state == "green_backstop":
                    return DedupDecision(True, "candidate_already_green", item.run_id)
            for item in candidates:
                if (
                    item.run.get("status") != "completed"
                    and candidate_run_has_committed_matrix(item.jobs)
                ):
                    return DedupDecision(True, "candidate_already_running", item.run_id)
            overlapping = [
                item
                for item in candidates
                if item.run.get("status") != "completed"
                and not backstop.has_executed_dedup_cancel(item.jobs)
            ]
            if not overlapping or time.monotonic() >= deadline:
                return DedupDecision(False)
            sleep_fn(min(poll_interval, max(0.0, deadline - time.monotonic())))

    return DedupDecision(False)


def _green_reuse_record(
    *,
    repository: str,
    sha: str,
    selection_dt: datetime,
    item: ClassifiedRun,
    confirm_dt: datetime,
    reason: str = "reused existing verified green full master backstop",
) -> CandidateRecord:
    created_dt = _parse_utc(item.run.get("created_at"), context="run created_at") if item.run.get("created_at") else None
    first_runner_dt = first_runner_acquired_utc(item.jobs)
    hist_verdict_raw = (item.terminal_job or {}).get("completed_at") or item.run.get("updated_at")
    hist_verdict_dt = _parse_utc(hist_verdict_raw, context="historical verdict time") if hist_verdict_raw else None
    return CandidateRecord(
        schema_version=1,
        repository=repository,
        sha=sha,
        selection_utc=_format_utc(selection_dt) or "",
        action="reuse_green",
        mode="reuse",
        run_id=item.run_id,
        run_attempt=item.run_attempt,
        run_event=item.event,
        first_runner_acquired_utc=_format_utc(first_runner_dt),
        verdict="success",
        verdict_utc=_format_utc(confirm_dt) or "",
        selection_to_verdict_seconds=None,
        confirm_latency_seconds=_elapsed_seconds(selection_dt, confirm_dt),
        historical_run_created_utc=_format_utc(created_dt),
        historical_verdict_utc=_format_utc(hist_verdict_dt),
        historical_execution_seconds=_elapsed_seconds(created_dt, hist_verdict_dt),
        historical_runner_wall_seconds=_elapsed_seconds(first_runner_dt, hist_verdict_dt),
        reason=reason,
    )


def _wait_for_verdict(
    api: backstop.GitHubApi,
    *,
    repository: str,
    sha: str,
    selection_dt: datetime,
    action: str,
    mode: str,
    initial_run: ClassifiedRun,
    controllers: dict[str, int],
    poll_interval: float,
    wait_timeout: float,
    now_fn: Callable[[], datetime],
    sleep_fn: Callable[[float], None],
) -> CandidateRecord:
    tracked_id = initial_run.run_id
    handoff_from: int | None = None
    deadline = time.monotonic() + max(0.0, wait_timeout)

    while True:
        run = fetch_single_run(api, tracked_id)
        if (
            run.get("head_branch") != backstop.MASTER_BRANCH
            or run.get("path") != backstop.WORKFLOW_PATH
            or not isinstance(run.get("head_sha"), str)
            or run["head_sha"].lower() != sha
        ):
            raise UnverifiedCandidateError(
                f"Tracked run {tracked_id} identity drifted away from master/{sha}"
            )
        attempt = _strict_run_attempt(run)
        jobs = fetch_run_jobs(api, tracked_id, attempt)
        item = classify_run(run, jobs, sha=sha, controllers=controllers)

        if item.state == "green_backstop":
            verdict_dt = now_fn()
            return CandidateRecord(
                schema_version=1,
                repository=repository,
                sha=sha,
                selection_utc=_format_utc(selection_dt) or "",
                action=action,
                mode=mode,
                run_id=item.run_id,
                run_attempt=item.run_attempt,
                run_event=item.event,
                first_runner_acquired_utc=_format_utc(first_runner_acquired_utc(item.jobs)),
                verdict="success",
                verdict_utc=_format_utc(verdict_dt) or "",
                selection_to_verdict_seconds=_elapsed_seconds(selection_dt, verdict_dt),
                handoff_from_run_id=handoff_from,
                reason="verified exact-attempt master-full-backstop green",
            )

        if item.state == "shell_non_proof":
            raise UnverifiedCandidateError(
                f"Run {item.run_id} attempt {item.run_attempt} concluded success without a verified "
                f"unique {backstop.TERMINAL_JOB!r} job (skipped-matrix shell is never proof)."
            )

        if item.state == "actual_red":
            verdict_dt = now_fn()
            return CandidateRecord(
                schema_version=1,
                repository=repository,
                sha=sha,
                selection_utc=_format_utc(selection_dt) or "",
                action=action,
                mode=mode,
                run_id=item.run_id,
                run_attempt=item.run_attempt,
                run_event=item.event,
                first_runner_acquired_utc=_format_utc(first_runner_acquired_utc(item.jobs)),
                verdict="failure",
                verdict_utc=_format_utc(verdict_dt) or "",
                selection_to_verdict_seconds=_elapsed_seconds(selection_dt, verdict_dt),
                handoff_from_run_id=handoff_from,
                reason=f"run {item.run_id} attempt {item.run_attempt} concluded {run.get('conclusion')}",
            )

        if item.state == "suppressed_or_cancelled":
            # A dedup-suppressed run hands off to the actually-producing run for the exact same SHA.
            peers = inspect_sha_runs(api, sha, controllers=controllers, exclude_run_id=tracked_id)
            for peer in peers:
                if peer.state == "green_backstop":
                    verdict_dt = now_fn()
                    return CandidateRecord(
                        schema_version=1,
                        repository=repository,
                        sha=sha,
                        selection_utc=_format_utc(selection_dt) or "",
                        action="reuse_handoff",
                        mode="reuse",
                        run_id=peer.run_id,
                        run_attempt=peer.run_attempt,
                        run_event=peer.event,
                        first_runner_acquired_utc=_format_utc(first_runner_acquired_utc(peer.jobs)),
                        verdict="success",
                        verdict_utc=_format_utc(verdict_dt) or "",
                        selection_to_verdict_seconds=_elapsed_seconds(selection_dt, verdict_dt),
                        handoff_from_run_id=tracked_id,
                        reason=f"run {tracked_id} yielded via dedup; producing run {peer.run_id} is green",
                    )
            for peer in peers:
                if peer.state in {"active_started", "active_candidate_pending"}:
                    handoff_from = tracked_id
                    tracked_id = peer.run_id
                    action = "reuse_handoff"
                    mode = "reuse"
                    break
            else:
                for peer in peers:
                    if peer.state == "actual_red":
                        verdict_dt = now_fn()
                        return CandidateRecord(
                            schema_version=1,
                            repository=repository,
                            sha=sha,
                            selection_utc=_format_utc(selection_dt) or "",
                            action="reuse_handoff",
                            mode="reuse",
                            run_id=peer.run_id,
                            run_attempt=peer.run_attempt,
                            run_event=peer.event,
                            first_runner_acquired_utc=_format_utc(first_runner_acquired_utc(peer.jobs)),
                            verdict="failure",
                            verdict_utc=_format_utc(verdict_dt) or "",
                            selection_to_verdict_seconds=_elapsed_seconds(selection_dt, verdict_dt),
                            handoff_from_run_id=tracked_id,
                            reason=f"run {tracked_id} yielded; producing run {peer.run_id} failed",
                        )
                raise UnverifiedCandidateError(
                    f"Tracked run {tracked_id} was cancelled/suppressed and no producing run for {sha} exists"
                )
            continue

        if item.state == "rejected_candidate":
            verdict_dt = now_fn()
            return CandidateRecord(
                schema_version=1,
                repository=repository,
                sha=sha,
                selection_utc=_format_utc(selection_dt) or "",
                action="rejected_candidate",
                mode="rejected",
                run_id=item.run_id,
                run_attempt=item.run_attempt,
                run_event=item.event,
                first_runner_acquired_utc=_format_utc(first_runner_acquired_utc(item.jobs)),
                verdict="rejected",
                verdict_utc=_format_utc(verdict_dt) or "",
                selection_to_verdict_seconds=_elapsed_seconds(selection_dt, verdict_dt),
                handoff_from_run_id=handoff_from,
                reason=f"candidate run {item.run_id} was rejected before heavy jobs",
            )

        if time.monotonic() >= deadline:
            raise UnverifiedCandidateError(
                f"Timed out waiting for run {tracked_id} attempt {attempt} at {sha} to finish"
            )
        sleep_fn(poll_interval)


def _discover_dispatched_run(
    api: backstop.GitHubApi,
    *,
    sha: str,
    controllers: dict[str, int],
    pre_dispatch_sha_ids: set[int],
    pre_dispatch_recent_ids: set[int],
    receipt_timeout: float,
    poll_interval: float,
    sleep_fn: Callable[[float], None],
) -> tuple[str, ClassifiedRun | None, str | None]:
    """Bind the newly created workflow_dispatch run without blind re-dispatch.

    Returns ``(status, classified_run, master_head_sha)`` where status is one of
    ``"bound"``, ``"head_moved"``, ``"ambiguous"``, or ``"missing"``.
    """
    deadline = time.monotonic() + max(0.0, receipt_timeout)
    while True:
        sha_dispatches = fetch_exact_sha_runs(api, sha, events=("workflow_dispatch",))
        new_matching = [
            run
            for run in sha_dispatches
            if _strict_run_id(run) not in pre_dispatch_sha_ids
            and is_trusted_candidate_run(run, sha, controllers)
        ]
        if len(new_matching) == 1:
            run = new_matching[0]
            run_id = _strict_run_id(run)
            attempt = _strict_run_attempt(run)
            jobs = fetch_run_jobs(api, run_id, attempt)
            return "bound", classify_run(run, jobs, sha=sha, controllers=controllers), sha
        if len(new_matching) > 1:
            return "ambiguous", None, None

        # Check if master moved between our pre-dispatch ref check and GitHub's dispatch resolution.
        recent = fetch_recent_master_dispatches(api)
        rejected_new = [
            run
            for run in recent
            if _strict_run_id(run) not in pre_dispatch_recent_ids
            and is_rejected_candidate_dispatch(run)
            and is_trusted_actor(run.get("actor"), controllers)
        ]
        if rejected_new:
            current_master = fetch_master_head_sha(api)
            if current_master != sha:
                run = rejected_new[0]
                run_id = _strict_run_id(run)
                attempt = _strict_run_attempt(run)
                jobs = fetch_run_jobs(api, run_id, attempt)
                return "head_moved", classify_run(run, jobs, sha=sha, controllers=controllers), current_master

        if time.monotonic() >= deadline:
            current_master = fetch_master_head_sha(api)
            if current_master != sha:
                return "head_moved", None, current_master
            return "missing", None, current_master
        sleep_fn(min(poll_interval, max(0.0, deadline - time.monotonic())))


def ensure_candidate_full(
    api: DispatchGitHubApi,
    *,
    repository: str,
    sha: str,
    wait: bool = False,
    root: Path = ROOT,
    poll_interval: float = 15.0,
    receipt_timeout: float = 60.0,
    wait_timeout: float = 3600.0,
    now_fn: Callable[[], datetime] = _utc_now,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> CandidateRecord:
    """Ensure exact master ``sha`` has a single full-backstop verification run."""
    selection_dt = now_fn()
    canonical_sha = validate_candidate_sha(sha)
    if repository != CANONICAL_REPOSITORY:
        raise CandidateGateError(
            f"RC candidate entry is restricted to {CANONICAL_REPOSITORY}, got {repository!r}"
        )
    controllers = load_trusted_controllers(root)

    # Confirm exact SHA is on master (either current head or already an ancestor of master).
    master_head_sha = fetch_master_head_sha(api)
    if master_head_sha != canonical_sha:
        require_on_master(api, canonical_sha)

    existing = inspect_sha_runs(api, canonical_sha, controllers=controllers)

    # 1. Reuse existing verified green full+backstop (never conflating confirm latency with history).
    for item in existing:
        if item.state == "green_backstop":
            return _green_reuse_record(
                repository=repository,
                sha=canonical_sha,
                selection_dt=selection_dt,
                item=item,
                confirm_dt=now_fn(),
            )

    # 2. Follow an already actually-started natural or candidate run.
    for item in existing:
        if item.state == "active_started":
            if wait:
                return _wait_for_verdict(
                    api,
                    repository=repository,
                    sha=canonical_sha,
                    selection_dt=selection_dt,
                    action="reuse_running",
                    mode="reuse",
                    initial_run=item,
                    controllers=controllers,
                    poll_interval=poll_interval,
                    wait_timeout=wait_timeout,
                    now_fn=now_fn,
                    sleep_fn=sleep_fn,
                )
            now_dt = now_fn()
            return CandidateRecord(
                schema_version=1,
                repository=repository,
                sha=canonical_sha,
                selection_utc=_format_utc(selection_dt) or "",
                action="reuse_running",
                mode="reuse",
                run_id=item.run_id,
                run_attempt=item.run_attempt,
                run_event=item.event,
                first_runner_acquired_utc=_format_utc(first_runner_acquired_utc(item.jobs)),
                verdict="pending",
                verdict_utc=_format_utc(now_dt) or "",
                reason="following existing actually-started full run",
            )

    # 3. Follow an already-dispatched same-SHA RC candidate run (even before its first job appears).
    for item in existing:
        if item.state == "active_candidate_pending":
            if wait:
                return _wait_for_verdict(
                    api,
                    repository=repository,
                    sha=canonical_sha,
                    selection_dt=selection_dt,
                    action="reuse_candidate_pending",
                    mode="reuse",
                    initial_run=item,
                    controllers=controllers,
                    poll_interval=poll_interval,
                    wait_timeout=wait_timeout,
                    now_fn=now_fn,
                    sleep_fn=sleep_fn,
                )
            now_dt = now_fn()
            return CandidateRecord(
                schema_version=1,
                repository=repository,
                sha=canonical_sha,
                selection_utc=_format_utc(selection_dt) or "",
                action="reuse_candidate_pending",
                mode="reuse",
                run_id=item.run_id,
                run_attempt=item.run_attempt,
                run_event=item.event,
                first_runner_acquired_utc=None,
                verdict="pending",
                verdict_utc=_format_utc(now_dt) or "",
                reason="following already-dispatched same-SHA RC candidate run",
            )

    # 4. Never re-dispatch an actually red SHA hoping for green.
    for item in existing:
        if item.state == "actual_red":
            now_dt = now_fn()
            return CandidateRecord(
                schema_version=1,
                repository=repository,
                sha=canonical_sha,
                selection_utc=_format_utc(selection_dt) or "",
                action="refused_red",
                mode="refused",
                run_id=item.run_id,
                run_attempt=item.run_attempt,
                run_event=item.event,
                first_runner_acquired_utc=_format_utc(first_runner_acquired_utc(item.jobs)),
                verdict="failure",
                verdict_utc=_format_utc(now_dt) or "",
                reason=f"existing full run {item.run_id} attempt {item.run_attempt} failed; refusing re-dispatch",
            )

    # 5. Dispatch is only valid when server master ref still equals the exact selected SHA.
    if master_head_sha != canonical_sha:
        now_dt = now_fn()
        return CandidateRecord(
            schema_version=1,
            repository=repository,
            sha=canonical_sha,
            selection_utc=_format_utc(selection_dt) or "",
            action="rejected_head_moved",
            mode="rejected",
            run_id=None,
            run_attempt=None,
            run_event=None,
            first_runner_acquired_utc=None,
            verdict="rejected",
            verdict_utc=_format_utc(now_dt) or "",
            master_head_sha=master_head_sha,
            reason=f"master ref is {master_head_sha}, not selected {canonical_sha}; refusing to dispatch",
        )

    # 6. Verify authenticated caller identity via GitHub /user (never self-reported).
    caller = api.get_user()
    if not is_trusted_actor(caller, controllers):
        now_dt = now_fn()
        return CandidateRecord(
            schema_version=1,
            repository=repository,
            sha=canonical_sha,
            selection_utc=_format_utc(selection_dt) or "",
            action="rejected_unauthorized",
            mode="rejected",
            run_id=None,
            run_attempt=None,
            run_event=None,
            first_runner_acquired_utc=None,
            verdict="rejected",
            verdict_utc=_format_utc(now_dt) or "",
            reason=f"authenticated GitHub caller {caller.get('login')!r} is not an authorized RC controller",
        )

    # Snapshot pre-dispatch workflow_dispatch IDs so receipt discovery is unambiguous.
    pre_sha_ids = {item.run_id for item in existing if item.event == "workflow_dispatch"}
    pre_recent_ids = {_strict_run_id(run) for run in fetch_recent_master_dispatches(api)}

    # Final pre-dispatch server master-ref check to narrow selection->dispatch race.
    master_head_sha = fetch_master_head_sha(api)
    if master_head_sha != canonical_sha:
        now_dt = now_fn()
        return CandidateRecord(
            schema_version=1,
            repository=repository,
            sha=canonical_sha,
            selection_utc=_format_utc(selection_dt) or "",
            action="rejected_head_moved",
            mode="rejected",
            run_id=None,
            run_attempt=None,
            run_event=None,
            first_runner_acquired_utc=None,
            verdict="rejected",
            verdict_utc=_format_utc(now_dt) or "",
            master_head_sha=master_head_sha,
            reason=f"master ref advanced to {master_head_sha} before dispatch; refusing to dispatch",
        )

    uncertain_error: str | None = None
    try:
        api.post_dispatch(
            backstop.WORKFLOW,
            ref=backstop.MASTER_BRANCH,
            inputs={"rc_candidate_sha": canonical_sha},
        )
    except DispatchUncertainError as exc:
        # Do NOT blind-retry POST; inspect GitHub to see whether the run was created.
        uncertain_error = str(exc)

    status, bound_run, observed_master = _discover_dispatched_run(
        api,
        sha=canonical_sha,
        controllers=controllers,
        pre_dispatch_sha_ids=pre_sha_ids,
        pre_dispatch_recent_ids=pre_recent_ids,
        receipt_timeout=receipt_timeout,
        poll_interval=min(poll_interval, 5.0),
        sleep_fn=sleep_fn,
    )

    if status == "head_moved":
        now_dt = now_fn()
        return CandidateRecord(
            schema_version=1,
            repository=repository,
            sha=canonical_sha,
            selection_utc=_format_utc(selection_dt) or "",
            action="rejected_head_moved",
            mode="rejected",
            run_id=bound_run.run_id if bound_run else None,
            run_attempt=bound_run.run_attempt if bound_run else None,
            run_event=bound_run.event if bound_run else None,
            first_runner_acquired_utc=None,
            verdict="rejected",
            verdict_utc=_format_utc(now_dt) or "",
            master_head_sha=observed_master,
            reason=f"master ref moved to {observed_master} during dispatch; rejected before heavy jobs",
        )

    if status == "ambiguous":
        raise UnverifiedCandidateError(
            f"Ambiguous dispatch receipt: multiple new RC candidate runs appeared for {canonical_sha}"
        )

    if status != "bound" or bound_run is None:
        detail = f" ({uncertain_error})" if uncertain_error else ""
        raise UnverifiedCandidateError(
            f"Missing dispatch receipt: no matching RC candidate run appeared for {canonical_sha}{detail}"
        )

    if wait:
        return _wait_for_verdict(
            api,
            repository=repository,
            sha=canonical_sha,
            selection_dt=selection_dt,
            action="dispatched",
            mode="dispatch",
            initial_run=bound_run,
            controllers=controllers,
            poll_interval=poll_interval,
            wait_timeout=wait_timeout,
            now_fn=now_fn,
            sleep_fn=sleep_fn,
        )

    if bound_run.state == "suppressed_or_cancelled":
        peers = inspect_sha_runs(api, canonical_sha, controllers=controllers, exclude_run_id=bound_run.run_id)
        for peer in peers:
            if peer.state == "green_backstop":
                return _green_reuse_record(
                    repository=repository,
                    sha=canonical_sha,
                    selection_dt=selection_dt,
                    item=peer,
                    confirm_dt=now_fn(),
                    reason=f"dispatched run {bound_run.run_id} yielded via dedup; producing run {peer.run_id} is green",
                )
        for peer in peers:
            if peer.state in {"active_started", "active_candidate_pending"}:
                now_dt = now_fn()
                return CandidateRecord(
                    schema_version=1,
                    repository=repository,
                    sha=canonical_sha,
                    selection_utc=_format_utc(selection_dt) or "",
                    action="reuse_handoff",
                    mode="reuse",
                    run_id=peer.run_id,
                    run_attempt=peer.run_attempt,
                    run_event=peer.event,
                    first_runner_acquired_utc=_format_utc(first_runner_acquired_utc(peer.jobs)),
                    verdict="pending",
                    verdict_utc=_format_utc(now_dt) or "",
                    handoff_from_run_id=bound_run.run_id,
                    reason=f"dispatched run {bound_run.run_id} yielded via dedup; following producing run {peer.run_id}",
                )

    now_dt = now_fn()
    return CandidateRecord(
        schema_version=1,
        repository=repository,
        sha=canonical_sha,
        selection_utc=_format_utc(selection_dt) or "",
        action="dispatched",
        mode="dispatch",
        run_id=bound_run.run_id,
        run_attempt=bound_run.run_attempt,
        run_event=bound_run.event,
        first_runner_acquired_utc=_format_utc(first_runner_acquired_utc(bound_run.jobs)),
        verdict="pending",
        verdict_utc=_format_utc(now_dt) or "",
        reason="dispatched independent RC candidate full run" + (f" (recovered after {uncertain_error})" if uncertain_error else ""),
    )


def _format_summary(record: CandidateRecord) -> str:
    parts = [
        f"sha={record.sha}",
        f"selection_utc={record.selection_utc}",
        f"mode={record.mode}",
        f"action={record.action}",
        f"verdict={record.verdict}",
        f"verdict_utc={record.verdict_utc}",
    ]
    if record.run_id is not None:
        parts.append(f"run={record.run_id}/{record.run_attempt} ({record.run_event})")
    if record.first_runner_acquired_utc is not None:
        parts.append(f"first_runner_utc={record.first_runner_acquired_utc}")
    if record.confirm_latency_seconds is not None:
        parts.append(f"confirm_latency_s={record.confirm_latency_seconds}")
    if record.historical_execution_seconds is not None:
        parts.append(f"historical_execution_s={record.historical_execution_seconds}")
    if record.selection_to_verdict_seconds is not None:
        parts.append(f"selection_to_verdict_s={record.selection_to_verdict_seconds}")
    if record.handoff_from_run_id is not None:
        parts.append(f"handoff_from={record.handoff_from_run_id}")
    if record.reason:
        parts.append(f"reason={record.reason}")
    return " | ".join(parts)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repository", default=os.environ.get("GITHUB_REPOSITORY", CANONICAL_REPOSITORY))
    parser.add_argument("--sha", required=True, help="Exact 40-character lowercase master commit SHA")
    parser.add_argument("--token", default=os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN", ""))
    parser.add_argument("--wait", action="store_true", help="Wait for the producing run to reach a terminal verdict")
    parser.add_argument("--poll-interval", type=float, default=15.0)
    parser.add_argument("--receipt-timeout", type=float, default=60.0)
    parser.add_argument("--wait-timeout", type=float, default=3600.0)
    parser.add_argument("--json-out", type=Path, help="Optional path to write the structured telemetry JSON record")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    selection_dt = _utc_now()
    try:
        api = DispatchGitHubApi(args.repository, args.token)
        record = ensure_candidate_full(
            api,
            repository=args.repository,
            sha=args.sha,
            wait=args.wait,
            poll_interval=args.poll_interval,
            receipt_timeout=args.receipt_timeout,
            wait_timeout=args.wait_timeout,
        )
    except UnverifiedCandidateError as exc:
        record = CandidateRecord(
            schema_version=1,
            repository=args.repository,
            sha=args.sha,
            selection_utc=_format_utc(selection_dt) or "",
            action="unverified",
            mode="unverified",
            run_id=None,
            run_attempt=None,
            run_event=None,
            first_runner_acquired_utc=None,
            verdict="unverified",
            verdict_utc=_format_utc(_utc_now()) or "",
            reason=str(exc),
        )
        if args.json_out:
            args.json_out.parent.mkdir(parents=True, exist_ok=True)
            args.json_out.write_text(json.dumps(record.to_dict(), indent=2, sort_keys=True) + "\n", encoding="utf-8")
        print(_format_summary(record), file=sys.stderr)
        return 2
    except (CandidateGateError, backstop.ReleaseBackstopError) as exc:
        print(f"::error::{exc}", file=sys.stderr)
        return 1

    if args.json_out:
        args.json_out.parent.mkdir(parents=True, exist_ok=True)
        args.json_out.write_text(json.dumps(record.to_dict(), indent=2, sort_keys=True) + "\n", encoding="utf-8")
    print(_format_summary(record))
    if record.verdict in {"success", "pending"}:
        return 0
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
