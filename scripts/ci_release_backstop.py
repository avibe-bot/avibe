#!/usr/bin/env python3
"""Gate a release tag on proof about its exact source SHA.

Every tag needs a successful full master lint backstop at that SHA unless a
GitHub-only RC carries Product's one unverified-job exception. With
``--rc-pull-request-gate``, a ``gh-vX.Y.ZrcN`` tag instead needs its SHA to be
the merge commit of a pull request merged into master whose head passed every
check master's ruleset requires; the full backstop is then only reported.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Callable

API_ROOT = os.environ.get("GITHUB_API_URL", "https://api.github.com").rstrip("/")
WORKFLOW = "lint.yml"
WORKFLOW_PATH = ".github/workflows/lint.yml"
MASTER_BRANCH = "master"
TERMINAL_JOB = "master-full-backstop"
SHA_RE = re.compile(r"^[0-9a-fA-F]{40}$")
# The canonical GitHub-only pre-release tag, as scripts/desktop_release.py reads it.
RC_TAG_RE = re.compile(r"gh-v(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)rc(0|[1-9][0-9]*)")
PASSING_CHECK_CONCLUSIONS = frozenset({"success", "skipped"})
FAILED_TESTS_PREFIX = "Failed tests:"
_TEST_NAME = r"[^,;\s]+/[^,;\s]+"
FAILED_TESTS_REASON_RE = re.compile(rf"Failed tests: {_TEST_NAME}(?:, {_TEST_NAME})*; \S.*")
RC_FINISHED_RED_JOBS = frozenset({"ios-shell / simulator"})
# From lint.yml and ci_scope.py: these named verdict steps must have failed
# with precisely these dependency mismatches, not just ended red themselves.
_RC_ECHOES = {
    "unit-tests": ("Require exactly the results declared by this CI mode", ("ios-shell",)),
    TERMINAL_JOB: ("Certify this exact SHA only after every full-scope job succeeded", ("ios-shell", "unit-tests")),
}


class ReleaseBackstopError(RuntimeError):
    """Raised when an exact full master backstop cannot be proven."""


@dataclass(frozen=True)
class BackstopProof:
    run_id: int
    source_sha: str
    event: str
    # Optional optimization provenance, not a new release-gate requirement.
    run_attempt: int = 0


@dataclass(frozen=True)
class UnverifiedJob:
    """Product's one RC override: a no-runner attestation or a proven sole failure."""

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
    # The backstop verdict being overridden (which may also be green for an attestation).
    backstop: str
    backstop_run_id: int | None = None
    # Set only when the narrow finished-red shape was proven.
    failed_run_attempt: int | None = None


@dataclass(frozen=True)
class PullRequestProof:
    source_sha: str
    pull_number: int
    head_sha: str
    # Reported, never required: "success", "pending", "failed", "missing" or "unknown".
    backstop: str
    backstop_run_id: int | None = None
    full_backstop: BackstopProof | None = None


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

    def get(self, path: str, *, query: dict[str, str | int] | None = None) -> Any:
        url = f"{self.api_root}/repos/{self.repository}/{path.lstrip('/')}"
        if query:
            url += "?" + urllib.parse.urlencode(query)
        request = urllib.request.Request(
            url,
            headers={
                "Accept": "application/vnd.github+json",
                "Authorization": f"Bearer {self.token}",
                "User-Agent": "avibe-release-backstop/1",
                "X-GitHub-Api-Version": "2022-11-28",
            },
        )
        try:
            with self.opener(request, timeout=30) as response:
                return json.load(response)
        except urllib.error.HTTPError as exc:
            raise ReleaseBackstopError(f"GitHub API request failed (HTTP {exc.code})") from exc
        except (OSError, urllib.error.URLError, json.JSONDecodeError) as exc:
            raise ReleaseBackstopError(f"GitHub API request failed ({type(exc).__name__})") from exc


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


