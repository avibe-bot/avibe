#!/usr/bin/env python3
"""Gate a release tag on proof about its exact source SHA.

Every tag needs a successful full master lint backstop at that SHA. With
``--rc-pull-request-gate``, a ``gh-vX.Y.ZrcN`` tag instead needs its SHA to be
the merge commit of a pull request merged into master whose head passed every
check master's ruleset requires; the full backstop is then only reported.
"""

from __future__ import annotations

import argparse
import hashlib
import http.client
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Callable

try:
    from scripts import ios_candidate_proof as ios_proof
except ImportError:  # run as `python3 scripts/ci_release_backstop.py`
    import ios_candidate_proof as ios_proof

API_ROOT = os.environ.get("GITHUB_API_URL", "https://api.github.com").rstrip("/")
PAGE_SIZE = 50
WORKFLOW = "lint.yml"
WORKFLOW_PATH = ".github/workflows/lint.yml"
MASTER_BRANCH = "master"
TERMINAL_JOB = "master-full-backstop"
RC_CANDIDATE_TITLE_PREFIX = "lint rc-candidate "
RC_CANDIDATE_REJECTED_PREFIX = "lint rc-candidate-rejected "
SHA_RE = re.compile(r"^[0-9a-fA-F]{40}$")
# The canonical GitHub-only pre-release tag, as scripts/desktop_release.py reads it.
RC_TAG_RE = re.compile(r"gh-v(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)rc(0|[1-9][0-9]*)")
PYPI_TAG_RE = re.compile(r"v[0-9]+\.[0-9]+\.[0-9]+(?:rc[0-9]+)?")
PASSING_CHECK_CONCLUSIONS = frozenset({"success", "skipped"})


class ReleaseBackstopError(RuntimeError):
    """Raised when an exact full master backstop cannot be proven."""


@dataclass(frozen=True)
class BackstopProof:
    run_id: int
    source_sha: str
    event: str
    # Optional optimization provenance, not a new release-gate requirement.
    run_attempt: int = 0
    # Mandatory trusted iOS RC candidate proof on commits carrying .github/workflows/ios-gate.yml.
    ios_gate: ios_proof.IosCandidateProof | None = None


@dataclass(frozen=True)
class UnverifiedJob:
    """Product's plain RC override: an accepted risk the operator attests, not evidence.

    The operator has read the backstop by hand and names the one job that never
    got a runner, a reason, and Product's go quoted. The gate does not prove the
    narrowness; it records it in the run and in the RC's notes.
    """

    job: str
    reason: str
    go: str

    def line(self) -> str:
        # Code spans render every field literally in Markdown.
        return f"not verified in this RC: `{self.job}` \u2014 `{self.reason}` (go: `{self.go}`)"


NOTES_LINE_RE = re.compile(r"not verified in this RC: `([^`\r\n]+)` \u2014 `([^`\r\n]+)` \(go: `([^`\r\n]+)`\)")
# Stage 1 binds the line it wrote to the tag's source; Stage 2 trusts no other prose.
NOTES_MARKER_RE = re.compile(r"^<!-- avibe:rc-unverified source=([0-9a-f]{40}) sha256=([0-9a-f]{64}) -->$")


@dataclass(frozen=True)
class UnverifiedProof:
    source_sha: str
    unverified: UnverifiedJob
    # The backstop's own verdict, reported and overridden: "pending", "failed" or "missing".
    backstop: str
    backstop_run_id: int | None = None
    ios_gate: ios_proof.IosCandidateProof | None = None


@dataclass(frozen=True)
class PullRequestProof:
    source_sha: str
    pull_number: int
    head_sha: str
    # Reported, never required: "success", "pending", "failed", "missing" or "unknown".
    backstop: str
    backstop_run_id: int | None = None
    full_backstop: BackstopProof | None = None
    ios_gate: ios_proof.IosCandidateProof | None = None


