#!/usr/bin/env python3
"""Shared verifier for trusted iOS RC candidate proofs (``.github/workflows/ios-gate.yml``).

Used by both ``scripts/ci_release_backstop.py`` (release tags, PyPI, Desktop)
and ``scripts/testflight_source_gate.py`` (TestFlight).

Trust boundary:
- Workflow path must be ``.github/workflows/ios-gate.yml`` on ``master``
  (``refs/heads/master``), never a PR branch, fork, or ``model-hub-ui-regression.yml``.
- Trigger event must be ``workflow_dispatch`` ONLY (never ``workflow_call``,
  ``schedule``, ``pull_request``, or ``push``).
- On ``workflow_dispatch``, GitHub's ``run.head_sha`` is the trusted workflow
  commit on ``master``, NOT necessarily the candidate ``source_sha``. We bind
  both independently: ``proof.workflow_sha == run.head_sha`` and
  ``proof.source_sha == candidate_sha``.
- Exact-attempt jobs (``actions/runs/{run_id}/attempts/{run_attempt}/jobs``)
  must show unique ``completed/success`` for ``gate-build``, all four
  ``gate-shard (0..3)``, and ``ios-gate-verdict``, with no failed/cancelled/
  skipped gate jobs and no nightly guard/watcher jobs.
- Mode must be ``rc`` via that exact attempt's ``ios-gate-rc-proof-<attempt>``
  artifact; ``optional-pr`` and ``nightly`` runs are never RC evidence, and
  artifacts are never borrowed across runs or attempts.
"""

from __future__ import annotations

from dataclasses import dataclass
import io
import json
import re
from typing import Any
import urllib.parse
import zipfile

IOS_GATE_WORKFLOW = "ios-gate.yml"
IOS_GATE_WORKFLOW_PATH = ".github/workflows/ios-gate.yml"
MASTER_BRANCH = "master"
MASTER_REF = "refs/heads/master"
AUTHORIZED_RC_EVENTS = frozenset({"workflow_dispatch"})
RC_BUILD_JOB = "gate-build"
RC_SHARD_JOBS = tuple(f"gate-shard ({index})" for index in range(4))
RC_VERDICT_JOB = "ios-gate-verdict"
REQUIRED_RC_JOBS = frozenset({RC_BUILD_JOB, *RC_SHARD_JOBS, RC_VERDICT_JOB})
NIGHTLY_ONLY_JOBS = frozenset({"guard-shards", "nightly-watcher"})
BAD_JOB_CONCLUSIONS = frozenset({"failure", "cancelled", "timed_out", "action_required", "stale"})
RC_PROOF_ARTIFACT_PREFIX = "ios-gate-rc-proof-"
RC_PROOF_FILENAME = "candidate-proof.json"
MAX_PROOF_ZIP_BYTES = 1024 * 1024
MIN_RC_CANDIDATE_COUNT = 284
SHA40_RE = re.compile(r"^[0-9a-f]{40}$")
SHA64_RE = re.compile(r"^[0-9a-f]{64}$")
POS_INT_RE = re.compile(r"^[1-9][0-9]*$")
MAX_RC_RUNS_SCANNED = 200


class IosCandidateProofError(RuntimeError):
    """Raised when a trusted iOS RC candidate proof cannot be verified."""


@dataclass(frozen=True)
class IosCandidateProof:
    run_id: int
    run_attempt: int
    workflow_sha: str
    source_sha: str
    event: str
    mode: str
    verdict_job: str
    plan_sha: str
    products_sha: str
    products_id: str
    rc_candidate_count: int
    assigned_count: int
    passed_count: int
    verdict_job_id: int = 0


def _normalize_sha40(value: Any, *, label: str) -> str:
    if not isinstance(value, str) or not SHA40_RE.fullmatch(value.lower()):
        raise IosCandidateProofError(f"Invalid {label} SHA")
    return value.lower()


def _paged(api: Any, path: str, *, query: dict[str, str], page_size: int = 50) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    total: int | None = None
    page = 1
    while True:
        payload = api.get(path, query={**query, "page": page, "per_page": page_size})
        page_items = payload
        if isinstance(payload, dict):
            if "total_count" in payload:
                count = payload["total_count"]
                if type(count) is not int or count < 0 or (total is not None and count != total):
                    raise IosCandidateProofError("GitHub returned an invalid list response")
                total = count
            page_items = next(
                (payload[key] for key in ("jobs", "workflow_runs", "artifacts") if key in payload),
                None,
            )
        if not isinstance(page_items, list):
            raise IosCandidateProofError("GitHub returned an invalid list response")
        for item in page_items:
            if isinstance(item, dict):
                items.append(item)
        if len(page_items) < page_size or (total is not None and len(items) >= total):
            if total is not None:
                ids = [item["id"] for item in items if isinstance(item.get("id"), int)]
                if len(items) != total or len(set(ids)) != len(ids):
                    raise IosCandidateProofError("GitHub returned an invalid list response")
            return items
        page += 1


