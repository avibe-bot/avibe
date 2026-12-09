#!/usr/bin/env python3
"""Refresh scripts/ci_python_tia_runtime.json from green master CI telemetry.

Parses per-test-file `CI_TEST_METRICS` JSON lines emitted by
`scripts/ci_pytest_metrics.py` (`CI_TEST_METRICS_MODULES=1`) across all Python
3.12 unit-test shards of a green `master` run, and builds a compact,
deterministic, fail-closed runtime module-to-test map (with SHA-256 file
content digests for snapshot-drift invalidation) for `scripts/ci_python_tia.py`.

Stdlib-only. Supports both:
- `--run-id <id>`: fetches all matching shard logs from GitHub Actions via `gh`
- `--logs-dir <dir>` / `--log-file <path>`: parses already-downloaded shard logs
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import re
import subprocess
import sys

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts.ci_python_tia import (
    DEFAULT_RUNTIME_MAP_PATH,
    ELIGIBLE_PRODUCT_ROOTS,
    MAX_SELECTED_FILES,
    RUNTIME_MAP_SCHEMA_VERSION,
    collect_snapshot_file_digests,
    file_content_digest,
    is_unit_test_path,
)
from scripts.ci_unit_test_shards import discover_unit_test_files

METRICS_MARKER = "CI_TEST_METRICS "
_SHARD_NAME_RE = re.compile(r"^unit-tests \(Python (?P<py>[^,]+), (?P<idx>\d+)/(?P<total>\d+)\)$")


def _is_tracked_non_test_module(path: str) -> bool:
    return path.endswith(".py") and path.startswith(ELIGIBLE_PRODUCT_ROOTS)


def parse_metrics_lines(lines: list[str] | tuple[str, ...]) -> dict[str, set[str]]:
    """Extract `{test_file: {loaded_repo_module, ...}}` from raw CI log lines."""
    test_to_modules: dict[str, set[str]] = {}
    for line in lines:
        idx = line.find(METRICS_MARKER)
        if idx == -1:
            continue
        raw_json = line[idx + len(METRICS_MARKER) :].strip()
        try:
            payload = json.loads(raw_json)
        except ValueError as exc:
            raise ValueError(f"Malformed CI_TEST_METRICS JSON: {exc}") from exc
        if not isinstance(payload, dict):
            raise ValueError("CI_TEST_METRICS payload must be a JSON object")
        test_file = payload.get("file")
        if not isinstance(test_file, str) or not is_unit_test_path(test_file):
            raise ValueError(f"Invalid test file in CI_TEST_METRICS: {test_file!r}")
        if "loaded_repo_modules" not in payload:
            raise ValueError(
                f"CI_TEST_METRICS for {test_file} is missing 'loaded_repo_modules' "
                "(was CI_TEST_METRICS_MODULES=1 enabled?)"
            )
        loaded = payload["loaded_repo_modules"]
        if not isinstance(loaded, list) or any(not isinstance(m, str) for m in loaded):
            raise ValueError(f"Invalid loaded_repo_modules for {test_file}")
        if test_file in test_to_modules:
            raise ValueError(f"Duplicate CI_TEST_METRICS record for {test_file}")
        test_to_modules[test_file] = set(loaded)
    return test_to_modules


def parse_log_files(log_paths: list[Path]) -> dict[str, set[str]]:
    """Parse one or more shard log files into a merged `{test_file: modules}` map."""
    if not log_paths:
        raise ValueError("At least one log file is required")
    merged: dict[str, set[str]] = {}
    for log_path in sorted(log_paths):
        lines = log_path.read_text(encoding="utf-8", errors="replace").splitlines()
        shard_records = parse_metrics_lines(lines)
        overlap = merged.keys() & shard_records.keys()
        if overlap:
            raise ValueError(f"Duplicate test file(s) across logs: {sorted(overlap)[:5]!r}")
        merged.update(shard_records)
    if not merged:
        raise ValueError("No CI_TEST_METRICS records found in provided log files")
    return merged


def build_runtime_map(
    test_to_modules: dict[str, set[str]],
    *,
    source_run_id: int | None,
    source_commit: str,
    repo_root: Path | None = None,
    measured_test_digests: dict[str, str] | None = None,
    file_digests: dict[str, str] | None = None,
    max_bounded_tests: int = MAX_SELECTED_FILES,
) -> dict[str, object]:
    """Invert per-test `loaded_repo_modules` into the compact checked-in schema."""
    if max_bounded_tests < MAX_SELECTED_FILES:
        raise ValueError(
            f"max_bounded_tests ({max_bounded_tests}) must be >= MAX_SELECTED_FILES ({MAX_SELECTED_FILES})"
        )
    if not test_to_modules:
        raise ValueError("Cannot build runtime map from empty telemetry")

    measured_test_files = sorted(test_to_modules)
    test_index = {path: idx for idx, path in enumerate(measured_test_files)}

    if measured_test_digests is not None:
        digest_list = [measured_test_digests[path] for path in measured_test_files]
    elif repo_root is not None:
        digest_list = []
        for path in measured_test_files:
            disk = repo_root / path
            if not disk.is_file() or disk.is_symlink():
                raise ValueError(f"Cannot hash measured test file missing from repo_root: {path}")
            digest_list.append(file_content_digest(disk))
    else:
        raise ValueError("Either repo_root or measured_test_digests must be provided")

    if file_digests is not None:
        non_test_digests = dict(sorted(file_digests.items()))
    elif repo_root is not None:
        non_test_digests = dict(sorted(collect_snapshot_file_digests(repo_root).items()))
    else:
        non_test_digests = {}

    inverted: dict[str, list[int]] = {}
    for test_file in measured_test_files:
        idx = test_index[test_file]
        for mod in sorted(test_to_modules[test_file]):
            if not _is_tracked_non_test_module(mod):
                continue
            inverted.setdefault(mod, []).append(idx)

    unbounded_modules: list[str] = []
    module_to_tests: dict[str, list[int]] = {}
    for mod in sorted(inverted):
        indices = inverted[mod]
        if len(indices) > max_bounded_tests:
            unbounded_modules.append(mod)
        else:
            module_to_tests[mod] = indices

    return {
        "schema_version": RUNTIME_MAP_SCHEMA_VERSION,
        "source_run_id": source_run_id,
        "source_commit": source_commit,
        "max_bounded_tests": max_bounded_tests,
        "measured_test_files": measured_test_files,
        "measured_test_digests": digest_list,
        "file_digests": non_test_digests,
        "unbounded_modules": unbounded_modules,
        "module_to_tests": module_to_tests,
    }


def _gh_json(endpoint: str) -> dict:
    proc = subprocess.run(
        ["gh", "api", endpoint],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"gh api {endpoint} failed: {proc.stderr.strip()}")
    return json.loads(proc.stdout)


def _fetch_run_logs(
    *,
    repo: str,
    run_id: int,
    python_version: str,
) -> tuple[str, dict[str, set[str]]]:
    run_meta = _gh_json(f"repos/{repo}/actions/runs/{run_id}")
    if run_meta.get("conclusion") != "success":
        raise RuntimeError(
            f"Refusing to refresh runtime map from non-green run {run_id} "
            f"(status={run_meta.get('status')!r}, conclusion={run_meta.get('conclusion')!r})"
        )
    head_branch = run_meta.get("head_branch")
    if head_branch != "master":
        raise RuntimeError(
            f"Refusing to refresh runtime map from non-master branch {head_branch!r}"
        )
    source_commit = str(run_meta.get("head_sha") or "")
    if not source_commit:
        raise RuntimeError(f"Run {run_id} is missing head_sha")

    jobs_payload = _gh_json(f"repos/{repo}/actions/runs/{run_id}/jobs?per_page=100")
    jobs = jobs_payload.get("jobs", [])
    matched_shards: dict[int, tuple[int, int]] = {}
    expected_total: int | None = None
    for job in jobs:
        name = str(job.get("name") or "")
        match = _SHARD_NAME_RE.match(name)
        if not match or match.group("py") != python_version:
            continue
        if job.get("conclusion") != "success":
            raise RuntimeError(f"Shard job {name!r} did not succeed: {job.get('conclusion')!r}")
        idx = int(match.group("idx"))
        total = int(match.group("total"))
        if expected_total is None:
            expected_total = total
        elif expected_total != total:
            raise RuntimeError(f"Inconsistent shard total in run {run_id}: {expected_total} vs {total}")
        matched_shards[idx] = (int(job["id"]), total)

    if not matched_shards or expected_total is None:
        raise RuntimeError(
            f"No completed unit-tests (Python {python_version}, */*) jobs found in run {run_id}"
        )
    missing_shards = sorted(set(range(expected_total)) - set(matched_shards))
    if missing_shards:
        raise RuntimeError(f"Missing shard(s) for Python {python_version}: {missing_shards}")

    merged: dict[str, set[str]] = {}
    for shard_idx in range(expected_total):
        job_id, _ = matched_shards[shard_idx]
        proc = subprocess.run(
            ["gh", "api", "--allow-escape-sequences", f"repos/{repo}/actions/jobs/{job_id}/logs"],
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode != 0:
            raise RuntimeError(f"Failed to fetch logs for job {job_id}: {proc.stderr.strip()}")
        shard_records = parse_metrics_lines(proc.stdout.splitlines())
        overlap = merged.keys() & shard_records.keys()
        if overlap:
            raise RuntimeError(f"Duplicate test file(s) in shard {shard_idx}: {sorted(overlap)[:5]!r}")
        merged.update(shard_records)
    return source_commit, merged


def render_runtime_map_json(payload: dict[str, object]) -> str:
    """Serialize the runtime map compactly and deterministically."""
    lines = ["{"]
    lines.append(f'  "schema_version": {json.dumps(payload["schema_version"])},')
    lines.append(f'  "source_run_id": {json.dumps(payload["source_run_id"])},')
    lines.append(f'  "source_commit": {json.dumps(payload["source_commit"])},')
    lines.append(f'  "max_bounded_tests": {json.dumps(payload["max_bounded_tests"])},')

    measured = payload["measured_test_files"]
    assert isinstance(measured, list)
    lines.append('  "measured_test_files": [')
    for i, item in enumerate(measured):
        comma = "," if i + 1 < len(measured) else ""
        lines.append(f"    {json.dumps(item)}{comma}")
    lines.append("  ],")

    measured_digests = payload["measured_test_digests"]
    assert isinstance(measured_digests, list)
    lines.append('  "measured_test_digests": [')
    for i, item in enumerate(measured_digests):
        comma = "," if i + 1 < len(measured_digests) else ""
        lines.append(f"    {json.dumps(item)}{comma}")
    lines.append("  ],")

    file_digests = payload["file_digests"]
    assert isinstance(file_digests, dict)
    digest_items = list(file_digests.items())
    lines.append('  "file_digests": {')
    for i, (rel, digest) in enumerate(digest_items):
        comma = "," if i + 1 < len(digest_items) else ""
        lines.append(f"    {json.dumps(rel)}: {json.dumps(digest)}{comma}")
    lines.append("  },")

    unbounded = payload["unbounded_modules"]
    assert isinstance(unbounded, list)
    lines.append('  "unbounded_modules": [')
    for i, item in enumerate(unbounded):
        comma = "," if i + 1 < len(unbounded) else ""
        lines.append(f"    {json.dumps(item)}{comma}")
    lines.append("  ],")

    mapping = payload["module_to_tests"]
    assert isinstance(mapping, dict)
    items = list(mapping.items())
    lines.append('  "module_to_tests": {')
    for i, (mod, indices) in enumerate(items):
        comma = "," if i + 1 < len(items) else ""
        compact_indices = json.dumps(indices, separators=(",", ":"))
        lines.append(f"    {json.dumps(mod)}: {compact_indices}{comma}")
    lines.append("  }")
    lines.append("}")
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--run-id", type=int, help="Green master GitHub Actions run ID")
    source.add_argument("--logs-dir", type=Path, help="Directory of shard *.log files")
    source.add_argument("--log-file", type=Path, action="append", help="Explicit shard log file(s)")
    parser.add_argument("--repo", default="avibe-bot/avibe", help="GitHub repo (owner/name)")
    parser.add_argument("--python-version", default="3.12", help="Python shard version to extract")
    parser.add_argument("--source-commit", default="", help="Source commit SHA when reading local logs")
    parser.add_argument(
        "--source-run-id-meta",
        type=int,
        default=None,
        help="Optional run ID metadata to stamp when reading local logs",
    )
    parser.add_argument(
        "--max-bounded-tests",
        type=int,
        default=MAX_SELECTED_FILES,
        help=f"Maximum test-file count kept in module_to_tests (default {MAX_SELECTED_FILES})",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=DEFAULT_RUNTIME_MAP_PATH,
        help=f"Output JSON path (default {DEFAULT_RUNTIME_MAP_PATH})",
    )
    parser.add_argument(
        "--repo-root",
        type=Path,
        default=Path(__file__).resolve().parents[1],
        help="Repository root for verifying discovered unit tests and hashing snapshot files",
    )
    parser.add_argument(
        "--allow-incomplete",
        action="store_true",
        help="Allow measured test files to differ from currently discovered tests/",
    )
    args = parser.parse_args(argv)

    if args.run_id is not None:
        source_commit, test_to_modules = _fetch_run_logs(
            repo=args.repo,
            run_id=args.run_id,
            python_version=args.python_version,
        )
        run_id_meta: int | None = args.run_id
    else:
        log_paths: list[Path] = []
        if args.logs_dir is not None:
            log_paths = sorted(args.logs_dir.glob("*.log"))
        elif args.log_file:
            log_paths = list(args.log_file)
        test_to_modules = parse_log_files(log_paths)
        source_commit = args.source_commit
        run_id_meta = args.source_run_id_meta

    if not args.allow_incomplete:
        discovered = {
            p.relative_to(args.repo_root).as_posix()
            for p in discover_unit_test_files(args.repo_root / "tests")
        }
        missing = sorted(discovered - set(test_to_modules))
        if missing:
            print(
                f"ERROR: {len(missing)} discovered unit test file(s) missing from telemetry "
                f"(first 5: {missing[:5]}). Pass --allow-incomplete to override.",
                file=sys.stderr,
            )
            return 1

    payload = build_runtime_map(
        test_to_modules,
        source_run_id=run_id_meta,
        source_commit=source_commit,
        repo_root=args.repo_root,
        max_bounded_tests=args.max_bounded_tests,
    )
    rendered = render_runtime_map_json(payload)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(rendered, encoding="utf-8")
    print(
        f"Wrote {args.output} ({len(rendered.encode('utf-8'))} bytes): "
        f"{len(payload['measured_test_files'])} measured tests, "
        f"{len(payload['file_digests'])} tracked non-test digests, "
        f"{len(payload['module_to_tests'])} bounded modules, "
        f"{len(payload['unbounded_modules'])} unbounded modules."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
