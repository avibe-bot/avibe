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
  (GitHub's evaluated ``run-name``, with no fallback to ``run.name``). Non-publishable
  diagnostic drill runs (``ios-gate drill <sha>``, ``mode="rc-drill"``,
  ``publishable_rc_proof=false``) are rejected across all attempts even if artifacts
  are renamed.
- BOTH ``source_sha`` AND ``workflow_sha`` (``run.head_sha``) are independently
  proven to be ancestors of ``refs/heads/master`` via GitHub's compare API.
- ``rc_set_sha256`` (and for schema v2, every exact RC method ID) is independently
  recomputed from GitHub's ``ios/ci/rc-candidate-set.tsv`` at exact ``source_sha``.
- Schema v1 (historical ``#4817``) proofs verify exact-attempt single-attempt jobs and
  optional isolated ``ios-gate-stall-retry-evidence-<attempt>`` artifacts without ever
  forgiving missing v2 evidence.
- Schema v2 proofs independently resolve every job's latest *actually executed* attempt
  across ``1..run_attempt`` (distinguishing GitHub's cloned green jobs from real new
  executions), fail closed if any shard re-ran and concluded non-success or lacks
  evidence (never falling back to an earlier green), verify the immutable build input
  artifact ID, and independently download and re-verify all 4 shard evidence zips
  (``ios-gate-evidence-<producing_attempt>-<shard>``) including in-shard 1x retries and
  prior failed shard attempts.
- Earlier non-green RC runs on the exact same ``source_sha`` are never erased
  and are surfaced in the proof summary line.
"""

from __future__ import annotations

import base64
import csv
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import hashlib
import io
import json
from pathlib import Path
import re
import sys
from typing import Any
import urllib.parse
import zipfile

_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))
from ios.scripts import xctest_stall_retry as stall_retry

IOS_GATE_WORKFLOW = "ios-gate.yml"
IOS_GATE_WORKFLOW_NAME = "ios-gate"
IOS_GATE_WORKFLOW_PATH = ".github/workflows/ios-gate.yml"
RC_RUN_NAME_PREFIX = "ios-gate rc "
DRILL_RUN_NAME_PREFIX = "ios-gate drill "
IOS_OPTIONAL_PR_WORKFLOW_PATH = ".github/workflows/ios-optional-pr.yml"
IOS_SHELL_WORKFLOW_PATH = ".github/workflows/ios-shell.yml"
RC_CANDIDATE_SET_PATH = "ios/ci/rc-candidate-set.tsv"
DORMANT_FEATURE_RC_PATH = "ios/ci/dormant-feature-rc.tsv"
DEFAULT_MAX_ANCESTOR_AGE_DAYS = 7
MAX_ANCESTOR_CANDIDATES = 50
MAX_NEGATIVE_RUNS_SCANNED = 1000
COMPARE_MAX_COMMITS = 250
COMPARE_MAX_FILES = 300
# Canonical audited Scheme A1 input paths for ios-gate.yml (sorted lexicographically).
# Any commit modifying, adding, removing, or renaming into/out of these paths invalidates
# ancestor proof and requires a fresh exact-SHA ios-gate run.
IOS_GATE_TRIGGER_PATHS: tuple[str, ...] = (
    ".github/workflows/ios-gate.yml",
    "Dockerfile",
    "assets/mascot/**",
    "ios/**",
    "packaging/iroh-apple/**",
    "scripts/cargo_notices.py",
    "scripts/ci_desktop_bootstrap_paths.py",
    "scripts/ci_docs_only.py",
    "scripts/ci_fast_pr.py",
    "scripts/ci_native_pr_tests.py",
    "scripts/ci_python_tia.py",
    "scripts/ci_release_backstop.py",
    "scripts/ci_scope.py",
    "scripts/ci_targeted_paths.py",
    "scripts/ci_ui_browser_tia.py",
    "scripts/ci_ui_vitest_tia.py",
    "scripts/ci_unit_test_shards.py",
    "scripts/ios_candidate_proof.py",
    "scripts/ios_rc_stall_ledger.py",
    "scripts/release_asset_download.py",
    "tests/fixtures/device_channel_wire/**",
    "tests/fixtures/direct_probation_cases.json",
    "tests/fixtures/live_activity/**",
    "tests/fixtures/mobile_health_real_shaped_upload.json",
    "tests/fixtures/push/**",
    "tests/fixtures/system_schedule_contract_vectors.json",
    "ui/**",
    "vibe/data/api_key_vendors.json",
    "vibe/data/media_types.json",
    "vibe/data/vault_sandbox_release.json",
    "vibe/message_types.json",
)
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
RC_ADJUDICATE_JOB = "gate-stall-adjudicate"
RC_RETRY_JOB = "gate-stall-retry"
RC_VERDICT_JOB = "ios-gate-verdict"
REQUIRED_RC_JOBS = frozenset({RC_BUILD_JOB, *RC_SHARD_JOBS, RC_VERDICT_JOB})
NIGHTLY_ONLY_JOBS = frozenset({"guard-shards", "nightly-watcher"})
BAD_JOB_CONCLUSIONS = frozenset({"failure", "cancelled", "timed_out", "action_required", "stale"})
RC_INPUT_ARTIFACT_PREFIX = "ios-gate-input-"
RC_EVIDENCE_ARTIFACT_PREFIX = "ios-gate-evidence-"
RC_PROOF_ARTIFACT_PREFIX = "ios-gate-rc-proof-"
RC_DRILL_PROOF_ARTIFACT_PREFIX = "ios-gate-drill-proof-"
RC_STALL_RETRY_PLAN_PREFIX = "ios-gate-stall-retry-plan-"
RC_STALL_RETRY_EVIDENCE_PREFIX = "ios-gate-stall-retry-evidence-"
RC_PROOF_FILENAME = "candidate-proof.json"
RC_BUCKETS = frozenset({"MAIN_PATH", "BOUNDARY_CONFIRMED", "BOUNDARY_PRESUMED"})
RC_EXCLUDED_BUCKETS = frozenset({"RETAIN_NOT_AUTOMATIC", "REMAINING_NIGHTLY_ONLY"})
ALL_RC_BUCKETS = RC_BUCKETS | RC_EXCLUDED_BUCKETS
MAX_PROOF_ZIP_BYTES = 4 * 1024 * 1024
MAX_RETRY_EVIDENCE_ZIP_BYTES = 16 * 1024 * 1024
MAX_SHARD_EVIDENCE_ZIP_BYTES = 24 * 1024 * 1024
MIN_RC_CANDIDATE_COUNT = 284
SHA40_RE = re.compile(r"^[0-9a-f]{40}$")
SHA64_RE = re.compile(r"^[0-9a-f]{64}$")
POS_INT_RE = re.compile(r"^[1-9][0-9]*$")
METHOD_ID_RE = re.compile(r"^(?:AvibeTests|AvibeSheetFixtureTests)/[A-Za-z_][A-Za-z0-9_]*/test[A-Za-z0-9_]*$")
_WAIT_RAN_OUT_RE = re.compile(
    r"Asynchronous wait failed: Exceeded timeout|The condition did not become true within"
)
_FIXTURE_WAIT_RE = re.compile(
    r"The signed-in fixture (?:did not bootstrap|settled on another state): "
    r"stage=bootstrap settled, elapsed=(?P<seconds>\d+(?:\.\d+)?) seconds"
)
_JOB_KEY_RE = re.compile(r"^  ([A-Za-z0-9_-]+):\s*(?:#.*)?$")
_TOP_LEVEL_RE = re.compile(r"^[A-Za-z0-9_-]+:")
RC_RUN_TITLE_RE = re.compile(r"^ios-gate rc ([0-9a-f]{40})$")
_WORKFLOW_DEVELOPER_DIR_RE = re.compile(r"^\s*DEVELOPER_DIR:\s*['\"]?([^\s'\"#]+)['\"]?(?:\s*#.*)?$", re.MULTILINE)
_WORKFLOW_XCODE_PIN_RE = re.compile(
    r"""xcodebuild\s+-version\s*\|\s*grep\s+-qx\s+['"](Xcode\s+[0-9]+(?:\.[0-9]+)*)['"]"""
)
_WORKFLOW_SDK_PIN_RE = re.compile(
    r"""xcrun\s+--sdk\s+iphonesimulator\s+--show-sdk-version\s*\|\s*grep\s+-qx\s+['"]([0-9]+(?:\.[0-9]+)*)['"]"""
)
MAX_RC_RUNS_SCANNED = 200


def trigger_list_sha256() -> str:
    """Return the canonical SHA-256 digest of ``IOS_GATE_TRIGGER_PATHS``."""
    canonical = "\n".join(sorted(IOS_GATE_TRIGGER_PATHS)) + "\n"
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _validate_repo_relative_posix_path(path: Any, *, label: str = "path") -> str:
    """Validate a normalized repo-relative POSIX path; fail closed on traversal or malformed input."""
    if not isinstance(path, str) or not path:
        raise IosCandidateProofError(f"Invalid empty or non-string {label}")
    if "\x00" in path or "\\" in path or path.startswith("/") or path.endswith("/") or "//" in path:
        raise IosCandidateProofError(f"Invalid non-normalized {label}: {path!r}")
    segments = path.split("/")
    if any(seg in {"", ".", ".."} for seg in segments):
        raise IosCandidateProofError(f"Invalid path segment in {label}: {path!r}")
    return path


def _path_matches_trigger(path: str) -> bool:
    """Return True iff repo-relative POSIX ``path`` matches ``IOS_GATE_TRIGGER_PATHS`` (strict, no fnmatch quirks)."""
    normalized = _validate_repo_relative_posix_path(path, label="compare file path")
    for pattern in IOS_GATE_TRIGGER_PATHS:
        if pattern.endswith("/**"):
            prefix = pattern[:-2]  # e.g. "ios/"
            if normalized == prefix[:-1] or normalized.startswith(prefix):
                return True
        elif normalized == pattern:
            return True
    return False


class IosCandidateProofError(RuntimeError):
    """Raised when a trusted iOS RC candidate proof cannot be verified."""


@dataclass(frozen=True)
class IosStallRetryProof:
    method: str
    display_name: str
    shard_index: int
    target: str
    first_round_exit: int
    first_round_outcome: str
    first_round_report_sha256: str
    first_round_log_sha256: str
    first_error: str
    stalls: tuple[str, ...]
    evidence_lines: tuple[str, ...]
    launch_durations: tuple[str, ...]
    retry_exit: int
    retry_outcome: str
    retry_report_sha256: str
    retry_log_sha256: str
    retry_plan_sha256: str
    recurrence_status: str | None = None
    flagged: bool = False
    escalate_to: str | None = None
    previous_candidate_sha: str | None = None
    unknown_reason: str | None = None

    def rc_notice(self) -> str:
        stalls = "; ".join(self.stalls)
        launches = ", ".join(self.launch_durations) if self.launch_durations else "none"
        raw_lines = " | ".join(self.evidence_lines)
        parts = [
            f"1 test passed on a stall-retry: {self.method}",
            f"stalls: {stalls}",
            f"launches: {launches}",
            f"log: {raw_lines}",
        ]
        if self.flagged:
            prev = f" ({self.previous_candidate_sha[:12]} -> current)" if self.previous_candidate_sha else ""
            parts.append(f"FLAGGED 2 consecutive RC candidates{prev} -> {self.escalate_to or 'ses3eqbd6mtfe'}")
        elif self.recurrence_status and self.recurrence_status.startswith("unknown_"):
            reason = f": {self.unknown_reason}" if self.unknown_reason else ""
            parts.append(f"ledger recurrence {self.recurrence_status}{reason}")
        return "; ".join(parts)


@dataclass(frozen=True)
class IosMethodRetryRecord:
    kind: str  # "in_shard_retry" | "shard_rerun"
    method: str
    shard_index: int
    shard_attempt: int
    target: str
    first_failure_reason: str
    first_failed_attempt: int | None = None
    first_pass_report_sha256: str | None = None
    retry_report_sha256: str | None = None

    def short_notice(self) -> str:
        reason = " ".join(self.first_failure_reason.split())[:220]
        if self.kind == "shard_rerun" and self.first_failed_attempt is not None:
            return (
                f"{self.method} (shard {self.shard_index}, failed attempt {self.first_failed_attempt} -> "
                f"passed attempt {self.shard_attempt}; reason: {reason})"
            )
        return f"{self.method} (shard {self.shard_index} attempt {self.shard_attempt} in-shard retry; reason: {reason})"


@dataclass(frozen=True)
class IosShardProvenance:
    shard_index: int
    producing_attempt: int
    producing_job_id: int
    evidence_artifact_id: int
    method_count: int
    cloned_from_attempt: int | None = None
    prior_attempts: tuple[dict[str, Any], ...] = ()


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
    stall_retry: IosStallRetryProof | None = None
    schema_version: int = 1
    build_attempt: int | None = None
    shard_provenance: tuple[IosShardProvenance, ...] = ()
    retry_records: tuple[IosMethodRetryRecord, ...] = ()
    retried_methods: tuple[str, ...] = ()
    unattributed_prior_failures: tuple[dict[str, Any], ...] = ()
    recurrence_status: str | None = None
    recurrence_flagged: bool = False
    recurrence_flagged_methods: tuple[str, ...] = ()
    recurrence_escalate_to: str | None = None
    recurrence_previous_candidate_sha: str | None = None
    recurrence_unknown_reason: str | None = None
    proof_sha: str = ""
    proof_mode: str = "exact"
    compared_files_count: int = 0
    compared_commits_count: int = 0
    trigger_list_sha256: str = ""
    toolchain_sdk_build: str | None = None

    def __post_init__(self) -> None:
        if not self.proof_sha:
            object.__setattr__(self, "proof_sha", self.source_sha)
        if not self.trigger_list_sha256:
            object.__setattr__(self, "trigger_list_sha256", trigger_list_sha256())

    def has_retries(self) -> bool:
        has_ledger_notice = self.recurrence_flagged or (
            self.recurrence_status is not None and self.recurrence_status.startswith("unknown_")
        )
        return (
            self.stall_retry is not None
            or bool(self.retry_records)
            or bool(self.retried_methods)
            or bool(self.unattributed_prior_failures)
            or has_ledger_notice
        )

    def mixed_attempt_notice(self) -> str | None:
        if not self.shard_provenance:
            return None
        attempts = {sp.producing_attempt for sp in self.shard_provenance}
        has_prior = any(sp.prior_attempts for sp in self.shard_provenance)
        if len(attempts) <= 1 and not has_prior and (self.build_attempt is None or self.build_attempt == self.run_attempt):
            return None
        per_shard = ", ".join(f"s{sp.shard_index}=a{sp.producing_attempt}" for sp in self.shard_provenance)
        prior_bits = []
        for sp in self.shard_provenance:
            for pa in sp.prior_attempts:
                prior_bits.append(f"s{sp.shard_index} a{pa.get('attempt')}={pa.get('conclusion')}")
        build_part = f"build=a{self.build_attempt}; " if self.build_attempt is not None else ""
        prior_part = f"; prior shard attempts: {', '.join(prior_bits)}" if prior_bits else ""
        return f"mixed-attempt shards ({build_part}{per_shard}{prior_part})"

    def retry_notice(self) -> str | None:
        if self.stall_retry is not None:
            return self.stall_retry.rc_notice()
        has_ledger_notice = self.recurrence_flagged or (
            self.recurrence_status is not None and self.recurrence_status.startswith("unknown_")
        )
        if not self.retry_records and not self.unattributed_prior_failures and not has_ledger_notice:
            return None
        parts: list[str] = []
        if self.retry_records:
            count = len(self.retry_records)
            label = "1 method" if count == 1 else f"{count} methods"
            details = "; ".join(rec.short_notice() for rec in self.retry_records)
            parts.append(f"{label} passed on retry: {details}")
        if self.unattributed_prior_failures:
            u_details = "; ".join(
                str(
                    u.get("reason")
                    or f"shard {u.get('shard_index')} attempt {u.get('first_failed_attempt')} "
                    f"({u.get('conclusion') or 'unknown'}) without attributable Failed method"
                )
                for u in self.unattributed_prior_failures
            )
            parts.append(f"unattributed prior shard failure rerun(s): {u_details}")
        if self.recurrence_flagged:
            flagged_names = ", ".join(self.recurrence_flagged_methods) or ", ".join(self.retried_methods)
            prev = (
                f" ({self.recurrence_previous_candidate_sha[:12]} -> current)"
                if self.recurrence_previous_candidate_sha
                else ""
            )
            parts.append(
                f"FLAGGED 2 consecutive RC candidates [{flagged_names}]{prev}: "
                f"fix or explicitly bound with verification before 3rd candidate -> "
                f"{self.recurrence_escalate_to or 'ses3eqbd6mtfe'}"
            )
        elif self.recurrence_status and self.recurrence_status.startswith("unknown_"):
            reason = f": {self.recurrence_unknown_reason}" if self.recurrence_unknown_reason else ""
            parts.append(f"ledger recurrence {self.recurrence_status}{reason}")
        return "; ".join(parts)

    def summary_fragment(self, *, include_stall_retry: bool = True) -> str:
        base = (
            f"run {self.run_id} attempt {self.run_attempt}, workflow_sha {self.workflow_sha[:12]}, "
            f"{self.verdict_job}, rc_set_sha256={self.rc_set_sha256}"
        )
        if self.proof_mode == "ancestor":
            base = (
                f"{base}; proof_mode=ancestor, proof_sha={self.proof_sha[:12]}, "
                f"compared_files={self.compared_files_count}, "
                f"compared_commits={self.compared_commits_count}, "
                f"trigger_list_sha256={self.trigger_list_sha256[:12]}"
            )
        if include_stall_retry:
            mixed = self.mixed_attempt_notice()
            if mixed:
                base = f"{base}; {mixed}"
            notice = self.retry_notice()
            if notice:
                base = f"{base}; {notice}"
        if self.prior_non_green_runs:
            return f"{base}; earlier non-green RC runs on record: {', '.join(self.prior_non_green_runs)}"
        return base


def expected_rc_run_name(source_sha: str) -> str:
    return f"{RC_RUN_NAME_PREFIX}{_normalize_sha40(source_sha, label='source')}"


def expected_drill_run_name(source_sha: str) -> str:
    return f"{DRILL_RUN_NAME_PREFIX}{_normalize_sha40(source_sha, label='source')}"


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


def _paged_limited(
    api: Any,
    path: str,
    *,
    query: dict[str, str],
    max_items: int,
    page_size: int = 100,
) -> tuple[list[dict[str, Any]], bool]:
    """Paginate a GitHub Actions list endpoint up to ``max_items``.

    Returns ``(items, truncated)`` where ``truncated`` is True iff the server
    indicated additional items exist beyond ``max_items``.
    """
    items: list[dict[str, Any]] = []
    seen_ids: set[int] = set()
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
        for idx, item in enumerate(page_items):
            if not isinstance(item, dict):
                continue
            item_id = item.get("id")
            if isinstance(item_id, int) and not isinstance(item_id, bool):
                if item_id in seen_ids:
                    raise IosCandidateProofError("GitHub returned an invalid list response")
                seen_ids.add(item_id)
            items.append(item)
            if len(items) >= max_items:
                remaining_on_page = any(isinstance(other, dict) for other in page_items[idx + 1:])
                has_more = (
                    remaining_on_page
                    or (total is not None and total > len(items))
                    or (total is None and len(page_items) >= page_size)
                )
                return items, has_more
        if len(page_items) < page_size or (total is not None and len(items) >= total):
            if total is not None and len(items) != total:
                raise IosCandidateProofError("GitHub returned an invalid list response")
            return items, False
        page += 1


def _parse_utc_timestamp(value: Any, *, label: str) -> datetime:
    if not isinstance(value, str) or not value.strip():
        raise IosCandidateProofError(f"Missing or invalid UTC timestamp for {label}")
    raw = value.strip()
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError:
        raise IosCandidateProofError(f"Unparseable UTC timestamp for {label}: {value!r}") from None
    if parsed.tzinfo is None:
        raise IosCandidateProofError(f"Timezone-naive timestamp for {label}: {value!r}")
    return parsed.astimezone(timezone.utc)


def _fetch_file_blob(api: Any, *, path: str, sha: str) -> tuple[str, dict[str, Any]]:
    """Fetch a regular file via GitHub contents API and return ``(blob_sha, payload)``."""
    payload = api.get(f"contents/{path}", query={"ref": sha})
    if not isinstance(payload, dict) or payload.get("type") != "file":
        raise IosCandidateProofError(f"Invalid GitHub contents response for {path} at {sha}")
    blob_sha = _normalize_sha40(payload.get("sha"), label=f"{path} blob at {sha[:12]}")
    return blob_sha, payload


def _parse_ios_gate_toolchain_pins(workflow_text: str, *, sha: str) -> tuple[str, str, str]:
    """Extract pinned ``(DEVELOPER_DIR, Xcode version, iOS Simulator SDK)`` from ``ios-gate.yml``."""
    dev_matches = _WORKFLOW_DEVELOPER_DIR_RE.findall(workflow_text)
    xcode_matches = _WORKFLOW_XCODE_PIN_RE.findall(workflow_text)
    sdk_matches = _WORKFLOW_SDK_PIN_RE.findall(workflow_text)
    if len(set(dev_matches)) != 1 or len(set(xcode_matches)) != 1 or len(set(sdk_matches)) != 1:
        raise IosCandidateProofError(
            f"Could not uniquely parse pinned Xcode/SDK toolchain from {IOS_GATE_WORKFLOW_PATH} at {sha[:12]}"
        )
    return dev_matches[0], xcode_matches[0], sdk_matches[0]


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


def parse_rc_candidate_set(tsv_text: str) -> tuple[dict[str, str], str]:
    """Parse ``ios/ci/rc-candidate-set.tsv`` into ``(rc_entries, rc_set_sha256)``."""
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
    return rc_entries, hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def compute_rc_set_digest(tsv_text: str) -> tuple[int, str]:
    """Compute ``(rc_count, rc_set_sha256)`` from ``ios/ci/rc-candidate-set.tsv`` text."""
    rc_entries, digest = parse_rc_candidate_set(tsv_text)
    return len(rc_entries), digest


def expected_rc_set_details_from_github(api: Any, source_sha: str) -> tuple[frozenset[str], str]:
    """Fetch ``ios/ci/rc-candidate-set.tsv`` at exact ``source_sha`` and return ``(method_ids, sha256)``."""
    payload = api.get(f"contents/{RC_CANDIDATE_SET_PATH}", query={"ref": source_sha})
    tsv_text = _decode_github_file(payload, path=RC_CANDIDATE_SET_PATH, sha=source_sha)
    rc_entries, digest = parse_rc_candidate_set(tsv_text)
    return frozenset(rc_entries), digest


def expected_rc_set_from_github(api: Any, source_sha: str) -> tuple[int, str]:
    """Fetch ``ios/ci/rc-candidate-set.tsv`` at exact ``source_sha`` and compute its RC digest."""
    methods, digest = expected_rc_set_details_from_github(api, source_sha)
    return len(methods), digest


def _parse_json_unique(raw_bytes: bytes, *, label: str) -> dict[str, Any]:
    def unique_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for key, value in pairs:
            if key in result:
                raise IosCandidateProofError(f"Duplicate key in {label}: {key!r}")
            result[key] = value
        return result

    try:
        parsed = json.loads(raw_bytes.decode("utf-8"), object_pairs_hook=unique_pairs)
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise IosCandidateProofError(f"{label} is malformed JSON") from None
    if not isinstance(parsed, dict):
        raise IosCandidateProofError(f"{label} must be a JSON object")
    return parsed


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
    return _parse_json_unique(raw_json, label="iOS RC proof JSON")


def _is_cloned_from_previous_success(prev_job: dict[str, Any], curr_job: dict[str, Any]) -> bool:
    """Return True iff GitHub cloned ``prev_job`` (completed/success) into ``curr_job`` without re-executing.

    Verified against live GitHub Actions failed-jobs reruns: a cloned job gets a
    new ``id`` and ``created_at``, while preserving the exact prior green job's
    ``started_at``, ``completed_at``, ``runner_id``, and ``runner_name``. Any
    missing or differing field fails closed by classifying ``curr_job`` as a new
    execution (which then demands fresh evidence for the newer attempt).
    """
    if (
        prev_job.get("status") != "completed"
        or prev_job.get("conclusion") != "success"
        or curr_job.get("status") != "completed"
        or curr_job.get("conclusion") != "success"
    ):
        return False
    prev_start = prev_job.get("started_at")
    prev_end = prev_job.get("completed_at")
    curr_start = curr_job.get("started_at")
    curr_end = curr_job.get("completed_at")
    prev_runner_id = prev_job.get("runner_id")
    curr_runner_id = curr_job.get("runner_id")
    prev_runner_name = prev_job.get("runner_name")
    curr_runner_name = curr_job.get("runner_name")
    return (
        isinstance(prev_start, str)
        and bool(prev_start)
        and prev_start == curr_start
        and isinstance(prev_end, str)
        and bool(prev_end)
        and prev_end == curr_end
        and type(prev_runner_id) is int
        and prev_runner_id > 0
        and prev_runner_id == curr_runner_id
        and isinstance(prev_runner_name, str)
        and bool(prev_runner_name)
        and prev_runner_name == curr_runner_name
    )


def resolve_effective_job_attempts(
    api: Any,
    *,
    run_id: int,
    current_attempt: int,
    workflow_sha: str,
    expected_build_attempt: int | None = None,
    require_verdict_completed: bool = True,
    allow_verdict_in_progress: bool = False,
    verdict_job_name: str = RC_VERDICT_JOB,
) -> dict[str, Any]:
    """Server-side resolver for latest *actually executed* attempt of ``gate-build`` and ``gate-shard (0..3)``.

    Walks ``attempts/1/jobs`` through ``attempts/{current_attempt}/jobs`` in order:
    - Distinguishes GitHub-cloned prior green jobs from real new executions.
    - If a shard or ``gate-build`` actually re-executed in a newer attempt and is
      red, cancelled, timed out, queued, in progress, or skipped, FAILS CLOSED
      immediately — never falls back to an earlier green or picks "last green".
    - If ``gate-build`` re-executed in a newer attempt, refuses any shard whose
      producing attempt precedes ``effective_build_attempt``.
    - Records every earlier actually-executed attempt in ``prior_attempts`` so
      cross-attempt failure history is never erased.
    """
    workflow_sha = _normalize_sha40(workflow_sha, label="workflow_sha")
    if type(run_id) is not int or run_id < 1 or type(current_attempt) is not int or current_attempt < 1:
        raise IosCandidateProofError(f"Invalid run_id/current_attempt ({run_id!r}/{current_attempt!r})")

    required_jobs = (
        REQUIRED_RC_JOBS
        if verdict_job_name == RC_VERDICT_JOB
        else frozenset({RC_BUILD_JOB, *RC_SHARD_JOBS, verdict_job_name})
    )
    tracked = (RC_BUILD_JOB, *RC_SHARD_JOBS)
    latest: dict[str, dict[str, Any]] = {}
    prior_executions: dict[str, list[dict[str, Any]]] = {name: [] for name in tracked}
    current_attempt_jobs: dict[str, dict[str, Any]] = {}

    for attempt in range(1, current_attempt + 1):
        jobs = _paged(api, f"actions/runs/{run_id}/attempts/{attempt}/jobs", query={})
        seen_in_attempt: dict[str, dict[str, Any]] = {}
        for job in jobs:
            name = job.get("name")
            if not isinstance(name, str):
                continue
            conclusion = job.get("conclusion")
            if name in NIGHTLY_ONLY_JOBS and conclusion == "success":
                raise IosCandidateProofError(
                    f"ios-gate run {run_id} attempt {attempt} ran nightly job {name!r}; nightly is not RC proof"
                )
            if attempt == current_attempt and conclusion in BAD_JOB_CONCLUSIONS:
                raise IosCandidateProofError(
                    f"ios-gate run {run_id} attempt {attempt} job {name!r} concluded {conclusion!r}"
                )
            if name in required_jobs or name in {RC_ADJUDICATE_JOB, RC_RETRY_JOB}:
                job_run_id = job.get("run_id")
                if job_run_id is not None and job_run_id != run_id:
                    raise IosCandidateProofError(
                        f"ios-gate run {run_id} attempt {attempt} job {name!r} identity mismatch (run_id={job_run_id!r})"
                    )
                job_attempt = job.get("run_attempt")
                if job_attempt is not None and job_attempt != attempt:
                    raise IosCandidateProofError(
                        f"ios-gate run {run_id} attempt {attempt} job {name!r} identity mismatch (run_attempt={job_attempt!r})"
                    )
                job_sha = job.get("head_sha")
                if job_sha is not None and (not isinstance(job_sha, str) or job_sha.lower() != workflow_sha):
                    raise IosCandidateProofError(
                        f"ios-gate run {run_id} attempt {attempt} job {name!r} identity mismatch (head_sha={job_sha!r})"
                    )
                if name in seen_in_attempt:
                    raise IosCandidateProofError(
                        f"ios-gate run {run_id} attempt {attempt} has duplicate job {name!r}"
                    )
                seen_in_attempt[name] = job

        if attempt == current_attempt:
            current_attempt_jobs = seen_in_attempt
            for legacy_job in (RC_ADJUDICATE_JOB, RC_RETRY_JOB):
                if legacy_job in seen_in_attempt and seen_in_attempt[legacy_job].get("conclusion") != "skipped":
                    raise IosCandidateProofError(
                        f"ios-gate v2 run {run_id} attempt {attempt} unexpectedly executed legacy job {legacy_job!r}"
                    )

        for name in tracked:
            curr = seen_in_attempt.get(name)
            if curr is None:
                continue
            job_id = curr.get("id")
            if type(job_id) is not int or job_id < 1:
                raise IosCandidateProofError(
                    f"ios-gate run {run_id} attempt {attempt} job {name!r} missing valid numeric id"
                )
            prev = latest.get(name)
            if prev is not None and _is_cloned_from_previous_success(prev["job"], curr):
                latest[name] = {
                    **prev,
                    "cloned_from_attempt": prev["producing_attempt"],
                    "attempt_job_id": job_id,
                }
            else:
                if prev is not None:
                    prior_executions[name].append({
                        "attempt": prev["producing_attempt"],
                        "job_id": prev["producing_job_id"],
                        "status": prev["status"],
                        "conclusion": prev["conclusion"],
                    })
                latest[name] = {
                    "producing_attempt": attempt,
                    "producing_job_id": job_id,
                    "attempt_job_id": job_id,
                    "cloned_from_attempt": None,
                    "status": curr.get("status"),
                    "conclusion": curr.get("conclusion"),
                    "job": curr,
                }

    missing_current = sorted(required_jobs - set(current_attempt_jobs))
    if missing_current:
        raise IosCandidateProofError(
            f"ios-gate run {run_id} attempt {current_attempt} missing required jobs: {missing_current}"
        )

    build_state = latest.get(RC_BUILD_JOB)
    if (
        build_state is None
        or build_state["status"] != "completed"
        or build_state["conclusion"] != "success"
    ):
        raise IosCandidateProofError(
            f"ios-gate run {run_id} attempt {current_attempt} latest {RC_BUILD_JOB!r} is "
            f"{None if build_state is None else build_state['status']}/"
            f"{None if build_state is None else build_state['conclusion']}, expected completed/success"
        )
    effective_build_attempt = build_state["producing_attempt"]
    if expected_build_attempt is not None and effective_build_attempt != expected_build_attempt:
        raise IosCandidateProofError(
            f"ios-gate run {run_id} attempt {current_attempt} resolved build_attempt={effective_build_attempt} "
            f"!= expected {expected_build_attempt}"
        )

    shards_out: dict[int, dict[str, Any]] = {}
    for index in range(4):
        shard_name = f"gate-shard ({index})"
        st = latest.get(shard_name)
        if st is None or st["status"] != "completed" or st["conclusion"] != "success":
            raise IosCandidateProofError(
                f"ios-gate run {run_id} attempt {current_attempt} latest {shard_name!r} is "
                f"{None if st is None else st['status']}/{None if st is None else st['conclusion']} "
                "(refusing to fall back to any earlier green attempt)"
            )
        if st["producing_attempt"] < effective_build_attempt:
            raise IosCandidateProofError(
                f"ios-gate run {run_id} attempt {current_attempt} {shard_name!r} producing_attempt "
                f"{st['producing_attempt']} precedes build_attempt {effective_build_attempt}"
            )
        shards_out[index] = {
            "shard_index": index,
            "producing_attempt": st["producing_attempt"],
            "producing_job_id": st["producing_job_id"],
            "producing_completed_at": st["job"].get("completed_at"),
            "cloned_from_attempt": st["cloned_from_attempt"],
            "prior_attempts": list(prior_executions[shard_name]),
        }

    verdict_job = current_attempt_jobs[verdict_job_name]
    verdict_job_id = verdict_job.get("id")
    if type(verdict_job_id) is not int or verdict_job_id < 1:
        raise IosCandidateProofError(
            f"ios-gate run {run_id} attempt {current_attempt} job {verdict_job_name!r} missing valid numeric id"
        )
    v_status = verdict_job.get("status")
    v_conclusion = verdict_job.get("conclusion")
    if require_verdict_completed:
        if v_status != "completed" or v_conclusion != "success":
            raise IosCandidateProofError(
                f"ios-gate run {run_id} attempt {current_attempt} job {verdict_job_name!r} is "
                f"{v_status}/{v_conclusion}, expected completed/success"
            )
    elif allow_verdict_in_progress:
        if v_conclusion in BAD_JOB_CONCLUSIONS or v_status not in {"queued", "in_progress", "completed"}:
            raise IosCandidateProofError(
                f"ios-gate run {run_id} attempt {current_attempt} job {verdict_job_name!r} has invalid live state "
                f"{v_status}/{v_conclusion}"
            )
        if v_status == "completed" and v_conclusion != "success":
            raise IosCandidateProofError(
                f"ios-gate run {run_id} attempt {current_attempt} job {verdict_job_name!r} concluded {v_conclusion!r}"
            )

    return {
        "run_id": run_id,
        "current_attempt": current_attempt,
        "workflow_sha": workflow_sha,
        "build_attempt": effective_build_attempt,
        "build_job_id": build_state["producing_job_id"],
        "build_completed_at": build_state["job"].get("completed_at"),
        "build_cloned_from_attempt": build_state["cloned_from_attempt"],
        "build_prior_attempts": list(prior_executions[RC_BUILD_JOB]),
        "verdict_job_id": verdict_job_id,
        "verdict_completed_at": verdict_job.get("completed_at"),
        "shards": shards_out,
    }


def _is_wait_timeout_error(error: str) -> bool:
    if _WAIT_RAN_OUT_RE.search(error):
        return True
    match = _FIXTURE_WAIT_RE.search(error)
    return bool(match) and float(match.group("seconds")) >= 60.0


def _validate_stall_retry_payload(
    proof: dict[str, Any],
) -> IosStallRetryProof | None:
    flag = proof.get("passed_on_stall_retry")
    raw = proof.get("stall_retry")
    if flag is not None and type(flag) is not bool:
        raise IosCandidateProofError("iOS RC proof passed_on_stall_retry must be a boolean")
    if flag is True and raw is None:
        raise IosCandidateProofError("iOS RC proof claims passed_on_stall_retry without first-round and retry evidence")
    if flag is False and raw is not None:
        raise IosCandidateProofError("iOS RC proof carries stall_retry evidence while passed_on_stall_retry is false")
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise IosCandidateProofError("iOS RC proof stall_retry must be an object")
    if raw.get("status") != "passed_on_stall_retry":
        raise IosCandidateProofError(f"Unsupported stall_retry status: {raw.get('status')!r}")
    method = raw.get("method")
    display_name = raw.get("display_name")
    shard_index = raw.get("shard_index")
    target = raw.get("target")
    if (
        not isinstance(method, str)
        or not METHOD_ID_RE.fullmatch(method)
        or not isinstance(display_name, str)
        or not display_name
        or type(shard_index) is not int
        or shard_index not in {0, 1, 2, 3}
        or not isinstance(target, str)
        or not method.startswith(f"{target}/")
    ):
        raise IosCandidateProofError("iOS RC proof stall_retry has invalid method/target/shard identity")

    first_round = raw.get("first_round")
    retry = raw.get("retry")
    if not isinstance(first_round, dict) or not isinstance(retry, dict):
        raise IosCandidateProofError("iOS RC proof stall_retry must include structured first_round and retry receipts")

    fr_exit = first_round.get("exit")
    fr_outcome = first_round.get("outcome")
    fr_skipped = first_round.get("skipped_count")
    fr_report_sha = first_round.get("report_sha256")
    fr_log_sha = first_round.get("log_sha256")
    fr_timing_sha = first_round.get("timing_sha256")
    fr_timing_ev = first_round.get("timing_evidence")
    fr_error = first_round.get("first_error")
    fr_stalls = first_round.get("stalls")
    fr_lines = first_round.get("evidence_lines")
    fr_launches = first_round.get("launch_durations_s")
    if (
        type(fr_exit) is not int
        or fr_exit != 65
        or fr_outcome != "Failed"
        or type(fr_skipped) is not int
        or fr_skipped != 0
        or not isinstance(fr_report_sha, str)
        or not SHA64_RE.fullmatch(fr_report_sha)
        or not isinstance(fr_log_sha, str)
        or not SHA64_RE.fullmatch(fr_log_sha)
        or not isinstance(fr_timing_sha, str)
        or not SHA64_RE.fullmatch(fr_timing_sha)
        or not isinstance(fr_timing_ev, dict)
        or not isinstance(fr_error, str)
        or not _is_wait_timeout_error(fr_error)
        or not isinstance(fr_stalls, list)
        or not fr_stalls
        or any(not isinstance(s, str) or not s.strip() for s in fr_stalls)
        or not isinstance(fr_lines, list)
        or not fr_lines
        or any(not isinstance(line, str) or not line.strip() for line in fr_lines)
        or not isinstance(fr_launches, list)
        or not fr_launches
    ):
        raise IosCandidateProofError("iOS RC proof stall_retry first_round receipt is invalid or lacks wait-timeout/stall evidence")

    parsed_timing = stall_retry.CaseEventTiming.from_dict(method, fr_timing_ev)
    if (
        parsed_timing is None
        or not _is_wait_timeout_error(parsed_timing.first_failure_message)
        or not stall_retry._error_matches_failure_message(fr_error, parsed_timing.first_failure_message)
    ):
        raise IosCandidateProofError(
            "iOS RC proof stall_retry first_round lacks valid same-clock xcresult start/failure event timing"
        )

    launch_descriptions: list[str] = []
    for item in fr_launches:
        if not isinstance(item, dict):
            raise IosCandidateProofError("iOS RC proof launch_durations_s entry must be an object")
        proc = item.get("process")
        secs = item.get("seconds")
        timing = item.get("timing")
        line = item.get("line")
        if (
            proc not in {"GPU", "WebContent"}
            or not isinstance(secs, (int, float))
            or isinstance(secs, bool)
            or float(secs) < 20.0
            or timing not in {"before_error", "after_error"}
            or not isinstance(line, str)
            or not line.strip()
        ):
            raise IosCandidateProofError("iOS RC proof launch_durations_s entry is invalid")
        delay = item.get("delay_after_failure_s")
        raw_line = stall_retry._ACTIONS_STAMP.sub("", line.strip())
        item_host = item.get("host")
        item_start = item.get("launch_start")
        item_end = item.get("launch_end")
        matching_records = [
            (rec_stamp, rec_host, rec_proc, rec_secs_str)
            for rec_stamp, rec_host, rec_proc, rec_secs_str in stall_retry.extract_oslog_launch_records(raw_line)
            if rec_proc == proc
            and rec_host == item_host
            and abs(float(rec_secs_str) - float(secs)) <= 1e-5
            and stall_retry.format_timestamp_utc(rec_stamp) == item_end
        ]
        if len(matching_records) != 1:
            raise IosCandidateProofError(
                "iOS RC proof launch_durations_s entry does not match a complete OSLog launch record on raw line"
            )
        line_stamp, line_host, _rec_proc, rec_secs_str = matching_records[0]
        if parsed_timing.host_process is not None and line_host != parsed_timing.host_process:
            raise IosCandidateProofError(
                "iOS RC proof launch_durations_s host does not match xcresult test host process"
            )
        ok, expected_start_iso, expected_end_iso, delay_dec = stall_retry.verify_launch_window(
            process=proc,
            duration_str=rec_secs_str,
            launch_end=line_stamp,
            test_start=parsed_timing.test_start,
            first_failure_time=parsed_timing.first_failure_time,
        )
        if not ok:
            raise IosCandidateProofError(
                "iOS RC proof launch_durations_s fails the exact 4-condition stall timing conjunction"
            )
        if item_start != expected_start_iso or item_end != expected_end_iso:
            raise IosCandidateProofError(
                "iOS RC proof launch_durations_s launch_start/launch_end does not match raw OSLog line"
            )
        if timing == "before_error":
            if delay_dec > Decimal("0") or delay is not None:
                raise IosCandidateProofError(
                    "iOS RC proof before_error launch cannot have launch_end after first_failure_time"
                )
        else:
            if (
                delay_dec <= Decimal("0")
                or delay_dec > Decimal("60")
                or not isinstance(delay, (int, float))
                or isinstance(delay, bool)
                or abs(float(delay) - float(delay_dec)) > 1e-5
            ):
                raise IosCandidateProofError(
                    "iOS RC proof after_error launch delay_after_failure_s invalid or out of (0, 60]s bound"
                )
        if delay is not None:
            launch_descriptions.append(f"{proc} {float(secs):.1f}s ({timing}, +{float(delay):.1f}s)")
        else:
            launch_descriptions.append(f"{proc} {float(secs):.1f}s ({timing})")

    r_method = retry.get("method")
    r_exit = retry.get("exit")
    r_outcome = retry.get("outcome")
    r_skipped = retry.get("skipped_count")
    r_report_sha = retry.get("report_sha256")
    r_log_sha = retry.get("log_sha256")
    r_plan_sha = retry.get("retry_plan_sha256")
    if (
        r_method != method
        or type(r_exit) is not int
        or r_exit != 0
        or r_outcome != "Passed"
        or type(r_skipped) is not int
        or r_skipped != 0
        or not isinstance(r_report_sha, str)
        or not SHA64_RE.fullmatch(r_report_sha)
        or not isinstance(r_log_sha, str)
        or not SHA64_RE.fullmatch(r_log_sha)
        or not isinstance(r_plan_sha, str)
        or not SHA64_RE.fullmatch(r_plan_sha)
        or r_report_sha == fr_report_sha
    ):
        raise IosCandidateProofError("iOS RC proof stall_retry isolated retry receipt is invalid")

    ledger_entry = proof.get("stall_ledger_entry")
    recurrence_status = None
    flagged = False
    escalate_to = None
    previous_candidate_sha = None
    unknown_reason = None
    if isinstance(ledger_entry, dict):
        if isinstance(ledger_entry.get("recurrence_status"), str):
            recurrence_status = ledger_entry["recurrence_status"]
        if type(ledger_entry.get("flagged")) is bool:
            flagged = ledger_entry["flagged"]
        if isinstance(ledger_entry.get("escalate_to"), str):
            escalate_to = ledger_entry["escalate_to"]
        if isinstance(ledger_entry.get("previous_candidate_sha"), str):
            previous_candidate_sha = ledger_entry["previous_candidate_sha"].lower()
        if isinstance(ledger_entry.get("unknown_reason"), str):
            unknown_reason = ledger_entry["unknown_reason"]

    return IosStallRetryProof(
        method=method,
        display_name=display_name,
        shard_index=shard_index,
        target=target,
        first_round_exit=fr_exit,
        first_round_outcome=fr_outcome,
        first_round_report_sha256=fr_report_sha,
        first_round_log_sha256=fr_log_sha,
        first_error=fr_error,
        stalls=tuple(fr_stalls),
        evidence_lines=tuple(fr_lines),
        launch_durations=tuple(launch_descriptions),
        retry_exit=r_exit,
        retry_outcome=r_outcome,
        retry_report_sha256=r_report_sha,
        retry_log_sha256=r_log_sha,
        retry_plan_sha256=r_plan_sha,
        recurrence_status=recurrence_status,
        flagged=flagged,
        escalate_to=escalate_to,
        previous_candidate_sha=previous_candidate_sha,
        unknown_reason=unknown_reason,
    )


def _verify_retry_evidence_zip(
    raw_zip: bytes,
    *,
    verified: IosCandidateProof,
) -> None:
    """Independently verify raw isolated retry evidence zip against v1 ``candidate-proof.json``."""
    sr = verified.stall_retry
    assert sr is not None
    if not raw_zip or len(raw_zip) > MAX_RETRY_EVIDENCE_ZIP_BYTES:
        raise IosCandidateProofError("iOS RC stall-retry evidence archive is empty or exceeds size bound")
    try:
        with zipfile.ZipFile(io.BytesIO(raw_zip)) as archive:
            names = set(archive.namelist())
            if names != {"retry-receipt.json", "retry.json", "retry.log"}:
                raise IosCandidateProofError(f"Unexpected stall-retry evidence archive members: {sorted(names)!r}")
            for member in names:
                if archive.getinfo(member).file_size > MAX_RETRY_EVIDENCE_ZIP_BYTES:
                    raise IosCandidateProofError(f"Stall-retry evidence member {member!r} exceeds size bound")
            receipt_bytes = archive.read("retry-receipt.json")
            report_bytes = archive.read("retry.json")
            log_bytes = archive.read("retry.log")
    except zipfile.BadZipFile:
        raise IosCandidateProofError("iOS RC stall-retry evidence artifact is not a valid zip archive") from None

    if hashlib.sha256(report_bytes).hexdigest() != sr.retry_report_sha256:
        raise IosCandidateProofError("Stall-retry evidence retry.json digest does not match candidate-proof.json")
    if hashlib.sha256(log_bytes).hexdigest() != sr.retry_log_sha256:
        raise IosCandidateProofError("Stall-retry evidence retry.log digest does not match candidate-proof.json")
    receipt = _parse_json_unique(receipt_bytes, label="stall-retry retry-receipt.json")
    report = _parse_json_unique(report_bytes, label="stall-retry retry.json")

    ident = receipt.get("identity")
    if (
        not isinstance(ident, dict)
        or ident.get("source_sha") != verified.source_sha
        or ident.get("workflow_sha") != verified.workflow_sha
        or ident.get("run") != str(verified.run_id)
        or ident.get("attempt") != str(verified.run_attempt)
        or ident.get("mode") != "rc"
        or receipt.get("plan") != verified.plan_sha
        or receipt.get("products") != verified.products_sha
        or receipt.get("products_id") != verified.products_id
        or receipt.get("retry_plan_sha") != sr.retry_plan_sha256
        or receipt.get("shard_index") != sr.shard_index
        or receipt.get("target") != sr.target
        or receipt.get("method") != sr.method
        or type(receipt.get("exit")) is not int
        or receipt.get("exit") != 0
        or receipt.get("report") != sr.retry_report_sha256
        or receipt.get("log") != sr.retry_log_sha256
    ):
        raise IosCandidateProofError("Stall-retry retry-receipt.json identity or digests mismatch")

    cases = _extract_xcresult_cases(report, expected_target=sr.target, allow_failed=False)
    if cases != {sr.method: "Passed"}:
        raise IosCandidateProofError(f"Stall-retry retry.json final outcomes do not match exact retried method Passed: {cases!r}")


def _extract_xcresult_cases(
    report: dict[str, Any],
    *,
    expected_target: str,
    allow_failed: bool,
) -> dict[str, str]:
    """Walk raw xcresult JSON tree; reject skips, flaky, expected failures, repetitions, duplicates, wrong bundles."""
    test_nodes = report.get("testNodes")
    if not isinstance(test_nodes, list):
        raise IosCandidateProofError(f"{expected_target}: xcresult JSON missing testNodes")
    cases: dict[str, list[Any]] = {}

    def visit(node: Any, bundle: str | None = None) -> None:
        if not isinstance(node, dict):
            return
        kind = node.get("nodeType")
        if kind in ("Unit test bundle", "UI test bundle"):
            bundle = node.get("name")
        result = node.get("result")
        if result in {"Skipped", "Expected Failure", "Flaky"}:
            raise IosCandidateProofError(
                f"{expected_target}: contains non-passing node: {node.get('name')} ({result})"
            )
        if kind == "Repetition":
            raise IosCandidateProofError(
                f"{expected_target}: XCTest Repetition node not allowed ({node.get('name')})"
            )
        if result == "Failed" and not allow_failed:
            raise IosCandidateProofError(
                f"{expected_target}: failed XCTest node where pass is required: {node.get('name')}"
            )
        if kind == "Test Case":
            if bundle != expected_target:
                raise IosCandidateProofError(
                    f"{expected_target}: unexpected XCTest bundle {bundle!r}"
                )
            node_id = str(node.get("nodeIdentifier", "")).removesuffix("()")
            full_id = f"{bundle}/{node_id}"
            cases.setdefault(full_id, []).append(result)
        for child in node.get("children", []):
            visit(child, bundle)

    for top in test_nodes:
        visit(top)
    if not cases:
        raise IosCandidateProofError(f"{expected_target}: xcresult JSON contains zero test cases")
    out: dict[str, str] = {}
    for method, results in cases.items():
        if len(results) != 1 or results[0] not in ({"Passed", "Failed"} if allow_failed else {"Passed"}):
            raise IosCandidateProofError(f"{expected_target}: invalid test case results for {method}: {results!r}")
        out[method] = str(results[0])
    return out


def _validate_clean_first_pass_log(log_text: str, *, target: str, expected_failed: set[str]) -> None:
    """Reject crashes, restarts, independent driver/xcodebuild errors, and unattributed failures."""
    current: tuple[str, str, str] | None = None
    failed_ids: set[str] = set()
    erred_ids: set[str] = set()
    ended = False
    driver_ended = False
    prev_raw: str | None = None
    for line in log_text.splitlines():
        raw = stall_retry._ACTIONS_STAMP.sub("", line)
        prev, prev_raw = prev_raw, raw
        record = raw.strip()
        if stall_retry._RESTARTED in line:
            raise IosCandidateProofError(f"{target}: first-pass log shows process crash/restart")
        error_of = stall_retry._ERROR_OF.search(line)
        if error_of:
            err_tuple = (error_of["target"], error_of["cls"], error_of["method"])
            if current is None or err_tuple != current:
                raise IosCandidateProofError(f"{target}: first-pass XCTest error outside its own method")
            erred_ids.add(f"{err_tuple[0]}/{err_tuple[1]}/{err_tuple[2]}")
        if (
            stall_retry._DRIVER_ERROR.match(record)
            and not stall_retry._is_split_process_assertion_continuation(prev, raw)
        ) or (not error_of and stall_retry._FILE_ERROR.search(record)):
            raise IosCandidateProofError(f"{target}: independent xcodebuild/driver error in first-pass log: {record}")
        if stall_retry._SELECTED_END.fullmatch(record):
            if ended or not failed_ids or current is not None:
                raise IosCandidateProofError(f"{target}: unexpected selected suite completion in first-pass log")
            ended = True
            continue
        if record == stall_retry._EXECUTE_FAILED:
            if not ended or driver_ended:
                raise IosCandidateProofError(f"{target}: unexpected xcodebuild completion in first-pass log")
            driver_ended = True
            continue
        case = stall_retry._CASE.search(line)
        if case:
            if ended:
                raise IosCandidateProofError(f"{target}: test activity after selected suite ended")
            full_id = f"{case['target']}/{case['cls']}/{case['method']}"
            if case["event"] == "started":
                current = (case["target"], case["cls"], case["method"])
            elif case["event"] == "failed":
                if current != (case["target"], case["cls"], case["method"]) or case["target"] != target:
                    raise IosCandidateProofError(f"{target}: {full_id} failed outside its own lines")
                failed_ids.add(full_id)
                current = None
            else:
                current = None
    if not ended or not driver_ended:
        raise IosCandidateProofError(f"{target}: first-pass xcodebuild log did not complete cleanly")
    if erred_ids - failed_ids:
        raise IosCandidateProofError(f"{target}: first-pass XCTest error without matching failed line")
    if failed_ids != expected_failed:
        raise IosCandidateProofError(
            f"{target}: first-pass log failed methods {sorted(failed_ids)} != xcresult failed {sorted(expected_failed)}"
        )


def _validate_clean_retry_log(log_text: str, *, target: str) -> None:
    prev_raw: str | None = None
    for line in log_text.splitlines():
        raw = stall_retry._ACTIONS_STAMP.sub("", line)
        prev, prev_raw = prev_raw, raw
        record = raw.strip()
        if stall_retry._RESTARTED in line:
            raise IosCandidateProofError(f"{target}: retry log shows process crash/restart")
        if (
            stall_retry._DRIVER_ERROR.match(record)
            and not stall_retry._is_split_process_assertion_continuation(prev, raw)
        ):
            raise IosCandidateProofError(f"{target}: independent xcodebuild/driver error in retry log: {record}")


def _verify_v2_shard_evidence_zip(
    raw_zip: bytes,
    *,
    repository: str,
    run_id: int,
    workflow_sha: str,
    source_sha: str,
    event: str,
    build_attempt: int,
    plan_sha: str,
    products_sha: str,
    products_id: str,
    shard_index: int,
    producing_attempt: int,
    claimed_methods: list[str],
) -> tuple[set[str], list[IosMethodRetryRecord], dict[str, Any] | None]:
    """Independently verify one v2 shard evidence zip (receipt, raw xcresult JSONs, logs, timings, 1x retries)."""
    if not raw_zip or len(raw_zip) > MAX_SHARD_EVIDENCE_ZIP_BYTES:
        raise IosCandidateProofError(
            f"Shard {shard_index} evidence archive is empty or exceeds size bound"
        )
    members: dict[str, bytes] = {}
    try:
        with zipfile.ZipFile(io.BytesIO(raw_zip)) as archive:
            names = archive.namelist()
            if len(names) != len(set(names)):
                raise IosCandidateProofError(f"Shard {shard_index} evidence zip has duplicate members")
            total_uncompressed = 0
            for name in names:
                info = archive.getinfo(name)
                if info.is_dir() or "/" in name or "\\" in name:
                    raise IosCandidateProofError(f"Shard {shard_index} evidence zip has unexpected member path {name!r}")
                total_uncompressed += info.file_size
                if info.file_size > MAX_SHARD_EVIDENCE_ZIP_BYTES or total_uncompressed > MAX_SHARD_EVIDENCE_ZIP_BYTES * 2:
                    raise IosCandidateProofError(f"Shard {shard_index} evidence zip member {name!r} exceeds size bound")
                members[name] = archive.read(name)
    except zipfile.BadZipFile:
        raise IosCandidateProofError(f"Shard {shard_index} evidence artifact is not a valid zip archive") from None

    if "receipt.json" not in members:
        raise IosCandidateProofError(f"Shard {shard_index} evidence zip missing receipt.json")
    receipt = _parse_json_unique(members["receipt.json"], label=f"shard {shard_index} receipt.json")
    ident = receipt.get("identity")
    if (
        not isinstance(ident, dict)
        or receipt.get("index") != shard_index
        or ident.get("repository") != repository
        or ident.get("workflow_path") != IOS_GATE_WORKFLOW_PATH
        or ident.get("workflow_ref") != MASTER_REF
        or str(ident.get("workflow_sha", "")).lower() != workflow_sha
        or str(ident.get("source_sha", "")).lower() != source_sha
        or ident.get("run") != str(run_id)
        or ident.get("attempt") != str(producing_attempt)
        or ident.get("event") != event
        or ident.get("mode") != "rc"
        or receipt.get("build_attempt") != str(build_attempt)
        or receipt.get("plan") != plan_sha
        or receipt.get("products") != products_sha
        or receipt.get("products_id") != products_id
    ):
        raise IosCandidateProofError(f"Shard {shard_index} receipt.json identity/build/plan/products mismatch")

    executions = receipt.get("executions")
    if not isinstance(executions, dict) or not executions:
        raise IosCandidateProofError(f"Shard {shard_index} receipt.json missing executions")

    expected_by_target: dict[str, set[str]] = {}
    for m in claimed_methods:
        if not isinstance(m, str) or not METHOD_ID_RE.fullmatch(m):
            raise IosCandidateProofError(f"Shard {shard_index}: invalid claimed method {m!r}")
        target = m.split("/", 1)[0]
        expected_by_target.setdefault(target, set()).add(m)
    if set(executions) != set(expected_by_target):
        raise IosCandidateProofError(
            f"Shard {shard_index}: receipt targets {sorted(executions)} != proof targets {sorted(expected_by_target)}"
        )

    expected_files = {"receipt.json", *(f"{t}.json" for t in executions)}
    for target, exe in executions.items():
        if not isinstance(exe, dict):
            raise IosCandidateProofError(f"Shard {shard_index} {target}: malformed execution entry")
        if exe.get("exit") == 65:
            expected_files.add(f"{target}.log")
            expected_files.add(f"{target}-timing.json")
            retries = exe.get("retries")
            if not isinstance(retries, list) or not retries:
                raise IosCandidateProofError(f"Shard {shard_index} {target}: exit 65 without verified in-shard retries")
            for idx, r_entry in enumerate(retries):
                if not isinstance(r_entry, dict):
                    raise IosCandidateProofError(f"Shard {shard_index} {target}: malformed retry entry")
                expected_files.add(f"{target}-retry-{idx}.json")
                expected_files.add(f"{target}-retry-{idx}.log")
    if set(members) != expected_files:
        raise IosCandidateProofError(
            f"Shard {shard_index}: evidence zip files {sorted(members)} != expected {sorted(expected_files)}"
        )

    passed_methods: set[str] = set()
    retry_records: list[IosMethodRetryRecord] = []
    for target, target_expected in expected_by_target.items():
        exe = executions[target]
        code = exe.get("exit")
        if type(code) is not int:
            raise IosCandidateProofError(f"Shard {shard_index} {target}: invalid xcodebuild exit {code!r}")
        report_bytes = members[f"{target}.json"]
        report_sha = hashlib.sha256(report_bytes).hexdigest()
        if exe.get("report") != report_sha:
            raise IosCandidateProofError(f"Shard {shard_index} {target}: report digest mismatch")
        report = _parse_json_unique(report_bytes, label=f"shard {shard_index} {target}.json")
        if code == 0:
            if any(k in exe for k in ("log", "timing", "retries")):
                raise IosCandidateProofError(f"Shard {shard_index} {target}: unexpected retry/log fields on exit 0")
            cases = _extract_xcresult_cases(report, expected_target=target, allow_failed=False)
            if set(cases) != target_expected:
                raise IosCandidateProofError(
                    f"Shard {shard_index} {target}: xcresult methods do not match proof shard method set"
                )
            passed_methods.update(cases)
            continue

        if code != 65:
            raise IosCandidateProofError(f"Shard {shard_index} {target}: unsupported xcodebuild exit {code}")
        log_bytes = members[f"{target}.log"]
        timing_bytes = members[f"{target}-timing.json"]
        if exe.get("log") != hashlib.sha256(log_bytes).hexdigest():
            raise IosCandidateProofError(f"Shard {shard_index} {target}: first-pass log digest mismatch")
        if exe.get("timing") != hashlib.sha256(timing_bytes).hexdigest():
            raise IosCandidateProofError(f"Shard {shard_index} {target}: first-pass timing digest mismatch")
        cases = _extract_xcresult_cases(report, expected_target=target, allow_failed=True)
        if set(cases) != target_expected:
            raise IosCandidateProofError(
                f"Shard {shard_index} {target}: first-pass xcresult methods do not match shard method set"
            )
        failed_methods = sorted(m for m, state in cases.items() if state == "Failed")
        if not failed_methods:
            raise IosCandidateProofError(f"Shard {shard_index} {target}: exit 65 with zero Failed methods")
        _validate_clean_first_pass_log(
            log_bytes.decode("utf-8", errors="replace"),
            target=target,
            expected_failed=set(failed_methods),
        )
        timing_doc = _parse_json_unique(timing_bytes, label=f"shard {shard_index} {target}-timing.json")
        case_timings = stall_retry.parse_timing_payload(timing_doc, expected_target=target)
        retries = exe.get("retries")
        if not isinstance(retries, list) or len(retries) != len(failed_methods):
            raise IosCandidateProofError(
                f"Shard {shard_index} {target}: retry count {len(retries) if isinstance(retries, list) else None} "
                f"!= failed method count {len(failed_methods)}"
            )
        seen_retry_digests: set[str] = {report_sha}
        for r_idx, (method, r_entry) in enumerate(zip(failed_methods, retries)):
            timing = case_timings.get(method)
            if timing is None or not timing.first_failure_message.strip():
                raise IosCandidateProofError(
                    f"Shard {shard_index} {target}: missing first_failure_message timing for {method}"
                )
            r_report_name = f"{target}-retry-{r_idx}.json"
            r_log_name = f"{target}-retry-{r_idx}.log"
            if (
                r_entry.get("method") != method
                or type(r_entry.get("exit")) is not int
                or r_entry.get("exit") != 0
                or r_entry.get("report_file") != r_report_name
                or r_entry.get("log_file") != r_log_name
            ):
                raise IosCandidateProofError(f"Shard {shard_index} {target}: invalid retry entry for {method}")
            r_report_bytes = members[r_report_name]
            r_log_bytes = members[r_log_name]
            r_report_sha = hashlib.sha256(r_report_bytes).hexdigest()
            r_log_sha = hashlib.sha256(r_log_bytes).hexdigest()
            if r_entry.get("report") != r_report_sha or r_entry.get("log") != r_log_sha:
                raise IosCandidateProofError(f"Shard {shard_index} {target}: retry artifact digest mismatch for {method}")
            if r_report_sha in seen_retry_digests:
                raise IosCandidateProofError(f"Shard {shard_index} {target}: duplicate retry report digest for {method}")
            seen_retry_digests.add(r_report_sha)
            r_report = _parse_json_unique(r_report_bytes, label=f"shard {shard_index} {r_report_name}")
            r_cases = _extract_xcresult_cases(r_report, expected_target=target, allow_failed=False)
            if r_cases != {method: "Passed"}:
                raise IosCandidateProofError(
                    f"Shard {shard_index} {target}: isolated retry for {method} produced {r_cases!r}"
                )
            _validate_clean_retry_log(r_log_bytes.decode("utf-8", errors="replace"), target=target)
            retry_records.append(
                IosMethodRetryRecord(
                    kind="in_shard_retry",
                    method=method,
                    shard_index=shard_index,
                    shard_attempt=producing_attempt,
                    target=target,
                    first_failure_reason=timing.first_failure_message,
                    first_pass_report_sha256=report_sha,
                    retry_report_sha256=r_report_sha,
                )
            )
        passed_methods.update(target_expected)

    raw_toolchain = receipt.get("toolchain")
    toolchain_doc = raw_toolchain if isinstance(raw_toolchain, dict) else None
    return passed_methods, retry_records, toolchain_doc


def _verify_attempt_jobs(
    jobs: list[dict[str, Any]],
    *,
    run_id: int,
    run_attempt: int,
    workflow_sha: str,
    has_stall_retry: bool = False,
) -> int:
    """Verify exact-attempt jobs for historical schema v1 (``#4817``) proofs."""
    counts: dict[str, int] = {}
    verdict_job_id = 0
    retry_job_conclusions: list[str | None] = []
    adjudicate_count = 0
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
        if name in REQUIRED_RC_JOBS or name in {RC_ADJUDICATE_JOB, RC_RETRY_JOB}:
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
            if name == RC_ADJUDICATE_JOB:
                adjudicate_count += 1
                if status != "completed" or conclusion != "success":
                    raise IosCandidateProofError(
                        f"ios-gate run {run_id} attempt {run_attempt} job {name!r} is {status}/{conclusion}, expected completed/success"
                    )
                continue
            if name == RC_RETRY_JOB:
                retry_job_conclusions.append(conclusion if status == "completed" else f"{status}/{conclusion}")
                continue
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
    if adjudicate_count > 1:
        raise IosCandidateProofError(f"ios-gate run {run_id} attempt {run_attempt} duplicate {RC_ADJUDICATE_JOB!r} job")
    if has_stall_retry:
        if adjudicate_count != 1:
            raise IosCandidateProofError(
                f"ios-gate run {run_id} attempt {run_attempt} stall-retry proof requires unique {RC_ADJUDICATE_JOB!r} job"
            )
        if retry_job_conclusions != ["success"]:
            raise IosCandidateProofError(
                f"ios-gate run {run_id} attempt {run_attempt} stall-retry proof requires unique completed/success "
                f"{RC_RETRY_JOB!r} job, got {retry_job_conclusions!r}"
            )
    else:
        if any(c != "skipped" for c in retry_job_conclusions):
            raise IosCandidateProofError(
                f"ios-gate run {run_id} attempt {run_attempt} ran {RC_RETRY_JOB!r} ({retry_job_conclusions!r}) "
                "without declaring stall_retry evidence in candidate-proof.json"
            )
    return verdict_job_id


def _validate_common_proof_fields(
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
) -> tuple[str, str, str, str, int, int, int]:
    if proof.get("publishable_rc_proof") is False:
        raise IosCandidateProofError("Diagnostic/non-publishable iOS gate proof cannot certify an RC candidate")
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
    skipped = proof.get("skipped_count", 0)
    if (
        type(rc_count) is not int
        or type(assigned) is not int
        or type(passed) is not int
        or type(skipped) is not int
        or skipped != 0
        or rc_count != expected_rc_count
        or rc_count < MIN_RC_CANDIDATE_COUNT
        or assigned < rc_count
        or passed != assigned
    ):
        raise IosCandidateProofError(
            f"iOS RC proof method counts invalid (rc={rc_count!r}, expected_rc={expected_rc_count}, "
            f"assigned={assigned!r}, passed={passed!r}, skipped={skipped!r})"
        )
    return plan_sha, products_sha, products_id, rc_set_sha256, rc_count, assigned, passed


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
    """Validate schema v1 (historical ``#4817``) or schema v2 structural fields."""
    schema_version = proof.get("schema_version")
    if schema_version not in (1, 2):
        raise IosCandidateProofError(f"Unsupported iOS RC proof schema_version: {schema_version!r}")
    plan_sha, products_sha, products_id, rc_set_sha256, rc_count, assigned, passed = _validate_common_proof_fields(
        proof,
        repository=repository,
        run_id=run_id,
        run_attempt=run_attempt,
        workflow_sha=workflow_sha,
        event=event,
        source_sha=source_sha,
        expected_rc_count=expected_rc_count,
        expected_rc_set_sha256=expected_rc_set_sha256,
    )
    if schema_version == 1:
        stall_retry_obj = _validate_stall_retry_payload(proof)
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
            stall_retry=stall_retry_obj,
            schema_version=1,
            retried_methods=(stall_retry_obj.method,) if stall_retry_obj is not None else (),
        )

    # Schema v2 structural validation (cryptographic shard zip & multi-attempt job verification follow).
    if proof.get("publishable_rc_proof") is not True:
        raise IosCandidateProofError("Schema v2 RC proof must explicitly set publishable_rc_proof=true")
    raw_build_attempt = proof.get("build_attempt")
    if not isinstance(raw_build_attempt, str) or not POS_INT_RE.fullmatch(raw_build_attempt):
        raise IosCandidateProofError(f"Schema v2 RC proof missing valid build_attempt: {raw_build_attempt!r}")
    build_attempt = int(raw_build_attempt)
    if build_attempt > run_attempt:
        raise IosCandidateProofError(
            f"Schema v2 RC proof build_attempt {build_attempt} exceeds run_attempt {run_attempt}"
        )
    if type(proof.get("build_job_id")) is not int or proof["build_job_id"] < 1:
        raise IosCandidateProofError("Schema v2 RC proof missing valid build_job_id")
    raw_prov = proof.get("shard_provenance")
    if not isinstance(raw_prov, list) or len(raw_prov) != 4:
        raise IosCandidateProofError("Schema v2 RC proof must list exact shard_provenance for shards 0..3")
    prov_items: list[IosShardProvenance] = []
    for expected_idx, item in enumerate(raw_prov):
        if not isinstance(item, dict):
            raise IosCandidateProofError(f"Schema v2 shard_provenance[{expected_idx}] must be an object")
        s_idx = item.get("shard_index")
        p_att = item.get("producing_attempt")
        p_job = item.get("producing_job_id")
        ev_id = item.get("evidence_artifact_id")
        methods = item.get("methods")
        outcomes = item.get("outcomes")
        cloned_from = item.get("cloned_from_attempt")
        prior_attempts = item.get("prior_attempts")
        if (
            s_idx != expected_idx
            or type(p_att) is not int
            or not (build_attempt <= p_att <= run_attempt)
            or type(p_job) is not int
            or p_job < 1
            or type(ev_id) is not int
            or ev_id < 1
            or not isinstance(methods, list)
            or not methods
            or not isinstance(outcomes, dict)
            or set(outcomes) != set(methods)
            or any(v != "Passed" for v in outcomes.values())
            or (cloned_from is not None and (type(cloned_from) is not int or cloned_from != p_att))
            or not isinstance(prior_attempts, list)
        ):
            raise IosCandidateProofError(f"Schema v2 shard_provenance[{expected_idx}] is invalid")
        prov_items.append(
            IosShardProvenance(
                shard_index=s_idx,
                producing_attempt=p_att,
                producing_job_id=p_job,
                evidence_artifact_id=ev_id,
                method_count=len(methods),
                cloned_from_attempt=cloned_from,
                prior_attempts=tuple(prior_attempts),
            )
        )

    raw_retry_records = proof.get("retry_records")
    raw_retried_methods = proof.get("retried_methods")
    if not isinstance(raw_retry_records, list) or not isinstance(raw_retried_methods, list):
        raise IosCandidateProofError("Schema v2 RC proof must include retry_records and retried_methods lists")
    if any(not isinstance(m, str) or not METHOD_ID_RE.fullmatch(m) for m in raw_retried_methods):
        raise IosCandidateProofError("Schema v2 RC proof has invalid retried_methods entries")
    parsed_records: list[IosMethodRetryRecord] = []
    for rec in raw_retry_records:
        if not isinstance(rec, dict):
            raise IosCandidateProofError("Schema v2 retry_records entry must be an object")
        kind = rec.get("kind")
        method = rec.get("method")
        s_idx = rec.get("shard_index")
        s_att = rec.get("shard_attempt")
        target = rec.get("target")
        if (
            kind not in {"in_shard_retry", "shard_rerun"}
            or not isinstance(method, str)
            or not METHOD_ID_RE.fullmatch(method)
            or type(s_idx) is not int
            or s_idx not in {0, 1, 2, 3}
            or not isinstance(target, str)
            or not method.startswith(f"{target}/")
        ):
            raise IosCandidateProofError("Schema v2 retry_records entry has invalid identity")
        if kind == "in_shard_retry":
            if not isinstance(s_att, str) or not POS_INT_RE.fullmatch(s_att):
                raise IosCandidateProofError("Schema v2 in_shard_retry missing shard_attempt")
            fp = rec.get("first_pass")
            rt = rec.get("retry")
            if (
                not isinstance(fp, dict)
                or not isinstance(rt, dict)
                or not isinstance(fp.get("first_failure_reason"), str)
                or not fp["first_failure_reason"].strip()
                or not isinstance(fp.get("report_sha256"), str)
                or not SHA64_RE.fullmatch(fp["report_sha256"])
                or not isinstance(rt.get("report_sha256"), str)
                or not SHA64_RE.fullmatch(rt["report_sha256"])
                or rt["report_sha256"] == fp["report_sha256"]
            ):
                raise IosCandidateProofError(f"Schema v2 in_shard_retry for {method} lacks valid first_pass/retry receipts")
            parsed_records.append(
                IosMethodRetryRecord(
                    kind="in_shard_retry",
                    method=method,
                    shard_index=s_idx,
                    shard_attempt=int(s_att),
                    target=target,
                    first_failure_reason=fp["first_failure_reason"],
                    first_pass_report_sha256=fp["report_sha256"],
                    retry_report_sha256=rt["report_sha256"],
                )
            )
        else:
            first_att = rec.get("first_failed_attempt")
            recov_att = rec.get("recovered_attempt")
            reason = rec.get("first_failure_reason")
            if (
                type(first_att) is not int
                or type(recov_att) is not int
                or not (1 <= first_att < recov_att <= run_attempt)
                or not isinstance(reason, str)
                or not reason.strip()
            ):
                raise IosCandidateProofError(f"Schema v2 shard_rerun record for {method} is invalid")
            parsed_records.append(
                IosMethodRetryRecord(
                    kind="shard_rerun",
                    method=method,
                    shard_index=s_idx,
                    shard_attempt=recov_att,
                    target=target,
                    first_failure_reason=reason,
                    first_failed_attempt=first_att,
                )
            )

    expected_retried_set = sorted({r.method for r in parsed_records})
    if sorted(set(raw_retried_methods)) != expected_retried_set:
        raise IosCandidateProofError(
            f"Schema v2 retried_methods {raw_retried_methods!r} != retry_records methods {expected_retried_set!r}"
        )

    raw_unattributed = proof.get("unattributed_prior_failures", [])
    if not isinstance(raw_unattributed, list) or any(not isinstance(u, dict) for u in raw_unattributed):
        raise IosCandidateProofError("Schema v2 unattributed_prior_failures must be a list of objects")
    for u in raw_unattributed:
        if (
            u.get("kind") != "shard_rerun_unattributed"
            or type(u.get("shard_index")) is not int
            or u["shard_index"] not in {0, 1, 2, 3}
            or type(u.get("first_failed_attempt")) is not int
            or type(u.get("recovered_attempt")) is not int
            or not (1 <= u["first_failed_attempt"] < u["recovered_attempt"] <= run_attempt)
            or not isinstance(u.get("reason"), str)
            or not u["reason"].strip()
        ):
            raise IosCandidateProofError(f"Schema v2 unattributed_prior_failures entry is invalid: {u!r}")

    ledger_entry = proof.get("stall_ledger_entry")
    rec_status = None
    rec_flagged = False
    rec_flagged_methods: tuple[str, ...] = ()
    rec_escalate = None
    rec_prev_sha = None
    rec_unknown = None
    if isinstance(ledger_entry, dict):
        if isinstance(ledger_entry.get("recurrence_status"), str):
            rec_status = ledger_entry["recurrence_status"]
        if type(ledger_entry.get("flagged")) is bool:
            rec_flagged = ledger_entry["flagged"]
        raw_fm = ledger_entry.get("flagged_methods")
        if isinstance(raw_fm, list) and all(isinstance(x, str) for x in raw_fm):
            rec_flagged_methods = tuple(raw_fm)
        elif isinstance(ledger_entry.get("flagged_method"), str):
            rec_flagged_methods = (ledger_entry["flagged_method"],)
        if isinstance(ledger_entry.get("escalate_to"), str):
            rec_escalate = ledger_entry["escalate_to"]
        if isinstance(ledger_entry.get("previous_candidate_sha"), str):
            rec_prev_sha = ledger_entry["previous_candidate_sha"].lower()
        if isinstance(ledger_entry.get("unknown_reason"), str):
            rec_unknown = ledger_entry["unknown_reason"]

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
        schema_version=2,
        build_attempt=build_attempt,
        shard_provenance=tuple(prov_items),
        retry_records=tuple(parsed_records),
        retried_methods=tuple(expected_retried_set),
        unattributed_prior_failures=tuple(raw_unattributed),
        recurrence_status=rec_status,
        recurrence_flagged=rec_flagged,
        recurrence_flagged_methods=rec_flagged_methods,
        recurrence_escalate_to=rec_escalate,
        recurrence_previous_candidate_sha=rec_prev_sha,
        recurrence_unknown_reason=rec_unknown,
    )