class _StripAuthOnCrossHostRedirect(urllib.request.HTTPRedirectHandler):
    """Strip GitHub Bearer auth when artifact zip downloads redirect to Azure SAS URLs."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        redirected = super().redirect_request(req, fp, code, msg, headers, newurl)
        if redirected is not None:
            orig_host = urllib.parse.urlsplit(req.full_url).hostname
            new_host = urllib.parse.urlsplit(newurl).hostname
            if orig_host != new_host:
                for header in ("Authorization", "X-GitHub-Api-Version", "X-github-api-version"):
                    redirected.headers.pop(header, None)
                    redirected.unredirected_hdrs.pop(header, None)
        return redirected


_SAFE_REDIRECT_OPENER = urllib.request.build_opener(_StripAuthOnCrossHostRedirect())


class GitHubApi:
    """Small authenticated GitHub REST client with no secret-bearing errors."""

    def __init__(
        self,
        repository: str,
        token: str,
        *,
        api_root: str = API_ROOT,
        opener: Callable[..., Any] = urllib.request.urlopen,
    ) -> None:
        if not repository or "/" not in repository:
            raise ReleaseBackstopError("GITHUB_REPOSITORY must be owner/repository")
        if not token:
            raise ReleaseBackstopError("GH_TOKEN is required to read GitHub Actions status")
        self.repository = repository
        self.token = token
        self.api_root = api_root.rstrip("/")
        self.opener = opener

    def _request(self, path: str, *, query: dict[str, str | int] | None = None, accept: str = "application/vnd.github+json") -> urllib.request.Request:
        url = f"{self.api_root}/repos/{self.repository}/{path.lstrip('/')}"
        if query:
            url += "?" + urllib.parse.urlencode(query)
        return urllib.request.Request(
            url,
            headers={
                "Accept": accept,
                "Authorization": f"Bearer {self.token}",
                "User-Agent": "avibe-release-backstop/1",
                "X-GitHub-Api-Version": "2022-11-28",
            },
        )

    def get(self, path: str, *, query: dict[str, str | int] | None = None) -> Any:
        request = self._request(path, query=query)
        for delay in (1, 2, 4, 0):  # No delay or retry after the last attempt.
            try:
                with self.opener(request, timeout=30) as response:
                    return json.load(response)
            except urllib.error.HTTPError as exc:
                exc.close()
                if not delay or not 500 <= exc.code < 600:
                    raise ReleaseBackstopError(f"GitHub API request failed (HTTP {exc.code})") from None
            except (OSError, http.client.IncompleteRead) as exc:  # Includes URLError and timeouts.
                if not delay:
                    raise ReleaseBackstopError(f"GitHub API request failed ({type(exc).__name__})") from None
            except json.JSONDecodeError as exc:
                raise ReleaseBackstopError(f"GitHub API request failed ({type(exc).__name__})") from None
            time.sleep(delay)

    def get_optional(self, path: str, *, query: dict[str, str | int] | None = None) -> Any | None:
        request = self._request(path, query=query)
        for delay in (1, 2, 4, 0):
            try:
                with self.opener(request, timeout=30) as response:
                    return json.load(response)
            except urllib.error.HTTPError as exc:
                exc.close()
                if exc.code == 404:
                    return None
                if not delay or not 500 <= exc.code < 600:
                    raise ReleaseBackstopError(f"GitHub API request failed (HTTP {exc.code})") from None
            except (OSError, http.client.IncompleteRead) as exc:
                if not delay:
                    raise ReleaseBackstopError(f"GitHub API request failed ({type(exc).__name__})") from None
            except json.JSONDecodeError as exc:
                raise ReleaseBackstopError(f"GitHub API request failed ({type(exc).__name__})") from None
            time.sleep(delay)

    def get_bytes(self, path: str, *, query: dict[str, str | int] | None = None) -> bytes:
        request = self._request(path, query=query)
        opener = _SAFE_REDIRECT_OPENER.open if self.opener is urllib.request.urlopen else self.opener
        for delay in (1, 2, 4, 0):
            try:
                with opener(request, timeout=30) as response:
                    return response.read()
            except urllib.error.HTTPError as exc:
                exc.close()
                if not delay or not 500 <= exc.code < 600:
                    raise ReleaseBackstopError(f"GitHub API request failed (HTTP {exc.code})") from None
            except (OSError, http.client.IncompleteRead) as exc:
                if not delay:
                    raise ReleaseBackstopError(f"GitHub API request failed ({type(exc).__name__})") from None
            time.sleep(delay)


def _sha(value: Any, *, context: str) -> str:
    if not isinstance(value, str) or SHA_RE.fullmatch(value) is None:
        raise ReleaseBackstopError(f"GitHub returned an invalid {context} SHA")
    return value.lower()


def resolve_tag_sha(api: GitHubApi, tag: str) -> str:
    """Resolve lightweight and arbitrarily nested annotated tags to a commit SHA."""

    if not tag:
        raise ReleaseBackstopError("release tag is empty")
    try:
        ref = api.get(f"git/ref/tags/{urllib.parse.quote(tag, safe='')}")
    except ReleaseBackstopError as exc:
        raise ReleaseBackstopError(f"could not resolve release tag '{tag}'") from exc
    current = ref.get("object") if isinstance(ref, dict) else None
    for _ in range(8):
        if not isinstance(current, dict):
            break
        object_type = current.get("type")
        object_sha = _sha(current.get("sha"), context=f"tag '{tag}'")
        if object_type == "commit":
            return object_sha
        if object_type != "tag":
            break
        annotated = api.get(f"git/tags/{object_sha}")
        current = annotated.get("object") if isinstance(annotated, dict) else None
    raise ReleaseBackstopError(f"release tag '{tag}' does not resolve to a commit")


def _paged(api: GitHubApi, path: str, *, query: dict[str, str]) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    total: int | None = None
    page = 1
    while True:
        payload = api.get(path, query={**query, "page": page, "per_page": PAGE_SIZE})
        page_items = payload
        if isinstance(payload, dict):
            if "total_count" in payload:
                count = payload["total_count"]
                if type(count) is not int or count < 0 or (total is not None and count != total):
                    raise ReleaseBackstopError("GitHub returned an invalid list response")
                total = count
            page_items = next(
                (payload[key] for key in ("jobs", "workflow_runs", "check_runs") if key in payload),
                None,
            )
        if not isinstance(page_items, list):
            raise ReleaseBackstopError("GitHub returned an invalid list response")
        for item in page_items:
            if isinstance(item, dict):
                items.append(item)
        if len(page_items) < PAGE_SIZE or (total is not None and len(items) >= total):
            if total is not None:
                # A repeated page can reach the advertised count while omitting jobs.
                ids = [item["id"] for item in items if isinstance(item.get("id"), int)]
                if len(items) != total or len(set(ids)) != len(ids):
                    raise ReleaseBackstopError("GitHub returned an invalid list response")
            return items
        page += 1


def _candidate_runs(api: GitHubApi, source_sha: str) -> list[dict[str, Any]]:
    path = f"actions/workflows/{urllib.parse.quote(WORKFLOW, safe='')}/runs"
    runs: list[dict[str, Any]] = []
    for event in ("push", "workflow_dispatch"):
        runs.extend(
            _paged(
                api,
                path,
                query={
                    "event": event,
                    "branch": MASTER_BRANCH,
                    "head_sha": source_sha,
                },
            )
        )
    return [
        run
        for run in runs
        if run.get("event") in {"push", "workflow_dispatch"}
        and run.get("head_branch") == MASTER_BRANCH
        and run.get("path") == WORKFLOW_PATH
        and isinstance(run.get("head_sha"), str)
        and run["head_sha"].lower() == source_sha
    ]


def is_rejected_or_mismatched_candidate_run(run: dict[str, Any], source_sha: str) -> bool:
    """Reject candidate dispatches whose server display_title rejects or names another SHA."""
    if run.get("event") != "workflow_dispatch":
        return False
    title = run.get("display_title")
    if not isinstance(title, str):
        return False
    if title.startswith(RC_CANDIDATE_REJECTED_PREFIX):
        return True
    if title.startswith(RC_CANDIDATE_TITLE_PREFIX):
        return title != f"{RC_CANDIDATE_TITLE_PREFIX}{source_sha}"
    return False


def verify_backstop_terminal_job(
    jobs: list[dict[str, Any]],
    *,
    run_id: int,
    run_attempt: int,
    source_sha: str,
) -> dict[str, Any] | None:
    """Return the unique completed/success master-full-backstop job bound to run/attempt/SHA.

    Rejects missing or duplicate terminal jobs, skipped shells, and fails closed
    when ``run_id``, ``run_attempt``, or ``head_sha`` is missing or mismatched.
    """
    terminal = [job for job in jobs if job.get("name") == TERMINAL_JOB]
    if len(terminal) != 1:
        return None
    job = terminal[0]
    if job.get("status") != "completed" or job.get("conclusion") != "success":
        return None
    job_run_id = job.get("run_id")
    if type(job_run_id) is not int or job_run_id != run_id:
        raise ReleaseBackstopError(
            f"job identity mismatch on {TERMINAL_JOB!r}: run_id={job_run_id!r} != {run_id}"
        )
    job_attempt = job.get("run_attempt")
    if type(job_attempt) is not int or job_attempt != run_attempt:
        raise ReleaseBackstopError(
            f"job identity mismatch on {TERMINAL_JOB!r}: run_attempt={job_attempt!r} != {run_attempt}"
        )
    job_sha = job.get("head_sha")
    if not isinstance(job_sha, str) or job_sha.lower() != source_sha:
        raise ReleaseBackstopError(
            f"job identity mismatch on {TERMINAL_JOB!r}: head_sha={job_sha!r} != {source_sha}"
        )
    return job


def _jobs(api: GitHubApi, run_id: int, run_attempt: int = 1) -> list[dict[str, Any]]:
    if type(run_attempt) is not int or run_attempt < 1:
        raise ReleaseBackstopError(f"invalid run_attempt={run_attempt!r} for run {run_id}")
    return _paged(api, f"actions/runs/{run_id}/attempts/{run_attempt}/jobs", query={})


def _backstop(api: GitHubApi, source_sha: str) -> tuple[BackstopProof | None, str, int | None, list[dict[str, Any]]]:
    """Return the exact-SHA proof, or the state and run that explain its absence.

    ``missing`` means no full pass finished at this SHA: none started, or the
    pending one was coalesced away or cancelled.
    """

    state: tuple[str, int | None] = ("missing", None)
    for run in _candidate_runs(api, source_sha):
        run_id = run.get("id")
        if not isinstance(run_id, int) or isinstance(run_id, bool):
            continue
        if is_rejected_or_mismatched_candidate_run(run, source_sha):
            continue
        if run.get("status") != "completed":
            state = ("pending", run_id)
        elif run.get("conclusion") == "success":
            attempt = run.get("run_attempt")
            if type(attempt) is not int or attempt < 1:
                raise ReleaseBackstopError(
                    f"full master backstop run {run_id} has invalid run_attempt={attempt!r}"
                )
            run_jobs = _jobs(api, run_id, attempt)
            if verify_backstop_terminal_job(
                run_jobs, run_id=run_id, run_attempt=attempt, source_sha=source_sha,
            ) is not None:
                proof = BackstopProof(run_id=run_id, source_sha=source_sha, event=str(run.get("event")),
                                      run_attempt=attempt)
                return proof, "success", run_id, run_jobs
        elif run.get("conclusion") not in {"cancelled", "skipped"} and state[0] == "missing":
            state = ("failed", run_id)
    return None, state[0], state[1], []


_IOS_JOB_PATTERNS = ("ios-gate", "ios-optional-pr", "ios-shell", "gate-build", "gate-shard", "ios-gate-verdict")


def _prove_ios_for_commit(
    api: GitHubApi,
    source_sha: str,
    *,
    backstop_proof: BackstopProof | None = None,
    backstop_jobs: list[dict[str, Any]] | None = None,
    require_legacy_simulator: bool = True,
    allow_ancestor: bool = False,
) -> ios_proof.IosCandidateProof | None:
    """Fail-closed iOS verification: trusted ios-gate RC OR verified legacy ios-shell / simulator."""
    try:
        commit_mode = ios_proof.classify_commit_ios_gate(api, source_sha)
        if commit_mode == "ios-gate":
            repository = getattr(api, "repository", "")
            return ios_proof.prove_ios_candidate(
                api, repository=repository, source_sha=source_sha, allow_ancestor=allow_ancestor,
            )
        if require_legacy_simulator:
            if backstop_proof is None or backstop_jobs is None:
                raise ReleaseBackstopError(
                    f"Legacy commit {source_sha} requires a green {ios_proof.LEGACY_IOS_JOB!r} job "
                    "in its exact full master backstop run."
                )
            ios_proof.verify_legacy_ios_simulator_job(
                backstop_jobs,
                run_id=backstop_proof.run_id,
                run_attempt=backstop_proof.run_attempt or 1,
                head_sha=source_sha,
            )
        return None
    except ios_proof.IosCandidateProofError as exc:
        raise ReleaseBackstopError(str(exc)) from None


def prove_backstop(api: GitHubApi, *, tag: str, allow_ancestor: bool = False) -> BackstopProof:
    return prove_backstop_sha(api, source_sha=resolve_tag_sha(api, tag), allow_ancestor=allow_ancestor)


def prove_backstop_sha(api: GitHubApi, *, source_sha: str, allow_ancestor: bool = False) -> BackstopProof:
    """Prove the exact master backstop. Only trusted release callers may opt into iOS ancestor reuse."""
    source_sha = _sha(source_sha, context="source")
    proof, _state, _run_id, run_jobs = _backstop(api, source_sha)
    if proof is None:
        raise ReleaseBackstopError(
            f"No successful full master backstop found for exact source SHA {source_sha}; "
            "wait for or re-run the full backstop at that SHA before releasing. "
            "A coalesced-away SHA cannot release without exact full proof."
        )
    ios_gate = _prove_ios_for_commit(
        api, source_sha, backstop_proof=proof, backstop_jobs=run_jobs, allow_ancestor=allow_ancestor,
    )
    if ios_gate is not None:
        return BackstopProof(
            run_id=proof.run_id,
            source_sha=proof.source_sha,
            event=proof.event,
            run_attempt=proof.run_attempt,
            ios_gate=ios_gate,
        )
    return proof


def _require_on_master(api: GitHubApi, source_sha: str) -> None:
    comparison = api.get(f"compare/{source_sha}...{MASTER_BRANCH}", query={"per_page": 1})
    comparison = comparison if isinstance(comparison, dict) else {}
    merge_base = comparison.get("merge_base_commit")
    if (
        comparison.get("status") not in {"ahead", "identical"}
        or not isinstance(merge_base, dict)
        or merge_base.get("sha") != source_sha
    ):
        raise ReleaseBackstopError(f"RC source SHA {source_sha} is not on {MASTER_BRANCH}")


def _timestamp(value: Any, *, context: str) -> datetime:
    if not isinstance(value, str):
        raise ReleaseBackstopError(f"GitHub returned an invalid {context}")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ReleaseBackstopError(f"GitHub returned an invalid {context}") from exc
    if parsed.tzinfo is None:
        raise ReleaseBackstopError(f"GitHub returned an invalid {context}")
    return parsed


def _merged_pull(api: GitHubApi, source_sha: str) -> tuple[int, str, datetime]:
    """Return the number, head SHA and merge time of the one PR whose merge into master is this SHA."""

    merged = [
        pull
        for pull in _paged(api, f"commits/{source_sha}/pulls", query={})
        if pull.get("merged_at")
        and pull.get("merge_commit_sha") == source_sha
        and isinstance(pull.get("base"), dict)
        and pull["base"].get("ref") == MASTER_BRANCH
    ]
    if len(merged) != 1:
        raise ReleaseBackstopError(
            f"Could not resolve RC source SHA {source_sha} to the one pull request merged into "
            f"{MASTER_BRANCH} as that commit; an RC is cut only from a pull request's merge commit."
        )
    number = merged[0].get("number")
    head = merged[0].get("head")
    if not isinstance(number, int) or isinstance(number, bool) or not isinstance(head, dict):
        raise ReleaseBackstopError("GitHub returned an invalid pull request")
    head_sha = _sha(head.get("sha"), context=f"pull request #{number} head")
    return number, head_sha, _timestamp(merged[0].get("merged_at"), context=f"pull request #{number} merge time")


def _required_checks(api: GitHubApi) -> list[tuple[str, int | None]]:
    """Return each context master's active rulesets require, with the app that must report it."""

    required: list[tuple[str, int | None]] = []
    for rule in _paged(api, f"rules/branches/{MASTER_BRANCH}", query={}):
        if rule.get("type") != "required_status_checks":
            continue
        parameters = rule.get("parameters")
        checks = parameters.get("required_status_checks") if isinstance(parameters, dict) else None
        for check in checks if isinstance(checks, list) else [None]:
            context = check.get("context") if isinstance(check, dict) else None
            if not isinstance(context, str) or not context:
                raise ReleaseBackstopError("GitHub returned an invalid required status check")
            integration = check.get("integration_id")
            required.append((context, integration if isinstance(integration, int) else None))
    if not required:
        raise ReleaseBackstopError(
            f"{MASTER_BRANCH} has no required status checks in an active ruleset; "
            "an RC cannot be proven without them."
        )
    return required


