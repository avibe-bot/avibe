"""Lookup and verify trusted master-produced Cargo debug dependency artifacts."""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
import hashlib
import hmac
import json
import lzma
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
from urllib.parse import urlencode
import zipfile

AUTHORITATIVE_WORKFLOW_PATH = '.github/workflows/lint.yml'
REUSABLE_WORKFLOW_RELPATH = '.github/workflows/desktop-shell.yml'
MASTER_BRANCH = 'master'
MASTER_REF = 'refs/heads/master'
UPLOAD_STEP_NAME = 'Upload trusted desktop debug dependency artifact'
ARCHIVE_MEMBER_NAME = 'desktop-debug-deps.tar.xz'

PRODUCER_JOBS: dict[str, tuple[str, str]] = {
    'macOS-ARM64': ('desktop-shell / macos-26', 'macos-26'),
    'macOS-ARM64-xcode-27': ('desktop-shell / xcode-27', 'xcode-27'),
    'Windows-X64': ('desktop-shell / windows-latest', 'windows-latest'),
}
MATRIX_HOST_MAP: dict[str, tuple[str, str, str]] = {
    'macos-26': ('macOS', 'ARM64', 'macOS-ARM64'),
    'xcode-27': ('macOS', 'ARM64', 'macOS-ARM64-xcode-27'),
    'windows-latest': ('Windows', 'X64', 'Windows-X64'),
}
PEER_HOSTS: dict[str, str] = {
    'macOS-ARM64': 'Windows-X64',
    'Windows-X64': 'macOS-ARM64',
}

# Margin for two observed ~375 MB manifest writes. Not a global reservation.
CACHE_HOST_LIMIT = 550_000_000
CACHE_HEADROOM = 800_000_000
CACHE_REPO_LIMIT = 10_000_000_000
CACHE_LIST_PER_PAGE = 100
MAX_CACHE_INVENTORY_PAGES = 20
PREPACK_CONTINUE_EXIT_CODE = 10

ARTIFACT_RETENTION_DAYS = 2
FRESH_SECONDS = 86400
MIN_EXPIRY_MARGIN_SECONDS = 3600
CLOCK_SKEW_SECONDS = 60
STEP_TIMESTAMP_SKEW_SECONDS = 10
# Full macOS and Windows debug dependency closures (~1.0-1.4 GB uncompressed)
# compress via `.tar.xz` to ~130-170 MB; keep upload slightly under
# ARTIFACT_MAX_BYTES so actions/upload-artifact's ZIP_STORED wrapper never
# pushes an admitted upload past the download verification cap while enforcing
# a strict 10x tar-bomb expansion ceiling.
ARCHIVE_MAX_BYTES = 199_000_000
ARTIFACT_MAX_BYTES = 200_000_000
ARCHIVE_MAX_UNCOMPRESSED_BYTES = 2_000_000_000
ARCHIVE_MAX_STREAM_OVERHEAD_BYTES = 64_000_000
ARTIFACT_LIST_PER_PAGE = 100
MAX_RUN_CHECKS = 5
MAX_JOB_PAGES = 5
JOB_PAGE_SIZE = 30
API_TIMEOUT_SECONDS = 15

_REPO_RE = re.compile(r'^[A-Za-z0-9._-]+/[A-Za-z0-9._-]+$')
_SHA_RE = re.compile(r'^[0-9a-f]{40}$')
_DIGEST_RE = re.compile(r'^sha256:[0-9a-f]{64}$')
_RUN_ID_RE = re.compile(r'^[1-9][0-9]*$')


class ApiError(RuntimeError):
    """Raised when a GitHub API request fails, times out, or returns invalid data."""


@dataclass(frozen=True)
class SelectedArtifact:
    artifact_id: int
    run_id: int
    digest: str
    size_in_bytes: int
    age_seconds: int
    head_sha: str
    fresh: bool = True


@dataclass(frozen=True)
class LookupResult:
    status: str  # 'hit' | 'miss' | 'error'
    reason: str
    selected: SelectedArtifact | None
    api_calls: int
    checked_runs: int
    elapsed_ms: int


@dataclass(frozen=True)
class CacheBudgetDecision:
    archive_bytes: int
    own_bytes: int
    sibling_bytes: int
    used_bytes: int
    sibling_reserve: int
    headroom: int
    host_limit: int
    repo_limit: int
    reason: str

    @property
    def fits(self) -> bool:
        return self.reason == 'fits'


def parse_timestamp(raw: object) -> datetime | None:
    if not isinstance(raw, str) or not raw:
        return None
    text = raw[:-1] + '+00:00' if raw.endswith('Z') else raw
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        return None
    return dt.astimezone(timezone.utc)


def resolve_artifact_host(runner_os: str, runner_arch: str, matrix_os: str | None = None) -> str:
    if matrix_os:
        spec = MATRIX_HOST_MAP.get(matrix_os)
        if spec is None:
            raise ValueError(f'Unsupported matrix.os: {matrix_os!r}')
        expected_os, expected_arch, host = spec
        if (runner_os, runner_arch) != (expected_os, expected_arch):
            raise ValueError(
                f'Runner {runner_os}/{runner_arch} does not match matrix.os {matrix_os!r}'
            )
        return host
    host = f'{runner_os}-{runner_arch}'
    if host not in PRODUCER_JOBS:
        raise ValueError(f'Unsupported host: {host!r}')
    return host


