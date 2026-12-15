"""Contract, dispatch, and hermetic execution tests for ios-optional-pr design_frames mode."""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
import textwrap

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW_PATH = ROOT / ".github/workflows/ios-optional-pr.yml"

SAMPLE_FRAME_IDS = (
    "composer/hold-glass/before-rc10-webkit,"
    "composer/hold-glass/after-holding-webkit,"
    "composer/hold-glass/after-locked-webkit,"
    "composer/hold-glass/after-cancel-webkit"
)
DESIGN_FRAME_IDS_RE = re.compile(r"^[a-z0-9][a-z0-9/_-]{0,80}(,[a-z0-9][a-z0-9/_-]{0,80}){0,7}$")
CLOSED_COUNT_LINE_RE = re.compile(r"^\[frames\] source=[0-9a-f]{12} ids=[0-9]+ captured=[0-9]+ expected=[0-9]+$")
CLOSED_PROBE_LINE_RE = re.compile(r"^\[frames\] probe server_http=([0-9]{3}|err) server_bytes=[0-9]+ sim_state=[A-Za-z0-9_-]+$")
CLOSED_RESULT_LINE_RE = re.compile(
    r"^\[frames\] result=(passed|failed) reason=(none|build|serve|boot|open|screenshot|upload)"
    r"(?: boot_phase=(create|boot|bootstatus|launch_safari)"
    r"| open_phase=(server_probe|launch_safari|openurl|settle|screenshot) open_index=[0-9]+ open_rc=-?[0-9]+)?$"
)
CLOSED_DIAG_LINE_RE = re.compile(r"^\[frames-diag\] [\x20-\x7e]{1,200}$")
PNG_BYTES = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16


def _load_workflow() -> tuple[str, dict]:
    raw = WORKFLOW_PATH.read_text(encoding="utf-8")
    return raw, yaml.safe_load(raw)


def _step_by_id(job: dict, step_id: str) -> dict:
    return next(step for step in job["steps"] if step.get("id") == step_id)


def _step_by_name(job: dict, name: str) -> dict:
    return next(step for step in job["steps"] if step.get("name") == name)