def _paged(
    api: GitHubApi, path: str, *, query: dict[str, str], shape: str | None = None,
) -> list[dict[str, Any]]:
    """The exception's proof additionally checks the jobs count or raw annotations shape."""
    items: list[dict[str, Any]] = []
    page = 1
    total = None
    # Full master job objects can include thousands of step records in a run.
    page_size = 30 if shape == "jobs" else 100
    while True:
        payload = api.get(path, query={**query, "page": page, "per_page": page_size})
        page_items = payload
        if shape == "jobs":
            count = payload.get("total_count") if isinstance(payload, dict) else None
            if type(count) is not int or count < 1 or (total is not None and count != total):
                raise ReleaseBackstopError("GitHub returned an incomplete job list for the full master run")
            total = count
            page_items = payload.get("jobs")
        elif shape is None and isinstance(payload, dict):
            page_items = next(
                (payload[key] for key in ("jobs", "workflow_runs", "check_runs") if key in payload),
                None,
            )
        if not isinstance(page_items, list) or (shape is not None and not all(isinstance(x, dict) for x in page_items)):
            raise ReleaseBackstopError("GitHub returned an invalid list response")
        items.extend(item for item in page_items if isinstance(item, dict))
        if total is not None and (len(items) > total or (len(page_items) < page_size and len(items) != total)):
            raise ReleaseBackstopError("GitHub returned an incomplete job list for the full master run")
        if len(page_items) < page_size or len(items) == total:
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


def _jobs(api: GitHubApi, run_id: int) -> list[dict[str, Any]]:
    return _paged(api, f"actions/runs/{run_id}/jobs", query={})


def _backstop(
    api: GitHubApi, source_sha: str, *, newly_attested_job: str | None = None,
) -> tuple[BackstopProof | None, str, int | None]:
    """Return the exact-SHA proof, or the state and run that explain its absence.

    ``missing`` means no full pass finished at this SHA: none started, or the
    pending one was coalesced away or cancelled.
    """

    candidates = _candidate_runs(api, source_sha)
    if newly_attested_job is not None:
        ids = [run["id"] for run in candidates if type(run.get("id")) is int and run["id"] > 0]
        if ids and any(
            job.get("name") == newly_attested_job and job.get("status") == "completed"
            and job.get("conclusion") == "failure"
            for job in _jobs(api, max(ids))
        ):
            raise ReleaseBackstopError(
                f"{newly_attested_job} actually completed with failure; a no-runner attestation cannot "
                "cover it. Use the finished-red format only for an allow-listed job."
            )
    state: tuple[str, int | None] = ("missing", None)
    for run in candidates:
        run_id = run.get("id")
        if not isinstance(run_id, int) or isinstance(run_id, bool):
            continue
        if run.get("status") != "completed":
            state = ("pending", run_id)
        elif run.get("conclusion") == "success":
            terminal = [job for job in _jobs(api, run_id) if job.get("name") == TERMINAL_JOB]
            if any(job.get("status") == "completed" and job.get("conclusion") == "success" for job in terminal):
                attempt = run.get("run_attempt")
                if not isinstance(attempt, int) or isinstance(attempt, bool) or attempt < 1:
                    attempt = 0  # No exact-attempt UI reuse; gate policy is unchanged.
                proof = BackstopProof(run_id=run_id, source_sha=source_sha, event=str(run.get("event")),
                                      run_attempt=attempt)
                return proof, "success", run_id
        elif run.get("conclusion") not in {"cancelled", "skipped"} and state[0] == "missing":
            state = ("failed", run_id)
    return None, *state


def prove_backstop(api: GitHubApi, *, tag: str) -> BackstopProof:
    return prove_backstop_sha(api, source_sha=resolve_tag_sha(api, tag))


def prove_backstop_sha(api: GitHubApi, *, source_sha: str) -> BackstopProof:
    """Prove an exact commit before a release workflow creates its tag."""
    source_sha = _sha(source_sha, context="source")
    proof, _state, _run_id = _backstop(api, source_sha)
    if proof is not None:
        return proof
    raise ReleaseBackstopError(
        f"No successful full master backstop found for exact source SHA {source_sha}; "
        "wait for or re-run the full backstop at that SHA before releasing. "
        "A coalesced-away SHA cannot release without exact full proof."
    )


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
    """Prove an RC's source is a master merge commit whose PR head passed the required checks."""

    source_sha = resolve_tag_sha(api, tag)
    _require_on_master(api, source_sha)
    pull_number, head_sha, merged_at = _merged_pull(api, source_sha)
    _require_green_checks(api, pull_number=pull_number, head_sha=head_sha, merged_at=merged_at)
    try:
        full_backstop, backstop, run_id = _backstop(api, source_sha)
    except ReleaseBackstopError:
        full_backstop, backstop, run_id = None, "unknown", None
    return PullRequestProof(
        source_sha=source_sha,
        pull_number=pull_number,
        head_sha=head_sha,
        backstop=backstop,
        backstop_run_id=run_id,
        full_backstop=full_backstop,
    )


