#!/usr/bin/env python3
"""Gate a TestFlight build on its exact source commit (ios-testflight.yml).

A commit may be built, signed and uploaded only when:

- it is named by its full 40-character SHA;
- it is on ``master`` (master's head, or an ancestor of it);
- its full master backstop is green, by the same rule a release tag uses
  (``scripts/ci_release_backstop.py``): a master ``lint`` run for exactly that
  SHA (``push`` or ``workflow_dispatch``) whose latest attempt concluded
  ``success`` with ``master-full-backstop`` green. A cancelled or unfinished
  run never counts;
- that exact run and attempt satisfy the iOS gate declared by that exact
  commit's ``.github/workflows/ios-shell.yml``:
  - for the 4-shard method gate: unique completed ``success`` for
    ``ios-shell / gate-verdict``, ``ios-shell / gate-build``, and all four
    ``ios-shell / gate-shard (0..3)`` jobs plus ``master-full-backstop`` in the
    exact same run, attempt, and head SHA, with no legacy
    ``ios-shell / simulator`` job present;
  - for pre-cutover legacy commits: unique completed ``success`` for
    ``ios-shell / simulator`` (and no ``ios-shell / gate-verdict`` present).
  Unknown workflow topologies fail closed.

There is no exception path. The gate prints the run and attempt it trusted and
fails closed on anything it cannot read.
"""

from __future__ import annotations

import argparse
import base64
import os
import re
import sys
from dataclasses import dataclass
from typing import Any

try:
    from scripts import ci_release_backstop as backstop
except ImportError:  # run as `python scripts/testflight_source_gate.py`
    import ci_release_backstop as backstop

IOS_JOB = "ios-shell / simulator"
LEGACY_IOS_JOB = IOS_JOB
GATE_BUILD_JOB = "ios-shell / gate-build"
GATE_SHARD_JOBS = tuple(f"ios-shell / gate-shard ({index})" for index in range(4))
GATE_VERDICT_JOB = "ios-shell / gate-verdict"
IOS_SHELL_WORKFLOW = ".github/workflows/ios-shell.yml"

LEGACY_JOB_TOPOLOGIES = frozenset({
    frozenset({"simulator"}),
    frozenset({"route", "simulator"}),
    frozenset({"simulator", "pr-shard", "pr-full-inputs", "pr-full-verdict"}),
})
FOUR_SHARD_REQUIRED_JOB_IDS = frozenset({"gate-build", "gate-shard", "gate-verdict"})
FOUR_SHARD_ALLOWED_JOB_IDS = FOUR_SHARD_REQUIRED_JOB_IDS | frozenset(
    {"pr-native", "pr-shard", "pr-full-inputs", "pr-full-verdict"}
)

INPUT_RE = re.compile(r"^[0-9a-fA-F]{40}$")
_JOB_KEY_RE = re.compile(r"^  ([A-Za-z0-9_-]+):\s*(?:#.*)?$")
_TOP_LEVEL_RE = re.compile(r"^[A-Za-z0-9_-]+:")


class TestFlightSourceError(RuntimeError):
    """The commit may not be built for TestFlight."""


@dataclass(frozen=True)
class SourceProof:
    source_sha: str
    run_id: int
    run_attempt: int
    event: str
    ios_job_id: int
    ios_job_name: str = LEGACY_IOS_JOB

    def line(self) -> str:
        return (
            f"TestFlight source {self.source_sha} verified: it is on master; full master backstop "
            f"run {self.run_id} attempt {self.run_attempt} (event {self.event}) succeeded, "
            f"and its {self.ios_job_name} job {self.ios_job_id} succeeded."
        )


def check_input(value: str) -> str:
    if not isinstance(value, str) or INPUT_RE.fullmatch(value.strip()) is None:
        raise TestFlightSourceError(
            f"source_sha must be a full 40-character commit SHA, got {value!r}"
        )
    return value.strip().lower()


def _parse_workflow_jobs(workflow_text: str) -> dict[str, str]:
    """Extract top-level job IDs and raw bodies from a GitHub workflow YAML using stdlib only."""
    lines = workflow_text.splitlines()
    in_jobs = False
    current_job: str | None = None
    bodies: dict[str, list[str]] = {}
    for line in lines:
        if not in_jobs:
            if line.strip() == "jobs:":
                in_jobs = True
            continue
        if _TOP_LEVEL_RE.match(line):
            break
        match = _JOB_KEY_RE.match(line)
        if match:
            job_id = match.group(1)
            if job_id in bodies:
                raise TestFlightSourceError(f"duplicate job {job_id!r} in {IOS_SHELL_WORKFLOW}")
            current_job = job_id
            bodies[job_id] = []
        elif current_job is not None:
            bodies[current_job].append(line)
    if not bodies:
        raise TestFlightSourceError(f"could not parse jobs from {IOS_SHELL_WORKFLOW}")
    return {job_id: "\n".join(body) for job_id, body in bodies.items()}