def test_design_frames_workflow_contract_and_credential_boundary() -> None:
    raw, wf = _load_workflow()
    triggers = wf.get(True) or wf.get("on")
    assert set(triggers) == {"workflow_dispatch"}
    inputs = triggers["workflow_dispatch"]["inputs"]

    assert inputs["design_frames"]["type"] == "boolean"
    assert inputs["design_frames"]["required"] is False
    assert inputs["design_frames"]["default"] is False

    assert inputs["design_frame_ids"]["type"] == "string"
    assert inputs["design_frame_ids"]["required"] is False
    assert inputs["design_frame_ids"]["default"] == ""
    assert DESIGN_FRAME_IDS_RE.fullmatch(SAMPLE_FRAME_IDS)

    # Entire workflow stays credential-free: no environment or secrets references.
    assert "environment" not in wf
    assert not re.search(r"\bsecrets\s*\.", raw)

    jobs = wf["jobs"]
    # Existing shard and fixture job conditions remain unchanged.
    assert " ".join(jobs["gate-build"]["if"].split()) == (
        "needs.prepare.result == 'success' && needs.prepare.outputs.execution_mode == 'shards'"
    )
    assert " ".join(jobs["gate-shard"]["if"].split()) == (
        "needs.prepare.outputs.execution_mode == 'shards' && "
        "needs.gate-build.result == 'success' && "
        "needs.gate-build.outputs.plan != '' && "
        "needs.gate-build.outputs.products != '' && "
        "needs.gate-build.outputs.build_attempt != ''"
    )
    assert " ".join(jobs["ios-optional-pr-verdict"]["if"].split()) == (
        "always() && needs.prepare.result == 'success' && needs.prepare.outputs.execution_mode == 'shards'"
    )
    assert " ".join(jobs["fixture-test"]["if"].split()) == (
        "needs.prepare.result == 'success' && needs.prepare.outputs.execution_mode == 'fixture'"
    )

    df_job = jobs["design-frames"]
    assert df_job["needs"] == "prepare"
    assert df_job["runs-on"] == "xcode-27"
    assert df_job["timeout-minutes"] >= 30
    assert df_job["permissions"] == {"contents": "read"}
    assert "environment" not in df_job
    assert "strategy" not in df_job
    assert "secrets" not in yaml.safe_dump(df_job)

    capture_step = _step_by_id(df_job, "capture")
    assert capture_step["timeout-minutes"] >= 20
    assert '["xcrun", "simctl", "bootstatus", sim_id, "-b"], 600' in capture_step["run"]
    assert '"--noproxy"' in capture_step["run"] and '"%{http_code} %{size_download}"' in capture_step["run"]

    # Untrusted string inputs are passed only via env, never interpolated in run:.
    for job_name, job_cfg in jobs.items():
        for step in job_cfg.get("steps", []):
            run_body = step.get("run", "")
            assert "inputs.design_frame_ids" not in run_body, (job_name, step.get("name"))
            assert "inputs.only_fixture_test" not in run_body, (job_name, step.get("name"))

    # Checkout in design-frames must not persist GITHUB_TOKEN before untrusted npm ci / design:build.
    df_checkouts = [s for s in df_job["steps"] if s.get("uses", "").startswith("actions/checkout@")]
    assert len(df_checkouts) == 1
    assert df_checkouts[0]["with"].get("persist-credentials") is False

    # Build step chains commands explicitly (no silent set -e masking in `if ! (...)`) and validates frames.
    build_run = _step_by_id(df_job, "build")["run"]
    assert "cd ui && npm ci" in build_run
    assert "cd ui && npm run design:build" in build_run
    assert "ssrLoadModule('/design/registry.ts')" in build_run
    assert "frame.hover" in build_run and "frame.press" in build_run and "frame.keyHold" in build_run

    # Exactly one upload-artifact step, restricted strictly to the frames PNG glob.
    uploads = [
        (idx, step)
        for idx, step in enumerate(df_job["steps"])
        if step.get("uses", "").startswith("actions/upload-artifact@")
    ]
    assert len(uploads) == 1
    upload_idx, upload_step = uploads[0]
    assert upload_step["with"]["name"] == "ios-design-frames-${{ needs.prepare.outputs.source_sha_short }}"
    assert upload_step["with"]["path"] == "${{ runner.temp }}/frames/*.png"
    assert upload_step["with"]["retention-days"] == 3
    assert upload_step["with"]["if-no-files-found"] == "error"

    # Cleanup + closed log step runs always() after upload.
    cleanup_idx = len(df_job["steps"]) - 1
    cleanup_step = df_job["steps"][cleanup_idx]
    assert cleanup_idx > upload_idx
    assert cleanup_step["if"] == "always()"

    # Every embedded Python heredoc in ios-optional-pr.yml compiles cleanly.
    heredoc_count = 0
    for job_cfg in jobs.values():
        for step in job_cfg.get("steps", []):
            run_body = step.get("run", "")
            for match in re.finditer(r"<<'PY'\n(.*?)\nPY(?:\n|$)", run_body, flags=re.DOTALL):
                compile(textwrap.dedent(match.group(1)), "<workflow-py>", "exec")
                heredoc_count += 1
    assert heredoc_count >= 3


@pytest.mark.parametrize(
    "frame_ids,valid",
    [
        ("composer/hold-glass/before-rc10-webkit", True),
        (SAMPLE_FRAME_IDS, True),
        (",".join(f"group/frame-{i}" for i in range(8)), True),
        ("a/" + "b" * 79, True),
        ("", False),
        ("frame-without-slash", False),
        ("composer/trailing-slash/", False),
        ("composer//double-slash", False),
        (",".join(f"group/frame-{i}" for i in range(9)), False),
        ("a/" + "b" * 80, False),
        ("Composer/hold-glass/before", False),
        ("/leading-slash/name", False),
        ("-leading-dash/name", False),
        ("composer/../escape", False),
        ("composer/with space", False),
        ("composer/semi;id", False),
        ("composer/query?x=1", False),
        ("group/frame-1,", False),
        ("group/frame-1,,group/frame-2", False),
    ],
)
def test_design_frames_prepare_id_regex_and_modes(tmp_path: Path, frame_ids: str, valid: bool) -> None:
    _, wf = _load_workflow()
    dispatch_step = _step_by_id(wf["jobs"]["prepare"], "dispatch")
    source_sha = "2f0faa2a76db1638170b7c746f2c9dab623bb9bd"
    workflow_sha = "f" * 40
    gh_out = tmp_path / "out"

    env = {
        **os.environ,
        "GITHUB_EVENT_NAME": "workflow_dispatch",
        "GITHUB_REF": "refs/heads/ci/ios-design-frames",
        "GITHUB_SHA": workflow_sha,
        "INPUT_SOURCE_SHA": source_sha,
        "INPUT_ONLY_FIXTURE_TEST": "",
        "INPUT_DESIGN_FRAMES": "true",
        "INPUT_DESIGN_FRAME_IDS": frame_ids,
        "GITHUB_OUTPUT": str(gh_out),
    }
    res = subprocess.run(["bash", "-e", "-c", dispatch_step["run"]], env=env, capture_output=True, text=True)
    if valid:
        assert res.returncode == 0, res.stderr
        outs = dict(line.split("=", 1) for line in gh_out.read_text(encoding="utf-8").splitlines())
        assert outs["source_sha"] == source_sha
        assert outs["source_sha_short"] == source_sha[:12]
        assert outs["execution_mode"] == "design-frames"
        assert outs["needs_fixture_resolve"] == "false"
        assert outs["design_frame_ids"] == frame_ids
    else:
        assert res.returncode != 0