def has_ios_gate_workflow(api: Any, source_sha: str) -> bool:
    """Return True if exact ``source_sha`` carries ``.github/workflows/ios-gate.yml``."""
    source_sha = _normalize_sha40(source_sha, label="source")
    if not hasattr(api, "get_optional"):
        return False
    payload = api.get_optional(f"contents/{IOS_GATE_WORKFLOW_PATH}", query={"ref": source_sha})
    if payload is None:
        return False
    if not isinstance(payload, dict) or payload.get("type") != "file":
        raise IosCandidateProofError(f"Unexpected GitHub contents entry for {IOS_GATE_WORKFLOW_PATH} at {source_sha}")
    return True


def _parse_proof_zip(raw_zip: bytes) -> dict[str, Any]:
    if not raw_zip or len(raw_zip) > MAX_PROOF_ZIP_BYTES:
        raise IosCandidateProofError("iOS RC proof artifact archive is empty or exceeds size bound")
    try:
        with zipfile.ZipFile(io.BytesIO(raw_zip)) as archive:
            names = archive.namelist()
            if names != [RC_PROOF_FILENAME]:
                raise IosCandidateProofError(f"Unexpected iOS RC proof archive contents: {names!r}")
            info = archive.getinfo(RC_PROOF_FILENAME)
            if info.file_size > MAX_PROOF_ZIP_BYTES:
                raise IosCandidateProofError("iOS RC proof JSON exceeds size bound")
            raw_json = archive.read(RC_PROOF_FILENAME)
    except zipfile.BadZipFile:
        raise IosCandidateProofError("iOS RC proof artifact is not a valid zip archive") from None

    def unique_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for key, value in pairs:
            if key in result:
                raise IosCandidateProofError(f"Duplicate key in iOS RC proof JSON: {key!r}")
            result[key] = value
        return result

    try:
        parsed = json.loads(raw_json.decode("utf-8"), object_pairs_hook=unique_pairs)
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise IosCandidateProofError("iOS RC proof JSON is malformed") from None
    if not isinstance(parsed, dict):
        raise IosCandidateProofError("iOS RC proof payload must be a JSON object")
    return parsed


def _verify_attempt_jobs(
    jobs: list[dict[str, Any]],
    *,
    run_id: int,
    run_attempt: int,
    workflow_sha: str,
) -> int:
    counts: dict[str, int] = {}
    verdict_job_id = 0
    for job in jobs:
        name = job.get("name")
        if not isinstance(name, str):
            continue
        status = job.get("status")
        conclusion = job.get("conclusion")
        if name in NIGHTLY_ONLY_JOBS and conclusion == "success":
            raise IosCandidateProofError(
                f"ios-gate run {run_id} attempt {run_attempt} ran nightly job {name!r}; nightly is not RC proof"
            )
        if conclusion in BAD_JOB_CONCLUSIONS:
            raise IosCandidateProofError(
                f"ios-gate run {run_id} attempt {run_attempt} job {name!r} concluded {conclusion!r}"
            )
        if name in REQUIRED_RC_JOBS:
            job_run_id = job.get("run_id")
            if job_run_id is not None and job_run_id != run_id:
                raise IosCandidateProofError(
                    f"ios-gate run {run_id} attempt {run_attempt} job {name!r} job identity mismatch (run_id={job_run_id!r})"
                )
            job_attempt = job.get("run_attempt")
            if job_attempt is not None and job_attempt != run_attempt:
                raise IosCandidateProofError(
                    f"ios-gate run {run_id} attempt {run_attempt} job {name!r} job identity mismatch (run_attempt={job_attempt!r})"
                )
            job_sha = job.get("head_sha")
            if job_sha is not None and (not isinstance(job_sha, str) or job_sha.lower() != workflow_sha):
                raise IosCandidateProofError(
                    f"ios-gate run {run_id} attempt {run_attempt} job {name!r} job identity mismatch (head_sha={job_sha!r})"
                )
            counts[name] = counts.get(name, 0) + 1
            if status != "completed" or conclusion != "success":
                raise IosCandidateProofError(
                    f"ios-gate run {run_id} attempt {run_attempt} job {name!r} is {status}/{conclusion}, expected completed/success"
                )
            if name == RC_VERDICT_JOB:
                job_id = job.get("id")
                if isinstance(job_id, int) and not isinstance(job_id, bool):
                    verdict_job_id = job_id
    missing = sorted(REQUIRED_RC_JOBS - set(counts))
    duplicates = sorted(name for name, count in counts.items() if count != 1)
    if missing or duplicates:
        raise IosCandidateProofError(
            f"ios-gate run {run_id} attempt {run_attempt} missing/duplicate required RC jobs "
            f"(missing={missing}, duplicates={duplicates})"
        )
    return verdict_job_id