def classify_ios_shell_workflow(workflow_text: str) -> str:
    """Classify the exact commit's ios-shell.yml topology; fail closed on unknown layouts."""
    jobs = _parse_workflow_jobs(workflow_text)
    job_ids = frozenset(jobs)
    if "simulator" in job_ids:
        if job_ids in LEGACY_JOB_TOPOLOGIES:
            return "legacy"
        raise TestFlightSourceError(
            f"unknown or mixed {IOS_SHELL_WORKFLOW} topology: {sorted(job_ids)}"
        )
    if FOUR_SHARD_REQUIRED_JOB_IDS <= job_ids <= FOUR_SHARD_ALLOWED_JOB_IDS:
        build_body = jobs["gate-build"]
        shard_body = jobs["gate-shard"]
        verdict_body = jobs["gate-verdict"]
        if (
            "python3 -m ios.scripts.method_gate prepare" in build_body
            and "shard: [0, 1, 2, 3]" in shard_body
            and "python3 -m ios.scripts.method_gate collect" in shard_body
            and "needs: [gate-build, gate-shard]" in verdict_body
            and "python3 -m ios.scripts.method_gate verdict" in verdict_body
        ):
            return "four-shard-gate"
    raise TestFlightSourceError(
        f"unknown {IOS_SHELL_WORKFLOW} workflow topology: {sorted(job_ids)}"
    )


def _fetch_ios_shell_workflow(api: backstop.GitHubApi, sha: str) -> str:
    try:
        payload = api.get(f"contents/{IOS_SHELL_WORKFLOW}", query={"ref": sha})
    except backstop.ReleaseBackstopError as error:
        raise TestFlightSourceError(f"could not read {IOS_SHELL_WORKFLOW} at {sha}: {error}") from None
    if (
        not isinstance(payload, dict)
        or payload.get("type") != "file"
        or payload.get("encoding") != "base64"
        or not isinstance(payload.get("content"), str)
    ):
        raise TestFlightSourceError(f"invalid {IOS_SHELL_WORKFLOW} content response at {sha}")
    try:
        return base64.b64decode(payload["content"]).decode("utf-8")
    except (ValueError, UnicodeDecodeError):
        raise TestFlightSourceError(f"could not decode {IOS_SHELL_WORKFLOW} at {sha}") from None


def _require_exact_job(
    jobs: list[dict[str, Any]],
    *,
    name: str,
    sha: str,
    run_id: int,
    run_attempt: int,
) -> dict[str, Any]:
    matches = [job for job in jobs if job.get("name") == name]
    if len(matches) != 1:
        raise TestFlightSourceError(
            f"run {run_id} attempt {run_attempt} for {sha} has {len(matches)} {name!r} jobs; "
            "exactly one must succeed"
        )
    job = matches[0]
    if job.get("status") != "completed" or job.get("conclusion") != "success":
        raise TestFlightSourceError(
            f"run {run_id} attempt {run_attempt} for {sha}: {name} is "
            f"{job.get('status')}/{job.get('conclusion')}, not success"
        )
    job_run_id = job.get("run_id")
    job_attempt = job.get("run_attempt")
    job_sha = job.get("head_sha")
    if (
        type(job_run_id) is not int
        or job_run_id != run_id
        or type(job_attempt) is not int
        or job_attempt != run_attempt
        or not isinstance(job_sha, str)
        or job_sha.lower() != sha
    ):
        raise TestFlightSourceError(
            f"run {run_id} attempt {run_attempt} for {sha}: {name} job identity mismatch "
            f"(run_id={job_run_id!r}, run_attempt={job_attempt!r}, head_sha={job_sha!r})"
        )
    return job


def _prove_legacy(api: backstop.GitHubApi, sha: str, proof: backstop.BackstopProof) -> SourceProof:
    if type(proof.run_attempt) is not int or proof.run_attempt < 1:
        raise TestFlightSourceError(f"run {proof.run_id} for {sha} has invalid run_attempt {proof.run_attempt!r}")
    try:
        jobs = backstop._paged(
            api,
            f"actions/runs/{proof.run_id}/attempts/{proof.run_attempt}/jobs",
            query={},
        )
    except backstop.ReleaseBackstopError as error:
        raise TestFlightSourceError(str(error)) from None
    if any(
        isinstance(job.get("name"), str) and job["name"].startswith("ios-shell / gate-")
        for job in jobs
    ):
        raise TestFlightSourceError(
            f"run {proof.run_id} attempt {proof.run_attempt} for {sha} mixes legacy {LEGACY_IOS_JOB!r} with {GATE_VERDICT_JOB!r}"
        )
    _require_exact_job(
        jobs,
        name=backstop.TERMINAL_JOB,
        sha=sha,
        run_id=proof.run_id,
        run_attempt=proof.run_attempt,
    )
    job = _require_exact_job(
        jobs,
        name=LEGACY_IOS_JOB,
        sha=sha,
        run_id=proof.run_id,
        run_attempt=proof.run_attempt,
    )
    job_id = job.get("id")
    return SourceProof(
        source_sha=sha,
        run_id=proof.run_id,
        run_attempt=proof.run_attempt,
        event=proof.event,
        ios_job_id=job_id if isinstance(job_id, int) else 0,
        ios_job_name=LEGACY_IOS_JOB,
    )