def _is_master_push_env(env: Mapping[str, str] | None = None) -> bool:
    environ = os.environ if env is None else env
    return environ.get('GITHUB_EVENT_NAME') == 'push' and environ.get('GITHUB_REF') == MASTER_REF


def _is_artifact_reader_env(env: Mapping[str, str] | None = None) -> bool:
    environ = os.environ if env is None else env
    return _is_master_push_env(environ) or environ.get('GITHUB_EVENT_NAME') == 'pull_request'


def key_pattern_for_host(host: str) -> re.Pattern[str]:
    if host not in PRODUCER_JOBS:
        raise ValueError(f'Unsupported host: {host!r}')
    return re.compile(rf'^desktop-pr-debug-v1-{re.escape(host)}-[0-9a-f]{{64}}$')


def validate_candidate_artifact(
    row: object,
    *,
    exact_key: str,
    current_run_id: int,
    now: datetime,
    require_fresh: bool = True,
) -> tuple[str | None, dict | None]:
    """Return (rejection_reason, normalized_meta) for an artifact listing row."""
    if not isinstance(row, dict):
        return 'invalid-row', None
    if row.get('name') != exact_key:
        return 'name-mismatch', None
    art_id = row.get('id')
    if type(art_id) is not int or art_id <= 0:
        return 'invalid-id', None
    if row.get('expired') is not False:
        return 'expired', None
    digest = row.get('digest')
    if not isinstance(digest, str) or not _DIGEST_RE.fullmatch(digest):
        return 'invalid-digest', None
    size = row.get('size_in_bytes')
    if type(size) is not int or not (0 < size <= ARTIFACT_MAX_BYTES):
        return 'invalid-size', None
    created_at = parse_timestamp(row.get('created_at'))
    expires_at = parse_timestamp(row.get('expires_at'))
    if created_at is None or expires_at is None or expires_at <= created_at:
        return 'invalid-timestamps', None
    age = (now - created_at).total_seconds()
    if age < -CLOCK_SKEW_SECONDS:
        return 'future-created-at', None
    is_fresh = age < FRESH_SECONDS
    if require_fresh and not is_fresh:
        return 'stale', None
    if (expires_at - now).total_seconds() < MIN_EXPIRY_MARGIN_SECONDS:
        return 'near-expiry', None

    wf = row.get('workflow_run')
    if not isinstance(wf, dict):
        return 'missing-workflow-run', None
    run_id = wf.get('id')
    if type(run_id) is not int or run_id <= 0 or run_id == current_run_id:
        return 'invalid-or-self-run', None
    if wf.get('head_branch') != MASTER_BRANCH:
        return 'non-master-branch', None
    repo_id = wf.get('repository_id')
    head_repo_id = wf.get('head_repository_id')
    if type(repo_id) is not int or repo_id <= 0 or type(head_repo_id) is not int or head_repo_id != repo_id:
        return 'fork-or-repo-mismatch', None
    head_sha = wf.get('head_sha')
    if not isinstance(head_sha, str) or not _SHA_RE.fullmatch(head_sha):
        return 'invalid-head-sha', None

    return None, {
        'id': art_id,
        'run_id': run_id,
        'digest': digest,
        'size_in_bytes': size,
        'created_at': created_at,
        'age_seconds': max(0, int(age)),
        'fresh': is_fresh,
        'repository_id': repo_id,
        'head_sha': head_sha,
    }


def is_trusted_producer_run(
    run: object,
    *,
    repo: str,
    run_id: int,
    expected_repo_id: int,
    expected_head_sha: str,
) -> bool:
    if not isinstance(run, dict):
        return False
    if run.get('id') != run_id:
        return False
    if run.get('event') != 'push':
        return False
    if run.get('head_branch') != MASTER_BRANCH:
        return False
    if run.get('path') != AUTHORITATIVE_WORKFLOW_PATH:
        return False
    if run.get('head_sha') != expected_head_sha:
        return False

    repo_obj = run.get('repository')
    head_repo_obj = run.get('head_repository')
    if not isinstance(repo_obj, dict) or not isinstance(head_repo_obj, dict):
        return False
    if repo_obj.get('id') != expected_repo_id or head_repo_obj.get('id') != expected_repo_id:
        return False
    if str(repo_obj.get('full_name', '')).lower() != repo.lower():
        return False
    if str(head_repo_obj.get('full_name', '')).lower() != repo.lower():
        return False

    referenced = run.get('referenced_workflows')
    if not isinstance(referenced, list) or not referenced:
        return False
    expected_ref_path = f'{repo.lower()}/{REUSABLE_WORKFLOW_RELPATH}@{expected_head_sha.lower()}'
    return any(
        isinstance(entry, dict)
        and entry.get('ref') == MASTER_REF
        and entry.get('sha') == expected_head_sha
        and str(entry.get('path', '')).lower() == expected_ref_path
        for entry in referenced
    )