def test_design_frames_prepare_ref_and_mutual_exclusion_guards(tmp_path: Path) -> None:
    _, wf = _load_workflow()
    dispatch_step = _step_by_id(wf["jobs"]["prepare"], "dispatch")
    source_sha = "2f0faa2a76db1638170b7c746f2c9dab623bb9bd"
    workflow_sha = "e" * 40

    def run_dispatch(
        *,
        ref: str,
        design_frames: str,
        only_fixture: str = "",
        frame_ids: str = SAMPLE_FRAME_IDS,
    ) -> tuple[subprocess.CompletedProcess[str], Path]:
        gh_out = tmp_path / f"out-{abs(hash((ref, design_frames, only_fixture, frame_ids)))}"
        gh_out.unlink(missing_ok=True)
        env = {
            **os.environ,
            "GITHUB_EVENT_NAME": "workflow_dispatch",
            "GITHUB_REF": ref,
            "GITHUB_SHA": workflow_sha,
            "INPUT_SOURCE_SHA": source_sha,
            "INPUT_ONLY_FIXTURE_TEST": only_fixture,
            "INPUT_DESIGN_FRAMES": design_frames,
            "INPUT_DESIGN_FRAME_IDS": frame_ids,
            "GITHUB_OUTPUT": str(gh_out),
        }
        return subprocess.run(["bash", "-e", "-c", dispatch_step["run"]], env=env, capture_output=True, text=True), gh_out

    # design_frames=false on master still selects shards even when default design_frame_ids is present.
    res, gh_out = run_dispatch(ref="refs/heads/master", design_frames="false")
    assert res.returncode == 0, res.stderr
    outs = dict(line.split("=", 1) for line in gh_out.read_text(encoding="utf-8").splitlines())
    assert outs["execution_mode"] == "shards"
    assert outs["design_frame_ids"] == ""

    # design_frames=false on a PR branch is still refused (master-only guard intact).
    res, _ = run_dispatch(ref="refs/heads/ci/ios-design-frames", design_frames="false")
    assert res.returncode != 0

    # design_frames=true combined with only_fixture_test (named or whitespace) is refused.
    for fixture_val in ("ShowHomeFixtureUITests.testShowHome", "   "):
        res, _ = run_dispatch(ref="refs/heads/master", design_frames="true", only_fixture=fixture_val)
        assert res.returncode != 0

    # design_frames=true requires explicit non-empty design_frame_ids.
    res, _ = run_dispatch(ref="refs/heads/ci/ios-design-frames", design_frames="true", frame_ids="")
    assert res.returncode != 0
    assert "explicit design_frame_ids" in res.stderr

    # design_frames=true requires a branch ref under refs/heads/.
    for bad_ref in ("refs/tags/v1.0.0", "refs/heads/", "refs/pull/1/merge"):
        res, _ = run_dispatch(ref=bad_ref, design_frames="true")
        assert res.returncode != 0

    # Non-boolean flag value is refused.
    res, _ = run_dispatch(ref="refs/heads/master", design_frames="yes")
    assert res.returncode != 0