def _require_rc_echo(api: GitHubApi, name: str, job: dict[str, Any]) -> None:
    verdict_step, echoed = _RC_ECHOES[name]
    steps = job.get("steps")
    if (
        not isinstance(steps, list)
        or any(not isinstance(step, dict) or step.get("status") != "completed" for step in steps)
        or [step.get("name") for step in steps if step.get("conclusion") == "failure"] != [verdict_step]
        or any(step.get("conclusion") not in ("success", "skipped", "failure") for step in steps)
    ):
        raise ReleaseBackstopError(f"{name} must fail in its verdict step alone; refusing the finished-red RC exception")

    # The jobs list says which step failed, not why. Read the linked Actions
    # check's failure annotations from this repo (never follow a response URL).
    url = job.get("check_run_url")
    match = re.search(r"/check-runs/([0-9]+)$", url) if isinstance(url, str) else None
    if match is None:
        raise ReleaseBackstopError(f"{name} has no linked check run for its failure annotations")
    annotations = _paged(api, f"check-runs/{match[1]}/annotations", query={}, shape="array")
    expected = {f"{dependency}: 'failure'; expected success in MASTER_FULL" for dependency in echoed}
    actual = [a.get("message") for a in annotations if a.get("annotation_level") == "failure"]
    if (
        any(a.get("annotation_level") not in ("notice", "warning", "failure") for a in annotations)
        or any(not isinstance(message, str) for message in actual)
        or sorted(actual) != sorted({"Process completed with exit code 1.", *expected})
    ):
        raise ReleaseBackstopError(f"{name} failure annotations do not prove it only echoed the simulator failure")


def _prove_finished_red_rc(api: GitHubApi, source_sha: str, unverified: UnverifiedJob) -> UnverifiedProof:
    if unverified.job not in RC_FINISHED_RED_JOBS:
        raise ReleaseBackstopError(f"{unverified.job} is not allow-listed for a finished-red RC exception")
    if not FAILED_TESTS_REASON_RE.fullmatch(unverified.reason):
        raise ReleaseBackstopError("Use 'Failed tests: Suite/testMethod; why each failure is unrelated' in the reason")

    candidates = _candidate_runs(api, source_sha)
    if not candidates or any(type(run.get("id")) is not int or run["id"] < 1 for run in candidates):
        raise ReleaseBackstopError(f"No full master lint run found for exact source SHA {source_sha} with a valid run ID")
    # Judge the newest run only, not a conveniently older red run alongside it.
    run = max(candidates, key=lambda run: run["id"])
    run_id, attempt = run["id"], run.get("run_attempt")
    if run.get("status") != "completed":
        raise ReleaseBackstopError(f"Full master lint run {run_id} is still in progress; wait for it to finish")
    if run.get("conclusion") != "failure" or type(attempt) is not int or attempt < 1:
        raise ReleaseBackstopError(f"Full master lint run {run_id} must have concluded failure with a known attempt")

    jobs = _paged(api, f"actions/runs/{run_id}/attempts/{attempt}/jobs", query={}, shape="jobs")
    by_name = {}
    ids = set()
    for job in jobs:
        name, job_id = job.get("name"), job.get("id")
        if not isinstance(name, str) or not name or type(job_id) is not int or job_id < 1:
            raise ReleaseBackstopError(f"Full master lint run {run_id} returned a job without a valid name or ID")
        if name in by_name or job_id in ids:
            raise ReleaseBackstopError(f"Full master lint run {run_id} returned a duplicate job: {name}")
        if (job.get("run_id"), job.get("run_attempt"), job.get("head_sha")) != (run_id, attempt, source_sha):
            raise ReleaseBackstopError(f"{name} does not belong to this run attempt at exact source SHA {source_sha}")
        if job.get("status") != "completed":
            raise ReleaseBackstopError(f"{name} is not completed in full master lint run {run_id}")
        by_name[name] = job
        ids.add(job_id)

    for name in (unverified.job, *_RC_ECHOES):
        if by_name.get(name, {}).get("conclusion") != "failure":
            raise ReleaseBackstopError(f"{name} must have concluded failure in full master lint run {run_id}")
    if by_name.get("changes", {}).get("conclusion") != "success":
        raise ReleaseBackstopError(f"Run {run_id} has no successful full-run change classification")
    for name, job in by_name.items():
        if name != unverified.job and name not in _RC_ECHOES and job.get("conclusion") not in ("success", "skipped"):
            raise ReleaseBackstopError(f"Additional non-green job in full master lint run {run_id}: {name} ({job.get('conclusion')})")
    for name in _RC_ECHOES:
        _require_rc_echo(api, name, by_name[name])
    return UnverifiedProof(source_sha, unverified, "failed", run_id, failed_run_attempt=attempt)