def is_trusted_producer_job(
    jobs: list[object],
    *,
    host: str,
    run_id: int,
    expected_head_sha: str,
    artifact_created_at: datetime,
) -> bool:
    expected_job_name, expected_label = PRODUCER_JOBS[host]
    matching = [j for j in jobs if isinstance(j, dict) and j.get('name') == expected_job_name]
    if len(matching) != 1:
        return False
    job = matching[0]
    if job.get('run_id') != run_id:
        return False
    if job.get('status') != 'completed' or job.get('conclusion') != 'success':
        return False
    if job.get('head_branch') != MASTER_BRANCH or job.get('head_sha') != expected_head_sha:
        return False
    labels = job.get('labels')
    if not isinstance(labels, list) or expected_label not in labels:
        return False

    job_started = parse_timestamp(job.get('started_at'))
    job_completed = parse_timestamp(job.get('completed_at'))
    if job_started is None or job_completed is None or job_completed < job_started:
        return False
    skew = timedelta(seconds=STEP_TIMESTAMP_SKEW_SECONDS)
    if not (job_started - skew <= artifact_created_at <= job_completed + skew):
        return False

    steps = job.get('steps')
    if not isinstance(steps, list):
        return False
    upload_steps = [s for s in steps if isinstance(s, dict) and s.get('name') == UPLOAD_STEP_NAME]
    if len(upload_steps) != 1:
        return False
    upload = upload_steps[0]
    if upload.get('status') != 'completed' or upload.get('conclusion') != 'success':
        return False
    step_started = parse_timestamp(upload.get('started_at'))
    step_completed = parse_timestamp(upload.get('completed_at'))
    if step_started is None or step_completed is None or step_completed < step_started:
        return False
    return step_started - skew <= artifact_created_at <= step_completed + skew


def gh_api_json(endpoint: str) -> tuple[dict, datetime | None]:
    try:
        raw = subprocess.check_output(
            ['gh', 'api', '--include', '-H', 'Cache-Control: no-cache', endpoint],
            text=True,
            encoding='utf-8',
            stderr=subprocess.PIPE,
            timeout=API_TIMEOUT_SECONDS,
        )
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired, OSError, UnicodeDecodeError) as exc:
        raise ApiError(f'gh api failed for {endpoint}: {exc}') from exc

    sep = '\r\n\r\n' if '\r\n\r\n' in raw else '\n\n'
    if sep not in raw:
        raise ApiError(f'Malformed HTTP response for {endpoint}')
    header_block, body = raw.split(sep, 1)
    server_now: datetime | None = None
    for line in header_block.splitlines():
        if line.lower().startswith('date:'):
            try:
                dt = parsedate_to_datetime(line.split(':', 1)[1].strip())
                server_now = dt.astimezone(timezone.utc) if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
            except (TypeError, ValueError):
                server_now = None
            break
    try:
        parsed = json.loads(body)
    except json.JSONDecodeError as exc:
        raise ApiError(f'Invalid JSON for {endpoint}: {exc}') from exc
    if not isinstance(parsed, dict):
        raise ApiError(f'Unexpected JSON root for {endpoint}')
    return parsed, server_now


