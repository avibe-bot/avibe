"""Real-workflow wiring tests for bounded retries on hand-written git fetch steps."""

from __future__ import annotations

import json
import os
import re
import stat
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS_DIR = ROOT / ".github" / "workflows"
ACTIONS_DIR = ROOT / ".github" / "actions"

EXPECTED_FETCH_SITES: list[tuple[str, str, str]] = [
    ("actions/device-test-seed/action.yml", "composite", "step[0]"),
    ("ios-direct-interop.yml", "interop", "Require current merged dependency inputs"),
    ("ios-gate.yml", "ios-gate-verdict", "Fetch candidate commit objects for read-only policy verification"),
    ("ios-optional-pr.yml", "prepare", "Resolve and validate only_fixture_test against candidate test-owners.tsv"),
    ("ios-optional-pr.yml", "ios-optional-pr-verdict", "Fetch candidate commit objects for read-only policy verification"),
    ("iroh-android-gate.yml", "gate", "Check out pinned iroh-ffi commit"),
    ("iroh-apple-gate.yml", "gate", "Check out pinned iroh-ffi commit"),
    ("lint.yml", "sensitive-proof", "Identify a proposed channel manifest (including deletion)"),
    ("lint.yml", "unit-test-shards", "Fetch pinned writers for device upgrade tests"),
    ("lint.yml", "unit-test-shards", "Fetch a release from before SQLite migrations"),
    ("lint.yml", "model-hub-hosted-wire", "Detect an engine manifest change"),
    ("lint.yml", "model-hub-lifecycle-native", "Fetch pinned released caller source (not a candidate rehearsal)"),
    ("lint.yml", "macos-native-checks", "Fetch pinned released caller source (not a candidate rehearsal)"),
    ("model-hub-engine-bundled-qualification.yml", "hosted-wire", "Compare hosted passthrough with master packaged pin"),
    ("release_ai.yml", "release", "Preserve silent-update marker (tag annotation or existing release body)"),
    ("release_ai.yml", "release", "Recheck tag after build wait"),
]

GIT_FETCH_LINE_RE = re.compile(r"\bgit\b[^\n]*\bfetch\b")


def _load_workflow(name: str) -> dict[str, Any]:
    return yaml.safe_load((WORKFLOWS_DIR / name).read_text(encoding="utf-8"))


def _get_step(workflow_name: str, job_id: str, step_name: str) -> tuple[dict[str, Any], dict[str, Any]]:
    if workflow_name.startswith("actions/"):
        doc = yaml.safe_load((ROOT / ".github" / workflow_name).read_text(encoding="utf-8"))
        runs = doc["runs"]
        idx = int(step_name.removeprefix("step[").removesuffix("]"))
        return runs, runs["steps"][idx]
    doc = _load_workflow(workflow_name)
    job = doc["jobs"][job_id]
    matches = [step for step in job["steps"] if step.get("name") == step_name]
    assert len(matches) == 1, f"Expected 1 step named {step_name!r} in {workflow_name}:{job_id}, found {len(matches)}"
    return job, matches[0]


