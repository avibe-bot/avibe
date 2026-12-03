#!/usr/bin/env python3
"""Shared verifier for trusted iOS RC candidate proofs (``.github/workflows/ios-gate.yml``).

Used by ``scripts/ci_release_backstop.py`` (release tags, PyPI, Desktop,
direct-transport) and ``scripts/testflight_source_gate.py`` (TestFlight).

Trust boundary:
- Commit classification is fail-closed: a commit must carry either
  ``.github/workflows/ios-gate.yml`` (post-cutover) or a known pre-cutover
  legacy ``.github/workflows/ios-shell.yml`` topology. Missing/renamed files
  or missing GitHub contents API capability always fail closed.
- Optional PR runs live in a separate workflow file
  (``.github/workflows/ios-optional-pr.yml``) and are never queried or accepted.
- Trusted RC runs require server-side workflow path ``.github/workflows/ios-gate.yml``,
  server-side ``head_branch == "master"``, server-side ``event == "workflow_dispatch"``,
  and exact server-side ``run.display_title == f"ios-gate rc {source_sha}"``
  (GitHub's evaluated ``run-name``, with no fallback to ``run.name``).
- BOTH ``source_sha`` AND ``workflow_sha`` (``run.head_sha``) are independently
  proven to be ancestors of ``refs/heads/master`` via GitHub's compare API.
- ``rc_set_sha256`` is independently recomputed from GitHub's
  ``ios/ci/rc-candidate-set.tsv`` at exact ``source_sha`` and matched against
  ``candidate-proof.json``.
- Exact-attempt jobs (``actions/runs/{run_id}/attempts/{run_attempt}/jobs``)
  must show unique ``completed/success`` for ``gate-build``, all four
  ``gate-shard (0..3)``, and ``ios-gate-verdict`` with matching ``run_id``,
  ``run_attempt``, and ``head_sha``.
- Earlier non-green RC runs on the exact same ``source_sha`` are never erased
  and are surfaced in the proof summary line.
"""

from __future__ import annotations

import base64
import csv
from dataclasses import dataclass
import hashlib
import io
import json
import re
from typing import Any
import urllib.parse
import zipfile

IOS_GATE_WORKFLOW = "ios-gate.yml"
IOS_GATE_WORKFLOW_NAME = "ios-gate"
IOS_GATE_WORKFLOW_PATH = ".github/workflows/ios-gate.yml"
RC_RUN_NAME_PREFIX = "ios-gate rc "
IOS_OPTIONAL_PR_WORKFLOW_PATH = ".github/workflows/ios-optional-pr.yml"
IOS_SHELL_WORKFLOW_PATH = ".github/workflows/ios-shell.yml"
RC_CANDIDATE_SET_PATH = "ios/ci/rc-candidate-set.tsv"
LEGACY_IOS_JOB = "ios-shell / simulator"
LEGACY_JOB_TOPOLOGIES = frozenset({
    frozenset({"simulator"}),
    frozenset({"route", "simulator"}),
    frozenset({"simulator", "pr-shard", "pr-full-inputs", "pr-full-verdict"}),
})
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
RC_BUCKETS = frozenset({"MAIN_PATH", "BOUNDARY_CONFIRMED", "BOUNDARY_PRESUMED"})
RC_EXCLUDED_BUCKETS = frozenset({"RETAIN_NOT_AUTOMATIC", "REMAINING_NIGHTLY_ONLY"})
ALL_RC_BUCKETS = RC_BUCKETS | RC_EXCLUDED_BUCKETS
MAX_PROOF_ZIP_BYTES = 1024 * 1024
MIN_RC_CANDIDATE_COUNT = 284
SHA40_RE = re.compile(r"^[0-9a-f]{40}$")
SHA64_RE = re.compile(r"^[0-9a-f]{64}$")
POS_INT_RE = re.compile(r"^[1-9][0-9]*$")
_JOB_KEY_RE = re.compile(r"^  ([A-Za-z0-9_-]+):\s*(?:#.*)?$")
_TOP_LEVEL_RE = re.compile(r"^[A-Za-z0-9_-]+:")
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
    rc_set_sha256: str
    verdict_job_id: int = 0
    prior_non_green_runs: tuple[str, ...] = ()

    def summary_fragment(self) -> str:
        base = (
            f"run {self.run_id} attempt {self.run_attempt}, workflow_sha {self.workflow_sha[:12]}, "
            f"{self.verdict_job}, rc_set_sha256={self.rc_set_sha256}"
        )
        if self.prior_non_green_runs:
            return f"{base}; earlier non-green RC runs on record: {', '.join(self.prior_non_green_runs)}"
        return base