def lookup_trusted_artifact(
    *,
    repo: str,
    host: str,
    exact_key: str,
    current_run_id: int,
    require_fresh: bool = True,
    api_get=gh_api_json,
    clock=lambda: datetime.now(timezone.utc),
) -> LookupResult:
    started = time.monotonic()
    if not _REPO_RE.fullmatch(repo):
        raise ValueError(f'Invalid repository: {repo!r}')
    if not key_pattern_for_host(host).fullmatch(exact_key):
        raise ValueError(f'Key does not match host {host}: {exact_key!r}')
    if type(current_run_id) is not int or current_run_id <= 0:
        raise ValueError(f'Invalid current_run_id: {current_run_id!r}')

    api_calls = 0
    checked_runs = 0
    saw_stale_or_expired = False
    saw_untrusted = False
    saw_api_error = False

    def fetch(endpoint: str) -> tuple[dict, datetime | None]:
        nonlocal api_calls
        api_calls += 1
        return api_get(endpoint)

    list_query = urlencode({'name': exact_key, 'per_page': ARTIFACT_LIST_PER_PAGE})
    try:
        listing, server_now = fetch(f'repos/{repo}/actions/artifacts?{list_query}')
    except ApiError:
        return LookupResult('error', 'artifacts-api-error', None, api_calls, checked_runs, int((time.monotonic() - started) * 1000))

    now = server_now or clock()
    raw_artifacts = listing.get('artifacts')
    if not isinstance(raw_artifacts, list):
        return LookupResult('error', 'invalid-artifacts-payload', None, api_calls, checked_runs, int((time.monotonic() - started) * 1000))

    candidates: list[dict] = []
    for row in raw_artifacts:
        rejection, meta = validate_candidate_artifact(
            row,
            exact_key=exact_key,
            current_run_id=current_run_id,
            now=now,
            require_fresh=require_fresh,
        )
        if meta is not None:
            candidates.append(meta)
        elif rejection in {'expired', 'stale', 'near-expiry'}:
            saw_stale_or_expired = True
        else:
            saw_untrusted = True

    total_count = listing.get('total_count')
    overflowed = isinstance(total_count, int) and total_count > len(raw_artifacts)
    run_cache: dict[int, tuple[dict | None, list[object] | None]] = {}
    budget_exhausted = False

    def verify_candidates(items: list[dict]) -> SelectedArtifact | None:
        nonlocal checked_runs, saw_untrusted, saw_api_error, budget_exhausted
        items.sort(key=lambda item: (item['created_at'], item['id']), reverse=True)
        for cand in items:
            rid = cand['run_id']
            if rid not in run_cache:
                if checked_runs >= MAX_RUN_CHECKS:
                    budget_exhausted = True
                    break
                checked_runs += 1
                try:
                    run_obj, _ = fetch(f'repos/{repo}/actions/runs/{rid}')
                except ApiError:
                    saw_api_error = True
                    run_cache[rid] = (None, None)
                    continue
                if not is_trusted_producer_run(
                    run_obj,
                    repo=repo,
                    run_id=rid,
                    expected_repo_id=cand['repository_id'],
                    expected_head_sha=cand['head_sha'],
                ):
                    saw_untrusted = True
                    run_cache[rid] = (None, None)
                    continue

                jobs_list: list[object] = []
                jobs_complete = False
                for page in range(1, MAX_JOB_PAGES + 1):
                    job_query = urlencode({'filter': 'latest', 'per_page': JOB_PAGE_SIZE, 'page': page})
                    try:
                        jobs_payload, _ = fetch(f'repos/{repo}/actions/runs/{rid}/jobs?{job_query}')
                    except ApiError:
                        saw_api_error = True
                        jobs_complete = False
                        break
                    page_jobs = jobs_payload.get('jobs')
                    job_total = jobs_payload.get('total_count')
                    if not isinstance(page_jobs, list) or type(job_total) is not int or job_total < 0:
                        saw_api_error = True
                        jobs_complete = False
                        break
                    jobs_list.extend(page_jobs)
                    if len(jobs_list) >= job_total or len(page_jobs) < JOB_PAGE_SIZE:
                        jobs_complete = len(jobs_list) >= job_total
                        break
                run_cache[rid] = (run_obj, jobs_list) if jobs_complete else (None, None)

            run_obj, jobs_list = run_cache[rid]
            if run_obj is None or jobs_list is None:
                continue
            if not is_trusted_producer_run(
                run_obj,
                repo=repo,
                run_id=rid,
                expected_repo_id=cand['repository_id'],
                expected_head_sha=cand['head_sha'],
            ):
                saw_untrusted = True
                continue
            if not is_trusted_producer_job(
                jobs_list,
                host=host,
                run_id=rid,
                expected_head_sha=cand['head_sha'],
                artifact_created_at=cand['created_at'],
            ):
                saw_untrusted = True
                continue

            return SelectedArtifact(
                artifact_id=cand['id'],
                run_id=rid,
                digest=cand['digest'],
                size_in_bytes=cand['size_in_bytes'],
                age_seconds=cand['age_seconds'],
                head_sha=cand['head_sha'],
                fresh=cand['fresh'],
            )
        return None

    selected = verify_candidates(candidates) if candidates else None

    # Bounded fallback when >100 same-name artifacts exist (e.g. PR name-flooding):
    # inspect remaining budget of recent master push runs of lint.yml directly.
    if selected is None and overflowed and checked_runs < MAX_RUN_CHECKS:
        remaining = MAX_RUN_CHECKS - checked_runs
        runs_query = urlencode({'branch': MASTER_BRANCH, 'event': 'push', 'per_page': remaining})
        try:
            runs_payload, _ = fetch(f'repos/{repo}/actions/workflows/lint.yml/runs?{runs_query}')
        except ApiError:
            saw_api_error = True
        else:
            fallback_candidates: list[dict] = []
            for run_row in (runs_payload.get('workflow_runs') or [])[:remaining]:
                if not isinstance(run_row, dict):
                    continue
                rid = run_row.get('id')
                if type(rid) is not int or rid <= 0 or rid == current_run_id or rid in run_cache:
                    continue
                run_art_query = urlencode({'name': exact_key, 'per_page': 10})
                try:
                    run_arts, _ = fetch(f'repos/{repo}/actions/runs/{rid}/artifacts?{run_art_query}')
                except ApiError:
                    saw_api_error = True
                    continue
                for row in run_arts.get('artifacts') or []:
                    rejection, meta = validate_candidate_artifact(
                        row,
                        exact_key=exact_key,
                        current_run_id=current_run_id,
                        now=now,
                        require_fresh=require_fresh,
                    )
                    if meta is not None:
                        fallback_candidates.append(meta)
                    elif rejection in {'expired', 'stale', 'near-expiry'}:
                        saw_stale_or_expired = True
                    else:
                        saw_untrusted = True
            if fallback_candidates:
                selected = verify_candidates(fallback_candidates)

    elapsed_ms = int((time.monotonic() - started) * 1000)
    if selected is not None:
        return LookupResult('hit', 'verified-master-push', selected, api_calls, checked_runs, elapsed_ms)
    if budget_exhausted:
        return LookupResult('miss', 'run-check-budget-exhausted', None, api_calls, checked_runs, elapsed_ms)
    if saw_api_error and not saw_untrusted and not saw_stale_or_expired:
        return LookupResult('error', 'producer-api-error', None, api_calls, checked_runs, elapsed_ms)
    if saw_untrusted:
        return LookupResult('miss', 'no-trusted-producer', None, api_calls, checked_runs, elapsed_ms)
    if saw_stale_or_expired:
        return LookupResult('miss', 'expired-or-stale', None, api_calls, checked_runs, elapsed_ms)
    return LookupResult('miss', 'no-exact-artifact', None, api_calls, checked_runs, elapsed_ms)


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open('rb') as f:
        while True:
            chunk = f.read(1024 * 1024)
            if not chunk:
                break
            h.update(chunk)
    return 'sha256:' + h.hexdigest()