def extract_prior_failed_methods_from_zip(raw_zip: bytes, *, strict: bool = False) -> list[dict[str, str]]:
    """Parse failed methods recorded in a prior attempt's shard evidence zip.

    When ``strict=True`` (used during producer/consumer verification of a listed
    non-expired prior shard artifact), raises ``IosCandidateProofError`` if the
    zip is empty, oversized, corrupt, or contains malformed JSON instead of
    silently returning an empty list.
    """
    if not raw_zip or len(raw_zip) > MAX_SHARD_EVIDENCE_ZIP_BYTES:
        if strict:
            raise IosCandidateProofError("Prior shard evidence archive is empty or exceeds size bound")
        return []
    members: dict[str, bytes] = {}
    try:
        with zipfile.ZipFile(io.BytesIO(raw_zip)) as archive:
            total = 0
            for name in archive.namelist():
                info = archive.getinfo(name)
                if info.is_dir() or "/" in name or "\\" in name:
                    if strict:
                        raise IosCandidateProofError(f"Prior shard evidence archive has invalid member {name!r}")
                    continue
                total += info.file_size
                if info.file_size > MAX_SHARD_EVIDENCE_ZIP_BYTES or total > MAX_SHARD_EVIDENCE_ZIP_BYTES * 2:
                    if strict:
                        raise IosCandidateProofError(f"Prior shard evidence member {name!r} exceeds size bound")
                    return []
                members[name] = archive.read(name)
    except zipfile.BadZipFile:
        if strict:
            raise IosCandidateProofError("Prior shard evidence artifact is not a valid zip archive") from None
        return []

    found: dict[str, str] = {}
    for target in ("AvibeTests", "AvibeSheetFixtureTests"):
        report_bytes = members.get(f"{target}.json")
        if not report_bytes:
            continue
        try:
            report = json.loads(report_bytes.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            if strict:
                raise IosCandidateProofError(f"Prior shard evidence {target}.json is malformed JSON") from None
            continue
        if not isinstance(report, dict) or not isinstance(report.get("testNodes"), list):
            if strict:
                raise IosCandidateProofError(f"Prior shard evidence {target}.json missing testNodes")
            continue
        timing_map: dict[str, str] = {}
        timing_bytes = members.get(f"{target}-timing.json")
        if timing_bytes:
            try:
                timing_doc = json.loads(timing_bytes.decode("utf-8"))
                parsed_timings = stall_retry.parse_timing_payload(timing_doc, expected_target=target)
                for m, ev in parsed_timings.items():
                    if ev.first_failure_message.strip():
                        timing_map[m] = ev.first_failure_message
            except Exception:
                pass

        def visit(node: Any, bundle: str | None = None) -> None:
            if not isinstance(node, dict):
                return
            kind = node.get("nodeType")
            if kind in ("Unit test bundle", "UI test bundle"):
                bundle = node.get("name")
            if kind == "Test Case" and bundle == target and node.get("result") == "Failed":
                node_id = str(node.get("nodeIdentifier", "")).removesuffix("()")
                full_id = f"{bundle}/{node_id}"
                if METHOD_ID_RE.fullmatch(full_id):
                    found[full_id] = timing_map.get(
                        full_id,
                        f"failed in prior shard attempt ({target})",
                    )
            for child in node.get("children", []):
                visit(child, bundle)

        for top in report["testNodes"]:
            visit(top)

    return [{"method": m, "first_failure_reason": found[m]} for m in sorted(found)]


def _validate_shard_toolchains(
    shard_toolchains: list[dict[str, Any] | None],
    *,
    expected_toolchain: tuple[str, str, str] | None,
) -> str | None:
    """Validate shard ``receipt['toolchain']`` records; enforce exact match when ``expected_toolchain`` is set."""
    required_keys = ("arch", "developer", "xcode", "sdk", "sdk_build")
    if expected_toolchain is None:
        sdk_builds: set[str] = set()
        for tc in shard_toolchains:
            if isinstance(tc, dict) and isinstance(tc.get("sdk_build"), str) and tc["sdk_build"].strip():
                sdk_builds.add(tc["sdk_build"].strip())
            else:
                return None
        return next(iter(sdk_builds)) if len(sdk_builds) == 1 else None

    expected_developer, expected_xcode, expected_sdk = expected_toolchain
    normalized: list[dict[str, str]] = []
    for idx, tc in enumerate(shard_toolchains):
        if not isinstance(tc, dict):
            raise IosCandidateProofError(f"Shard {idx} receipt.json missing toolchain metadata")
        entry: dict[str, str] = {}
        for key in required_keys:
            val = tc.get(key)
            if not isinstance(val, str) or not val.strip():
                raise IosCandidateProofError(f"Shard {idx} receipt.json toolchain.{key} is missing or empty")
            entry[key] = val.strip()
        normalized.append(entry)
    first = normalized[0]
    for idx, entry in enumerate(normalized[1:], start=1):
        if entry != first:
            raise IosCandidateProofError(
                f"Shard {idx} toolchain {entry!r} does not match shard 0 toolchain {first!r}"
            )
    if first["developer"] != expected_developer:
        raise IosCandidateProofError(
            f"Ancestor proof toolchain developer {first['developer']!r} != workflow DEVELOPER_DIR {expected_developer!r}"
        )
    xcode_lines = [line.strip() for line in first["xcode"].splitlines() if line.strip()]
    if not xcode_lines or xcode_lines[0] != expected_xcode:
        raise IosCandidateProofError(
            f"Ancestor proof toolchain xcode {first['xcode']!r} != workflow pin {expected_xcode!r}"
        )
    if first["sdk"] != expected_sdk:
        raise IosCandidateProofError(
            f"Ancestor proof toolchain sdk {first['sdk']!r} != workflow pin {expected_sdk!r}"
        )
    return first["sdk_build"]


def _verify_v2_run_end_to_end(
    api: Any,
    *,
    proof_payload: dict[str, Any],
    verified: IosCandidateProof,
    artifacts: list[dict[str, Any]],
    repository: str,
    run_id: int,
    attempt: int,
    workflow_sha: str,
    event: str,
    source_sha: str,
    expected_rc_methods: frozenset[str],
    expected_toolchain: tuple[str, str, str] | None = None,
    verdict_max_age: tuple[datetime, int] | None = None,
) -> tuple[int, str | None]:
    """Independently re-verify v2 multi-attempt jobs, build input artifact ID, and all 4 shard evidence zips."""
    assert verified.build_attempt is not None
    resolved = resolve_effective_job_attempts(
        api,
        run_id=run_id,
        current_attempt=attempt,
        workflow_sha=workflow_sha,
        expected_build_attempt=verified.build_attempt,
        require_verdict_completed=True,
    )
    if proof_payload.get("build_job_id") != resolved["build_job_id"]:
        raise IosCandidateProofError(
            f"Schema v2 build_job_id {proof_payload.get('build_job_id')!r} != server-verified {resolved['build_job_id']}"
        )
    if verdict_max_age is not None:
        now_utc, max_age_days = verdict_max_age
        max_age_delta = timedelta(days=max_age_days)
        freshness_checks = [
            ("verdict completed_at", resolved.get("verdict_completed_at")),
            ("gate-build completed_at", resolved.get("build_completed_at")),
            *(
                (f"gate-shard ({idx}) completed_at", resolved["shards"][idx].get("producing_completed_at"))
                for idx in range(4)
            ),
        ]
        for label, raw_ts in freshness_checks:
            completed_at = _parse_utc_timestamp(raw_ts, label=f"ios-gate run {run_id} {label}")
            if now_utc - completed_at > max_age_delta:
                raise IosCandidateProofError(
                    f"Ancestor proof {label} {completed_at.isoformat()} exceeds "
                    f"{max_age_days}-day freshness window"
                )

    # Verify ios-gate-input-<build_attempt> whenever it is still listed on GitHub (3-day retention).
    # After 3 days GitHub drops expired build-input binaries from the artifact list; the 90-day shard
    # receipts verified below still independently bind build_attempt, plan_sha, products_sha, and products_id.
    input_art_name = f"{RC_INPUT_ARTIFACT_PREFIX}{verified.build_attempt}"
    input_arts = [a for a in artifacts if a.get("name") == input_art_name]
    if input_arts:
        if len(input_arts) != 1 or str(input_arts[0].get("id")) != verified.products_id:
            raise IosCandidateProofError(
                f"Schema v2 {input_art_name} artifact identity does not match proof products_id={verified.products_id}"
            )

    # Reject any run carrying a drill proof artifact alongside an RC proof artifact.
    if any(str(a.get("name", "")).startswith(RC_DRILL_PROOF_ARTIFACT_PREFIX) for a in artifacts):
        raise IosCandidateProofError("Run carries non-publishable drill proof artifact")

    # Independently verify all 4 shard provenance records and download + re-verify all 4 shard evidence zips.
    all_passed_methods: set[str] = set()
    observed_in_shard_retries: list[IosMethodRetryRecord] = []
    observed_prior_failed_methods: set[str] = set()
    expected_unattributed_keys: set[tuple[int, int, int]] = set()
    shard_toolchains: list[dict[str, Any] | None] = []
    raw_prov_list = proof_payload["shard_provenance"]
    for idx in range(4):
        raw_prov = raw_prov_list[idx]
        srv = resolved["shards"][idx]
        if (
            raw_prov["producing_attempt"] != srv["producing_attempt"]
            or raw_prov["producing_job_id"] != srv["producing_job_id"]
            or raw_prov.get("cloned_from_attempt") != srv["cloned_from_attempt"]
        ):
            raise IosCandidateProofError(
                f"Shard {idx} provenance mismatch against server-verified attempt history"
            )
        expected_prior_tuples = [
            (p["attempt"], p["job_id"], p["conclusion"]) for p in srv["prior_attempts"]
        ]
        claimed_priors = raw_prov.get("prior_attempts", [])
        claimed_prior_tuples = [
            (p.get("attempt"), p.get("job_id"), p.get("conclusion"))
            for p in claimed_priors
            if isinstance(p, dict)
        ]
        if claimed_prior_tuples != expected_prior_tuples:
            raise IosCandidateProofError(
                f"Shard {idx} prior_attempts history {claimed_prior_tuples!r} != server-verified {expected_prior_tuples!r}"
            )
        # Strictly re-verify every prior attempt's evidence availability, failed methods, and unattributed failures.
        for prior, claimed_prior in zip(srv["prior_attempts"], claimed_priors):
            prior_att = prior["attempt"]
            prior_conclusion = prior.get("conclusion")
            prior_ev_name = f"{RC_EVIDENCE_ARTIFACT_PREFIX}{prior_att}-{idx}"
            prior_arts = [
                a for a in artifacts
                if a.get("name") == prior_ev_name and not a.get("expired", False) and type(a.get("id")) is int
            ]
            if len(prior_arts) > 1:
                raise IosCandidateProofError(f"Shard {idx} prior attempt {prior_att} has ambiguous {prior_ev_name}")
            if len(prior_arts) == 1:
                try:
                    prior_zip = api.get_bytes(f"actions/artifacts/{prior_arts[0]['id']}/zip")
                except Exception as exc:
                    raise IosCandidateProofError(
                        f"Shard {idx} prior attempt {prior_att} {prior_ev_name} could not be downloaded: {exc}"
                    ) from None
                extracted_failed = extract_prior_failed_methods_from_zip(prior_zip, strict=True)
                if claimed_prior.get("evidence_available") is not True:
                    raise IosCandidateProofError(
                        f"Shard {idx} prior attempt {prior_att} claims evidence_available!=true despite live {prior_ev_name}"
                    )
                claimed_failed_names = sorted(
                    fm["method"]
                    for fm in claimed_prior.get("failed_methods", [])
                    if isinstance(fm, dict) and isinstance(fm.get("method"), str)
                )
                extracted_failed_names = [fm["method"] for fm in extracted_failed]
                if claimed_failed_names != extracted_failed_names:
                    raise IosCandidateProofError(
                        f"Shard {idx} prior attempt {prior_att} failed_methods {claimed_failed_names!r} "
                        f"!= independently extracted {extracted_failed_names!r}"
                    )
                for m in extracted_failed_names:
                    observed_prior_failed_methods.add(m)
            else:
                extracted_failed = []
                if claimed_prior.get("evidence_available") is not False or claimed_prior.get("failed_methods"):
                    raise IosCandidateProofError(
                        f"Shard {idx} prior attempt {prior_att} claims prior evidence not present on server"
                    )
            if prior_conclusion not in {"success", "skipped"} and not extracted_failed:
                expected_unattributed_keys.add((idx, prior_att, srv["producing_attempt"]))

        ev_name = f"{RC_EVIDENCE_ARTIFACT_PREFIX}{srv['producing_attempt']}-{idx}"
        ev_arts = [
            a for a in artifacts
            if a.get("name") == ev_name and not a.get("expired", False)
        ]
        if len(ev_arts) != 1 or ev_arts[0].get("id") != raw_prov["evidence_artifact_id"]:
            raise IosCandidateProofError(
                f"Shard {idx} evidence artifact {ev_name} missing, expired, or ID mismatch"
            )
        ev_zip = api.get_bytes(f"actions/artifacts/{ev_arts[0]['id']}/zip")
        shard_methods, shard_retries, shard_toolchain = _verify_v2_shard_evidence_zip(
            ev_zip,
            repository=repository,
            run_id=run_id,
            workflow_sha=workflow_sha,
            source_sha=source_sha,
            event=event,
            build_attempt=verified.build_attempt,
            plan_sha=verified.plan_sha,
            products_sha=verified.products_sha,
            products_id=verified.products_id,
            shard_index=idx,
            producing_attempt=srv["producing_attempt"],
            claimed_methods=raw_prov["methods"],
        )
        if all_passed_methods & shard_methods:
            raise IosCandidateProofError(f"Shard {idx}: duplicate method across shards")
        all_passed_methods.update(shard_methods)
        observed_in_shard_retries.extend(shard_retries)
        shard_toolchains.append(shard_toolchain)

    toolchain_sdk_build = _validate_shard_toolchains(
        shard_toolchains,
        expected_toolchain=expected_toolchain,
    )

    if len(all_passed_methods) != verified.assigned_count:
        raise IosCandidateProofError(
            f"Verified shard methods count {len(all_passed_methods)} != proof assigned_count {verified.assigned_count}"
        )
    missing_rc = expected_rc_methods - all_passed_methods
    if missing_rc:
        raise IosCandidateProofError(
            f"Verified shard methods omit {len(missing_rc)} required RC candidate methods "
            f"(first: {sorted(missing_rc)[0]})"
        )

    # Every in-shard retry observed in the raw shard evidence zips MUST be declared faithfully in candidate-proof.json.
    claimed_in_shard = [
        (r.shard_index, r.shard_attempt, r.method, r.first_pass_report_sha256, r.retry_report_sha256)
        for r in verified.retry_records
        if r.kind == "in_shard_retry"
    ]
    observed_in_shard = [
        (r.shard_index, r.shard_attempt, r.method, r.first_pass_report_sha256, r.retry_report_sha256)
        for r in observed_in_shard_retries
    ]
    if sorted(claimed_in_shard) != sorted(observed_in_shard):
        raise IosCandidateProofError(
            "Schema v2 candidate-proof.json retry_records do not match raw shard evidence zips"
        )
    missing_prior_history = observed_prior_failed_methods - set(verified.retried_methods)
    if missing_prior_history:
        raise IosCandidateProofError(
            f"Schema v2 candidate-proof.json erased prior-attempt failed method(s): {sorted(missing_prior_history)}"
        )
    claimed_unattributed_keys = {
        (u["shard_index"], u["first_failed_attempt"], u["recovered_attempt"])
        for u in verified.unattributed_prior_failures
    }
    if claimed_unattributed_keys != expected_unattributed_keys:
        raise IosCandidateProofError(
            f"Schema v2 unattributed_prior_failures {sorted(claimed_unattributed_keys)!r} "
            f"!= server-verified {sorted(expected_unattributed_keys)!r}"
        )

    return resolved["verdict_job_id"], toolchain_sdk_build


def _extract_rc_run_sha(run: dict[str, Any], *, require_success: bool) -> str | None:
    """Return the canonical 40-hex candidate SHA for a trusted ``ios-gate rc <sha>`` run, or None."""
    run_id = run.get("id")
    attempt = run.get("run_attempt")
    event = run.get("event")
    if (
        type(run_id) is not int
        or run_id < 1
        or type(attempt) is not int
        or attempt < 1
        or event not in AUTHORIZED_RC_EVENTS
        or run.get("path") != IOS_GATE_WORKFLOW_PATH
        or run.get("head_branch") != MASTER_BRANCH
        or run.get("status") != "completed"
    ):
        return None
    conclusion = run.get("conclusion")
    if require_success:
        if conclusion != "success":
            return None
    elif conclusion == "success":
        return None
    title = run.get("display_title")
    if not isinstance(title, str):
        return None
    match = RC_RUN_TITLE_RE.fullmatch(title)
    if match is None:
        return None
    candidate_sha = match.group(1)
    if require_success and event == "push":
        head_sha = run.get("head_sha")
        if not isinstance(head_sha, str) or head_sha.lower() != candidate_sha:
            return None
    return candidate_sha


def _compare_ancestor_range(
    api: Any,
    *,
    proof_sha: str,
    source_sha: str,
) -> tuple[set[str], int, int] | None:
    """Inspect ``compare/{proof_sha}...{source_sha}``.

    Returns ``None`` if ``proof_sha`` is NOT a strict ancestor of ``source_sha``.
    Once ``proof_sha`` is proven to be a strict ancestor, enforces every truncation,
    pagination, commit-set, and A1 trigger-path gate fail-closed (raising
    ``IosCandidateProofError`` on any violation).
    """
    page1 = api.get(f"compare/{proof_sha}...{source_sha}", query={"per_page": 100, "page": 1})
    if not isinstance(page1, dict):
        raise IosCandidateProofError(
            f"GitHub returned invalid compare response for {proof_sha[:12]}...{source_sha[:12]}"
        )
    merge_base = page1.get("merge_base_commit")
    base_sha = (
        merge_base.get("sha").lower()
        if isinstance(merge_base, dict) and isinstance(merge_base.get("sha"), str)
        else ""
    )
    behind_by = page1.get("behind_by")
    if (
        page1.get("status") != "ahead"
        or type(behind_by) is not int
        or behind_by != 0
        or base_sha != proof_sha
    ):
        return None

    total_commits = page1.get("total_commits")
    if type(total_commits) is not int or total_commits < 1 or total_commits >= COMPARE_MAX_COMMITS:
        raise IosCandidateProofError(
            f"Ancestor proof refused: compare {proof_sha[:12]}..{source_sha[:12]} has "
            f"total_commits={total_commits!r} (required 1..{COMPARE_MAX_COMMITS - 1}; fail closed)"
        )
    files = page1.get("files")
    if not isinstance(files, list) or len(files) >= COMPARE_MAX_FILES:
        raise IosCandidateProofError(
            f"Ancestor proof refused: compare {proof_sha[:12]}..{source_sha[:12]} files list invalid or "
            f"truncated (count={len(files) if isinstance(files, list) else None}, limit < {COMPARE_MAX_FILES})"
        )
    commits_page = page1.get("commits")
    if not isinstance(commits_page, list):
        raise IosCandidateProofError(
            f"Ancestor proof refused: compare {proof_sha[:12]}..{source_sha[:12]} missing commits list"
        )
    all_commits: list[Any] = list(commits_page)
    page = 2
    while len(all_commits) < total_commits and len(commits_page) == 100 and page <= 3:
        next_page = api.get(f"compare/{proof_sha}...{source_sha}", query={"per_page": 100, "page": page})
        if not isinstance(next_page, dict) or not isinstance(next_page.get("commits"), list):
            raise IosCandidateProofError(
                f"Ancestor proof refused: compare {proof_sha[:12]}..{source_sha[:12]} page {page} invalid"
            )
        commits_page = next_page["commits"]
        if not commits_page:
            break
        all_commits.extend(commits_page)
        page += 1
    if len(all_commits) != total_commits:
        raise IosCandidateProofError(
            f"Ancestor proof refused: compare {proof_sha[:12]}..{source_sha[:12]} returned "
            f"{len(all_commits)} commits != total_commits {total_commits}"
        )
    intermediate_shas: set[str] = set()
    for commit in all_commits:
        if not isinstance(commit, dict):
            raise IosCandidateProofError("Ancestor proof refused: compare commit entry is not an object")
        c_sha = _normalize_sha40(commit.get("sha"), label="compare commit")
        if c_sha in intermediate_shas:
            raise IosCandidateProofError(
                f"Ancestor proof refused: compare {proof_sha[:12]}..{source_sha[:12]} returned duplicate commit {c_sha}"
            )
        intermediate_shas.add(c_sha)
    if source_sha not in intermediate_shas:
        raise IosCandidateProofError(
            f"Ancestor proof refused: compare {proof_sha[:12]}..{source_sha[:12]} commits omit source_sha {source_sha}"
        )

    for entry in files:
        if not isinstance(entry, dict):
            raise IosCandidateProofError("Ancestor proof refused: compare file entry is not an object")
        filename = _validate_repo_relative_posix_path(entry.get("filename"), label="compare filename")
        if _path_matches_trigger(filename):
            raise IosCandidateProofError(
                f"Ancestor proof refused: {proof_sha[:12]}..{source_sha[:12]} modifies iOS-gate input path {filename!r}"
            )
        prev_filename = entry.get("previous_filename")
        if entry.get("status") == "renamed":
            prev_validated = _validate_repo_relative_posix_path(
                prev_filename, label="compare renamed previous_filename"
            )
            if _path_matches_trigger(prev_validated):
                raise IosCandidateProofError(
                    f"Ancestor proof refused: {proof_sha[:12]}..{source_sha[:12]} renames iOS-gate input path {prev_validated!r}"
                )
        elif prev_filename is not None:
            prev_validated = _validate_repo_relative_posix_path(
                prev_filename, label="compare previous_filename"
            )
            if _path_matches_trigger(prev_validated):
                raise IosCandidateProofError(
                    f"Ancestor proof refused: {proof_sha[:12]}..{source_sha[:12]} previous path touches iOS-gate input {prev_validated!r}"
                )

    return intermediate_shas, len(files), total_commits


def _verify_exact_rc_runs(
    api: Any,
    *,
    runs: list[dict[str, Any]],
    repository: str,
    source_sha: str,
    wanted_run_name: str,
    expected_rc_methods: frozenset[str],
    expected_rc_set_sha256: str,
    prior_non_green: list[str],
) -> tuple[IosCandidateProof | None, list[str]]:
    """Verify exact-SHA ``ios-gate rc <source_sha>`` runs newest-first; return ``(proof, rejection_reasons)``."""
    expected_rc_count = len(expected_rc_methods)
    rejection_reasons: list[str] = []
    for run in runs:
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
            toolchain_sdk_build: str | None = None
            if verified.schema_version == 1:
                if any(str(a.get("name", "")).startswith(RC_DRILL_PROOF_ARTIFACT_PREFIX) for a in artifacts):
                    raise IosCandidateProofError("Run carries non-publishable drill proof artifact")
                retry_plan_name = f"{RC_STALL_RETRY_PLAN_PREFIX}{attempt}"
                retry_evidence_name = f"{RC_STALL_RETRY_EVIDENCE_PREFIX}{attempt}"
                retry_plan_arts = [
                    art for art in artifacts
                    if art.get("name") == retry_plan_name and not art.get("expired", False)
                ]
                retry_ev_arts = [
                    art for art in artifacts
                    if art.get("name") == retry_evidence_name and not art.get("expired", False)
                ]
                if verified.stall_retry is not None:
                    if len(retry_plan_arts) != 1 or len(retry_ev_arts) != 1 or type(retry_ev_arts[0].get("id")) is not int:
                        raise IosCandidateProofError(
                            f"Stall-retry proof requires exact-attempt {retry_plan_name} and {retry_evidence_name}"
                        )
                    retry_ev_zip = api.get_bytes(f"actions/artifacts/{retry_ev_arts[0]['id']}/zip")
                    _verify_retry_evidence_zip(retry_ev_zip, verified=verified)
                elif retry_ev_arts:
                    raise IosCandidateProofError(
                        f"Run carries {retry_evidence_name} without declaring stall_retry in candidate-proof.json"
                    )
                jobs = _paged(api, f"actions/runs/{run_id}/attempts/{attempt}/jobs", query={})
                if attempt > 1:
                    prev_jobs = _paged(api, f"actions/runs/{run_id}/attempts/{attempt - 1}/jobs", query={})
                    prev_by_name = {
                        j["name"]: j for j in prev_jobs if isinstance(j.get("name"), str)
                    }
                    for curr_job in jobs:
                        j_name = curr_job.get("name")
                        if j_name in REQUIRED_RC_JOBS and j_name in prev_by_name:
                            c_start = curr_job.get("started_at")
                            c_created = curr_job.get("created_at")
                            started_before_created = (
                                isinstance(c_start, str)
                                and isinstance(c_created, str)
                                and bool(c_start)
                                and bool(c_created)
                                and c_start < c_created
                            )
                            if _is_cloned_from_previous_success(prev_by_name[j_name], curr_job) or started_before_created:
                                raise IosCandidateProofError(
                                    f"Schema v1 proof cannot span cloned cross-attempt job {j_name!r} "
                                    f"(attempt {attempt} cloned from {attempt - 1}; schema v2 required)"
                                )
                verdict_job_id = _verify_attempt_jobs(
                    jobs,
                    run_id=run_id,
                    run_attempt=attempt,
                    workflow_sha=workflow_sha,
                    has_stall_retry=(verified.stall_retry is not None),
                )
            else:
                verdict_job_id, toolchain_sdk_build = _verify_v2_run_end_to_end(
                    api,
                    proof_payload=proof_payload,
                    verified=verified,
                    artifacts=artifacts,
                    repository=repository,
                    run_id=run_id,
                    attempt=attempt,
                    workflow_sha=workflow_sha,
                    event=str(event),
                    source_sha=source_sha,
                    expected_rc_methods=expected_rc_methods,
                )
            return (
                IosCandidateProof(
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
                    stall_retry=verified.stall_retry,
                    schema_version=verified.schema_version,
                    build_attempt=verified.build_attempt,
                    shard_provenance=verified.shard_provenance,
                    retry_records=verified.retry_records,
                    retried_methods=verified.retried_methods,
                    unattributed_prior_failures=verified.unattributed_prior_failures,
                    recurrence_status=verified.recurrence_status,
                    recurrence_flagged=verified.recurrence_flagged,
                    recurrence_flagged_methods=verified.recurrence_flagged_methods,
                    recurrence_escalate_to=verified.recurrence_escalate_to,
                    recurrence_previous_candidate_sha=verified.recurrence_previous_candidate_sha,
                    recurrence_unknown_reason=verified.recurrence_unknown_reason,
                    proof_sha=source_sha,
                    proof_mode="exact",
                    compared_files_count=0,
                    compared_commits_count=0,
                    trigger_list_sha256=trigger_list_sha256(),
                    toolchain_sdk_build=toolchain_sdk_build,
                ),
                rejection_reasons,
            )
        except Exception as exc:
            rejection_reasons.append(f"run {run_id} attempt {attempt}: {exc}")
            continue
    return None, rejection_reasons


def _prove_ios_ancestor(
    api: Any,
    *,
    repository: str,
    source_sha: str,
    workflow_runs_path: str,
    expected_rc_methods: frozenset[str],
    expected_rc_set_sha256: str,
    max_ancestor_age_days: int,
    now_utc: datetime,
) -> IosCandidateProof:
    """Phase 2 fail-closed ancestor proof: certify ``source_sha`` from the newest clean <=Nd green v2 RC ancestor."""
    expected_rc_count = len(expected_rc_methods)
    wanted_run_name = expected_rc_run_name(source_sha)

    # Step 1: Query green candidate runs separately (status=success) so cancelled runs cannot evict them.
    green_by_id: dict[int, dict[str, Any]] = {}
    for event in sorted(AUTHORIZED_RC_EVENTS):
        batch, _truncated = _paged_limited(
            api,
            workflow_runs_path,
            query={"event": event, "branch": MASTER_BRANCH, "status": "success"},
            max_items=MAX_RC_RUNS_SCANNED,
        )
        for run in batch:
            run_id = run.get("id")
            if type(run_id) is int and run_id >= 1:
                green_by_id[run_id] = run

    rediscovered_exact_by_id: dict[int, dict[str, Any]] = {}
    candidate_runs: list[tuple[str, dict[str, Any]]] = []
    seen_candidate_shas: set[str] = set()
    for run_id in sorted(green_by_id, reverse=True):
        run = green_by_id[run_id]
        cand_sha = _extract_rc_run_sha(run, require_success=True)
        if cand_sha is None:
            continue
        if cand_sha == source_sha:
            rediscovered_exact_by_id[run_id] = run
            continue
        if cand_sha in seen_candidate_shas or len(candidate_runs) >= MAX_ANCESTOR_CANDIDATES:
            continue
        seen_candidate_shas.add(cand_sha)
        candidate_runs.append((cand_sha, run))

    # Step 2: Query all completed RC runs using only documented GitHub REST 2022-11-28 parameters
    # (status=completed, no created filter so reruns of older runs are never hidden) up to
    # MAX_NEGATIVE_RUNS_SCANNED. Classify every conclusion != "success" locally (covering failure,
    # cancelled, timed_out, action_required, stale, startup_failure, neutral, skipped, or missing),
    # and also merge any exact-SHA green RC runs found beyond status=success's 200-run window.
    non_green_by_sha: dict[str, dict[int, dict[str, Any]]] = {}
    total_completed_scanned = 0
    for event in sorted(AUTHORIZED_RC_EVENTS):
        remaining = MAX_NEGATIVE_RUNS_SCANNED - total_completed_scanned
        batch, truncated = _paged_limited(
            api,
            workflow_runs_path,
            query={"event": event, "branch": MASTER_BRANCH, "status": "completed"},
            max_items=max(1, remaining),
            page_size=100,
        )
        total_completed_scanned += len(batch)
        if truncated or total_completed_scanned > MAX_NEGATIVE_RUNS_SCANNED:
            raise IosCandidateProofError(
                f"Ancestor proof refused: negative-evidence scan truncated at {MAX_NEGATIVE_RUNS_SCANNED} runs "
                f"(event={event}, status=completed)"
            )
        for run in batch:
            success_sha = _extract_rc_run_sha(run, require_success=True)
            if success_sha == source_sha:
                rediscovered_exact_by_id[run["id"]] = run
                continue
            run_sha = _extract_rc_run_sha(run, require_success=False)
            if run_sha is None:
                continue
            non_green_by_sha.setdefault(run_sha, {})[run["id"]] = run

    # Never silently discard an exact-SHA green run evicted past Phase 1's or status=success's window:
    # verify all rediscovered exact runs newest-first (returning proof_mode="exact" if valid) and
    # fail closed if they fail verification.
    rediscovered_exact_runs = [
        rediscovered_exact_by_id[rid] for rid in sorted(rediscovered_exact_by_id, reverse=True)
    ]
    if rediscovered_exact_runs:
        exact_prior_non_green = [
            f"run {rid} attempt {r.get('run_attempt', '?')} ({r.get('conclusion') or 'unknown'})"
            for rid, r in sorted(non_green_by_sha.get(source_sha, {}).items(), reverse=True)
        ]
        exact_proof, exact_rejections = _verify_exact_rc_runs(
            api,
            runs=rediscovered_exact_runs,
            repository=repository,
            source_sha=source_sha,
            wanted_run_name=wanted_run_name,
            expected_rc_methods=expected_rc_methods,
            expected_rc_set_sha256=expected_rc_set_sha256,
            prior_non_green=exact_prior_non_green,
        )
        if exact_proof is not None:
            return exact_proof
        detail = f" (rejected: {'; '.join(exact_rejections[:3])})" if exact_rejections else ""
        raise IosCandidateProofError(
            f"No passing trusted iOS RC candidate proof ({IOS_GATE_WORKFLOW_PATH} on {MASTER_BRANCH}, "
            f"run-name {wanted_run_name!r}, {RC_VERDICT_JOB}) found for exact source SHA {source_sha}{detail}; "
            "refusing ancestor fallback because exact-SHA RC run(s) failed verification."
        )

    if source_sha in non_green_by_sha:
        offending = ", ".join(
            f"run {rid} ({r.get('conclusion')})" for rid, r in sorted(non_green_by_sha[source_sha].items(), reverse=True)
        )
        raise IosCandidateProofError(
            f"No passing trusted iOS RC candidate proof for {source_sha}: "
            f"source_sha itself has non-green RC run(s) ({offending}); ancestor proof refused."
        )

    # Step 3: Select the NEWEST strict ancestor candidate on master within the freshness window.
    selected: tuple[str, dict[str, Any], set[str], int, int] | None = None
    skip_notes: list[str] = []
    for cand_sha, run in candidate_runs:
        run_id = run["id"]
        try:
            updated_at = _parse_utc_timestamp(run.get("updated_at"), label=f"ios-gate run {run_id} updated_at")
        except IosCandidateProofError as exc:
            skip_notes.append(f"run {run_id} ({cand_sha[:12]}): {exc}")
            continue
        if now_utc - updated_at > timedelta(days=max_ancestor_age_days):
            skip_notes.append(
                f"run {run_id} ({cand_sha[:12]}): expired (updated_at {updated_at.isoformat()} > {max_ancestor_age_days}d)"
            )
            continue
        compared = _compare_ancestor_range(api, proof_sha=cand_sha, source_sha=source_sha)
        if compared is None:
            continue
        intermediate_shas, compared_files_count, compared_commits_count = compared
        selected = (cand_sha, run, intermediate_shas, compared_files_count, compared_commits_count)
        break

    if selected is None:
        detail = f" (candidates checked: {'; '.join(skip_notes[:3])})" if skip_notes else ""
        raise IosCandidateProofError(
            f"No passing trusted iOS RC candidate proof ({IOS_GATE_WORKFLOW_PATH} on {MASTER_BRANCH}, "
            f"run-name {wanted_run_name!r}, {RC_VERDICT_JOB}) found for exact source SHA {source_sha}, "
            f"and no qualifying <={max_ancestor_age_days}d ancestor RC proof was found{detail}. "
            f"{IOS_OPTIONAL_PR_WORKFLOW_PATH} and non-iOS master backstops never certify iOS RC candidates."
        )

    # Step 4: Enforce Gates (c), (b), (a), and (d2) strictly on the selected newest true ancestor (never skip past it).
    proof_sha, run, intermediate_shas, compared_files_count, compared_commits_count = selected
    run_id = run["id"]
    attempt = run["run_attempt"]
    event = str(run["event"])

    # Gate (c): Zero non-green RC runs in (proof_sha, source_sha].
    offending_shas = sorted(intermediate_shas & set(non_green_by_sha))
    if offending_shas:
        details = "; ".join(
            f"{sha[:12]}: " + ", ".join(
                f"run {rid} ({r.get('conclusion')})" for rid, r in sorted(non_green_by_sha[sha].items(), reverse=True)
            )
            for sha in offending_shas
        )
        raise IosCandidateProofError(
            f"Ancestor proof refused: non-green iOS RC run(s) exist in ({proof_sha[:12]}, {source_sha[:12]}]: {details}"
        )

    workflow_sha = _normalize_sha40(run.get("head_sha"), label=f"ios-gate run {run_id} head_sha")
    _require_on_master(api, proof_sha, label=f"ancestor proof_sha (run {run_id})")
    _require_on_master(api, workflow_sha, label=f"ios-gate run {run_id} workflow_sha")

    # Gate (b): Workflow & dormant-feature manifest blob immutability.
    source_wf_blob, source_wf_payload = _fetch_file_blob(api, path=IOS_GATE_WORKFLOW_PATH, sha=source_sha)
    proof_wf_blob, _proof_wf_payload = _fetch_file_blob(api, path=IOS_GATE_WORKFLOW_PATH, sha=workflow_sha)
    if source_wf_blob != proof_wf_blob:
        raise IosCandidateProofError(
            f"Ancestor proof refused: {IOS_GATE_WORKFLOW_PATH} blob differs between source_sha {source_sha[:12]} "
            f"({source_wf_blob[:12]}) and proof workflow_sha {workflow_sha[:12]} ({proof_wf_blob[:12]})"
        )
    source_wf_text = _decode_github_file(source_wf_payload, path=IOS_GATE_WORKFLOW_PATH, sha=source_sha)
    expected_toolchain = _parse_ios_gate_toolchain_pins(source_wf_text, sha=source_sha)

    source_dormant_blob, _ = _fetch_file_blob(api, path=DORMANT_FEATURE_RC_PATH, sha=source_sha)
    proof_dormant_blob, _ = _fetch_file_blob(api, path=DORMANT_FEATURE_RC_PATH, sha=proof_sha)
    if source_dormant_blob != proof_dormant_blob:
        raise IosCandidateProofError(
            f"Ancestor proof refused: {DORMANT_FEATURE_RC_PATH} blob differs between source_sha {source_sha[:12]} "
            f"({source_dormant_blob[:12]}) and ancestor proof_sha {proof_sha[:12]} ({proof_dormant_blob[:12]})"
        )

    # Gate (a) & (d2): Full schema-v2 cryptographic proof verification on proof_sha against source_sha's RC set
    # plus pinned Xcode/SDK toolchain match and verdict/build/shard completion freshness.
    expected_artifact = f"{RC_PROOF_ARTIFACT_PREFIX}{attempt}"
    artifacts = _paged(api, f"actions/runs/{run_id}/artifacts", query={})
    matching = [
        art for art in artifacts
        if art.get("name") == expected_artifact and not art.get("expired", False)
    ]
    if len(matching) != 1 or type(matching[0].get("id")) is not int:
        raise IosCandidateProofError(
            f"Ancestor proof run {run_id} attempt {attempt} missing or ambiguous {expected_artifact}"
        )
    raw_zip = api.get_bytes(f"actions/artifacts/{matching[0]['id']}/zip")
    proof_payload = _parse_proof_zip(raw_zip)
    verified = _validate_proof_payload(
        proof_payload,
        repository=repository,
        run_id=run_id,
        run_attempt=attempt,
        workflow_sha=workflow_sha,
        event=event,
        source_sha=proof_sha,
        expected_rc_count=expected_rc_count,
        expected_rc_set_sha256=expected_rc_set_sha256,
    )
    if verified.schema_version != 2:
        raise IosCandidateProofError(
            f"Ancestor proof refused: run {run_id} uses schema_version={verified.schema_version}; "
            "schema_version=2 is strictly required for ancestor proofs"
        )
    verdict_job_id, toolchain_sdk_build = _verify_v2_run_end_to_end(
        api,
        proof_payload=proof_payload,
        verified=verified,
        artifacts=artifacts,
        repository=repository,
        run_id=run_id,
        attempt=attempt,
        workflow_sha=workflow_sha,
        event=event,
        source_sha=proof_sha,
        expected_rc_methods=expected_rc_methods,
        expected_toolchain=expected_toolchain,
        verdict_max_age=(now_utc, max_ancestor_age_days),
    )

    return IosCandidateProof(
        run_id=verified.run_id,
        run_attempt=verified.run_attempt,
        workflow_sha=verified.workflow_sha,
        source_sha=source_sha,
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
        prior_non_green_runs=(),
        stall_retry=verified.stall_retry,
        schema_version=verified.schema_version,
        build_attempt=verified.build_attempt,
        shard_provenance=verified.shard_provenance,
        retry_records=verified.retry_records,
        retried_methods=verified.retried_methods,
        unattributed_prior_failures=verified.unattributed_prior_failures,
        recurrence_status=verified.recurrence_status,
        recurrence_flagged=verified.recurrence_flagged,
        recurrence_flagged_methods=verified.recurrence_flagged_methods,
        recurrence_escalate_to=verified.recurrence_escalate_to,
        recurrence_previous_candidate_sha=verified.recurrence_previous_candidate_sha,
        recurrence_unknown_reason=verified.recurrence_unknown_reason,
        proof_sha=proof_sha,
        proof_mode="ancestor",
        compared_files_count=compared_files_count,
        compared_commits_count=compared_commits_count,
        trigger_list_sha256=trigger_list_sha256(),
        toolchain_sdk_build=toolchain_sdk_build,
    )


def prove_ios_candidate(
    api: Any,
    *,
    repository: str,
    source_sha: str,
    allow_ancestor: bool = True,
    max_ancestor_age_days: int = DEFAULT_MAX_ANCESTOR_AGE_DAYS,
    now_utc: datetime | None = None,
) -> IosCandidateProof:
    """Verify a passing trusted ``ios-gate.yml`` RC proof for ``source_sha``.

    Always tries an exact-SHA proof first (Phase 1). When ``allow_ancestor=True``
    and no exact-SHA RC run exists on ``source_sha``, falls back to the fail-closed
    Phase 2 ancestor resolver (requiring a <=``max_ancestor_age_days`` green schema-v2
    RC ancestor on ``master`` with zero A1 iOS-gate input path changes, zero non-green
    intermediate RC runs, identical workflow/dormant blobs, and matching pinned toolchain).
    """
    if type(max_ancestor_age_days) is not int or max_ancestor_age_days < 1:
        raise IosCandidateProofError(f"Invalid max_ancestor_age_days: {max_ancestor_age_days!r}")
    source_sha = _normalize_sha40(source_sha, label="source")
    _require_on_master(api, source_sha, label="candidate source_sha")
    expected_rc_methods, expected_rc_set_sha256 = expected_rc_set_details_from_github(api, source_sha)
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

    exact_proof, rejection_reasons = _verify_exact_rc_runs(
        api,
        runs=ordered,
        repository=repository,
        source_sha=source_sha,
        wanted_run_name=wanted_run_name,
        expected_rc_methods=expected_rc_methods,
        expected_rc_set_sha256=expected_rc_set_sha256,
        prior_non_green=prior_non_green,
    )
    if exact_proof is not None:
        return exact_proof

    if allow_ancestor and not rejection_reasons and not prior_non_green:
        effective_now = now_utc if now_utc is not None else datetime.now(timezone.utc)
        if effective_now.tzinfo is None:
            raise IosCandidateProofError("now_utc must be timezone-aware")
        return _prove_ios_ancestor(
            api,
            repository=repository,
            source_sha=source_sha,
            workflow_runs_path=workflow_runs_path,
            expected_rc_methods=expected_rc_methods,
            expected_rc_set_sha256=expected_rc_set_sha256,
            max_ancestor_age_days=max_ancestor_age_days,
            now_utc=effective_now.astimezone(timezone.utc),
        )

    non_green_detail = (
        f" (non-green RC runs on exact SHA: {', '.join(prior_non_green)})"
        if prior_non_green and not rejection_reasons
        else ""
    )
    detail = f" (rejected: {'; '.join(rejection_reasons[:3])})" if rejection_reasons else non_green_detail
    raise IosCandidateProofError(
        f"No passing trusted iOS RC candidate proof ({IOS_GATE_WORKFLOW_PATH} on {MASTER_BRANCH}, "
        f"run-name {wanted_run_name!r}, {RC_VERDICT_JOB}) found for exact source SHA {source_sha}{detail}. "
        f"{IOS_OPTIONAL_PR_WORKFLOW_PATH} and non-iOS master backstops never certify iOS RC candidates."
    )