def _validate_proof_payload(
    proof: dict[str, Any],
    *,
    repository: str,
    run_id: int,
    run_attempt: int,
    workflow_sha: str,
    event: str,
    source_sha: str,
) -> IosCandidateProof:
    if proof.get("schema_version") != 1:
        raise IosCandidateProofError(f"Unsupported iOS RC proof schema_version: {proof.get('schema_version')!r}")
    if proof.get("repository") != repository:
        raise IosCandidateProofError("iOS RC proof repository mismatch")
    if proof.get("workflow_path") != IOS_GATE_WORKFLOW_PATH or proof.get("workflow_ref") != MASTER_REF:
        raise IosCandidateProofError("iOS RC proof workflow path or ref is not trusted master ios-gate.yml")
    if _normalize_sha40(proof.get("workflow_sha"), label="proof workflow_sha") != workflow_sha:
        raise IosCandidateProofError("iOS RC proof workflow_sha does not match GitHub run head_sha")
    if proof.get("event") != event or event not in AUTHORIZED_RC_EVENTS:
        raise IosCandidateProofError(f"iOS RC proof event {proof.get('event')!r} is unauthorized or mismatched")
    if proof.get("run_id") != str(run_id) or proof.get("run_attempt") != str(run_attempt):
        raise IosCandidateProofError("iOS RC proof run_id/run_attempt mismatch (cross-run/attempt reuse forbidden)")
    if proof.get("mode") != "rc":
        raise IosCandidateProofError(f"iOS gate mode {proof.get('mode')!r} cannot certify an RC candidate")
    if _normalize_sha40(proof.get("source_sha"), label="proof source_sha") != source_sha:
        raise IosCandidateProofError("iOS RC proof source_sha does not match candidate SHA")
    if proof.get("verdict_job") != RC_VERDICT_JOB:
        raise IosCandidateProofError(f"Unexpected iOS RC verdict_job: {proof.get('verdict_job')!r}")
    if proof.get("shard_count") != 4 or proof.get("shards") != [0, 1, 2, 3]:
        raise IosCandidateProofError("iOS RC proof must cover exact shards [0, 1, 2, 3]")
    plan_sha = proof.get("plan_sha")
    products_sha = proof.get("products_sha")
    products_id = proof.get("products_id")
    if (
        not isinstance(plan_sha, str)
        or not SHA64_RE.fullmatch(plan_sha)
        or not isinstance(products_sha, str)
        or not SHA64_RE.fullmatch(products_sha)
        or not isinstance(products_id, str)
        or not POS_INT_RE.fullmatch(products_id)
    ):
        raise IosCandidateProofError("iOS RC proof has invalid plan/products digest or artifact ID")
    rc_count = proof.get("rc_candidate_count")
    assigned = proof.get("assigned_count")
    passed = proof.get("passed_count")
    if (
        type(rc_count) is not int
        or type(assigned) is not int
        or type(passed) is not int
        or rc_count < MIN_RC_CANDIDATE_COUNT
        or assigned < rc_count
        or passed != assigned
    ):
        raise IosCandidateProofError(
            f"iOS RC proof method counts invalid (rc={rc_count!r}, assigned={assigned!r}, passed={passed!r})"
        )
    return IosCandidateProof(
        run_id=run_id,
        run_attempt=run_attempt,
        workflow_sha=workflow_sha,
        source_sha=source_sha,
        event=event,
        mode="rc",
        verdict_job=RC_VERDICT_JOB,
        plan_sha=plan_sha,
        products_sha=products_sha,
        products_id=products_id,
        rc_candidate_count=rc_count,
        assigned_count=assigned,
        passed_count=passed,
    )