def _normalize_debug_member_path(name: str) -> str:
    raw_name = name.replace('\\', '/')
    if not raw_name or raw_name.startswith('/') or ':' in raw_name.split('/', 1)[0]:
        raise ValueError(f'Unsafe tar member path {name!r}')
    if any(seg == '..' for seg in raw_name.split('/')):
        raise ValueError(f'Tar member escapes debug/: {name!r}')
    pure = PurePosixPath(raw_name)
    parts = pure.parts
    if not parts or parts[0] != 'debug' or any(p in ('..', '') for p in parts):
        raise ValueError(f'Tar member escapes debug/: {name!r}')
    return pure.as_posix()


def _remove_path(path: Path) -> None:
    if path.is_symlink() or path.is_file():
        path.unlink()
    elif path.is_dir():
        shutil.rmtree(path)


class _BoundedStream:
    """Wrap a decompressed stream and fail closed once total bytes read exceed limit."""

    def __init__(self, stream, limit: int) -> None:
        self._stream = stream
        self._limit = limit
        self.bytes_read = 0

    def read(self, size: int = -1) -> bytes:
        if self.bytes_read > self._limit:
            raise ValueError('Decompressed tar stream exceeds safety limit')
        remaining = self._limit - self.bytes_read
        if size is None or size < 0:
            to_read = min(remaining + 1, 1024 * 1024)
        else:
            to_read = min(size, remaining + 1)
        data = self._stream.read(to_read)
        self.bytes_read += len(data)
        if self.bytes_read > self._limit:
            raise ValueError('Decompressed tar stream exceeds safety limit')
        return data