def expected_rc_run_name(source_sha: str) -> str:
    return f"{RC_RUN_NAME_PREFIX}{_normalize_sha40(source_sha, label='source')}"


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


def _decode_github_file(payload: Any, *, path: str, sha: str) -> str:
    if (
        not isinstance(payload, dict)
        or payload.get("type") != "file"
        or payload.get("encoding") != "base64"
        or not isinstance(payload.get("content"), str)
    ):
        raise IosCandidateProofError(f"Invalid GitHub contents response for {path} at {sha}")
    try:
        return base64.b64decode(payload["content"]).decode("utf-8")
    except (ValueError, UnicodeDecodeError):
        raise IosCandidateProofError(f"Could not decode {path} at {sha}") from None


def _parse_workflow_jobs(workflow_text: str, *, path: str) -> set[str]:
    in_jobs = False
    jobs: set[str] = set()
    for line in workflow_text.splitlines():
        if not in_jobs:
            if line.strip() == "jobs:":
                in_jobs = True
            continue
        if _TOP_LEVEL_RE.match(line):
            break
        match = _JOB_KEY_RE.match(line)
        if match:
            job_id = match.group(1)
            if job_id in jobs:
                raise IosCandidateProofError(f"Duplicate job {job_id!r} in {path}")
            jobs.add(job_id)
    if not jobs:
        raise IosCandidateProofError(f"Could not parse jobs from {path}")
    return jobs


def classify_ios_shell_workflow(workflow_text: str) -> str:
    """Classify a pre-cutover commit's ``ios-shell.yml`` topology; fail closed on unknown layouts."""
    job_ids = frozenset(_parse_workflow_jobs(workflow_text, path=IOS_SHELL_WORKFLOW_PATH))
    if "simulator" in job_ids and job_ids in LEGACY_JOB_TOPOLOGIES:
        return "legacy"
    raise IosCandidateProofError(
        f"unknown or unsupported {IOS_SHELL_WORKFLOW_PATH} topology: {sorted(job_ids)}"
    )


def classify_commit_ios_gate(api: Any, source_sha: str) -> str:
    """Fail-closed classification: ``'ios-gate'`` or verified pre-cutover ``'legacy-ios-shell'``.

    Never silently skips iOS verification if ``ios-gate.yml`` is deleted/renamed
    or if the API client lacks ``get_optional``.
    """
    source_sha = _normalize_sha40(source_sha, label="source")
    if not hasattr(api, "get_optional"):
        raise IosCandidateProofError(
            "GitHub API client lacks contents inspection capability (get_optional); refusing to skip iOS gate"
        )
    try:
        gate_entry = api.get_optional(f"contents/{IOS_GATE_WORKFLOW_PATH}", query={"ref": source_sha})
    except Exception as exc:
        raise IosCandidateProofError(
            f"could not read {IOS_GATE_WORKFLOW_PATH} at {source_sha}: {exc}"
        ) from None
    if gate_entry is not None:
        if not isinstance(gate_entry, dict) or gate_entry.get("type") != "file":
            raise IosCandidateProofError(
                f"Unexpected GitHub contents entry for {IOS_GATE_WORKFLOW_PATH} at {source_sha}"
            )
        return "ios-gate"
    try:
        legacy_entry = api.get_optional(f"contents/{IOS_SHELL_WORKFLOW_PATH}", query={"ref": source_sha})
    except Exception as exc:
        raise IosCandidateProofError(
            f"could not read {IOS_SHELL_WORKFLOW_PATH} at {source_sha}: {exc}"
        ) from None
    if legacy_entry is None:
        raise IosCandidateProofError(
            f"Commit {source_sha} carries neither {IOS_GATE_WORKFLOW_PATH} nor legacy "
            f"{IOS_SHELL_WORKFLOW_PATH}; refusing to skip iOS verification."
        )
    workflow_text = _decode_github_file(legacy_entry, path=IOS_SHELL_WORKFLOW_PATH, sha=source_sha)
    classify_ios_shell_workflow(workflow_text)
    return "legacy-ios-shell"