def _write_fake_apple_tools(
    bin_dir: Path,
    log_file: Path,
    *,
    xcode_version: str = "Xcode 27.2\nBuild version 27B1\n",
    sdk_version: str = "27.2\n",
    include_pro_max: bool = True,
    sim_state: str = "Booted",
    list_devices_mode: str = "present",
    fail_openurl: bool = False,
    openurl_stderr: str = "",
    bad_screenshot: bool = False,
) -> None:
    bin_dir.mkdir(parents=True, exist_ok=True)
    sim_udid = "11111111-2222-4333-8444-555555555555"

    xcodebuild = bin_dir / "xcodebuild"
    xcodebuild.write_text(
        f"#!{sys.executable}\nimport sys\nsys.stdout.write({xcode_version!r})\n",
        encoding="utf-8",
    )
    xcodebuild.chmod(0o755)

    devices = []
    if include_pro_max:
        devices.append(
            {
                "name": "iPhone 18 Pro Max",
                "udid": "AAAAAAAA-BBBB-4CCC-8DDD-EEEEEEEEEEEE",
                "isAvailable": True,
                "deviceTypeIdentifier": "com.apple.CoreSimulator.SimDeviceType.iPhone-18-Pro-Max",
            }
        )
    devices.append(
        {
            "name": "iPhone 18 Pro",
            "udid": "99999999-BBBB-4CCC-8DDD-EEEEEEEEEEEE",
            "isAvailable": True,
            "deviceTypeIdentifier": "com.apple.CoreSimulator.SimDeviceType.iPhone-18-Pro",
        }
    )
    inventory = json.dumps({"devices": {"com.apple.CoreSimulator.SimRuntime.iOS-27-2": devices}})
    all_devices_list = list(devices)
    if list_devices_mode == "present":
        all_devices_list.append(
            {"name": "design-frames-test", "udid": sim_udid, "state": sim_state, "isAvailable": True}
        )
    all_devices = json.dumps({"devices": {"com.apple.CoreSimulator.SimRuntime.iOS-27-2": all_devices_list}})
    if list_devices_mode == "bad_json":
        all_devices = "not-valid-json{"

    xcrun = bin_dir / "xcrun"
    xcrun.write_text(
        textwrap.dedent(
            f"""\
            #!{sys.executable}
            import json
            from pathlib import Path
            import sys
            import urllib.request

            args = sys.argv[1:]
            log_file = Path({str(log_file)!r})
            with log_file.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(args) + "\\n")

            if args == ["--sdk", "iphonesimulator", "--show-sdk-version"]:
                sys.stdout.write({sdk_version!r})
                raise SystemExit(0)

            if args[:4] == ["simctl", "list", "devices", "available"]:
                sys.stdout.write({inventory!r})
                raise SystemExit(0)

            if args[:4] == ["simctl", "list", "devices", "--json"]:
                if {list_devices_mode!r} == "fail_rc":
                    raise SystemExit(1)
                sys.stdout.write({all_devices!r})
                raise SystemExit(0)

            if args[:2] == ["simctl", "create"]:
                sys.stdout.write("{sim_udid}\\n")
                raise SystemExit(0)

            if args[:2] == ["simctl", "openurl"]:
                if {fail_openurl!r}:
                    if {openurl_stderr!r}:
                        sys.stderr.write({openurl_stderr!r})
                    raise SystemExit(1)
                opener = urllib.request.build_opener(urllib.request.ProxyHandler({{}}))
                with opener.open(args[3], timeout=2.0) as resp:
                    if resp.status != 200:
                        raise SystemExit(1)
                raise SystemExit(0)

            if args[:2] == ["simctl", "io"] and len(args) == 5 and args[3] == "screenshot":
                out_path = Path(args[4])
                if {bad_screenshot!r}:
                    out_path.write_bytes(b"not-a-png")
                else:
                    out_path.write_bytes({PNG_BYTES!r})
                raise SystemExit(0)

            raise SystemExit(0)
            """
        ),
        encoding="utf-8",
    )
    xcrun.chmod(0o755)

    # Cap fake-Safari settle sleeps (>= 1s) when executing the workflow capture
    # heredoc against the fake Apple tools above, while preserving real short
    # HTTP readiness polls (0.25s), SIGTERM grace waits (0.5s), and real
    # sys.executable for the loopback http.server subprocess.
    py_shim = bin_dir / "python3"
    py_shim.write_text(
        textwrap.dedent(
            f"""\
            #!{sys.executable}
            import os
            import sys
            import time

            if sys.argv[1:] == ["-I", "-"]:
                _real_sleep = time.sleep
                time.sleep = lambda seconds: _real_sleep(0.01 if float(seconds) >= 1.0 else float(seconds))
                exec(compile(sys.stdin.read(), "<workflow-capture>", "exec"), {{"__name__": "__main__"}})
            else:
                os.execv(sys.executable, [sys.executable, *sys.argv[1:]])
            """
        ),
        encoding="utf-8",
    )
    py_shim.chmod(0o755)