def prove_release(
    api: GitHubApi, *, tag: str, rc_pull_request_gate: bool = False, unverified: UnverifiedJob | None = None,
    source_sha: str | None = None,
) -> BackstopProof | PullRequestProof | UnverifiedProof:
    if unverified is not None:
        if not RC_TAG_RE.fullmatch(tag):
            raise ReleaseBackstopError(f"An unverified-job exception applies only to gh-vX.Y.ZrcN tags, not {tag}")
        source = source_sha or resolve_tag_sha(api, tag)
        if unverified.reason.startswith(FAILED_TESTS_PREFIX):
            return _prove_finished_red_rc(api, source, unverified)
        # Otherwise the operator attests that the job never started. Refuse a
        # fresh attestation contradicted by the run. Stage 2 can only consume
        # Stage 1's already published attestation (source_sha supplied).
        _, state, run_id = _backstop(api, source, newly_attested_job=unverified.job if source_sha is None else None)
        return UnverifiedProof(source_sha=source, unverified=unverified, backstop=state, backstop_run_id=run_id)
    if rc_pull_request_gate and RC_TAG_RE.fullmatch(tag):
        return prove_rc_pull_request(api, tag=tag)
    return prove_backstop(api, tag=tag)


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
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repository", default=os.environ.get("GITHUB_REPOSITORY", ""))
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--tag", help="Resolve an existing release tag before checking its source")
    source.add_argument("--source-sha", help="Check the source commit before creating a tag")
    parser.add_argument("--token", default=os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN", ""))
    parser.add_argument(
        "--rc-pull-request-gate",
        action="store_true",
        help="gate a gh-vX.Y.ZrcN tag on its pull request's required checks instead of the full backstop",
    )
    # Product's one RC override, attested no-runner or proven finished-red.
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
        api = GitHubApi(args.repository, args.token)
        unverified = _unverified_from(args.unverified_job, args.unverified_reason, args.unverified_go)
        if args.unverified_from_notes:
            if unverified is not None or args.tag is None:
                raise ReleaseBackstopError("--unverified-from-notes takes a tag and no override inputs")
            try:
                proof = prove_release(api, tag=args.tag)
            except ReleaseBackstopError:
                # Only a red RC consults its notes; a green or stable tag never reads them.
                if not RC_TAG_RE.fullmatch(args.tag):
                    raise
                # Resolve once: the marker, the backstop report and the proof name the same commit.
                source_sha = resolve_tag_sha(api, args.tag)
                unverified = unverified_from_notes(api, args.tag, source_sha)
                if unverified is None:
                    raise
                proof = prove_release(api, tag=args.tag, unverified=unverified, source_sha=source_sha)
        elif args.source_sha is not None:
            if unverified is not None:
                raise ReleaseBackstopError("An unverified-job exception is checked against a tag, not a bare SHA")
            proof = prove_backstop_sha(api, source_sha=args.source_sha)
        else:
            proof = prove_release(
                api, tag=args.tag, rc_pull_request_gate=args.rc_pull_request_gate, unverified=unverified
            )
    except ReleaseBackstopError as exc:
        print(f"::error::{exc}", file=sys.stderr)
        return 1
    outputs = [f"source_sha={proof.source_sha}"]
    if isinstance(proof, UnverifiedProof):
        line = proof.unverified.line()
        if proof.failed_run_attempt is not None:
            run = f" (run {proof.backstop_run_id}, attempt {proof.failed_run_attempt})"
            verdict = "the simulator is the only failed producer; accepted for this RC with Product's go."
        else:
            run = f" (run {proof.backstop_run_id})" if proof.backstop_run_id else ""
            verdict = "overridden by the operator's attestation."
        report = f"Full master backstop at {proof.source_sha}: {proof.backstop}{run}; {verdict}"
        print(report)
        print(f"::warning::{line}")
        outputs.append(f"unverified_line={line}")
        summary = os.environ.get("GITHUB_STEP_SUMMARY")
        if summary:
            with open(summary, "a", encoding="utf-8") as handle:
                handle.write(f"{report}\n\n{line}\n")
    elif isinstance(proof, BackstopProof):
        print(f"Exact full master backstop verified for {proof.source_sha} (run {proof.run_id}, event {proof.event}).")
    else:
        print(
            f"RC pull-request gate verified for {proof.source_sha}: it is on {MASTER_BRANCH} and pull request "
            f"#{proof.pull_number} passed every required check on its head {proof.head_sha}."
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
    github_output = os.environ.get("GITHUB_OUTPUT")
    if github_output:
        with open(github_output, "a", encoding="utf-8") as output:
            output.write("".join(f"{line}\n" for line in outputs))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