def verify_legacy_ios_simulator_job(
    jobs: list[dict[str, Any]],
    *,
    run_id: int,
    run_attempt: int,
    head_sha: str,
) -> int:
    """Verify unique completed/success ``ios-shell / simulator`` job on a pre-cutover run/attempt."""
    head_sha = _normalize_sha40(head_sha, label="legacy head_sha")
    matching = [job for job in jobs if job.get("name") == LEGACY_IOS_JOB]
    if len(matching) != 1:
        raise IosCandidateProofError(
            f"Legacy commit {head_sha} requires exactly one {LEGACY_IOS_JOB!r} job in lint run "
            f"{run_id} attempt {run_attempt}, found {len(matching)}"
        )
    job = matching[0]
    job_id = job.get("id")
    if (
        job.get("status") != "completed"
        or job.get("conclusion") != "success"
        or not isinstance(job_id, int)
        or isinstance(job_id, bool)
    ):
        raise IosCandidateProofError(
            f"Legacy {LEGACY_IOS_JOB!r} job in run {run_id} attempt {run_attempt} is "
            f"{job.get('status')}/{job.get('conclusion')}, expected completed/success"
        )
    job_run_id = job.get("run_id")
    if job_run_id is not None and job_run_id != run_id:
        raise IosCandidateProofError(f"job identity mismatch on {LEGACY_IOS_JOB!r}: run_id={job_run_id!r} != {run_id}")
    job_attempt = job.get("run_attempt")
    if job_attempt is not None and job_attempt != run_attempt:
        raise IosCandidateProofError(
            f"job identity mismatch on {LEGACY_IOS_JOB!r}: run_attempt={job_attempt!r} != {run_attempt}"
        )
    job_sha = job.get("head_sha")
    if job_sha is not None and (not isinstance(job_sha, str) or job_sha.lower() != head_sha):
        raise IosCandidateProofError(
            f"job identity mismatch on {LEGACY_IOS_JOB!r}: head_sha={job_sha!r} != {head_sha}"
        )
    return job_id


def _require_on_master(api: Any, sha: str, *, label: str) -> None:
    sha = _normalize_sha40(sha, label=label)
    comparison = api.get(f"compare/{sha}...{MASTER_BRANCH}", query={"per_page": 1})
    comparison = comparison if isinstance(comparison, dict) else {}
    merge_base = comparison.get("merge_base_commit")
    base_sha = merge_base.get("sha").lower() if isinstance(merge_base, dict) and isinstance(merge_base.get("sha"), str) else ""
    if comparison.get("status") not in {"ahead", "identical"} or base_sha != sha:
        raise IosCandidateProofError(f"{label} {sha} is not on {MASTER_BRANCH}")