def test_design_frames_capture_and_cleanup_happy_path_closed_log(tmp_path: Path) -> None:
    _, wf = _load_workflow()
    df_job = wf["jobs"]["design-frames"]
    capture_step = _step_by_id(df_job, "capture")
    cleanup_step = _step_by_name(df_job, "Emit closed log and clean up")

    runner_temp = tmp_path / "runner-temp"
    design_out = runner_temp / "design-out"
    design_out.mkdir(parents=True)
    (design_out / "design.html").write_text("<html><body>ok</body></html>", encoding="utf-8")

    bin_dir = tmp_path / "fake-bin"
    tool_log = tmp_path / "tool-calls.jsonl"
    _write_fake_apple_tools(bin_dir, tool_log, include_pro_max=True)

    source_sha = "2f0faa2a76db1638170b7c746f2c9dab623bb9bd"
    frame_id = "composer/hold-glass/before-rc10-webkit"
    gh_out = tmp_path / "capture-out"

    base_env = {
        **os.environ,
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "RUNNER_TEMP": str(runner_temp),
        "SOURCE_SHA": source_sha,
        "SOURCE_SHA_SHORT": source_sha[:12],
        "DESIGN_FRAME_IDS": frame_id,
        "IOS_SIMULATOR_RUNTIME": "com.apple.CoreSimulator.SimRuntime.iOS-27-2",
        "IOS_SIMULATOR_DEVICE": "iPhone 18 Pro",
        "GITHUB_RUN_ID": "42",
        "GITHUB_RUN_ATTEMPT": "1",
        "GITHUB_OUTPUT": str(gh_out),
    }

    cap_res = subprocess.run(["bash", "-e", "-c", capture_step["run"]], env=base_env, capture_output=True, text=True)
    assert cap_res.returncode == 0, cap_res.stderr
    # Capture step emits zero public log lines (no URLs, paths, or page text).
    assert cap_res.stdout == ""
    assert cap_res.stderr == ""

    outs = dict(line.split("=", 1) for line in gh_out.read_text(encoding="utf-8").splitlines())
    assert outs == {"ready": "true", "captured": "2", "expected": "2"}

    captured_pngs = sorted(p.name for p in (runner_temp / "frames").glob("*.png"))
    assert captured_pngs == [
        "01-composer-hold-glass-before-rc10-webkit-light.png",
        "02-composer-hold-glass-before-rc10-webkit-dark.png",
    ]
    assert not (runner_temp / "design-frames-server.pid").exists()

    calls = [json.loads(line) for line in tool_log.read_text(encoding="utf-8").splitlines()]
    create_calls = [c for c in calls if c[:2] == ["simctl", "create"]]
    assert len(create_calls) == 1
    assert create_calls[0][3] == "com.apple.CoreSimulator.SimDeviceType.iPhone-18-Pro-Max"

    open_urls = [c[3] for c in calls if c[:2] == ["simctl", "openurl"]]
    assert (
        "http://127.0.0.1:8765/design.html?frame=composer%2Fhold-glass%2Fbefore-rc10-webkit&theme=light&lang=zh"
        in open_urls
    )
    assert (
        "http://127.0.0.1:8765/design.html?frame=composer%2Fhold-glass%2Fbefore-rc10-webkit&theme=dark&lang=zh"
        in open_urls
    )

    cleanup_env = {
        **base_env,
        "VERIFY_HEAD_OUTCOME": "success",
        "SETUP_NODE_OUTCOME": "success",
        "BUILD_OUTCOME": "success",
        "CAPTURE_OUTCOME": "success",
        "UPLOAD_OUTCOME": "success",
    }
    clean_res = subprocess.run(["bash", "-e", "-c", cleanup_step["run"]], env=cleanup_env, capture_output=True, text=True)
    assert clean_res.returncode == 0, clean_res.stderr
    assert clean_res.stderr == ""
    lines = clean_res.stdout.splitlines()
    assert lines == [
        f"[frames] source={source_sha[:12]} ids=1 captured=2 expected=2",
        "[frames] probe server_http=200 server_bytes=28 sim_state=Booted",
        "[frames] result=passed reason=none",
    ]
    assert CLOSED_COUNT_LINE_RE.fullmatch(lines[0])
    assert CLOSED_PROBE_LINE_RE.fullmatch(lines[1])
    assert CLOSED_RESULT_LINE_RE.fullmatch(lines[2])

    # Simulator shut down and deleted; frames and design-out directories deleted.
    all_calls = [json.loads(line) for line in tool_log.read_text(encoding="utf-8").splitlines()]
    assert ["simctl", "shutdown", "11111111-2222-4333-8444-555555555555"] in all_calls
    assert ["simctl", "delete", "11111111-2222-4333-8444-555555555555"] in all_calls
    assert not (runner_temp / "frames").exists()
    assert not (runner_temp / "design-out").exists()