def _validate_and_extract_tar_xz(archive: Path, *, stage_dir: Path | None = None) -> int:
    """Validate that archive is a safe xz tar under debug/ (and optionally stage in one pass)."""
    total_uncompressed = 0
    regular_files = 0
    seen_regular_paths: set[str] = set()
    seen_file_paths: set[str] = set()
    seen_dir_paths: set[str] = set()
    seen_parent_dirs: set[str] = set()
    stream_limit = ARCHIVE_MAX_UNCOMPRESSED_BYTES + min(
        ARCHIVE_MAX_STREAM_OVERHEAD_BYTES,
        max(65_536, ARCHIVE_MAX_UNCOMPRESSED_BYTES // 8),
    )
    stage_tmp: Path | None = None
    if stage_dir is not None:
        stage_dir.parent.mkdir(parents=True, exist_ok=True)
        stage_tmp = Path(tempfile.mkdtemp(prefix='desktop-debug-stage-', dir=stage_dir.parent))
    try:
        with lzma.open(archive, 'rb') as raw_xz:
            bounded = _BoundedStream(raw_xz, stream_limit)
            with tarfile.open(fileobj=bounded, mode='r|') as tar:
                for member in tar:
                    if member.issparse() or member.type == tarfile.GNUTYPE_SPARSE:
                        raise ValueError(f'Unsafe sparse tar member: {member.name!r}')
                    if not (member.isreg() or member.isdir() or member.islnk()):
                        raise ValueError(f'Unsafe tar member type for {member.name!r}')
                    if member.mode & 0o6000:
                        raise ValueError(f'Unsafe setuid/setgid tar member mode for {member.name!r}')
                    member_path = _normalize_debug_member_path(member.name)
                    ancestors = [
                        parent.as_posix()
                        for parent in PurePosixPath(member_path).parents
                        if parent.as_posix() != '.'
                    ]
                    if any(anc in seen_file_paths for anc in ancestors):
                        raise ValueError(f'Tar member collides with existing file path: {member.name!r}')
                    if member.isdir():
                        if member_path in seen_file_paths or member_path in seen_dir_paths:
                            raise ValueError(f'Duplicate or colliding tar directory: {member.name!r}')
                        seen_dir_paths.add(member_path)
                    else:
                        if (
                            member_path in seen_file_paths
                            or member_path in seen_dir_paths
                            or member_path in seen_parent_dirs
                        ):
                            raise ValueError(f'Duplicate or colliding tar member path: {member.name!r}')
                        if member.isreg():
                            if member.size < 0:
                                raise ValueError(f'Negative tar member size: {member.name!r}')
                            if total_uncompressed + member.size > ARCHIVE_MAX_UNCOMPRESSED_BYTES:
                                raise ValueError('Uncompressed tar payload exceeds safety limit')
                            total_uncompressed += member.size
                            seen_regular_paths.add(member_path)
                            regular_files += 1
                        else:
                            target_path = _normalize_debug_member_path(member.linkname)
                            if target_path == member_path or target_path not in seen_regular_paths:
                                raise ValueError(f'Unsafe tar hard link {member.name!r} -> {member.linkname!r}')
                            regular_files += 1
                        seen_file_paths.add(member_path)
                    seen_parent_dirs.update(ancestors)
                    if stage_tmp is not None:
                        tar.extract(member, path=stage_tmp, filter='data')
                        if member.isdir() and os.name != 'nt':
                            os.chmod(stage_tmp / member_path, (member.mode | 0o700) & 0o755)
        if regular_files == 0:
            raise ValueError('Archive contains no regular files under debug/')
        if stage_tmp is not None:
            if not (stage_tmp / 'debug').is_dir():
                raise ValueError('Archive did not produce debug/ directory')
            assert stage_dir is not None
            _remove_path(stage_dir)
            stage_tmp.replace(stage_dir)
            stage_tmp = None
    finally:
        if stage_tmp is not None:
            shutil.rmtree(stage_tmp, ignore_errors=True)
    return regular_files


def unpack_verified_artifact(
    *,
    download_dir: Path,
    output_archive: Path,
    expected_digest: str,
    expected_size: int,
    stage_dir: Path | None = None,
) -> tuple[int, int]:
    """Verify downloaded artifact zip digest & layout, then place output_archive or stage_dir.

    When `stage_dir` is provided, the verified `.tar.xz` stream is validated and
    extracted in a single pass into `stage_dir` (and the temporary `.tar.xz` is
    removed), avoiding a second full decompression during staging.

    Returns (archive_bytes, tar_file_count).
    """
    _remove_path(output_archive)
    if stage_dir is not None:
        _remove_path(stage_dir)

    if not _DIGEST_RE.fullmatch(expected_digest):
        raise ValueError(f'Invalid expected digest: {expected_digest!r}')
    if type(expected_size) is not int or not (0 < expected_size <= ARTIFACT_MAX_BYTES):
        raise ValueError(f'Invalid expected size: {expected_size!r}')
    if not download_dir.is_dir():
        raise ValueError(f'Download directory missing: {download_dir}')

    entries = list(download_dir.iterdir())
    if len(entries) != 1:
        raise ValueError(f'Expected 1 downloaded artifact zip, found {len(entries)}')
    zip_path = entries[0]
    if zip_path.is_symlink() or not zip_path.is_file() or zip_path.suffix != '.zip':
        raise ValueError(f'Unexpected downloaded artifact entry: {zip_path.name}')
    actual_zip_size = zip_path.stat().st_size
    if actual_zip_size != expected_size or not (0 < actual_zip_size <= ARTIFACT_MAX_BYTES):
        raise ValueError(f'Downloaded zip size mismatch: actual={actual_zip_size} expected={expected_size}')

    actual_digest = _sha256_file(zip_path)
    if not hmac.compare_digest(actual_digest, expected_digest):
        raise ValueError(f'Downloaded zip digest mismatch: actual={actual_digest} expected={expected_digest}')

    output_archive.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix='desktop-debug-deps-', suffix='.tar.xz', dir=output_archive.parent)
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, 'wb') as dst, zipfile.ZipFile(zip_path, 'r') as zf:
            infos = zf.infolist()
            if len(infos) != 1 or infos[0].filename != ARCHIVE_MEMBER_NAME:
                raise ValueError(f'Unexpected zip contents: {[i.filename for i in infos]}')
            info = infos[0]
            mode = (info.external_attr >> 16) & 0o170000
            if info.is_dir() or mode == 0o120000:
                raise ValueError('Artifact zip member is not a regular file')
            if not (0 < info.file_size <= ARTIFACT_MAX_BYTES):
                raise ValueError(f'Archive member size out of bounds: {info.file_size}')
            written = 0
            with zf.open(info, 'r') as src:
                while True:
                    chunk = src.read(1024 * 1024)
                    if not chunk:
                        break
                    written += len(chunk)
                    if written > ARTIFACT_MAX_BYTES or written > info.file_size:
                        raise ValueError('Archive member exceeded declared or maximum byte limit')
                    dst.write(chunk)
            if written != info.file_size:
                raise ValueError(f'Truncated zip member: wrote={written} expected={info.file_size}')

        archive_bytes = tmp_path.stat().st_size
        file_count = _validate_and_extract_tar_xz(tmp_path, stage_dir=stage_dir)
        if stage_dir is None:
            tmp_path.replace(output_archive)
        else:
            tmp_path.unlink(missing_ok=True)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        if stage_dir is not None:
            _remove_path(stage_dir)
        raise
    finally:
        shutil.rmtree(download_dir, ignore_errors=True)

    return archive_bytes, file_count


def _write_outputs(path: str | None, pairs: dict[str, str]) -> None:
    if not path:
        return
    with open(path, 'a', encoding='utf-8') as out:
        for key, value in pairs.items():
            print(f'{key}={value}', file=out)


def _write_summary(path: str | None, line: str) -> None:
    print(line)
    if path:
        with open(path, 'a', encoding='utf-8') as summary:
            print(line, file=summary)