def compute_rc_set_digest(tsv_text: str) -> tuple[int, str]:
    """Compute ``(rc_count, rc_set_sha256)`` from ``ios/ci/rc-candidate-set.tsv`` text."""
    reader = csv.reader(io.StringIO(tsv_text), delimiter="\t", strict=True)
    header = next(reader, None)
    if header != ["target", "class", "method", "bucket", "median_s", "evidence"]:
        raise IosCandidateProofError(f"Invalid header in {RC_CANDIDATE_SET_PATH}")
    rc_entries: dict[str, str] = {}
    seen: set[str] = set()
    for row in reader:
        if len(row) != 6:
            raise IosCandidateProofError(f"Malformed row in {RC_CANDIDATE_SET_PATH}")
        target, cls, method, bucket, _seconds, evidence = row
        full_id = f"{target}/{cls}/{method}"
        if not evidence or full_id in seen or bucket not in ALL_RC_BUCKETS:
            raise IosCandidateProofError(f"Invalid or duplicate entry in {RC_CANDIDATE_SET_PATH}: {full_id}")
        seen.add(full_id)
        if bucket in RC_BUCKETS:
            rc_entries[full_id] = bucket
    if len(rc_entries) < MIN_RC_CANDIDATE_COUNT:
        raise IosCandidateProofError(
            f"{RC_CANDIDATE_SET_PATH} has only {len(rc_entries)} RC methods (< {MIN_RC_CANDIDATE_COUNT})"
        )
    canonical = "".join(f"{method}\t{rc_entries[method]}\n" for method in sorted(rc_entries))
    return len(rc_entries), hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def expected_rc_set_from_github(api: Any, source_sha: str) -> tuple[int, str]:
    """Fetch ``ios/ci/rc-candidate-set.tsv`` at exact ``source_sha`` and compute its RC digest."""
    payload = api.get(f"contents/{RC_CANDIDATE_SET_PATH}", query={"ref": source_sha})
    tsv_text = _decode_github_file(payload, path=RC_CANDIDATE_SET_PATH, sha=source_sha)
    return compute_rc_set_digest(tsv_text)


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
    expected_rc_count: int,
    expected_rc_set_sha256: str,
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
    rc_set_sha256 = proof.get("rc_set_sha256")
    if (
        not isinstance(plan_sha, str)
        or not SHA64_RE.fullmatch(plan_sha)
        or not isinstance(products_sha, str)
        or not SHA64_RE.fullmatch(products_sha)
        or not isinstance(products_id, str)
        or not POS_INT_RE.fullmatch(products_id)
        or not isinstance(rc_set_sha256, str)
        or not SHA64_RE.fullmatch(rc_set_sha256)
    ):
        raise IosCandidateProofError("iOS RC proof has invalid plan/products/rc_set digest or artifact ID")
    if rc_set_sha256 != expected_rc_set_sha256:
        raise IosCandidateProofError(
            f"iOS RC proof rc_set_sha256 {rc_set_sha256} does not match candidate manifest {expected_rc_set_sha256}"
        )
    rc_count = proof.get("rc_candidate_count")
    assigned = proof.get("assigned_count")
    passed = proof.get("passed_count")
    if (
        type(rc_count) is not int
        or type(assigned) is not int
        or type(passed) is not int
        or rc_count != expected_rc_count
        or rc_count < MIN_RC_CANDIDATE_COUNT
        or assigned < rc_count
        or passed != assigned
    ):
        raise IosCandidateProofError(
            f"iOS RC proof method counts invalid (rc={rc_count!r}, expected_rc={expected_rc_count}, "
            f"assigned={assigned!r}, passed={passed!r})"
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
        rc_set_sha256=rc_set_sha256,
    )


