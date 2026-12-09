#!/usr/bin/env python3
"""Best-effort, fail-closed fetcher for the latest master Python TIA runtime map.

Executed inside the `changes` job on eligible fast PRs only. Discovers the most
recent non-expired `python-tia-runtime-map` artifact uploaded by a completed
`success` `lint.yml` push run on `refs/heads/master`, verifies via real Git
history that `artifact.source_commit` is an ancestor of the PR's effective base
commit within a bounded commit distance, checks `source_commit..base_sha` for
global invalidators, and writes the verified map (with `fetch_context`) atomically
to `--out`.

On any API error, timeout, missing token, stale/unverifiable ancestry, drifted
global invalidator, or corrupt artifact, removes `--out`, logs one concise
fallback line to stderr, and exits 0 so `changes` falls back cleanly to
static-AST TIA / full 8 shards without ever failing the workflow.

Stdlib-only: runs in `changes` before third-party Python dependencies exist.
"""
from __future__ import annotations

import argparse
from dataclasses import dataclass
import io
import json
import lzma
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time
import zipfile
import zlib

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts.ci_python_tia import (
    AST_DRIFT_GUARD_VERSION,
    AST_DRIFT_VERIFIABLE_PRODUCT_ROOTS,
    extract_python_dependency_signature,
    has_identical_normalized_ast,
    is_ast_drift_verifiable_product_module,
    is_hex_sha40,
    is_runtime_map_global_invalidator,
    validate_runtime_map_payload,
)

ARTIFACT_NAME = "python-tia-runtime-map"
ARTIFACT_JSON_NAME = "python-tia-runtime-map.json"
WORKFLOW_FILE = "lint.yml"
TARGET_BRANCH = "master"
DEFAULT_MAX_COMMIT_DISTANCE = 25
DEFAULT_TIMEOUT_SECONDS = 10.0
MAX_RUN_ARTIFACT_PROBES = 5
MAX_ZIP_BYTES = 10 * 1024 * 1024
MAX_JSON_BYTES = 20 * 1024 * 1024
MAX_AST_BLOB_BYTES = 10 * 1024 * 1024
MAX_AST_VERIFIED_FILES = 64

_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_REGULAR_FILE_MODES = frozenset({"100644", "100755"})


@dataclass(frozen=True)
class DriftedFileEntry:
    """One file entry from `git diff --raw -z --no-renames` between two commits."""

    path: str
    status: str
    old_mode: str
    new_mode: str