def test_design_frames_failure_reasons_fallback_device_and_orphan_server_cleanup(tmp_path: Path) -> None:
    _, wf = _load_workflow()
    df_job = wf["jobs"]["design-frames"]
    capture_step = _step_by_id(df_job, "capture")
    cleanup_step = _step_by_name(df_job, "Emit closed log and clean up")

    source_sha = "2f0faa2a76db1638170b7c746f2c9dab623bb9bd"
    frame_id = "composer/hold-glass/before-rc10-webkit"

    # 1. Boot failure (wrong Xcode version) + missing xcodebuild (OSError) emit zero traceback stderr.
    rt_boot = tmp_path / "rt-boot"
    (rt_boot / "design-out").mkdir(parents=True)
    (rt_boot / "design-out" / "design.html").write_text("ok", encoding="utf-8")
    bin_boot = tmp_path / "bin-boot"
    log_boot = tmp_path / "log-boot.jsonl"
    _write_fake_apple_tools(bin_boot, log_boot, xcode_version="Xcode 26.6\n")
    env_boot = {
        **os.environ,
        "PATH": f"{bin_boot}:{os.environ['PATH']}",
        "RUNNER_TEMP": str(rt_boot),
        "SOURCE_SHA": source_sha,
        "SOURCE_SHA_SHORT": source_sha[:12],
        "DESIGN_FRAME_IDS": SAMPLE_FRAME_IDS,
        "GITHUB_OUTPUT": str(tmp_path / "out-boot"),
    }
    cap_res = subprocess.run(["bash", "-e", "-c", capture_step["run"]], env=env_boot, capture_output=True, text=True)
    assert cap_res.returncode != 0
    assert cap_res.stdout == ""
    assert cap_res.stderr == ""

    empty_bin = tmp_path / "empty-bin"
    empty_bin.mkdir()
    py_dir = str(Path(sys.executable).parent)
    env_missing = {
        **env_boot,
        "PATH": f"{empty_bin}:{py_dir}",
    }
    bash_bin = shutil.which("bash") or "/bin/bash"
    miss_res = subprocess.run([bash_bin, "-e", "-c", capture_step["run"]], env=env_missing, capture_output=True, text=True)
    assert miss_res.returncode != 0
    assert miss_res.stdout == ""
    assert miss_res.stderr == ""
    clean_res = subprocess.run(
        ["bash", "-e", "-c", cleanup_step["run"]],
        env={
            **env_boot,
            "VERIFY_HEAD_OUTCOME": "success",
            "SETUP_NODE_OUTCOME": "success",
            "BUILD_OUTCOME": "success",
            "CAPTURE_OUTCOME": "failure",
            "UPLOAD_OUTCOME": "skipped",
        },
        capture_output=True,
        text=True,
    )
    assert clean_res.returncode != 0
    assert clean_res.stdout.splitlines() == [
        f"[frames] source={source_sha[:12]} ids=4 captured=0 expected=8",
        "[frames] result=failed reason=boot boot_phase=create",
    ]

    # 2. Fallback to iPhone 18 Pro when Pro Max absent; open failure retries with Safari restart,
    #    cleans up created simulator, and emits bounded printable-ASCII diagnostics (<=10 lines, <=200 chars).
    rt_open = tmp_path / "rt-open"
    (rt_open / "design-out").mkdir(parents=True)
    (rt_open / "design-out" / "design.html").write_text("ok", encoding="utf-8")
    bin_open = tmp_path / "bin-open"
    log_open = tmp_path / "log-open.jsonl"
    noisy_stderr = "\n".join(
        [f"line-{i:02d}-\x1b[31m中文\x00-" + ("x" * 240) for i in range(1, 15)]
    ) + "\n"
    _write_fake_apple_tools(
        bin_open,
        log_open,
        include_pro_max=False,
        fail_openurl=True,
        openurl_stderr=noisy_stderr,
    )
    env_open = {
        **os.environ,
        "PATH": f"{bin_open}:{os.environ['PATH']}",
        "RUNNER_TEMP": str(rt_open),
        "SOURCE_SHA": source_sha,
        "SOURCE_SHA_SHORT": source_sha[:12],
        "DESIGN_FRAME_IDS": frame_id,
        "IOS_SIMULATOR_DEVICE": "iPhone 18 Pro",
        "GITHUB_OUTPUT": str(tmp_path / "out-open"),
    }
    cap_res = subprocess.run(["bash", "-e", "-c", capture_step["run"]], env=env_open, capture_output=True, text=True)
    assert cap_res.returncode != 0
    assert cap_res.stdout == ""
    assert cap_res.stderr == ""
    clean_res = subprocess.run(
        ["bash", "-e", "-c", cleanup_step["run"]],
        env={
            **env_open,
            "VERIFY_HEAD_OUTCOME": "success",
            "SETUP_NODE_OUTCOME": "success",
            "BUILD_OUTCOME": "success",
            "CAPTURE_OUTCOME": "failure",
            "UPLOAD_OUTCOME": "skipped",
        },
        capture_output=True,
        text=True,
    )
    assert clean_res.returncode != 0
    open_lines = clean_res.stdout.splitlines()
    assert open_lines[:3] == [
        f"[frames] source={source_sha[:12]} ids=1 captured=0 expected=2",
        "[frames] probe server_http=200 server_bytes=2 sim_state=Booted",
        "[frames] result=failed reason=open open_phase=openurl open_index=0 open_rc=1",
    ]
    assert CLOSED_PROBE_LINE_RE.fullmatch(open_lines[1])
    assert CLOSED_RESULT_LINE_RE.fullmatch(open_lines[2])
    diag_lines = open_lines[3:]
    assert len(diag_lines) == 10
    assert all(CLOSED_DIAG_LINE_RE.fullmatch(line) for line in diag_lines)
    assert diag_lines[0].startswith("[frames-diag] line-05-")
    assert diag_lines[-1].startswith("[frames-diag] line-14-")
    open_calls = [json.loads(line) for line in log_open.read_text(encoding="utf-8").splitlines()]
    create_calls = [c for c in open_calls if c[:2] == ["simctl", "create"]]
    assert create_calls[0][3] == "com.apple.CoreSimulator.SimDeviceType.iPhone-18-Pro"
    assert ["simctl", "terminate", "11111111-2222-4333-8444-555555555555", "com.apple.mobilesafari"] in open_calls
    assert ["simctl", "shutdown", "11111111-2222-4333-8444-555555555555"] in open_calls
    assert ["simctl", "delete", "11111111-2222-4333-8444-555555555555"] in open_calls

    # 2b. Missing or unparseable sim_state must NOT abort server_probe: log Missing / ParseError and proceed to openurl.
    for mode, expected_sim_state in (("missing", "Missing"), ("bad_json", "ParseError")):
        rt_probe = tmp_path / f"rt-probe-{mode}"
        (rt_probe / "design-out").mkdir(parents=True)
        (rt_probe / "design-out" / "design.html").write_text("ok", encoding="utf-8")
        bin_probe = tmp_path / f"bin-probe-{mode}"
        log_probe = tmp_path / f"log-probe-{mode}.jsonl"
        _write_fake_apple_tools(
            bin_probe,
            log_probe,
            list_devices_mode=mode,
            fail_openurl=False,
        )
        env_probe = {
            **os.environ,
            "PATH": f"{bin_probe}:{os.environ['PATH']}",
            "RUNNER_TEMP": str(rt_probe),
            "SOURCE_SHA": source_sha,
            "SOURCE_SHA_SHORT": source_sha[:12],
            "DESIGN_FRAME_IDS": frame_id,
            "GITHUB_OUTPUT": str(tmp_path / f"out-probe-{mode}"),
        }
        cap_probe = subprocess.run(["bash", "-e", "-c", capture_step["run"]], env=env_probe, capture_output=True, text=True)
        assert cap_probe.returncode == 0, cap_probe.stderr
        clean_probe = subprocess.run(
            ["bash", "-e", "-c", cleanup_step["run"]],
            env={
                **env_probe,
                "VERIFY_HEAD_OUTCOME": "success",
                "SETUP_NODE_OUTCOME": "success",
                "BUILD_OUTCOME": "success",
                "CAPTURE_OUTCOME": "success",
                "UPLOAD_OUTCOME": "success",
            },
            capture_output=True,
            text=True,
        )
        assert clean_probe.returncode == 0, clean_probe.stderr
        assert clean_probe.stdout.splitlines() == [
            f"[frames] source={source_sha[:12]} ids=1 captured=2 expected=2",
            f"[frames] probe server_http=200 server_bytes=2 sim_state={expected_sim_state}",
            "[frames] result=passed reason=none",
        ]
        probe_calls = [json.loads(line) for line in log_probe.read_text(encoding="utf-8").splitlines()]
        assert any(c[:2] == ["simctl", "openurl"] for c in probe_calls)

    # 3. Closed reason mapping for build, upload, and captured != expected, plus orphan server cleanup.
    for case_name, state_payload, outcomes, expected_lines in (
        (
            "build-fail",
            None,
            {"VERIFY_HEAD_OUTCOME": "success", "SETUP_NODE_OUTCOME": "success", "BUILD_OUTCOME": "failure", "CAPTURE_OUTCOME": "skipped", "UPLOAD_OUTCOME": "skipped"},
            [f"[frames] source={source_sha[:12]} ids=4 captured=0 expected=8", "[frames] result=failed reason=build"],
        ),
        (
            "upload-fail",
            {"captured": 8, "expected": 8, "reason": "none"},
            {"VERIFY_HEAD_OUTCOME": "success", "SETUP_NODE_OUTCOME": "success", "BUILD_OUTCOME": "success", "CAPTURE_OUTCOME": "success", "UPLOAD_OUTCOME": "failure"},
            [f"[frames] source={source_sha[:12]} ids=4 captured=8 expected=8", "[frames] result=failed reason=upload"],
        ),
        (
            "short-capture",
            {"captured": 7, "expected": 8, "reason": "none", "open_phase": "screenshot", "open_index": 8, "open_rc": 0},
            {"VERIFY_HEAD_OUTCOME": "success", "SETUP_NODE_OUTCOME": "success", "BUILD_OUTCOME": "success", "CAPTURE_OUTCOME": "success", "UPLOAD_OUTCOME": "success"},
            [
                f"[frames] source={source_sha[:12]} ids=4 captured=7 expected=8",
                "[frames] result=failed reason=screenshot open_phase=screenshot open_index=8 open_rc=0",
            ],
        ),
        (
            "open-server-probe-fail",
            {
                "captured": 0,
                "expected": 8,
                "reason": "open",
                "open_phase": "server_probe",
                "open_index": 0,
                "open_rc": 7,
                "server_http": "err",
                "server_bytes": 0,
                "sim_state": "Shutdown",
                "open_stderr_tail": ["curl: (7) Failed to connect"],
            },
            {"VERIFY_HEAD_OUTCOME": "success", "SETUP_NODE_OUTCOME": "success", "BUILD_OUTCOME": "success", "CAPTURE_OUTCOME": "failure", "UPLOAD_OUTCOME": "skipped"},
            [
                f"[frames] source={source_sha[:12]} ids=4 captured=0 expected=8",
                "[frames] probe server_http=err server_bytes=0 sim_state=Shutdown",
                "[frames] result=failed reason=open open_phase=server_probe open_index=0 open_rc=7",
                "[frames-diag] curl: (7) Failed to connect",
            ],
        ),
        (
            "boot-bootstatus-fail",
            {"captured": 0, "expected": 8, "reason": "boot", "boot_phase": "bootstatus"},
            {"VERIFY_HEAD_OUTCOME": "success", "SETUP_NODE_OUTCOME": "success", "BUILD_OUTCOME": "success", "CAPTURE_OUTCOME": "failure", "UPLOAD_OUTCOME": "skipped"},
            [f"[frames] source={source_sha[:12]} ids=4 captured=0 expected=8", "[frames] result=failed reason=boot boot_phase=bootstatus"],
        ),
        (
            "boot-launch-safari-fail",
            {"captured": 0, "expected": 8, "reason": "boot", "boot_phase": "launch_safari"},
            {"VERIFY_HEAD_OUTCOME": "success", "SETUP_NODE_OUTCOME": "success", "BUILD_OUTCOME": "success", "CAPTURE_OUTCOME": "failure", "UPLOAD_OUTCOME": "skipped"},
            [f"[frames] source={source_sha[:12]} ids=4 captured=0 expected=8", "[frames] result=failed reason=boot boot_phase=launch_safari"],
        ),
        (
            "serve-fail",
            {"captured": 0, "expected": 8, "reason": "serve"},
            {"VERIFY_HEAD_OUTCOME": "success", "SETUP_NODE_OUTCOME": "success", "BUILD_OUTCOME": "success", "CAPTURE_OUTCOME": "failure", "UPLOAD_OUTCOME": "skipped"},
            [f"[frames] source={source_sha[:12]} ids=4 captured=0 expected=8", "[frames] result=failed reason=serve"],
        ),
    ):
        rt = tmp_path / f"rt-{case_name}"
        rt.mkdir(parents=True)
        if state_payload is not None:
            (rt / "design-frames-state.json").write_text(json.dumps(state_payload), encoding="utf-8")
        orphan = None
        if case_name == "serve-fail":
            orphan = subprocess.Popen(
                [sys.executable, "-I", "-c", "import time; time.sleep(60)"],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
            (rt / "design-frames-server.pid").write_text(f"{orphan.pid}\n", encoding="utf-8")
        try:
            res = subprocess.run(
                ["bash", "-e", "-c", cleanup_step["run"]],
                env={
                    **os.environ,
                    "RUNNER_TEMP": str(rt),
                    "SOURCE_SHA": source_sha,
                    "SOURCE_SHA_SHORT": source_sha[:12],
                    "DESIGN_FRAME_IDS": SAMPLE_FRAME_IDS,
                    **outcomes,
                },
                capture_output=True,
                text=True,
            )
            assert res.returncode != 0
            lines = res.stdout.splitlines()
            assert lines == expected_lines
            assert CLOSED_COUNT_LINE_RE.fullmatch(lines[0])
            result_line = next(line for line in lines if line.startswith("[frames] result="))
            assert CLOSED_RESULT_LINE_RE.fullmatch(result_line)
            if orphan is not None:
                assert orphan.wait(timeout=5) != 0
        finally:
            if orphan is not None and orphan.poll() is None:
                os.killpg(orphan.pid, signal.SIGKILL)
                orphan.wait(timeout=5)