def prove_ios_candidate(api: Any, *, repository: str, source_sha: str) -> IosCandidateProof:
    """Verify a passing trusted ``ios-gate.yml`` RC ``workflow_dispatch`` run for exact ``source_sha``."""
    source_sha = _normalize_sha40(source_sha, label="source")
    _require_on_master(api, source_sha, label="candidate source_sha")
    expected_rc_count, expected_rc_set_sha256 = expected_rc_set_from_github(api, source_sha)
    wanted_run_name = expected_rc_run_name(source_sha)

    workflow_runs_path = f"actions/workflows/{urllib.parse.quote(IOS_GATE_WORKFLOW, safe='')}/runs"
    candidates: list[dict[str, Any]] = []
    for event in sorted(AUTHORIZED_RC_EVENTS):
        runs = _paged(
            api,
            workflow_runs_path,
            query={"event": event, "branch": MASTER_BRANCH, "status": "completed"},
        )
        candidates.extend(runs)

    by_id: dict[int, dict[str, Any]] = {}
    for run in candidates:
        run_id = run.get("id")
        if type(run_id) is int and run_id >= 1:
            by_id[run_id] = run
    ordered = [by_id[run_id] for run_id in sorted(by_id, reverse=True)][:MAX_RC_RUNS_SCANNED]

    # Earlier non-green RC runs on this exact SHA remain on record (never erased by a later green).
    prior_non_green: list[str] = []
    for run in ordered:
        if (
            run.get("path") == IOS_GATE_WORKFLOW_PATH
            and run.get("head_branch") == MASTER_BRANCH
            and run.get("event") in AUTHORIZED_RC_EVENTS
            and run.get("display_title") == wanted_run_name
            and run.get("status") == "completed"
            and run.get("conclusion") != "success"
        ):
            prior_non_green.append(
                f"run {run['id']} attempt {run.get('run_attempt', '?')} ({run.get('conclusion') or 'unknown'})"
            )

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
            or run.get("display_title") != wanted_run_name
            or run.get("status") != "completed"
            or run.get("conclusion") != "success"
        ):
            continue
        workflow_sha = _normalize_sha40(run.get("head_sha"), label=f"ios-gate run {run_id} head_sha")
        try:
            _require_on_master(api, workflow_sha, label=f"ios-gate run {run_id} workflow_sha")
        except IosCandidateProofError as exc:
            rejection_reasons.append(f"run {run_id} attempt {attempt}: {exc}")
            continue
        expected_artifact = f"{RC_PROOF_ARTIFACT_PREFIX}{attempt}"
        artifacts = _paged(api, f"actions/runs/{run_id}/artifacts", query={})
        matching = [
            art
            for art in artifacts
            if art.get("name") == expected_artifact and not art.get("expired", False)
        ]
        if not matching:
            rejection_reasons.append(f"run {run_id} attempt {attempt}: missing {expected_artifact}")
            continue
        if len(matching) != 1 or type(matching[0].get("id")) is not int:
            rejection_reasons.append(f"run {run_id} attempt {attempt}: ambiguous RC proof artifact")
            continue
        artifact_id = matching[0]["id"]
        try:
            raw_zip = api.get_bytes(f"actions/artifacts/{artifact_id}/zip")
            proof_payload = _parse_proof_zip(raw_zip)
            verified = _validate_proof_payload(
                proof_payload,
                repository=repository,
                run_id=run_id,
                run_attempt=attempt,
                workflow_sha=workflow_sha,
                event=str(event),
                source_sha=source_sha,
                expected_rc_count=expected_rc_count,
                expected_rc_set_sha256=expected_rc_set_sha256,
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
                rc_set_sha256=verified.rc_set_sha256,
                verdict_job_id=verdict_job_id,
                prior_non_green_runs=tuple(prior_non_green),
            )
        except Exception as exc:
            rejection_reasons.append(f"run {run_id} attempt {attempt}: {exc}")
            continue

    detail = f" (rejected: {'; '.join(rejection_reasons[:3])})" if rejection_reasons else ""
    raise IosCandidateProofError(
        f"No passing trusted iOS RC candidate proof ({IOS_GATE_WORKFLOW_PATH} on {MASTER_BRANCH}, "
        f"run-name {wanted_run_name!r}, {RC_VERDICT_JOB}) found for exact source SHA {source_sha}{detail}. "
        f"{IOS_OPTIONAL_PR_WORKFLOW_PATH} and non-iOS master backstops never certify iOS RC candidates."
    )