def _require_green_checks(api: GitHubApi, *, pull_number: int, head_sha: str, merged_at: datetime) -> None:
    """Judge each required context as the ruleset did when the pull request merged.

    Only check runs that completed at or before the merge count: a run started
    afterwards (a label event, a manual rerun) can neither block nor vouch for
    the merged state. A context with no qualifying run is missing.
    """
    runs = [
        run
        for run in _paged(api, f"commits/{head_sha}/check-runs", query={"filter": "all"})
        if isinstance(run.get("id"), int)
    ]
    problems: list[str] = []
    for context, integration in _required_checks(api):
        matching = [
            run
            for run in runs
            if run.get("name") == context
            and (integration is None or (isinstance(run.get("app"), dict) and run["app"].get("id") == integration))
        ]
        settled = [
            run
            for run in matching
            if run.get("status") == "completed"
            and run.get("completed_at") is not None
            and _timestamp(run.get("completed_at"), context=f"{context} check-run completion time") <= merged_at
        ]
        if not settled:
            if matching:
                newest = max(matching, key=lambda run: run["id"])
                state = newest.get("conclusion") or newest.get("status")
                problems.append(f"{context} (no run completed before the merge; newest is {state})")
            else:
                problems.append(f"{context} (missing)")
            continue
        # As the ruleset did at merge, judge a context by its newest settled run.
        # Newest means most recently created, not last to finish: a superseded
        # run cancelled after its replacement completed must not decide.
        newest = max(settled, key=lambda run: run["id"])
        if newest.get("conclusion") not in PASSING_CHECK_CONCLUSIONS:
            problems.append(f"{context} ({newest.get('conclusion')})")
    if problems:
        raise ReleaseBackstopError(
            f"Required checks are not green on pull request #{pull_number} head {head_sha} as merged: "
            + ", ".join(problems)
        )