def _cmd_lookup() -> int:
    if not _is_artifact_reader_env():
        raise SystemExit('Trusted debug artifact lookup is restricted to master push and pull_request runs.')
    require_fresh = _is_master_push_env()
    host = resolve_artifact_host(
        os.environ['RUNNER_OS'],
        os.environ['RUNNER_ARCH'],
        os.environ.get('MATRIX_OS'),
    )
    repo = os.environ['GITHUB_REPOSITORY']
    exact_key = os.environ['EXACT_KEY']
    run_id_raw = os.environ['GITHUB_RUN_ID']
    if not _RUN_ID_RE.fullmatch(run_id_raw):
        raise SystemExit(f'Invalid GITHUB_RUN_ID: {run_id_raw!r}')

    result = lookup_trusted_artifact(
        repo=repo,
        host=host,
        exact_key=exact_key,
        current_run_id=int(run_id_raw),
        require_fresh=require_fresh,
    )
    output_path = os.environ.get('GITHUB_OUTPUT')
    summary_path = os.environ.get('GITHUB_STEP_SUMMARY')
    if result.selected is not None:
        sel = result.selected
        fresh_text = 'true' if sel.fresh else 'false'
        _write_outputs(output_path, {
            'status': 'hit',
            'found': 'true',
            'fresh': fresh_text,
            'artifact_id': str(sel.artifact_id),
            'run_id': str(sel.run_id),
            'digest': sel.digest,
            'size_in_bytes': str(sel.size_in_bytes),
        })
        _write_summary(
            summary_path,
            f"Desktop Cargo artifact lookup ({host}): "
            f"status=hit reason={result.reason} fresh={fresh_text} artifact_id={sel.artifact_id} "
            f"run_id={sel.run_id} digest={sel.digest} bytes={sel.size_in_bytes} "
            f"age_seconds={sel.age_seconds} api_calls={result.api_calls} "
            f"checked_runs={result.checked_runs} elapsed_ms={result.elapsed_ms}",
        )
    else:
        _write_outputs(output_path, {
            'status': result.status,
            'found': 'false',
            'fresh': 'false',
        })
        _write_summary(
            summary_path,
            f"Desktop Cargo artifact lookup ({host}): "
            f"status={result.status} reason={result.reason} "
            f"api_calls={result.api_calls} checked_runs={result.checked_runs} elapsed_ms={result.elapsed_ms}",
        )
    return 0


def _cmd_unpack() -> int:
    if not _is_artifact_reader_env():
        raise SystemExit('Trusted debug artifact unpack is restricted to master push and pull_request runs.')
    size_raw = os.environ['EXPECTED_SIZE']
    if not _RUN_ID_RE.fullmatch(size_raw):
        raise SystemExit(f'Invalid EXPECTED_SIZE: {size_raw!r}')
    raw_stage_dir = os.environ.get('STAGE_DIR', '').strip()
    stage_dir = Path(raw_stage_dir) if raw_stage_dir else None
    archive_bytes, file_count = unpack_verified_artifact(
        download_dir=Path(os.environ['DOWNLOAD_DIR']),
        output_archive=Path(os.environ['OUTPUT_ARCHIVE']),
        expected_digest=os.environ['EXPECTED_DIGEST'],
        expected_size=int(size_raw),
        stage_dir=stage_dir,
    )
    _write_outputs(os.environ.get('GITHUB_OUTPUT'), {
        'ready': 'true',
        'archive_bytes': str(archive_bytes),
    })
    _write_summary(
        os.environ.get('GITHUB_STEP_SUMMARY'),
        f"Desktop Cargo artifact verify ({os.environ.get('RUNNER_OS', '?')}/{os.environ.get('RUNNER_ARCH', '?')}): "
        f"verified_digest={os.environ['EXPECTED_DIGEST']} archive_bytes={archive_bytes} files={file_count}",
    )
    return 0


def _validate_cache_inventory_row(row: object, seen_ids: set[int]) -> dict:
    if not isinstance(row, dict):
        raise ValueError('Invalid cache inventory entry')
    cache_id = row.get('id')
    if type(cache_id) is not int or cache_id <= 0:
        raise ValueError(f'Invalid cache entry id: {cache_id!r}')
    if cache_id in seen_ids:
        raise ValueError(f'Duplicate cache entry id in inventory: {cache_id}')
    ref = row.get('ref')
    key = row.get('key')
    size = row.get('size_in_bytes')
    if not isinstance(ref, str) or not isinstance(key, str):
        raise ValueError(f'Missing ref or key for cache entry {cache_id}')
    if type(size) is not int or size < 0:
        raise ValueError(f'Invalid size_in_bytes for cache entry {cache_id}: {size!r}')
    seen_ids.add(cache_id)
    return row


def fetch_cache_inventory(*, repo: str, api_get=gh_api_json) -> list[dict]:
    """Fetch a complete, shift-free, duplicate-free Actions cache inventory."""
    if not _REPO_RE.fullmatch(repo):
        raise ValueError(f'Invalid repository: {repo!r}')
    rows: list[dict] = []
    seen_ids: set[int] = set()
    expected_total: int | None = None
    for page in range(1, MAX_CACHE_INVENTORY_PAGES + 1):
        query = urlencode({
            'per_page': CACHE_LIST_PER_PAGE,
            'page': page,
            'sort': 'created_at',
            'direction': 'asc',
        })
        payload, _ = api_get(f'repos/{repo}/actions/caches?{query}')
        total_count = payload.get('total_count')
        entries = payload.get('actions_caches')
        if type(total_count) is not int or total_count < 0 or not isinstance(entries, list):
            raise ValueError('Missing or invalid cache inventory payload')
        if expected_total is None:
            expected_total = total_count
        elif total_count != expected_total:
            raise ValueError(f'Cache inventory changed during pagination: {expected_total} -> {total_count}')
        for row in entries:
            rows.append(_validate_cache_inventory_row(row, seen_ids))
        if len(rows) == expected_total:
            return rows
        if len(rows) > expected_total or not entries:
            raise ValueError(f'Incomplete cache inventory: got {len(rows)} of {expected_total}')
    raise ValueError(f'Cache inventory exceeded {MAX_CACHE_INVENTORY_PAGES} pages')


