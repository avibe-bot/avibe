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
- and its iOS candidate proof is green:
  - for commits carrying ``.github/workflows/ios-gate.yml``: a passing trusted
    ``ios-gate.yml`` ``mode=rc`` ``workflow_dispatch`` run on ``master``
    verified by the shared ``scripts/ios_candidate_proof.py`` checker (exact
    ``source_sha``, exact run/attempt jobs ``gate-build``, ``gate-shard (0..3)``,
    ``ios-gate-verdict``, and exact-attempt ``ios-gate-rc-proof-<attempt>``
    artifact). ``optional-pr`` runs never qualify;
  - for pre-cutover legacy commits carrying ``.github/workflows/ios-shell.yml``
    (without ``ios-gate.yml``): unique completed ``success`` for
    ``ios-shell / simulator`` in that exact ``lint`` run and attempt.

There is no exception path. The gate prints the runs and attempts it trusted
and fails closed on anything it cannot read.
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
    from scripts import ios_candidate_proof as ios_proof
except ImportError:  # run as `python scripts/testflight_source_gate.py`
    import ci_release_backstop as backstop
    import ios_candidate_proof as ios_proof

IOS_JOB = "ios-shell / simulator"
LEGACY_IOS_JOB = IOS_JOB
IOS_SHELL_WORKFLOW = ".github/workflows/ios-shell.yml"