def prove_rc_pull_request(api: GitHubApi, *, tag: str) -> PullRequestProof:
    """Prove an RC's source is a master merge commit whose PR head passed the required checks.

    Historical option (no current workflow invokes ``--rc-pull-request-gate``).
    Still enforces the trusted iOS RC candidate proof on post-cutover commits.
    """

    source_sha = resolve_tag_sha(api, tag)
    _require_on_master(api, source_sha)
    pull_number, head_sha, merged_at = _merged_pull(api, source_sha)
    _require_green_checks(api, pull_number=pull_number, head_sha=head_sha, merged_at=merged_at)
    ios_gate = _prove_ios_for_commit(api, source_sha, require_legacy_simulator=False)
    try:
        full_backstop, backstop, run_id, _jobs_list = _backstop(api, source_sha)
    except ReleaseBackstopError:
        full_backstop, backstop, run_id = None, "unknown", None
    return PullRequestProof(
        source_sha=source_sha,
        pull_number=pull_number,
        head_sha=head_sha,
        backstop=backstop,
        backstop_run_id=run_id,
        full_backstop=full_backstop,
        ios_gate=ios_gate,
    )


def prove_release(
    api: GitHubApi, *, tag: str, rc_pull_request_gate: bool = False, unverified: UnverifiedJob | None = None,
    source_sha: str | None = None, allow_ancestor: bool = False,
) -> BackstopProof | PullRequestProof | UnverifiedProof:
    if unverified is not None:
        if not RC_TAG_RE.fullmatch(tag):
            raise ReleaseBackstopError(f"An unverified-job exception applies only to gh-vX.Y.ZrcN tags, not {tag}")
        source_sha = source_sha or resolve_tag_sha(api, tag)
        lowered_job = unverified.job.lower()
        if any(token in lowered_job for token in _IOS_JOB_PATTERNS):
            raise ReleaseBackstopError(
                "The manual no-runner RC override cannot substitute for the trusted iOS RC candidate proof."
            )
        # Existing manual no-runner override covers only one non-iOS full-backstop job;
        # it never replaces the trusted iOS RC candidate proof.
        ios_gate = _prove_ios_for_commit(api, source_sha, require_legacy_simulator=False, allow_ancestor=allow_ancestor)
        proof, state, run_id, _jobs_list = _backstop(api, source_sha)
        # The attestation replaces the verdict, green or not; the report keeps the observed state.
        if proof is not None:
            state, run_id = "success", proof.run_id
        return UnverifiedProof(
            source_sha=source_sha,
            unverified=unverified,
            backstop=state,
            backstop_run_id=run_id,
            ios_gate=ios_gate,
        )
    if rc_pull_request_gate and RC_TAG_RE.fullmatch(tag):
        return prove_rc_pull_request(api, tag=tag)
    return prove_backstop(api, tag=tag, allow_ancestor=allow_ancestor)