def evaluate_cache_budget(rows: list[dict], *, host: str, archive_bytes: int) -> CacheBudgetDecision:
    """Evaluate the unchanged Actions cache budget for archive_bytes (0 for pre-pack check)."""
    if host not in PEER_HOSTS:
        raise ValueError(f'Unknown host; leaving cache cold: {host!r}')
    if type(archive_bytes) is not int or archive_bytes < 0:
        raise ValueError(f'Invalid archive_bytes: {archive_bytes!r}')
    seen_ids: set[int] = set()
    validated = [_validate_cache_inventory_row(row, seen_ids) for row in rows]
    peer = PEER_HOSTS[host]
    own_re = re.compile(rf'^desktop-pr-debug-v1-{re.escape(host)}-[0-9a-f]{{64}}-[0-9]+-[0-9]+$')
    peer_re = re.compile(rf'^desktop-pr-debug-v1-{re.escape(peer)}-[0-9a-f]{{64}}-[0-9]+-[0-9]+$')

    used = 0
    own = 0
    sibling = 0
    for row in validated:
        size = row['size_in_bytes']
        used += size
        if row['ref'] == MASTER_REF:
            if own_re.fullmatch(row['key']):
                own += size
            if peer_re.fullmatch(row['key']):
                sibling += size

    reserve = max(0, CACHE_HOST_LIMIT - sibling)
    reasons: list[str] = []
    if archive_bytes > CACHE_HOST_LIMIT:
        reasons.append('archive-over-host-limit')
    elif own + archive_bytes > CACHE_HOST_LIMIT:
        reasons.append('existing-host-entries')
    if used + archive_bytes + reserve + CACHE_HEADROOM > CACHE_REPO_LIMIT:
        reasons.append('repository-headroom')
    reason = ','.join(reasons) if reasons else 'fits'
    return CacheBudgetDecision(
        archive_bytes=archive_bytes,
        own_bytes=own,
        sibling_bytes=sibling,
        used_bytes=used,
        sibling_reserve=reserve,
        headroom=CACHE_HEADROOM,
        host_limit=CACHE_HOST_LIMIT,
        repo_limit=CACHE_REPO_LIMIT,
        reason=reason,
    )


def _cmd_cache_budget(args: list[str]) -> int:
    if os.environ.get('GITHUB_EVENT_NAME') != 'push' or os.environ.get('GITHUB_REF') != MASTER_REF:
        raise SystemExit('Trusted debug cache budget check is restricted to master push runs.')
    if args == ['--prepack']:
        prepack = True
        archive_bytes = 0
    elif len(args) == 2 and args[0] == '--bytes' and _RUN_ID_RE.fullmatch(args[1]):
        prepack = False
        archive_bytes = int(args[1])
    else:
        raise SystemExit('Usage: ci_desktop_debug_artifact.py cache-budget (--prepack | --bytes <positive-int>)')

    runner_os = os.environ['RUNNER_OS']
    runner_arch = os.environ['RUNNER_ARCH']
    host = f'{runner_os}-{runner_arch}'
    repo = os.environ['GITHUB_REPOSITORY']
    try:
        rows = fetch_cache_inventory(repo=repo)
        decision = evaluate_cache_budget(rows, host=host, archive_bytes=archive_bytes)
    except (ApiError, ValueError) as exc:
        print(f'Desktop Cargo {runner_os}/{runner_arch}: cache inventory check failed: {exc}', file=sys.stderr)
        return 1

    if prepack:
        if decision.fits:
            return PREPACK_CONTINUE_EXIT_CODE
        _write_summary(
            os.environ.get('GITHUB_STEP_SUMMARY'),
            f'Desktop Cargo {runner_os}/{runner_arch}: prepack_skip=true compressed_bytes=0 '
            f'own_bytes={decision.own_bytes} sibling_bytes={decision.sibling_bytes} '
            f'used_bytes={decision.used_bytes} sibling_reserve={decision.sibling_reserve} '
            f'headroom={decision.headroom} host_limit={decision.host_limit} '
            f'repo_limit={decision.repo_limit} budget={decision.reason}',
        )
        print('::notice::Desktop debug cache not saved: pre-pack inventory already exceeds the measured operating budget; skipped archive build.')
        return 0

    _write_summary(
        os.environ.get('GITHUB_STEP_SUMMARY'),
        f'Desktop Cargo {runner_os}/{runner_arch}: compressed_bytes={decision.archive_bytes} '
        f'own_bytes={decision.own_bytes} sibling_bytes={decision.sibling_bytes} '
        f'used_bytes={decision.used_bytes} sibling_reserve={decision.sibling_reserve} '
        f'headroom={decision.headroom} host_limit={decision.host_limit} '
        f'repo_limit={decision.repo_limit} budget={decision.reason}',
    )
    if decision.fits:
        _write_outputs(os.environ.get('GITHUB_OUTPUT'), {'fits': 'true'})
    else:
        print('::notice::Desktop debug cache not saved: exceeds the measured operating budget.')
    return 0


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if args == ['lookup']:
        return _cmd_lookup()
    if args == ['unpack']:
        return _cmd_unpack()
    if args and args[0] == 'cache-budget':
        return _cmd_cache_budget(args[1:])
    raise SystemExit('Usage: ci_desktop_debug_artifact.py <lookup|unpack|cache-budget>')


if __name__ == '__main__':
    raise SystemExit(main())