LEGACY_JOB_TOPOLOGIES = frozenset({
    frozenset({"simulator"}),
    frozenset({"route", "simulator"}),
    frozenset({"simulator", "pr-shard", "pr-full-inputs", "pr-full-verdict"}),
})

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
    ios_gate_run_id: int | None = None
    ios_gate_run_attempt: int | None = None
    ios_rc_set_sha256: str | None = None
    prior_non_green_runs: tuple[str, ...] = ()
    ios_stall_retry: ios_proof.IosStallRetryProof | None = None
    ios_retry_notice: str | None = None
    ios_retried_methods: tuple[str, ...] = ()
    ios_mixed_attempt_notice: str | None = None

    def line(self) -> str:
        if self.ios_gate_run_id is not None:
            rc_digest = f", rc_set_sha256={self.ios_rc_set_sha256}" if self.ios_rc_set_sha256 else ""
            mixed = f"; {self.ios_mixed_attempt_notice}" if self.ios_mixed_attempt_notice else ""
            notice = self.ios_retry_notice or (
                self.ios_stall_retry.rc_notice() if self.ios_stall_retry is not None else None
            )
            retry = f"; {notice}" if notice else ""
            prior = (
                f"; earlier non-green RC runs on record: {', '.join(self.prior_non_green_runs)}"
                if self.prior_non_green_runs
                else ""
            )
            return (
                f"TestFlight source {self.source_sha} verified: it is on master; non-iOS full master "
                f"backstop run {self.run_id} attempt {self.run_attempt} (event {self.event}) succeeded, "
                f"and trusted ios-gate RC run {self.ios_gate_run_id} attempt {self.ios_gate_run_attempt} "
                f"({self.ios_job_name}{rc_digest}) succeeded{mixed}{retry}{prior}."
            )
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
    """Classify a pre-cutover commit's ios-shell.yml topology; fail closed on unknown layouts."""
    jobs = _parse_workflow_jobs(workflow_text)
    job_ids = frozenset(jobs)
    if "simulator" in job_ids and job_ids in LEGACY_JOB_TOPOLOGIES:
        return "legacy"
    raise TestFlightSourceError(
        f"unknown or unsupported {IOS_SHELL_WORKFLOW} topology: {sorted(job_ids)}"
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


def _attempt_jobs(api: backstop.GitHubApi, run_id: int, run_attempt: int) -> list[dict[str, Any]]:
    return backstop._paged(api, f"actions/runs/{run_id}/attempts/{run_attempt}/jobs", query={})


def _exact_attempt_number(run: dict[str, Any]) -> int | None:
    attempt = run.get("run_attempt")
    if isinstance(attempt, int) and not isinstance(attempt, bool) and attempt >= 1:
        return attempt
    return None


def _succeeded_unique_job(
    jobs: list[dict[str, Any]],
    name: str,
    *,
    run_id: int,
    run_attempt: int,
    head_sha: str,
) -> int | None:
    matching = [job for job in jobs if job.get("name") == name]
    if len(matching) != 1:
        return None
    job = matching[0]
    job_id = job.get("id")
    if (
        job.get("status") != "completed"
        or job.get("conclusion") != "success"
        or not isinstance(job_id, int)
        or isinstance(job_id, bool)
    ):
        return None
    job_run_id = job.get("run_id")
    if type(job_run_id) is not int or job_run_id != run_id:
        raise TestFlightSourceError(
            f"job identity mismatch on {name!r}: run_id={job_run_id!r} != {run_id}"
        )
    job_attempt = job.get("run_attempt")
    if type(job_attempt) is not int or job_attempt != run_attempt:
        raise TestFlightSourceError(
            f"job identity mismatch on {name!r}: run_attempt={job_attempt!r} != {run_attempt}"
        )
    job_sha = job.get("head_sha")
    if not isinstance(job_sha, str) or job_sha.lower() != head_sha:
        raise TestFlightSourceError(
            f"job identity mismatch on {name!r}: head_sha={job_sha!r} != {head_sha}"
        )
    return job_id


def _verify_master_backstop_run(api: backstop.GitHubApi, sha: str) -> tuple[int, int, str, list[dict[str, Any]]]:
    for run in backstop._candidate_runs(api, sha):
        run_id = run.get("id")
        if not isinstance(run_id, int) or isinstance(run_id, bool):
            continue
        if backstop.is_rejected_or_mismatched_candidate_run(run, sha):
            continue
        if run.get("status") != "completed" or run.get("conclusion") != "success":
            continue
        attempt = _exact_attempt_number(run)
        if attempt is None:
            raise TestFlightSourceError(
                f"full master backstop run {run_id} has invalid run_attempt={run.get('run_attempt')!r}"
            )
        jobs = _attempt_jobs(api, run_id, attempt)
        if _succeeded_unique_job(
            jobs, backstop.TERMINAL_JOB, run_id=run_id, run_attempt=attempt, head_sha=sha,
        ) is None:
            continue
        return run_id, attempt, str(run.get("event")), jobs
    raise TestFlightSourceError(
        f"No green full master backstop ({backstop.TERMINAL_JOB}) found for exact source SHA {sha}; "
        "wait for or run the master backstop at that SHA before uploading to TestFlight."
    )


def prove_source(api: backstop.GitHubApi, *, source_sha: str) -> SourceProof:
    sha = check_input(source_sha)
    try:
        backstop._require_on_master(api, sha)
    except backstop.ReleaseBackstopError as error:
        raise TestFlightSourceError(str(error)) from None

    try:
        commit_mode = ios_proof.classify_commit_ios_gate(api, sha)
    except (backstop.ReleaseBackstopError, ios_proof.IosCandidateProofError) as error:
        raise TestFlightSourceError(str(error)) from None

    try:
        run_id, attempt, event, jobs = _verify_master_backstop_run(api, sha)
    except backstop.ReleaseBackstopError as error:
        raise TestFlightSourceError(str(error)) from None

    if commit_mode == "ios-gate":
        try:
            # App Store / TestFlight signing stays exact-SHA only (never ancestor proof).
            rc = ios_proof.prove_ios_candidate(
                api, repository=api.repository, source_sha=sha, allow_ancestor=False
            )
        except (backstop.ReleaseBackstopError, ios_proof.IosCandidateProofError) as error:
            raise TestFlightSourceError(str(error)) from None
        return SourceProof(
            source_sha=sha,
            run_id=run_id,
            run_attempt=attempt,
            event=event,
            ios_job_id=rc.verdict_job_id,
            ios_job_name=rc.verdict_job,
            ios_gate_run_id=rc.run_id,
            ios_gate_run_attempt=rc.run_attempt,
            ios_rc_set_sha256=rc.rc_set_sha256,
            prior_non_green_runs=rc.prior_non_green_runs,
            ios_stall_retry=rc.stall_retry,
            ios_retry_notice=rc.retry_notice(),
            ios_retried_methods=rc.retried_methods,
            ios_mixed_attempt_notice=rc.mixed_attempt_notice(),
        )

    # Pre-cutover legacy commits without ios-gate.yml must still prove unique ios-shell / simulator.
    try:
        sim_id = ios_proof.verify_legacy_ios_simulator_job(
            jobs, run_id=run_id, run_attempt=attempt, head_sha=sha,
        )
    except ios_proof.IosCandidateProofError as error:
        raise TestFlightSourceError(str(error)) from None
    return SourceProof(
        source_sha=sha,
        run_id=run_id,
        run_attempt=attempt,
        event=event,
        ios_job_id=sim_id,
        ios_job_name=LEGACY_IOS_JOB,
    )


def prove(api: backstop.GitHubApi, source_sha: str) -> SourceProof:
    return prove_source(api, source_sha=source_sha)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repository", default=os.environ.get("GITHUB_REPOSITORY", ""))
    parser.add_argument("--source-sha", required=True, help="Full 40-character master commit SHA to build")
    parser.add_argument("--token", default=os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN", ""))
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        api = backstop.GitHubApi(args.repository, args.token)
        proof = prove_source(api, source_sha=args.source_sha)
    except (backstop.ReleaseBackstopError, TestFlightSourceError) as error:
        print(f"::error::{error}", file=sys.stderr)
        return 1
    print(proof.line())
    outputs = [
        f"source_sha={proof.source_sha}",
        f"run_id={proof.run_id}",
        f"run_attempt={proof.run_attempt}",
        f"ios_job_id={proof.ios_job_id}",
        f"ios_job_name={proof.ios_job_name}",
    ]
    if proof.ios_gate_run_id is not None:
        outputs.append(f"ios_gate_run_id={proof.ios_gate_run_id}")
        outputs.append(f"ios_gate_run_attempt={proof.ios_gate_run_attempt}")
        if proof.ios_rc_set_sha256:
            outputs.append(f"ios_rc_set_sha256={proof.ios_rc_set_sha256}")
        retry_notice = proof.ios_retry_notice or (
            proof.ios_stall_retry.rc_notice() if proof.ios_stall_retry is not None else None
        )
        if retry_notice is not None:
            print(f"::warning title=iOS RC passed on retry::{retry_notice}")
            if proof.ios_stall_retry is not None:
                outputs.append(f"ios_gate_stall_retry_method={proof.ios_stall_retry.method}")
            elif proof.ios_retried_methods:
                outputs.append(f"ios_gate_stall_retry_method={proof.ios_retried_methods[0]}")
                outputs.append(f"ios_gate_retried_methods={','.join(proof.ios_retried_methods)}")
    github_output = os.environ.get("GITHUB_OUTPUT")
    if github_output:
        with open(github_output, "a", encoding="utf-8") as output:
            output.write("".join(f"{line}\n" for line in outputs))
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as handle:
            handle.write(f"{proof.line()}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
