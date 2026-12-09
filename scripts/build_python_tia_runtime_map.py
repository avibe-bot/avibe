#!/usr/bin/env python3
"""Build a compact deterministic Python TIA runtime module map from master metrics.

Reads one or more JSONL metric files produced by `scripts/ci_unit_test_lanes.py`
and `scripts/ci_pytest_metrics.py` (`CI_TEST_METRICS_MODULES=1`,
`CI_TEST_METRICS_FILE=...`) and writes `python-tia-runtime-map.json`:

- `schema_version`: 1
- `source_commit`: `$GITHUB_SHA` (or `--source-commit`)
- `source_run_id`: `$GITHUB_RUN_ID` (or `--source-run-id`)
- `max_tests_per_module`: bounded threshold (default 80, matching `MAX_SELECTED_FILES`)
- `measured_test_files`: sorted list of observed unit test files
- `prefork_baseline_modules`: sorted list of repo `.py` files imported before fork
- `unbounded_modules`: sorted list of repo `.py` files in `prefork_baseline_modules`
  or observed in more than `max_tests_per_module` test files
- `module_to_tests`: `{repo_py: [idx, ...]}` sorted integer indices into
  `measured_test_files` for bounded modules (`1..max_tests_per_module` tests)
- `stats`: summary counters

Stdlib-only so the master publish job runs without installing dependencies.
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys

SCHEMA_VERSION = 1
DEFAULT_MAX_TESTS_PER_MODULE = 80
_METRICS_PREFIX = "CI_TEST_METRICS "
_BASELINE_PREFIX = "CI_TEST_METRICS_BASELINE "
_EXCLUDED_MODULE_PARTS = frozenset({
    ".venv",
    "venv",
    "node_modules",
    "__pycache__",
    ".git",
    "_tmp",
})


class MetricsMapError(ValueError):
    """Raised when input metrics are missing, incomplete, or malformed."""


def _normalize_rel_py_path(raw: object, *, field: str, source: str) -> str:
    if not isinstance(raw, str):
        raise MetricsMapError(f"{source}: {field} entry must be a string, got {type(raw).__name__}")
    rel = raw.strip().removeprefix("./")
    if not rel or not rel.endswith(".py"):
        raise MetricsMapError(f"{source}: {field} entry must be a repo-relative .py path, got {raw!r}")
    if rel.startswith("/") or "\\" in rel:
        raise MetricsMapError(f"{source}: {field} entry must be POSIX repo-relative, got {raw!r}")
    parts = rel.split("/")
    if any(part in ("", ".", "..") for part in parts):
        raise MetricsMapError(f"{source}: {field} entry has invalid path segment, got {raw!r}")
    return rel


def _is_excluded_module(rel: str) -> bool:
    if rel.startswith("tests/e2e/"):
        return True
    return any(part in _EXCLUDED_MODULE_PARTS for part in rel.split("/"))


def discover_input_files(raw_inputs: list[Path]) -> list[Path]:
    """Expand files and directories (recursively finding `*.jsonl`) deterministically."""
    if not raw_inputs:
        raise MetricsMapError("At least one input JSONL file or directory is required")
    discovered: list[Path] = []
    seen: set[Path] = set()
    for path in raw_inputs:
        if not path.exists():
            raise MetricsMapError(f"Input path does not exist: {path}")
        if path.is_dir():
            matches = sorted(p for p in path.rglob("*.jsonl") if p.is_file())
            for match in matches:
                resolved = match.resolve()
                if resolved not in seen:
                    seen.add(resolved)
                    discovered.append(match)
        elif path.is_file():
            resolved = path.resolve()
            if resolved not in seen:
                seen.add(resolved)
                discovered.append(path)
        else:
            raise MetricsMapError(f"Input path is neither a regular file nor directory: {path}")
    if not discovered:
        raise MetricsMapError("No JSONL metric files found in provided inputs")
    return sorted(discovered, key=lambda p: p.as_posix())


def _parse_jsonl_line(raw_line: str, *, source: str) -> dict:
    line = raw_line.strip()
    if line.startswith(_BASELINE_PREFIX):
        line = line.removeprefix(_BASELINE_PREFIX).strip()
    elif line.startswith(_METRICS_PREFIX):
        line = line.removeprefix(_METRICS_PREFIX).strip()
    try:
        decoded = json.loads(line)
    except json.JSONDecodeError as exc:
        raise MetricsMapError(f"{source}: corrupt JSON line: {exc}") from exc
    if not isinstance(decoded, dict):
        raise MetricsMapError(f"{source}: expected JSON object, got {type(decoded).__name__}")
    return decoded


def build_runtime_map(
    input_paths: list[Path],
    *,
    source_commit: str = "",
    source_run_id: str = "",
    max_tests_per_module: int = DEFAULT_MAX_TESTS_PER_MODULE,
    expected_input_files: int | None = None,
) -> dict:
    """Aggregate one or more shard JSONL metric files into a compact runtime map."""
    if max_tests_per_module < 1:
        raise MetricsMapError(f"max_tests_per_module must be >= 1, got {max_tests_per_module}")
    files = discover_input_files(input_paths)
    if expected_input_files is not None and len(files) != expected_input_files:
        raise MetricsMapError(
            f"Expected {expected_input_files} JSONL metric file(s), found {len(files)}: "
            + ", ".join(p.as_posix() for p in files)
        )

    prefork_baseline: set[str] = set()
    per_test_modules: dict[str, set[str]] = {}
    per_test_child_counts: dict[str, int] = {}

    for file_path in files:
        try:
            text = file_path.read_text(encoding="utf-8")
        except OSError as exc:
            raise MetricsMapError(f"Failed to read {file_path}: {exc}") from exc
        for line_no, raw_line in enumerate(text.splitlines(), start=1):
            if not raw_line.strip():
                continue
            source = f"{file_path}:{line_no}"
            record = _parse_jsonl_line(raw_line, source=source)

            record_type = record.get("record_type")
            is_baseline = record_type == "baseline" or (
                record_type is None and "prefork_baseline_modules" in record and "file" not in record
            )
            if is_baseline:
                raw_baseline = record.get("prefork_baseline_modules")
                if not isinstance(raw_baseline, list):
                    raise MetricsMapError(f"{source}: prefork_baseline_modules must be a list")
                for entry in raw_baseline:
                    rel = _normalize_rel_py_path(entry, field="prefork_baseline_modules", source=source)
                    if not _is_excluded_module(rel):
                        prefork_baseline.add(rel)
                continue

            if "file" not in record:
                raise MetricsMapError(f"{source}: unrecognized metrics record (missing 'file' or baseline marker)")

            test_file = _normalize_rel_py_path(record["file"], field="file", source=source)
            raw_modules = record.get("loaded_repo_modules")
            if not isinstance(raw_modules, list):
                raise MetricsMapError(
                    f"{source}: test record for {test_file} is missing a list 'loaded_repo_modules'"
                )
            child_count_raw = record.get("child_process_count", 0)
            if isinstance(child_count_raw, bool) or not isinstance(child_count_raw, int) or child_count_raw < 0:
                raise MetricsMapError(
                    f"{source}: child_process_count must be a non-negative integer, got {child_count_raw!r}"
                )

            modules = per_test_modules.setdefault(test_file, set())
            for entry in raw_modules:
                rel = _normalize_rel_py_path(entry, field="loaded_repo_modules", source=source)
                if not _is_excluded_module(rel):
                    modules.add(rel)
            prev_count = per_test_child_counts.get(test_file, 0)
            per_test_child_counts[test_file] = max(prev_count, child_count_raw)

    if not per_test_modules:
        raise MetricsMapError("No test file metric records found across provided inputs")

    measured_test_files = sorted(per_test_modules)
    test_index = {path: idx for idx, path in enumerate(measured_test_files)}

    module_indices: dict[str, set[int]] = {}
    for test_file, modules in per_test_modules.items():
        idx = test_index[test_file]
        for mod in modules:
            module_indices.setdefault(mod, set()).add(idx)

    all_modules = sorted(set(module_indices) | prefork_baseline)
    unbounded_modules: list[str] = []
    module_to_tests: dict[str, list[int]] = {}

    for mod in all_modules:
        indices = sorted(module_indices.get(mod, ()))
        if mod in prefork_baseline or len(indices) > max_tests_per_module:
            unbounded_modules.append(mod)
        elif indices:
            module_to_tests[mod] = indices

    total_child_processes = sum(per_test_child_counts.values())
    tests_with_child_processes = sum(1 for count in per_test_child_counts.values() if count > 0)

    return {
        "schema_version": SCHEMA_VERSION,
        "source_commit": source_commit,
        "source_run_id": source_run_id,
        "max_tests_per_module": max_tests_per_module,
        "measured_test_files": measured_test_files,
        "prefork_baseline_modules": sorted(prefork_baseline),
        "unbounded_modules": unbounded_modules,
        "module_to_tests": module_to_tests,
        "stats": {
            "input_files": len(files),
            "measured_test_file_count": len(measured_test_files),
            "total_child_processes": total_child_processes,
            "tests_with_child_processes": tests_with_child_processes,
            "prefork_baseline_module_count": len(prefork_baseline),
            "bounded_module_count": len(module_to_tests),
            "unbounded_module_count": len(unbounded_modules),
            "total_module_count": len(module_to_tests) + len(unbounded_modules),
        },
    }


def format_summary(runtime_map: dict, *, output_bytes: int | None = None) -> str:
    """Format a compact Markdown summary for stdout and `$GITHUB_STEP_SUMMARY`."""
    stats = runtime_map["stats"]
    lines = [
        "### Python TIA Runtime Map Summary",
        "",
        "| Metric | Value |",
        "| --- | ---: |",
        f"| Source commit | `{runtime_map.get('source_commit') or 'local'}` |",
        f"| Source run ID | `{runtime_map.get('source_run_id') or 'local'}` |",
        f"| Input JSONL files | {stats['input_files']} |",
        f"| Measured test files | {stats['measured_test_file_count']} |",
        f"| Child Python processes captured | {stats['total_child_processes']} (across {stats['tests_with_child_processes']} test file(s)) |",
        f"| Prefork baseline modules (unbounded) | {stats['prefork_baseline_module_count']} |",
        f"| Bounded modules (1..{runtime_map['max_tests_per_module']} tests) | {stats['bounded_module_count']} |",
        f"| Unbounded modules | {stats['unbounded_module_count']} |",
        f"| Total tracked modules | {stats['total_module_count']} |",
    ]
    if output_bytes is not None:
        lines.append(f"| Artifact JSON size | {output_bytes} bytes |")
    lines.append("")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "inputs",
        nargs="+",
        type=Path,
        help="One or more shard JSONL files or directories containing *.jsonl metric files.",
    )
    parser.add_argument(
        "--out",
        required=True,
        type=Path,
        help="Destination path for python-tia-runtime-map.json.",
    )
    parser.add_argument(
        "--source-commit",
        default=os.environ.get("GITHUB_SHA", ""),
        help="Commit SHA that produced the telemetry (default: $GITHUB_SHA).",
    )
    parser.add_argument(
        "--source-run-id",
        default=os.environ.get("GITHUB_RUN_ID", ""),
        help="GitHub Actions run ID that produced the telemetry (default: $GITHUB_RUN_ID).",
    )
    parser.add_argument(
        "--max-tests-per-module",
        type=int,
        default=DEFAULT_MAX_TESTS_PER_MODULE,
        help=f"Maximum tests per module before marking unbounded (default: {DEFAULT_MAX_TESTS_PER_MODULE}).",
    )
    parser.add_argument(
        "--expected-input-files",
        type=int,
        default=None,
        help="Fail closed unless exactly this many JSONL input files are found.",
    )
    parser.add_argument(
        "--step-summary",
        type=Path,
        default=None,
        help="Optional Markdown summary file to append to (defaults to $GITHUB_STEP_SUMMARY if set).",
    )
    args = parser.parse_args(argv)

    try:
        runtime_map = build_runtime_map(
            args.inputs,
            source_commit=args.source_commit,
            source_run_id=args.source_run_id,
            max_tests_per_module=args.max_tests_per_module,
            expected_input_files=args.expected_input_files,
        )
    except MetricsMapError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    serialized = json.dumps(runtime_map, sort_keys=True, separators=(",", ":")) + "\n"
    encoded = serialized.encode("utf-8")
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_bytes(encoded)

    summary = format_summary(runtime_map, output_bytes=len(encoded))
    print(summary, flush=True)

    summary_path = args.step_summary
    if summary_path is None:
        env_summary = os.environ.get("GITHUB_STEP_SUMMARY", "").strip()
        if env_summary:
            summary_path = Path(env_summary)
    if summary_path is not None:
        summary_path.parent.mkdir(parents=True, exist_ok=True)
        with open(summary_path, "a", encoding="utf-8") as fh:
            fh.write(summary)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