_EXCEPTION_FIELD_LIMITS = {"job": 200, "reason": 300, "go": 500}


def _unverified_from(job: str, reason: str, go: str) -> UnverifiedJob | None:
    values = {"job": job.strip(), "reason": reason.strip(), "go": go.strip()}
    if not any(values.values()):
        return None
    for name, value in values.items():
        if not value:
            raise ReleaseBackstopError("An unverified-job exception needs the job, a reason and the go, all three")
        if (
            len(value) > _EXCEPTION_FIELD_LIMITS[name]
            or value.splitlines() != [value]  # Unicode line separators too, as Stage 2 reads lines.
            or any(ord(ch) < 32 or ch in "`<>" for ch in value)
        ):
            # No backticks (literal rendering) and no angle brackets (release-control comments).
            raise ReleaseBackstopError(
                f"The exception's {name} must be one plain line of at most {_EXCEPTION_FIELD_LIMITS[name]} "
                "characters, without backticks or angle brackets"
            )
    return UnverifiedJob(**values)


def unverified_from_notes(api: GitHubApi, tag: str, source_sha: str) -> UnverifiedJob | None:
    """Read the one override Stage 1 wrote and bound into this exact tag's published notes, if any.

    Trust boundary (Product's decision D): Stage 1 is the only writer of this marker. Anyone
    who can edit release notes can also dispatch Stage 1, so release editors are trusted the
    same as release operators; the marker guards against accidental prose, not against them.
    """
    release = api.get(f"releases/tags/{urllib.parse.quote(tag, safe='')}")
    body = release.get("body") if isinstance(release, dict) else None
    # LF records (CRLF tolerated), the same boundaries Stage 1's grep scrub uses.
    lines = re.split(r"\r?\n", body) if isinstance(body, str) else []
    markers = [(i, NOTES_MARKER_RE.fullmatch(line)) for i, line in enumerate(lines)]
    markers = [(i, m) for i, m in markers if m]
    if not markers:
        return None
    if len(markers) > 1:
        raise ReleaseBackstopError(f"The notes for {tag} carry more than one unverified-job marker")
    index, marker = markers[0]
    source, digest = marker.groups()
    if source != source_sha:
        raise ReleaseBackstopError(f"The unverified-job marker in {tag}'s notes names another source")
    line = lines[index - 1] if index > 0 else ""
    match = NOTES_LINE_RE.fullmatch(line)
    if match is None or hashlib.sha256(line.encode("utf-8")).hexdigest() != digest:
        raise ReleaseBackstopError(f"The unverified-job line in {tag}'s notes does not match its Stage 1 marker")
    try:
        unverified = _unverified_from(*match.groups())
    except ReleaseBackstopError as exc:
        raise ReleaseBackstopError(f"The unverified-job line in {tag}'s notes is not a valid override: {exc}") from None
    return unverified


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--repository", default=os.environ.get("GITHUB_REPOSITORY", ""))
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--tag", help="Resolve an existing release tag before checking its source")
    source.add_argument("--source-sha", help="Check the source commit before creating a tag")
    parser.add_argument(
        "--allow-ancestor", action="store_true",
        help="trusted release checks only: allow a verified iOS RC ancestor when no exact RC run exists",
    )
    parser.add_argument("--expected-source-sha", help="At publication, require the tag to still name the preflight SHA")
    parser.add_argument("--unpublished-tag", help="With --source-sha, require an unused tag ref and no published release")
    parser.add_argument("--token", default=os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN", ""))
    parser.add_argument(
        "--rc-pull-request-gate",
        action="store_true",
        help="gate a gh-vX.Y.ZrcN tag on its pull request's required checks instead of the full backstop",
    )
    # The plain override: one named job that never got a runner, on an RC tag only.
    parser.add_argument("--unverified-job", default=os.environ.get("RELEASE_UNVERIFIED_JOB", ""))
    parser.add_argument("--unverified-reason", default=os.environ.get("RELEASE_UNVERIFIED_REASON", ""))
    parser.add_argument("--unverified-go", default=os.environ.get("RELEASE_UNVERIFIED_GO", ""))
    parser.add_argument(
        "--unverified-from-notes",
        action="store_true",
        help="desktop Stage 2: honour only the override line in this tag's published Stage 1 notes",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        # Never infer this opt-in from environment, tag, release notes or dispatch inputs.
        if args.allow_ancestor and (
            args.rc_pull_request_gate
            or (args.tag is not None and not (RC_TAG_RE.fullmatch(args.tag) or PYPI_TAG_RE.fullmatch(args.tag)))
            or (args.unpublished_tag is not None and not RC_TAG_RE.fullmatch(args.unpublished_tag))
        ):
            raise ReleaseBackstopError("--allow-ancestor requires a wheel/Desktop release tag, source SHA or unpublished RC dry run")
        api = GitHubApi(args.repository, args.token)
        unverified = _unverified_from(args.unverified_job, args.unverified_reason, args.unverified_go)
        if args.unpublished_tag is not None:
            if args.source_sha is None or args.unverified_from_notes or args.rc_pull_request_gate:
                raise ReleaseBackstopError("--unpublished-tag requires the full --source-sha proof")
            source_sha = _sha(args.source_sha, context="source")
            _require_on_master(api, source_sha)
            tag = urllib.parse.quote(args.unpublished_tag, safe='')
            # The read-only release-by-tag endpoint proves nothing about drafts.
            if any(api.get_optional(path) is not None for path in (f"git/ref/tags/{tag}", f"releases/tags/{tag}")):
                raise ReleaseBackstopError("Dry run requires no git ref of that name and no published release of that name")
        if args.unverified_from_notes:
            if unverified is not None or args.tag is None:
                raise ReleaseBackstopError("--unverified-from-notes takes a tag and no override inputs")
            try:
                proof = prove_release(api, tag=args.tag, allow_ancestor=args.allow_ancestor)
            except ReleaseBackstopError:
                # Only a red RC consults its notes; a green or stable tag never reads them.
                if not RC_TAG_RE.fullmatch(args.tag):
                    raise
                # Resolve once: the marker, the backstop report and the proof name the same commit.
                source_sha = resolve_tag_sha(api, args.tag)
                unverified = unverified_from_notes(api, args.tag, source_sha)
                if unverified is None:
                    raise
                proof = prove_release(
                    api, tag=args.tag, unverified=unverified, source_sha=source_sha, allow_ancestor=args.allow_ancestor,
                )
        elif args.source_sha is not None:
            if unverified is not None:
                raise ReleaseBackstopError("An unverified-job exception is checked against a tag, not a bare SHA")
            proof = prove_backstop_sha(api, source_sha=args.source_sha, allow_ancestor=args.allow_ancestor)
        else:
            proof = prove_release(
                api, tag=args.tag, rc_pull_request_gate=args.rc_pull_request_gate, unverified=unverified,
                allow_ancestor=args.allow_ancestor,
            )
        if args.expected_source_sha is not None:
            if args.tag is None:
                raise ReleaseBackstopError("--expected-source-sha requires --tag")
            # Re-read after the evidence downloads: both the proof and the live tag
            # must still name the source that supplied the build.
            expected = _sha(args.expected_source_sha, context="expected source")
            if proof.source_sha != expected or resolve_tag_sha(api, args.tag) != expected:
                raise ReleaseBackstopError(f"Release tag {args.tag} changed since preflight at {expected}")
    except ReleaseBackstopError as exc:
        print(f"::error::{exc}", file=sys.stderr)
        return 1
    report_tag = args.tag or args.unpublished_tag
    is_rc_tag = bool(report_tag and RC_TAG_RE.fullmatch(report_tag))
    outputs = [f"source_sha={proof.source_sha}"]
    if isinstance(proof, UnverifiedProof):
        line = proof.unverified.line()
        run = f" (run {proof.backstop_run_id})" if proof.backstop_run_id else ""
        ios_detail = (
            f"; iOS RC proof verified ({proof.ios_gate.summary_fragment(include_stall_retry=is_rc_tag)})"
            if proof.ios_gate is not None
            else ""
        )
        report = f"Full master backstop at {proof.source_sha}: {proof.backstop}{run}; overridden by the operator's attestation{ios_detail}."
        print(report)
        print(f"::warning::{line}")
        outputs.append(f"unverified_line={line}")
        summary = os.environ.get("GITHUB_STEP_SUMMARY")
        if summary:
            with open(summary, "a", encoding="utf-8") as handle:
                handle.write(f"{report}\n\n{line}\n")
    elif isinstance(proof, BackstopProof):
        ios_detail = (
            f"; iOS RC candidate proof verified ({proof.ios_gate.summary_fragment(include_stall_retry=is_rc_tag)})"
            if proof.ios_gate is not None
            else ""
        )
        print(f"Exact full master backstop verified for {proof.source_sha} (run {proof.run_id}, event {proof.event}){ios_detail}.")
    else:
        ios_detail = (
            f"; iOS RC candidate proof verified ({proof.ios_gate.summary_fragment(include_stall_retry=is_rc_tag)})"
            if proof.ios_gate is not None
            else ""
        )
        print(
            f"RC pull-request gate verified for {proof.source_sha}: it is on {MASTER_BRANCH} and pull request "
            f"#{proof.pull_number} passed every required check on its head {proof.head_sha}{ios_detail}."
        )
        run = f" (run {proof.backstop_run_id})" if proof.backstop_run_id else ""
        print(f"Full master backstop at {proof.source_sha}: {proof.backstop}{run}. It does not gate an RC.")
        if proof.backstop == "failed":
            print(
                f"::warning::The full master backstop failed at RC source {proof.source_sha}{run}. "
                "The RC is not blocked; report it as docs/release.md describes."
            )
    # The RC path already inspected the backstop for reporting. Reuse only that
    # existing successful proof; pending/missing/red RCs incur no new discovery
    # requests and never wait for the backstop just to build their UI.
    full_backstop = (
        proof if isinstance(proof, BackstopProof) else None if isinstance(proof, UnverifiedProof) else proof.full_backstop
    )
    if full_backstop is not None:
        outputs.extend([f"run_id={full_backstop.run_id}", f"run_attempt={full_backstop.run_attempt}"])
    ios_gate = proof.ios_gate
    if ios_gate is not None:
        outputs.extend([
            f"ios_gate_run_id={ios_gate.run_id}",
            f"ios_gate_run_attempt={ios_gate.run_attempt}",
            f"ios_rc_set_sha256={ios_gate.rc_set_sha256}",
            f"ios_gate_proof_sha={ios_gate.proof_sha}",
            f"ios_gate_proof_mode={ios_gate.proof_mode}",
            f"ios_gate_compared_files_count={ios_gate.compared_files_count}",
            f"ios_gate_trigger_list_sha256={ios_gate.trigger_list_sha256}",
        ])
        print(
            "iOS RC proof provenance: "
            f"ios_gate_proof_mode={ios_gate.proof_mode} "
            f"ios_gate_proof_sha={ios_gate.proof_sha} "
            f"ios_gate_compared_files_count={ios_gate.compared_files_count} "
            f"ios_gate_trigger_list_sha256={ios_gate.trigger_list_sha256}"
        )
        if ios_gate.proof_mode == "ancestor":
            summary = os.environ.get("GITHUB_STEP_SUMMARY")
            if summary:
                with open(summary, "a", encoding="utf-8") as handle:
                    handle.write(
                        "\n### iOS RC Ancestor Proof\n"
                        f"- `proof_mode`: `ancestor`\n"
                        f"- `proof_sha`: `{ios_gate.proof_sha}`\n"
                        f"- `compared_files_count`: `{ios_gate.compared_files_count}`\n"
                        f"- `compared_commits_count`: `{ios_gate.compared_commits_count}`\n"
                        f"- `trigger_list_sha256`: `{ios_gate.trigger_list_sha256}`\n"
                        "- **Rollout shadow validation**: For the first two candidates tagged on an ancestor proof, "
                        "manually dispatch the non-blocking exact-SHA `ios-gate` **only after** Stage 1, PyPI "
                        "(`publish.yml`) and Stage 2 (`desktop-release.yml`, including `announce-stable`) have all "
                        "finished for this tag. Track the count manually. Any disagreement escalates to Product "
                        "and turns ancestor mode off until explained.\n"
                    )
        retry_notice = ios_gate.retry_notice()
        if is_rc_tag and retry_notice is not None:
            print(f"::warning title=iOS RC passed on retry::{retry_notice}")
            if ios_gate.stall_retry is not None:
                outputs.append(f"ios_gate_stall_retry_method={ios_gate.stall_retry.method}")
            elif ios_gate.retried_methods:
                outputs.append(f"ios_gate_stall_retry_method={ios_gate.retried_methods[0]}")
                outputs.append(f"ios_gate_retried_methods={','.join(ios_gate.retried_methods)}")
            summary = os.environ.get("GITHUB_STEP_SUMMARY")
            if summary:
                with open(summary, "a", encoding="utf-8") as handle:
                    handle.write(f"\n**iOS RC retry notice**: {retry_notice}\n")
    github_output = os.environ.get("GITHUB_OUTPUT")
    if github_output:
        with open(github_output, "a", encoding="utf-8") as output:
            output.write("".join(f"{line}\n" for line in outputs))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