def _prove_four_shard_gate(api: backstop.GitHubApi, sha: str, proof: backstop.BackstopProof) -> SourceProof:
    if type(proof.run_attempt) is not int or proof.run_attempt < 1:
        raise TestFlightSourceError(f"run {proof.run_id} for {sha} has invalid run_attempt {proof.run_attempt!r}")
    try:
        jobs = backstop._paged(
            api,
            f"actions/runs/{proof.run_id}/attempts/{proof.run_attempt}/jobs",
            query={},
        )
    except backstop.ReleaseBackstopError as error:
        raise TestFlightSourceError(str(error)) from None

    if any(job.get("name") == LEGACY_IOS_JOB for job in jobs):
        raise TestFlightSourceError(
            f"run {proof.run_id} attempt {proof.run_attempt} for {sha} unexpectedly includes legacy {LEGACY_IOS_JOB!r}"
        )
    expected_gate_jobs = {GATE_BUILD_JOB, *GATE_SHARD_JOBS, GATE_VERDICT_JOB}
    extra_gate_jobs = sorted(
        {
            str(job.get("name"))
            for job in jobs
            if isinstance(job.get("name"), str)
            and job["name"].startswith("ios-shell / gate-")
            and job["name"] not in expected_gate_jobs
        }
    )
    if extra_gate_jobs:
        raise TestFlightSourceError(
            f"run {proof.run_id} attempt {proof.run_attempt} for {sha} has unexpected iOS gate jobs: {extra_gate_jobs}"
        )

    _require_exact_job(
        jobs,
        name=backstop.TERMINAL_JOB,
        sha=sha,
        run_id=proof.run_id,
        run_attempt=proof.run_attempt,
    )
    for name in (GATE_BUILD_JOB, *GATE_SHARD_JOBS):
        _require_exact_job(
            jobs,
            name=name,
            sha=sha,
            run_id=proof.run_id,
            run_attempt=proof.run_attempt,
        )
    verdict_job = _require_exact_job(
        jobs,
        name=GATE_VERDICT_JOB,
        sha=sha,
        run_id=proof.run_id,
        run_attempt=proof.run_attempt,
    )
    job_id = verdict_job.get("id")
    return SourceProof(
        source_sha=sha,
        run_id=proof.run_id,
        run_attempt=proof.run_attempt,
        event=proof.event,
        ios_job_id=job_id if isinstance(job_id, int) else 0,
        ios_job_name=GATE_VERDICT_JOB,
    )


def prove(api: backstop.GitHubApi, value: str) -> SourceProof:
    sha = check_input(value)
    try:
        backstop._require_on_master(api, sha)
    except backstop.ReleaseBackstopError as error:
        # The backstop words this for an RC; an unreadable or unknown commit keeps its reason.
        reason = "" if "is not on" in str(error) else f" ({error})"
        raise TestFlightSourceError(f"{sha} is not on master{reason}") from None
    try:
        proof = backstop.prove_backstop_sha(api, source_sha=sha)
    except backstop.ReleaseBackstopError as error:
        raise TestFlightSourceError(str(error)) from None
    topology = classify_ios_shell_workflow(_fetch_ios_shell_workflow(api, sha))
    if topology == "legacy":
        return _prove_legacy(api, sha, proof)
    return _prove_four_shard_gate(api, sha, proof)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repository", default=os.environ.get("GITHUB_REPOSITORY", ""))
    parser.add_argument("--source-sha", default=os.environ.get("SOURCE_SHA", ""))
    parser.add_argument("--token", default=os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN", ""))
    args = parser.parse_args(argv)
    try:
        sha = check_input(args.source_sha)
        api = backstop.GitHubApi(args.repository, args.token)
        proof = prove(api, sha)
    except (TestFlightSourceError, backstop.ReleaseBackstopError) as error:
        print(f"::error::{error}", file=sys.stderr)
        return 1
    print(proof.line())
    output = os.environ.get("GITHUB_OUTPUT")
    if output:
        with open(output, "a", encoding="utf-8") as handle:
            handle.write(f"source_sha={proof.source_sha}\nrun_id={proof.run_id}\nrun_attempt={proof.run_attempt}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