def _run_cmd(
    cmd: list[str],
    *,
    cwd: Path | None = None,
    env: dict[str, str] | None = None,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(
        cmd,
        cwd=str(cwd) if cwd is not None else None,
        env=env,
        capture_output=True,
        timeout=max(0.5, timeout),
        check=False,
    )


def _git(
    repo_root: Path,
    *args: str,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
) -> subprocess.CompletedProcess[bytes]:
    return _run_cmd(["git", "-C", str(repo_root), *args], timeout=timeout)


def _is_shallow_repo(repo_root: Path, *, timeout: float) -> bool:
    res = _git(repo_root, "rev-parse", "--is-shallow-repository", timeout=timeout)
    return res.returncode == 0 and res.stdout.strip() == b"true"


def resolve_effective_base_sha(
    repo_root: Path,
    base_sha: str,
    *,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
) -> tuple[str | None, str]:
    """Resolve the true base commit of the checked-out PR tree.

    On GitHub Actions `pull_request` events, `HEAD` is a synthetic 2-parent merge
    commit whose first parent (`HEAD^1`) is either `base_sha` or a proven
    first-parent advance of `base_sha` on `master`. Diffing against `HEAD^1`
    ensures commits that landed between `pull_request.base.sha` and `HEAD^1` are
    included in drift verification.
    """
    if not is_hex_sha40(base_sha):
        return None, f"invalid base SHA {base_sha!r}"

    parents_res = _git(repo_root, "rev-list", "--parents", "-n", "1", "HEAD", timeout=timeout)
    if parents_res.returncode != 0:
        return None, "unable to inspect HEAD parents"
    parts = parents_res.stdout.decode("ascii", errors="replace").strip().split()
    if len(parts) == 3:
        parent0 = parts[1]
        if not is_hex_sha40(parent0):
            return None, "invalid HEAD^1 commit SHA"
        if parent0 == base_sha:
            return base_sha, ""

        def _first_parent_ancestors() -> list[str]:
            rev = _git(
                repo_root,
                "rev-list",
                "--first-parent",
                "--max-count=256",
                parent0,
                timeout=timeout,
            )
            if rev.returncode != 0:
                return []
            return rev.stdout.decode("ascii", errors="replace").splitlines()

        ancestors = _first_parent_ancestors()
        if base_sha not in ancestors and _is_shallow_repo(repo_root, timeout=timeout):
            _git(repo_root, "fetch", "--no-tags", "--depth=256", "origin", parent0, timeout=timeout)
            ancestors = _first_parent_ancestors()
        if base_sha in ancestors:
            return parent0, ""
        return None, "HEAD^1 is not a proven first-parent advance of PR base SHA"

    exists = _git(repo_root, "cat-file", "-e", f"{base_sha}^{{commit}}", timeout=timeout)
    if exists.returncode != 0:
        return None, f"base commit {base_sha[:12]} not found in checkout"
    return base_sha, ""


def _gh_api_bytes(
    endpoint: str,
    *,
    env: dict[str, str],
    timeout: float,
) -> tuple[bytes | None, str]:
    try:
        res = _run_cmd(["gh", "api", endpoint], env=env, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return None, f"gh api {endpoint} failed ({type(exc).__name__})"
    if res.returncode != 0:
        return None, f"gh api returned exit {res.returncode}"
    return res.stdout, ""


def find_successful_master_runs(
    repo: str,
    *,
    env: dict[str, str],
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
) -> tuple[list[dict], str]:
    """List recent completed `success` `push` runs of `lint.yml` on `master`, newest-first."""
    if not _REPO_RE.fullmatch(repo):
        return [], f"invalid repository name {repo!r}"
    if not (env.get("GH_TOKEN") or env.get("GITHUB_TOKEN")):
        return [], "missing GH_TOKEN/GITHUB_TOKEN"

    raw_runs, err = _gh_api_bytes(
        f"repos/{repo}/actions/workflows/{WORKFLOW_FILE}/runs"
        f"?branch={TARGET_BRANCH}&event=push&status=success&per_page=30",
        env=env,
        timeout=timeout,
    )
    if raw_runs is None:
        return [], err
    try:
        runs_doc = json.loads(raw_runs.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        return [], f"malformed workflow runs API response ({type(exc).__name__})"

    runs_list = runs_doc.get("workflow_runs") if isinstance(runs_doc, dict) else None
    if not isinstance(runs_list, list):
        return [], "missing workflow_runs list in API response"

    verified: list[dict] = []
    for run in runs_list:
        if not isinstance(run, dict):
            continue
        run_id = run.get("id")
        head_sha = run.get("head_sha")
        if (
            isinstance(run_id, bool)
            or not isinstance(run_id, int)
            or run_id <= 0
            or run.get("status") != "completed"
            or run.get("conclusion") != "success"
            or run.get("event") != "push"
            or run.get("head_branch") != TARGET_BRANCH
            or not is_hex_sha40(head_sha)
        ):
            continue
        verified.append({
            "run_id": run_id,
            "head_sha": head_sha,
            "created_at": str(run.get("created_at") or ""),
        })

    verified.sort(key=lambda r: (r["created_at"], r["run_id"]), reverse=True)
    if not verified:
        return [], f"no completed success {TARGET_BRANCH} push {WORKFLOW_FILE} run found"
    return verified, ""


def find_run_runtime_map_artifact(
    repo: str,
    run_id: int,
    *,
    env: dict[str, str],
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
) -> tuple[dict | None, str]:
    """Find the newest non-expired `python-tia-runtime-map` artifact on a specific workflow run."""
    raw_artifacts, err = _gh_api_bytes(
        f"repos/{repo}/actions/runs/{run_id}/artifacts?name={ARTIFACT_NAME}&per_page=10",
        env=env,
        timeout=timeout,
    )
    if raw_artifacts is None:
        return None, err
    try:
        artifacts_doc = json.loads(raw_artifacts.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        return None, f"malformed run artifacts API response ({type(exc).__name__})"

    raw_list = artifacts_doc.get("artifacts") if isinstance(artifacts_doc, dict) else None
    if not isinstance(raw_list, list):
        return None, "missing artifacts list in run artifacts API response"

    candidates: list[dict] = []
    for item in raw_list:
        if not isinstance(item, dict):
            continue
        if item.get("name") != ARTIFACT_NAME or item.get("expired") is not False:
            continue
        art_id = item.get("id")
        size = item.get("size_in_bytes")
        if (
            isinstance(art_id, bool)
            or not isinstance(art_id, int)
            or art_id <= 0
            or isinstance(size, bool)
            or not isinstance(size, int)
            or size <= 0
            or size > MAX_ZIP_BYTES
        ):
            continue
        candidates.append({
            "artifact_id": art_id,
            "created_at": str(item.get("created_at") or ""),
            "size_in_bytes": size,
        })

    if not candidates:
        return None, ""
    candidates.sort(key=lambda a: (a["created_at"], a["artifact_id"]), reverse=True)
    return candidates[0], ""


def _parse_raw_diff_entries(raw: bytes) -> list[DriftedFileEntry] | None:
    if not raw:
        return []
    if not raw.endswith(b"\0"):
        return None
    fields = raw[:-1].split(b"\0")
    if len(fields) % 2:
        return None

    entries_by_path: dict[str, DriftedFileEntry] = {}
    for header, raw_path in zip(fields[::2], fields[1::2]):
        try:
            meta = header.decode("ascii").split()
            path = raw_path.decode("utf-8")
        except UnicodeDecodeError:
            return None
        if len(meta) != 5 or not meta[0].startswith(":"):
            return None
        old_mode, new_mode, status = meta[0][1:], meta[1], meta[4]
        # Fail closed on symlinks (120000), submodules (160000), or unexpected statuses.
        if status not in {"A", "M", "D"} or {old_mode, new_mode} - {"000000", "100644", "100755"}:
            return None
        entries_by_path[path] = DriftedFileEntry(
            path=path,
            status=status,
            old_mode=old_mode,
            new_mode=new_mode,
        )
    return [entries_by_path[p] for p in sorted(entries_by_path)]


def _resolve_pr_changed_paths(
    repo_root: Path,
    effective_base: str,
    *,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
) -> tuple[frozenset[str] | None, str]:
    """Return paths modified by the PR itself when `HEAD` is a synthetic 2-parent PR merge."""
    parents_res = _git(repo_root, "rev-list", "--parents", "-n", "1", "HEAD", timeout=timeout)
    if parents_res.returncode != 0:
        return None, "unable to inspect HEAD parents for PR diff"
    parts = parents_res.stdout.decode("ascii", errors="replace").strip().split()
    if len(parts) != 3 or parts[1] != effective_base:
        return frozenset(), ""

    diff_res = _git(
        repo_root,
        "diff",
        "--name-only",
        "-z",
        "--no-renames",
        effective_base,
        "HEAD",
        "--",
        timeout=timeout,
    )
    if diff_res.returncode != 0:
        return None, "unable to inspect PR changed paths"
    raw = diff_res.stdout
    if not raw:
        return frozenset(), ""
    if not raw.endswith(b"\0"):
        return None, "malformed PR changed paths output"
    paths: set[str] = set()
    for raw_path in raw[:-1].split(b"\0"):
        try:
            paths.add(raw_path.decode("utf-8"))
        except UnicodeDecodeError:
            return None, "non-UTF-8 path in PR diff"
    return frozenset(paths), ""


def verify_ancestor_and_diff_entries(
    repo_root: Path,
    source_commit: str,
    base_sha: str,
    *,
    max_commit_distance: int = DEFAULT_MAX_COMMIT_DISTANCE,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
    shallow_fetched: list[bool] | None = None,
) -> tuple[int, list[DriftedFileEntry]] | None:
    """Verify `source_commit` is an ancestor of `base_sha` within `max_commit_distance` and return diff entries."""
    if not (is_hex_sha40(source_commit) and is_hex_sha40(base_sha)):
        return None
    if max_commit_distance < 0:
        return None

    if source_commit == base_sha:
        check = _git(repo_root, "cat-file", "-e", f"{base_sha}^{{commit}}", timeout=timeout)
        return (0, []) if check.returncode == 0 else None

    def _is_local_ancestor() -> bool:
        exists = _git(repo_root, "cat-file", "-e", f"{source_commit}^{{commit}}", timeout=timeout)
        if exists.returncode != 0:
            return False
        anc = _git(repo_root, "merge-base", "--is-ancestor", source_commit, base_sha, timeout=timeout)
        return anc.returncode == 0

    fetched_flag = shallow_fetched if shallow_fetched is not None else [False]
    if not _is_local_ancestor():
        if not fetched_flag[0] and _is_shallow_repo(repo_root, timeout=timeout):
            fetched_flag[0] = True
            depth = max_commit_distance + 1
            _git(repo_root, "fetch", "--no-tags", f"--depth={depth}", "origin", base_sha, timeout=timeout)
        if not _is_local_ancestor():
            return None

    count_res = _git(repo_root, "rev-list", "--count", f"{source_commit}..{base_sha}", timeout=timeout)
    if count_res.returncode != 0:
        return None
    try:
        distance = int(count_res.stdout.decode("ascii").strip())
    except (UnicodeDecodeError, ValueError):
        return None
    if distance < 0 or distance > max_commit_distance:
        return None

    diff_res = _git(
        repo_root,
        "diff",
        "--raw",
        "-z",
        "--no-renames",
        "--no-abbrev",
        "--no-ext-diff",
        "--no-textconv",
        "--ignore-submodules=none",
        source_commit,
        base_sha,
        "--",
        timeout=timeout,
    )
    if diff_res.returncode != 0:
        return None
    entries = _parse_raw_diff_entries(diff_res.stdout)
    if entries is None:
        return None
    return distance, entries


def verify_ancestor_and_diff(
    repo_root: Path,
    source_commit: str,
    base_sha: str,
    *,
    max_commit_distance: int = DEFAULT_MAX_COMMIT_DISTANCE,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
    shallow_fetched: list[bool] | None = None,
) -> tuple[int, list[str]] | None:
    """Verify `source_commit` is an ancestor of `base_sha` within `max_commit_distance` and return drifted files."""
    verified = verify_ancestor_and_diff_entries(
        repo_root,
        source_commit,
        base_sha,
        max_commit_distance=max_commit_distance,
        timeout=timeout,
        shallow_fetched=shallow_fetched,
    )
    if verified is None:
        return None
    distance, entries = verified
    return distance, [entry.path for entry in entries]


def _read_git_blob(
    repo_root: Path,
    commit_sha: str,
    rel_path: str,
    *,
    timeout: float,
) -> tuple[bytes | None, str]:
    try:
        res = _git(repo_root, "show", f"{commit_sha}:{rel_path}", timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return None, f"git show failed ({type(exc).__name__})"
    if res.returncode != 0:
        return None, "unreadable git blob"
    if len(res.stdout) > MAX_AST_BLOB_BYTES:
        return None, f"blob exceeds AST size cap ({len(res.stdout)} bytes)"
    return res.stdout, ""


def verify_product_module_ast_drift(
    repo_root: Path,
    source_commit: str,
    base_sha: str,
    entry: DriftedFileEntry,
    *,
    prefork_baseline: frozenset[str] = frozenset(),
    pr_changed_paths: frozenset[str] | None = frozenset(),
    require_exact_ast: bool = False,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
) -> tuple[bool, str, str]:
    """Verify AST drift safety of a modified-in-place `.py` product module.

    Returns `(ok, match_kind, reason)` where `match_kind` is:
    - `"exact_ast"` when normalized ASTs are 100% identical (comment/formatting-only;
      safe for both bounded and unbounded modules).
    - `"dep_sig"` when dependency signatures are identical for a bounded module
      (`require_exact_ast=False`, whose full recorded runtime test set is unioned).
    - `""` when failing closed.
    """
    if entry.status != "M":
        return False, "", f"status={entry.status}"
    if entry.old_mode != entry.new_mode or entry.old_mode not in _REGULAR_FILE_MODES:
        return False, "", f"mode {entry.old_mode}->{entry.new_mode}"
    if not is_ast_drift_verifiable_product_module(entry.path, prefork_baseline=prefork_baseline):
        return False, "", "always-fail-closed path"
    if pr_changed_paths is None:
        return False, "", "PR changed paths unavailable"
    if entry.path in pr_changed_paths:
        return False, "", "also modified by PR"

    old_blob, old_err = _read_git_blob(repo_root, source_commit, entry.path, timeout=timeout)
    if old_blob is None:
        return False, "", f"source {old_err}"
    new_blob, new_err = _read_git_blob(repo_root, base_sha, entry.path, timeout=timeout)
    if new_blob is None:
        return False, "", f"base {new_err}"

    try:
        if has_identical_normalized_ast(old_blob, new_blob, rel_path=entry.path):
            return True, "exact_ast", "normalized AST unchanged"
        if require_exact_ast:
            return False, "", "executable AST changed for unbounded/unobserved module"
        old_sig = extract_python_dependency_signature(old_blob, rel_path=entry.path)
        new_sig = extract_python_dependency_signature(new_blob, rel_path=entry.path)
    except (SyntaxError, ValueError, RecursionError) as exc:
        return False, "", f"AST parse failed ({type(exc).__name__})"

    if old_sig != new_sig:
        return False, "", "AST dependency signature changed"
    return True, "dep_sig", "AST dependency signature unchanged"


def download_and_extract_artifact(
    repo: str,
    artifact_id: int,
    *,
    env: dict[str, str],
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
) -> tuple[dict | None, str]:
    """Download an Actions artifact zip and parse `python-tia-runtime-map.json` safely."""
    zip_bytes, err = _gh_api_bytes(
        f"repos/{repo}/actions/artifacts/{artifact_id}/zip",
        env=env,
        timeout=timeout,
    )
    if zip_bytes is None:
        return None, err
    if not zip_bytes or len(zip_bytes) > MAX_ZIP_BYTES:
        return None, f"artifact zip size out of bounds ({len(zip_bytes)} bytes)"

    try:
        with zipfile.ZipFile(io.BytesIO(zip_bytes)) as zf:
            infos = zf.infolist()
            target_info: zipfile.ZipInfo | None = None
            for info in infos:
                name = info.filename
                if name.startswith("/") or "\\" in name or ".." in name.split("/"):
                    return None, f"unsafe zip member path {name!r}"
                if name == ARTIFACT_JSON_NAME:
                    if target_info is not None:
                        return None, f"duplicate {ARTIFACT_JSON_NAME} entry in zip"
                    target_info = info
            if target_info is None:
                return None, f"missing {ARTIFACT_JSON_NAME} in artifact zip"
            if target_info.file_size > MAX_JSON_BYTES:
                return None, f"uncompressed artifact JSON exceeds limit ({target_info.file_size} bytes)"
            with zf.open(target_info, "r") as member:
                data = member.read(MAX_JSON_BYTES + 1)
    except (
        zipfile.BadZipFile,
        zipfile.LargeZipFile,
        zlib.error,
        lzma.LZMAError,
        EOFError,
        OSError,
        RuntimeError,
        ValueError,
    ) as exc:
        return None, f"corrupt artifact zip ({type(exc).__name__})"

    if len(data) > MAX_JSON_BYTES:
        return None, "uncompressed artifact JSON exceeded byte cap"
    try:
        decoded = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        return None, f"corrupt artifact JSON ({type(exc).__name__})"
    if not isinstance(decoded, dict):
        return None, "artifact JSON root must be an object"
    return decoded, ""


def _remove_if_exists(path: Path) -> None:
    try:
        path.unlink()
    except FileNotFoundError:
        pass
    except OSError:
        pass


def _write_atomic_json(out_path: Path, payload: dict) -> None:
    out_path.parent.mkdir(parents=True, exist_ok=True)
    serialized = json.dumps(payload, sort_keys=True, separators=(",", ":")) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=".python-tia-map-", suffix=".tmp", dir=str(out_path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(serialized)
        os.replace(tmp_path, out_path)
    except BaseException:
        _remove_if_exists(tmp_path)
        raise


def fetch_runtime_map(
    *,
    repo: str,
    base_sha: str,
    out_path: Path,
    repo_root: Path,
    env: dict[str, str] | None = None,
    max_commit_distance: int = DEFAULT_MAX_COMMIT_DISTANCE,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
) -> tuple[bool, str]:
    """Fetch, verify, and write the latest valid master Python TIA runtime map.

    Returns `(True, status_message)` when a verified map was written to `out_path`,
    or `(False, fallback_reason)` when failing closed (with `out_path` removed).
    """
    _remove_if_exists(out_path)
    active_env = dict(os.environ) if env is None else dict(env)
    deadline = time.monotonic() + max(timeout * 2.5, 20.0)

    def _remaining() -> float:
        return min(timeout, max(0.5, deadline - time.monotonic()))

    try:
        effective_base, err = resolve_effective_base_sha(repo_root, base_sha, timeout=_remaining())
        if effective_base is None:
            return False, err
        pr_changed_paths, _pr_diff_err = _resolve_pr_changed_paths(
            repo_root,
            effective_base,
            timeout=_remaining(),
        )

        runs, err = find_successful_master_runs(repo, env=active_env, timeout=_remaining())
        if not runs:
            return False, err

        shallow_fetched = [False]
        selected_cand: dict | None = None
        selected_distance = 0
        selected_entries: list[DriftedFileEntry] = []
        probed_ancestor_runs = 0

        for run in runs:
            if time.monotonic() >= deadline:
                return False, "timed out while verifying candidate master run ancestry"
            verified = verify_ancestor_and_diff_entries(
                repo_root,
                run["head_sha"],
                effective_base,
                max_commit_distance=max_commit_distance,
                timeout=_remaining(),
                shallow_fetched=shallow_fetched,
            )
            if verified is None:
                continue

            probed_ancestor_runs += 1
            artifact, art_err = find_run_runtime_map_artifact(
                repo,
                run["run_id"],
                env=active_env,
                timeout=_remaining(),
            )
            if art_err:
                return False, art_err
            if artifact is not None:
                selected_cand = {
                    "artifact_id": artifact["artifact_id"],
                    "run_id": run["run_id"],
                    "head_sha": run["head_sha"],
                }
                selected_distance, selected_entries = verified
                break
            if probed_ancestor_runs >= MAX_RUN_ARTIFACT_PROBES:
                break

        if selected_cand is None:
            if probed_ancestor_runs == 0:
                return (
                    False,
                    f"no completed success {TARGET_BRANCH} {WORKFLOW_FILE} run is an ancestor of "
                    f"{effective_base[:12]} within {max_commit_distance} commit(s)",
                )
            return (
                False,
                f"no non-expired {ARTIFACT_NAME} artifact found across {probed_ancestor_runs} "
                f"ancestor {TARGET_BRANCH} run(s) of {effective_base[:12]}",
            )

        payload, err = download_and_extract_artifact(
            repo,
            selected_cand["artifact_id"],
            env=active_env,
            timeout=_remaining(),
        )
        if payload is None:
            return False, err

        validated, err = validate_runtime_map_payload(payload)
        if validated is None:
            return False, f"artifact schema invalid: {err}"

        if validated["source_commit"] != selected_cand["head_sha"]:
            return (
                False,
                f"artifact source_commit ({validated['source_commit'][:12]}) does not match "
                f"workflow run head_sha ({selected_cand['head_sha'][:12]})",
            )
        if str(validated["source_run_id"]) != str(selected_cand["run_id"]):
            return (
                False,
                f"artifact source_run_id ({validated['source_run_id']}) does not match "
                f"workflow run id ({selected_cand['run_id']})",
            )

        prefork_set = validated["prefork_baseline_modules"]
        unbounded_set = validated["unbounded_modules"] | prefork_set
        module_to_tests = validated["module_to_tests"]
        selected_drifted = [entry.path for entry in selected_entries]
        ast_verified_drifted: list[str] = []
        ast_exact_drifted: list[str] = []
        ast_checked_count = 0
        drift_range = f"{selected_cand['head_sha'][:12]}..{effective_base[:12]}"

        for entry in selected_entries:
            path = entry.path
            is_product_py = path.startswith(AST_DRIFT_VERIFIABLE_PRODUCT_ROOTS) and path.endswith(".py")
            is_global_inv = is_runtime_map_global_invalidator(path, unbounded_set)

            # Mode changes on any file, or additions/deletions/renames (emitted as
            # D+A) on any product Python module, are always fail-closed.
            if entry.status == "M" and entry.old_mode != entry.new_mode:
                return (
                    False,
                    f"file mode changed ({entry.old_mode}->{entry.new_mode}) "
                    f"between {drift_range}: {path}",
                )
            if is_product_py and entry.status != "M":
                return (
                    False,
                    f"product module drifted ({entry.status} {entry.old_mode}->{entry.new_mode}) "
                    f"between {drift_range}: {path}",
                )

            if is_global_inv:
                if not is_ast_drift_verifiable_product_module(path, prefork_baseline=prefork_set):
                    return (
                        False,
                        f"global invalidator drifted between {drift_range}: {path}",
                    )
                if time.monotonic() >= deadline:
                    return (
                        False,
                        f"timed out while verifying AST drift between {drift_range}: {path}",
                    )
                if ast_checked_count >= MAX_AST_VERIFIED_FILES:
                    return (
                        False,
                        f"AST drift verification cap ({MAX_AST_VERIFIED_FILES}) exceeded "
                        f"between {drift_range}: {path}",
                    )
                ast_checked_count += 1
                require_exact_ast = path in unbounded_set or path not in module_to_tests
                ast_ok, match_kind, ast_reason = verify_product_module_ast_drift(
                    repo_root,
                    selected_cand["head_sha"],
                    effective_base,
                    entry,
                    prefork_baseline=prefork_set,
                    pr_changed_paths=pr_changed_paths,
                    require_exact_ast=require_exact_ast,
                    timeout=_remaining(),
                )
                if not ast_ok:
                    return (
                        False,
                        f"global invalidator drifted between {drift_range}: {path} ({ast_reason})",
                    )
                if match_kind == "exact_ast":
                    ast_exact_drifted.append(path)
                else:
                    ast_verified_drifted.append(path)

        ast_verified_sorted = sorted(ast_verified_drifted)
        ast_exact_sorted = sorted(ast_exact_drifted)
        enriched = dict(payload)
        enriched["fetch_context"] = {
            "verified": True,
            "effective_base_sha": effective_base,
            "commit_distance": selected_distance,
            "drifted_files": selected_drifted,
            "ast_drift_guard_version": AST_DRIFT_GUARD_VERSION,
            "ast_verified_drifted_files": ast_verified_sorted,
            "ast_exact_drifted_files": ast_exact_sorted,
            "artifact_id": selected_cand["artifact_id"],
            "run_id": selected_cand["run_id"],
        }
        _write_atomic_json(out_path, enriched)

        return (
            True,
            f"fetched artifact {selected_cand['artifact_id']} from master run {selected_cand['run_id']} "
            f"(source_commit={selected_cand['head_sha'][:12]}, distance={selected_distance}, "
            f"drifted={len(selected_drifted)}, ast_verified={len(ast_verified_sorted)}, "
            f"ast_exact={len(ast_exact_sorted)}, bounded={len(module_to_tests)}, "
            f"unbounded={len(unbounded_set)})",
        )
    except Exception as exc:
        _remove_if_exists(out_path)
        return False, f"unexpected error ({type(exc).__name__})"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--repo",
        default=os.environ.get("GITHUB_REPOSITORY", ""),
        help="GitHub owner/repo (default: $GITHUB_REPOSITORY).",
    )
    parser.add_argument(
        "--base-sha",
        required=True,
        help="PR base commit SHA to verify artifact ancestry and drift against.",
    )
    parser.add_argument(
        "--out",
        required=True,
        type=Path,
        help="Destination JSON path for the verified runtime map.",
    )
    parser.add_argument(
        "--repo-root",
        type=Path,
        default=Path.cwd(),
        help="Local git checkout root (default: current working directory).",
    )
    parser.add_argument(
        "--max-commit-distance",
        type=int,
        default=DEFAULT_MAX_COMMIT_DISTANCE,
        help=f"Maximum commits behind base SHA on master (default: {DEFAULT_MAX_COMMIT_DISTANCE}).",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=DEFAULT_TIMEOUT_SECONDS,
        help=f"Per-command timeout in seconds (default: {DEFAULT_TIMEOUT_SECONDS}).",
    )
    parser.add_argument(
        "--step-summary",
        type=Path,
        default=None,
        help="Optional summary file to append a one-line status note to (defaults to $GITHUB_STEP_SUMMARY).",
    )
    args = parser.parse_args(argv)

    ok, detail = fetch_runtime_map(
        repo=args.repo,
        base_sha=args.base_sha,
        out_path=args.out,
        repo_root=args.repo_root,
        max_commit_distance=args.max_commit_distance,
        timeout=args.timeout,
    )
    prefix = "loaded" if ok else "fallback to static/full"
    line = f"python-tia-runtime-map: {prefix} ({detail})"
    print(line, file=sys.stderr, flush=True)

    summary_path = args.step_summary
    if summary_path is None:
        env_summary = os.environ.get("GITHUB_STEP_SUMMARY", "").strip()
        if env_summary:
            summary_path = Path(env_summary)
    if summary_path is not None:
        try:
            summary_path.parent.mkdir(parents=True, exist_ok=True)
            with summary_path.open("a", encoding="utf-8") as fh:
                fh.write(f"- `python_tia_runtime_map`: **{prefix}** ({detail})\n")
        except OSError:
            pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