def _write_executable(path: Path, body: str) -> None:
    path.write_text(body, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


def _make_harness(
    tmp_path: Path,
    *,
    fail_codes: list[int],
    cat_file_e_rc: int = 0,
    rev_parse_map: dict[str, str] | None = None,
    show_output: str = '{"asset_release_tag":"v0.0.0-test"}\n',
) -> tuple[Path, Path, Path, Path, Path, Path]:
    """Create hermetic stub executables and log files for running real workflow step scripts."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    git_log = tmp_path / "git-log.jsonl"
    sleep_log = tmp_path / "sleep-log.jsonl"
    downstream_log = tmp_path / "downstream-log.jsonl"
    fetch_count_file = tmp_path / "fetch-count.txt"
    github_output = tmp_path / "github-output.txt"
    github_env = tmp_path / "github-env.txt"
    github_output.write_text("", encoding="utf-8")
    github_env.write_text("", encoding="utf-8")

    rev_map_json = json.dumps(rev_parse_map or {})
    fail_codes_json = json.dumps(fail_codes)

    _write_executable(
        bin_dir / "git",
        f"""#!{sys.executable}
import json, os, pathlib, sys

args = sys.argv[1:]
# Detect subcommand after optional -C <dir>
idx = 0
while idx < len(args) and args[idx] == "-C":
    idx += 2
subcmd = args[idx] if idx < len(args) else ""

entry = {{
    "subcmd": subcmd,
    "args": args,
    "cwd": os.getcwd(),
    "low_speed_limit": os.environ.get("GIT_HTTP_LOW_SPEED_LIMIT"),
    "low_speed_time": os.environ.get("GIT_HTTP_LOW_SPEED_TIME"),
}}
with open({str(git_log)!r}, "a", encoding="utf-8") as fh:
    fh.write(json.dumps(entry) + "\\n")

if subcmd == "fetch":
    count_path = pathlib.Path({str(fetch_count_file)!r})
    n = int(count_path.read_text(encoding="utf-8")) if count_path.exists() else 0
    count_path.write_text(str(n + 1), encoding="utf-8")
    fail_codes = {fail_codes_json}
    if n < len(fail_codes):
        sys.exit(fail_codes[n])
    sys.exit(0)

if subcmd == "cat-file":
    if "-e" in args:
        sys.exit({cat_file_e_rc})
    if "-t" in args:
        print("commit")
        sys.exit(0)
    sys.exit(0)

if subcmd == "rev-parse":
    rev_map = {rev_map_json}
    target = args[-1]
    print(rev_map.get(target, "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"))
    sys.exit(0)

if subcmd == "diff":
    # Return 0 (no diff) so downstream checks finish cleanly without extra steps.
    sys.exit(0)

if subcmd == "show":
    sys.stdout.write({show_output!r})
    sys.exit(0)

sys.exit(0)
""",
    )

    _write_executable(
        bin_dir / "sleep",
        f"""#!{sys.executable}
import json, sys
with open({str(sleep_log)!r}, "a", encoding="utf-8") as fh:
    fh.write(json.dumps(sys.argv[1:]) + "\\n")
""",
    )

    for tool in ("python3", "python", "gh", "jq", "sha256sum", "cmp"):
        _write_executable(
            bin_dir / tool,
            f"""#!{sys.executable}
import json, os, sys
with open({str(downstream_log)!r}, "a", encoding="utf-8") as fh:
    fh.write(json.dumps({{
        "tool": {tool!r},
        "args": sys.argv[1:],
        "low_speed_limit": os.environ.get("GIT_HTTP_LOW_SPEED_LIMIT"),
        "low_speed_time": os.environ.get("GIT_HTTP_LOW_SPEED_TIME"),
    }}) + "\\n")
if {tool!r} == "jq":
    print("v0.0.0-test")
elif {tool!r} == "sha256sum":
    print("0" * 64 + "  fixture")
elif {tool!r} == "gh":
    sys.exit(1)
sys.exit(0)
""",
        )

    return bin_dir, git_log, sleep_log, downstream_log, github_output, github_env


def _read_jsonl(path: Path) -> list[Any]:
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def _site_fixture(
    tmp_path: Path, workflow_name: str, job_id: str, step_name: str
) -> tuple[dict[str, str], dict[str, str], list[str], int, str]:
    """Return (extra_env, rev_parse_map, expected_fetch_argv, cat_file_e_rc, downstream_signal)."""
    runner_temp = tmp_path / "runner-temp"
    runner_temp.mkdir(exist_ok=True)
    extra_env: dict[str, str] = {"RUNNER_TEMP": str(runner_temp)}
    rev_map: dict[str, str] = {}
    cat_file_e_rc = 0
    downstream_signal = "git_after_fetch"

    if (workflow_name, job_id, step_name) == ("actions/device-test-seed/action.yml", "composite", "step[0]"):
        rev_map = {"refs/tags/v3.2.10^{commit}": "d65d94d61e15d8dc06d8971f85c49be150318d04"}
        expected_argv = ["fetch", "--no-tags", "--depth=1", "origin", "refs/tags/v3.2.10:refs/tags/v3.2.10"]
    elif (workflow_name, job_id, step_name) == (
        "lint.yml", "sensitive-proof", "Identify a proposed channel manifest (including deletion)"
    ):
        extra_env.update({"GITHUB_SHA": "1111111111111111111111111111111111111111", "EVENT_BASE": ""})
        expected_argv = ["fetch", "--no-tags", "--depth=2", "origin", "1111111111111111111111111111111111111111"]
    elif (workflow_name, job_id, step_name) == (
        "lint.yml", "unit-test-shards", "Fetch pinned writers for device upgrade tests"
    ):
        rev_map = {
            "refs/tags/gh-v3.2.12rc1^{commit}": "9fa6a36faa4aa14722533ab80045738b3ccbad82",
            "refs/tags/gh-v3.2.11rc7^{commit}": "c9bc6cdb239cc749e1056611124225b243289bbf",
            "refs/tags/v3.2.11^{commit}": "c9bc6cdb239cc749e1056611124225b243289bbf",
        }
        expected_argv = [
            "fetch", "--no-tags", "--depth=1", "origin",
            "refs/tags/gh-v3.2.12rc1:refs/tags/gh-v3.2.12rc1",
            "refs/tags/gh-v3.2.11rc7:refs/tags/gh-v3.2.11rc7",
            "refs/tags/v3.2.11:refs/tags/v3.2.11",
        ]
    elif (workflow_name, job_id, step_name) == (
        "lint.yml", "unit-test-shards", "Fetch a release from before SQLite migrations"
    ):
        rev_map = {"refs/tags/v1.0.0^{commit}": "fd7678278c4f703c84f3f026365d57e17e3cd0a6"}
        expected_argv = ["fetch", "--no-tags", "--depth=1", "origin", "refs/tags/v1.0.0:refs/tags/v1.0.0"]
    elif (workflow_name, job_id, step_name) == (
        "lint.yml", "model-hub-hosted-wire", "Detect an engine manifest change"
    ):
        extra_env.update({
            "GITHUB_EVENT_NAME": "pull_request",
            "BASE_SHA": "2222222222222222222222222222222222222222",
        })
        cat_file_e_rc = 1  # force cache miss so fetch runs
        expected_argv = ["fetch", "--no-tags", "--depth=1", "origin", "2222222222222222222222222222222222222222"]
    elif (workflow_name, job_id, step_name) in (
        ("lint.yml", "model-hub-lifecycle-native", "Fetch pinned released caller source (not a candidate rehearsal)"),
        ("lint.yml", "macos-native-checks", "Fetch pinned released caller source (not a candidate rehearsal)"),
    ):
        expected_argv = ["fetch", "--no-tags", "--depth=1", "origin", "ea402b8bc3ab5f7f29cc85b28f22aed17544cc2d"]
        downstream_signal = "none"
    elif (workflow_name, job_id, step_name) == (
        "release_ai.yml", "release", "Preserve silent-update marker (tag annotation or existing release body)"
    ):
        tag = "gh-v3.2.15rc99"
        sha = "3333333333333333333333333333333333333333"
        extra_env.update({
            "TAG": tag,
            "GH_TOKEN": "stub",
            "UNVERIFIED_LINE": "",
            "GITHUB_REPOSITORY": "avibe-bot/avibe",
            "GITHUB_RUN_ID": "42",
        })
        rev_map = {
            f"refs/tags/{tag}^{{commit}}": sha,
            "FETCH_HEAD": sha,
            f"{sha}^{{commit}}": sha,
        }
        (tmp_path / "release.md").write_text("Release notes\n", encoding="utf-8")
        expected_argv = ["fetch", "--no-tags", "--refmap=", "origin", f"refs/tags/{tag}"]
    elif (workflow_name, job_id, step_name) == (
        "release_ai.yml", "release", "Recheck tag after build wait"
    ):
        tag = "gh-v3.2.15rc99"
        sha = "4444444444444444444444444444444444444444"
        extra_env.update({"TAG": tag})
        rev_map = {"FETCH_HEAD^{commit}": sha, "HEAD": sha}
        expected_argv = ["fetch", "--no-tags", "origin", f"refs/tags/{tag}"]
    elif (workflow_name, job_id, step_name) in (
        ("ios-gate.yml", "ios-gate-verdict", "Fetch candidate commit objects for read-only policy verification"),
        ("ios-optional-pr.yml", "ios-optional-pr-verdict", "Fetch candidate commit objects for read-only policy verification"),
    ):
        sha = "5555555555555555555555555555555555555555"
        extra_env.update({"SOURCE_SHA": sha})
        expected_argv = ["fetch", "--no-tags", "--depth=1", "origin", sha]
    elif (workflow_name, job_id, step_name) == (
        "ios-optional-pr.yml", "prepare", "Resolve and validate only_fixture_test against candidate test-owners.tsv"
    ):
        wf_sha = "6666666666666666666666666666666666666666"
        src_sha = "7777777777777777777777777777777777777777"
        extra_env.update({"WORKFLOW_SHA": wf_sha, "SOURCE_SHA": src_sha})
        rev_map = {"HEAD": wf_sha}
        expected_argv = ["fetch", "--no-tags", "--depth=1", "origin", src_sha]
        downstream_signal = "tool"
    elif (workflow_name, job_id, step_name) == (
        "ios-direct-interop.yml", "interop", "Require current merged dependency inputs"
    ):
        expected_argv = ["fetch", "origin", "master"]
        downstream_signal = "tool"
    elif (workflow_name, job_id, step_name) == (
        "model-hub-engine-bundled-qualification.yml", "hosted-wire", "Compare hosted passthrough with master packaged pin"
    ):
        tag = "v0.0.0-test"
        cand_dir = tmp_path / "patches" / "model-hub-engine-candidates" / tag
        cand_dir.mkdir(parents=True)
        (cand_dir / "model-hub-engine-manifest.json").write_text('{"asset_release_tag":"v0.0.0-test"}\n', encoding="utf-8")
        extra_env.update({"ASSET_RELEASE_TAG": tag, "GITHUB_TOKEN": "stub"})
        expected_argv = ["fetch", "--no-tags", "--depth=1", "origin", "refs/heads/master"]
        downstream_signal = "tool"
    elif (workflow_name, job_id, step_name) in {
        ("iroh-android-gate.yml", "gate", "Check out pinned iroh-ffi commit"),
        ("iroh-apple-gate.yml", "gate", "Check out pinned iroh-ffi commit"),
    }:
        gate_dir = tmp_path / "gate"
        gate_dir.mkdir()
        commit = "8888888888888888888888888888888888888888"
        tag = "v0.99.0"
        (gate_dir / "versions.env").write_text(
            f'IROH_FFI_COMMIT="{commit}"\nIROH_FFI_TAG="{tag}"\n', encoding="utf-8"
        )
        extra_env.update({"IROH_GATE_DIR": str(gate_dir)})
        rev_map = {"HEAD": commit, f"{tag}^{{commit}}": commit}
        checkout_dir = str(runner_temp / "iroh-ffi")
        expected_argv = [
            "-C", checkout_dir, "fetch", "--depth=1", "origin", commit, f"refs/tags/{tag}:refs/tags/{tag}"
        ]
    else:
        raise AssertionError(f"Unhandled site: {(workflow_name, job_id, step_name)}")

    return extra_env, rev_map, expected_argv, cat_file_e_rc, downstream_signal


def test_workflow_git_fetch_inventory_is_complete_and_bash_compatible():
    found: list[tuple[str, str, str]] = []
    for path in sorted(WORKFLOWS_DIR.glob("*.yml")):
        doc = yaml.safe_load(path.read_text(encoding="utf-8"))
        for job_id, job in (doc.get("jobs") or {}).items():
            if not isinstance(job, dict):
                continue
            default_shell = ((job.get("defaults") or {}).get("run") or {}).get("shell")
            runs_on = str(job.get("runs-on", ""))
            for step in job.get("steps") or []:
                run = step.get("run")
                if isinstance(run, str) and GIT_FETCH_LINE_RE.search(run):
                    found.append((path.name, job_id, step.get("name", "")))
                    # Must not source any external fetch retry helper from the checked-out tree.
                    assert "source scripts/" not in run and ". scripts/" not in run
                    # Must explicitly use bash when the job can run on Windows (pwsh default).
                    step_shell = step.get("shell") or default_shell
                    if "windows" in runs_on.lower() or "matrix.runner" in runs_on:
                        assert step_shell == "bash", f"{path.name}:{job_id}:{step.get('name')} must set shell: bash"

    for path in sorted(ACTIONS_DIR.glob("*/action.yml")):
        doc = yaml.safe_load(path.read_text(encoding="utf-8"))
        for idx, step in enumerate((doc.get("runs") or {}).get("steps") or []):
            run = step.get("run")
            if isinstance(run, str) and GIT_FETCH_LINE_RE.search(run):
                found.append((f"actions/{path.parent.name}/action.yml", "composite", f"step[{idx}]"))
                assert "source scripts/" not in run and ". scripts/" not in run
                assert step.get("shell") == "bash", f"{path}: step[{idx}] must set shell: bash"

    assert sorted(found) == sorted(EXPECTED_FETCH_SITES)


@pytest.mark.parametrize(("workflow_name", "job_id", "step_name"), EXPECTED_FETCH_SITES)
@pytest.mark.parametrize("mode", ["first_success", "retry_recovery", "exhaustion"])
def test_handwritten_git_fetch_retry_wiring(tmp_path, workflow_name, job_id, step_name, mode):
    _, step = _get_step(workflow_name, job_id, step_name)
    command = step["run"]

    extra_env, rev_map, expected_argv, cat_file_e_rc, downstream_signal = _site_fixture(
        tmp_path, workflow_name, job_id, step_name
    )
    fail_codes = {
        "first_success": [],
        "retry_recovery": [128, 128],
        "exhaustion": [128, 128, 42],
    }[mode]

    bin_dir, git_log, sleep_log, downstream_log, github_output, github_env = _make_harness(
        tmp_path, fail_codes=fail_codes, cat_file_e_rc=cat_file_e_rc, rev_parse_map=rev_map
    )

    env = {
        "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
        "GITHUB_OUTPUT": str(github_output),
        "GITHUB_ENV": str(github_env),
        **extra_env,
    }
    # Deliberately omit GIT_HTTP_LOW_SPEED_* from outer env to prove each fetch sets 1/45 itself.
    result = subprocess.run(
        ["bash", "--noprofile", "--norc", "-e", "-o", "pipefail", "-c", command],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=15,
    )

    git_calls = _read_jsonl(git_log)
    fetch_calls = [c for c in git_calls if c["subcmd"] == "fetch"]
    sleep_calls = _read_jsonl(sleep_log)
    downstream_calls = _read_jsonl(downstream_log)

    expected_attempts = 1 if mode == "first_success" else 3
    assert len(fetch_calls) == expected_attempts, f"{workflow_name}:{step_name} {mode}: {result.stderr}"
    for call in fetch_calls:
        assert call["args"] == expected_argv
        assert call["low_speed_limit"] == "1"
        assert call["low_speed_time"] == "45"

    expected_sleeps = [] if mode == "first_success" else [["5"], ["10"]]
    assert sleep_calls == expected_sleeps

    if mode == "exhaustion":
        assert result.returncode == 42, f"Expected exact final exit code 42, got {result.returncode}: {result.stderr}"
        # No git command after the last failed fetch and no downstream tool execution.
        last_fetch_idx = max(i for i, c in enumerate(git_calls) if c["subcmd"] == "fetch")
        assert git_calls[last_fetch_idx + 1 :] == []
        assert downstream_calls == []
        assert github_output.read_text(encoding="utf-8") == ""
        assert github_env.read_text(encoding="utf-8") == ""
    else:
        assert result.returncode == 0, f"{workflow_name}:{step_name} {mode}: {result.stdout}\n{result.stderr}"
        last_fetch_idx = max(i for i, c in enumerate(git_calls) if c["subcmd"] == "fetch")
        post_fetch_git = git_calls[last_fetch_idx + 1 :]
        if downstream_signal == "git_after_fetch":
            assert post_fetch_git, f"Expected post-fetch git command for {workflow_name}:{step_name}"
        elif downstream_signal == "tool":
            assert downstream_calls, f"Expected downstream tool call for {workflow_name}:{step_name}"
        # Inline 1/45 env must not leak to downstream commands.
        for call in post_fetch_git:
            assert call["low_speed_limit"] is None
            assert call["low_speed_time"] is None
        for call in downstream_calls:
            assert call["low_speed_limit"] is None
            assert call["low_speed_time"] is None


@pytest.mark.parametrize("event_name,cat_file_e_rc", [("push", 1), ("pull_request", 0)])
def test_hosted_wire_manifest_guard_skips_fetch(tmp_path, event_name, cat_file_e_rc):
    _, step = _get_step("lint.yml", "model-hub-hosted-wire", "Detect an engine manifest change")
    bin_dir, git_log, sleep_log, _, github_output, github_env = _make_harness(
        tmp_path, fail_codes=[128, 128, 128], cat_file_e_rc=cat_file_e_rc
    )
    env = {
        "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
        "GITHUB_EVENT_NAME": event_name,
        "BASE_SHA": "2222222222222222222222222222222222222222",
        "GITHUB_OUTPUT": str(github_output),
        "GITHUB_ENV": str(github_env),
    }
    result = subprocess.run(
        ["bash", "--noprofile", "--norc", "-e", "-o", "pipefail", "-c", step["run"]],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert result.returncode == 0, result.stderr
    git_calls = _read_jsonl(git_log)
    assert [c for c in git_calls if c["subcmd"] == "fetch"] == []
    assert _read_jsonl(sleep_log) == []
    assert "changed=false" in github_output.read_text(encoding="utf-8")


def test_ios_optional_pr_same_sha_guard_skips_fetch(tmp_path):
    _, step = _get_step(
        "ios-optional-pr.yml", "prepare", "Resolve and validate only_fixture_test against candidate test-owners.tsv"
    )
    sha = "6666666666666666666666666666666666666666"
    bin_dir, git_log, sleep_log, downstream_log, github_output, github_env = _make_harness(
        tmp_path, fail_codes=[128, 128, 128], rev_parse_map={"HEAD": sha}
    )
    env = {
        "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
        "WORKFLOW_SHA": sha,
        "SOURCE_SHA": sha,
        "GITHUB_OUTPUT": str(github_output),
        "GITHUB_ENV": str(github_env),
    }
    result = subprocess.run(
        ["bash", "--noprofile", "--norc", "-e", "-o", "pipefail", "-c", step["run"]],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert result.returncode == 0, result.stderr
    git_calls = _read_jsonl(git_log)
    assert [c for c in git_calls if c["subcmd"] == "fetch"] == []
    assert _read_jsonl(sleep_log) == []
    assert len(_read_jsonl(downstream_log)) == 1


def test_device_test_seed_pin_mismatch_fails_closed_without_retrying_fetch(tmp_path):
    _, step = _get_step("actions/device-test-seed/action.yml", "composite", "step[0]")
    bin_dir, git_log, sleep_log, _, github_output, github_env = _make_harness(
        tmp_path,
        fail_codes=[],
        rev_parse_map={"refs/tags/v3.2.10^{commit}": "0" * 40},
    )
    env = {
        "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
        "GITHUB_OUTPUT": str(github_output),
        "GITHUB_ENV": str(github_env),
    }
    result = subprocess.run(
        ["bash", "--noprofile", "--norc", "-e", "-o", "pipefail", "-c", step["run"]],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert result.returncode != 0
    git_calls = _read_jsonl(git_log)
    assert len([c for c in git_calls if c["subcmd"] == "fetch"]) == 1
    assert _read_jsonl(sleep_log) == []