def prove_ios_candidate(api: Any, *, repository: str, source_sha: str) -> IosCandidateProof:
    """Verify a passing trusted ``ios-gate.yml`` ``mode=rc`` run for exact ``source_sha``."""
    source_sha = _normalize_sha40(source_sha, label="source")
    workflow_runs_path = f"actions/workflows/{urllib.parse.quote(IOS_GATE_WORKFLOW, safe='')}/runs"
    candidates: list[dict[str, Any]] = []
    for event in sorted(AUTHORIZED_RC_EVENTS):
        runs = _paged(
            api,
            workflow_runs_path,
            query={"event": event, "branch": MASTER_BRANCH, "status": "completed"},
        )
        candidates.extend(runs)
    # Deduplicate by run id and inspect newest first.
    by_id: dict[int, dict[str, Any]] = {}
    for run in candidates:
        run_id = run.get("id")
        if type(run_id) is int and run_id >= 1:
            by_id[run_id] = run
    ordered = [by_id[run_id] for run_id in sorted(by_id, reverse=True)][:MAX_RC_RUNS_SCANNED]

    rejection_reasons: list[str] = []
    for run in ordered:
        run_id = run["id"]
        attempt = run.get("run_attempt")
        event = run.get("event")
        if (
            type(attempt) is not int
            or attempt < 1
            or event not in AUTHORIZED_RC_EVENTS
            or run.get("path") != IOS_GATE_WORKFLOW_PATH
            or run.get("head_branch") != MASTER_BRANCH
            or run.get("status") != "completed"
            or run.get("conclusion") != "success"
        ):
            continue
        workflow_sha = _normalize_sha40(run.get("head_sha"), label=f"ios-gate run {run_id} head_sha")
        expected_artifact = f"{RC_PROOF_ARTIFACT_PREFIX}{attempt}"
        artifacts = _paged(api, f"actions/runs/{run_id}/artifacts", query={})
        matching = [
            art
            for art in artifacts
            if art.get("name") == expected_artifact and not art.get("expired", False)
        ]
        if not matching:
            # Could be an optional-pr or nightly dispatch on ios-gate.yml (no rc-proof artifact).
            continue
        if len(matching) != 1 or type(matching[0].get("id")) is not int:
            rejection_reasons.append(f"run {run_id} attempt {attempt}: ambiguous RC proof artifact")
            continue
        artifact_id = matching[0]["id"]
        try:
            raw_zip = api.get_bytes(f"actions/artifacts/{artifact_id}/zip")
            proof_payload = _parse_proof_zip(raw_zip)
        except Exception as exc:
            rejection_reasons.append(f"run {run_id} attempt {attempt}: {exc}")
            continue
        raw_proof_sha = proof_payload.get("source_sha")
        if not isinstance(raw_proof_sha, str) or raw_proof_sha.lower() != source_sha:
            continue
        # Matched source_sha: every remaining invariant must hold; otherwise record rejection and fail closed.
        try:
            verified = _validate_proof_payload(
                proof_payload,
                repository=repository,
                run_id=run_id,
                run_attempt=attempt,
                workflow_sha=workflow_sha,
                event=str(event),
                source_sha=source_sha,
            )
            jobs = _paged(api, f"actions/runs/{run_id}/attempts/{attempt}/jobs", query={})
            verdict_job_id = _verify_attempt_jobs(
                jobs, run_id=run_id, run_attempt=attempt, workflow_sha=workflow_sha,
            )
            return IosCandidateProof(
                run_id=verified.run_id,
                run_attempt=verified.run_attempt,
                workflow_sha=verified.workflow_sha,
                source_sha=verified.source_sha,
                event=verified.event,
                mode=verified.mode,
                verdict_job=verified.verdict_job,
                plan_sha=verified.plan_sha,
                products_sha=verified.products_sha,
                products_id=verified.products_id,
                rc_candidate_count=verified.rc_candidate_count,
                assigned_count=verified.assigned_count,
                passed_count=verified.passed_count,
                verdict_job_id=verdict_job_id,
            )
        except IosCandidateProofError as exc:
            rejection_reasons.append(f"run {run_id} attempt {attempt}: {exc}")
            continue

    detail = f" (rejected: {'; '.join(rejection_reasons[:3])})" if rejection_reasons else ""
    raise IosCandidateProofError(
        f"No passing trusted iOS RC candidate proof ({IOS_GATE_WORKFLOW_PATH} on {MASTER_BRANCH}, "
        f"mode=rc, {RC_VERDICT_JOB}) found for exact source SHA {source_sha}{detail}. "
        "optional-pr, nightly, and non-iOS master backstops do not certify iOS RC candidates."
    )
