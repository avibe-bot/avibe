"""Concurrency, teardown, and ordering contracts for desktop/scripts/build-runtime-bundle.py."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import threading
import time
import zipfile
from pathlib import Path

import pytest

from tests.test_desktop_runtime_bundle_builder import builder


def _fake_runtime_sources(tmp_path: Path) -> Path:
    sources = {
        "schema_version": 2,
        "npm_version": "10.9.9",
        "sdist_build_allowlist": ["claude-agent-sdk"],
        "required_binary_wheels": ["curl-cffi"],
        "targets": {
            "aarch64-apple-darwin": {
                "os": "macos",
                "arch": "aarch64",
                "python": {"url": "https://example.invalid/cpython.tar.gz", "sha256": "a" * 64},
                "node": {"url": "https://example.invalid/node.tar.gz", "sha256": "b" * 64},
                "python_entrypoint": "python/bin/python3",
                "node_source": "bin/node",
                "node_entrypoint": "tools/bin/node",
                "npm_source": "lib/node_modules/npm",
                "npm_entrypoint": "tools/npm/bin/npm-cli.js",
                "voice_codec_minimum_macos": "11.0",
            },
            "x86_64-pc-windows-msvc": {
                "os": "windows",
                "arch": "x86_64",
                "python": {"url": "https://example.invalid/cpython-win.tar.gz", "sha256": "c" * 64},
                "node": {"url": "https://example.invalid/node-win.zip", "sha256": "d" * 64},
                "python_entrypoint": "python/python.exe",
                "node_source": "node.exe",
                "node_entrypoint": "tools/bin/node.exe",
                "npm_source": "node_modules/npm",
                "npm_entrypoint": "tools/npm/bin/npm-cli.js",
            },
        },
        "voice_codec": {
            "url": "https://example.invalid/opus-1.5.2.tar.gz",
            "sha256": "e" * 64,
            "version": "1.5.2",
        },
    }
    path = tmp_path / "runtime-sources.json"
    path.write_text(json.dumps(sources), encoding="utf-8")
    return path


def _setup_main_harness(monkeypatch, tmp_path: Path, *, target: str, codesign: bool = False):
    """Wire fake filesystem inputs so builder.main() runs its real ThreadPoolExecutor flow."""
    desktop_dir = tmp_path / "desktop"
    desktop_dir.mkdir()
    sources_path = _fake_runtime_sources(tmp_path)
    manifest = tmp_path / "show-runtime-manifest.json"
    manifest.write_text('{"runtime_version":"3.2.13"}\n', encoding="utf-8")
    output_dir = tmp_path / "output"
    cache_dir = tmp_path / "cache"

    monkeypatch.setattr(builder, "DESKTOP_DIR", desktop_dir)
    monkeypatch.setattr(builder, "SOURCES_PATH", sources_path)
    monkeypatch.setenv("AVIBE_DESKTOP_SHOW_MANIFEST", str(manifest))
    argv = [
        "build-runtime-bundle.py",
        "--target",
        target,
        "--output",
        str(output_dir),
        "--cache",
        str(cache_dir),
    ]
    if codesign:
        argv.extend(["--codesign-identity", "Developer ID Fixture"])
    else:
        monkeypatch.delenv("AVIBE_CODESIGN_IDENTITY", raising=False)
        monkeypatch.delenv("AVIBE_CODESIGN_KEYCHAIN", raising=False)
    monkeypatch.setattr(sys, "argv", argv)
    return output_dir, manifest


def _populate_staged_node(staged: Path, target_config: dict[str, str]) -> Path:
    node_dest = staged / target_config["node_entrypoint"]
    node_dest.parent.mkdir(parents=True, exist_ok=True)
    node_dest.write_bytes(b"node-binary")
    npm_dest = staged / target_config["npm_entrypoint"]
    npm_dest.parent.mkdir(parents=True, exist_ok=True)
    npm_dest.write_text("npm-cli", encoding="utf-8")
    licenses = staged / "licenses"
    licenses.mkdir(parents=True, exist_ok=True)
    for name in ("node-LICENSE", "avibe-LICENSE", "npm-LICENSE"):
        (licenses / name).write_text(name, encoding="utf-8")
    return staged


def test_main_overlaps_node_and_voice_codec_with_python_build_and_stages_before_signing(
    monkeypatch, tmp_path
):
    """On macOS, Node staging and libopus compilation run concurrently with Python assembly
    and synchronize before signing, probing, and archiving.
    """
    output_dir, manifest = _setup_main_harness(
        monkeypatch, tmp_path, target="aarch64-apple-darwin", codesign=True
    )
    events: list[str] = []
    # A 3-party barrier proves Python assembly, Node staging, and libopus build
    # are all active concurrently (serial execution would hit BrokenBarrierError).
    overlap_barrier = threading.Barrier(3, timeout=5.0)

    def fake_download(source, cache_dir):
        path = cache_dir / Path(source["url"]).name
        path.write_bytes(b"archive")
        return path

    def fake_extract(archive, destination):
        python_dir = destination / "python"
        (python_dir / "bin").mkdir(parents=True, exist_ok=True)
        (python_dir / "bin" / "python3").write_bytes(b"python")
        site = python_dir / "lib" / "python3.12" / "site-packages" / "vibe"
        site.mkdir(parents=True, exist_ok=True)
        (site / "show_runtime_manifest.json").write_bytes(manifest.read_bytes())
        return python_dir

    def fake_prepare_node(target_config, node_source, cache_dir, work_dir, expected_npm, *, cancel_event=None):
        overlap_barrier.wait()
        staged = work_dir / "node-staged"
        staged.mkdir()
        return _populate_staged_node(staged, target_config)

    def fake_compile_voice_codec(target_config, source, cache_dir, work_dir, *, cancel_event=None):
        overlap_barrier.wait()
        built_lib = work_dir / "voice-codec-prefix" / "lib" / "libopus.0.dylib"
        built_lib.parent.mkdir(parents=True, exist_ok=True)
        built_lib.write_bytes(b"opus-dylib")
        copying = work_dir / "voice-codec-source" / "COPYING"
        copying.parent.mkdir(parents=True, exist_ok=True)
        copying.write_text("opus-license", encoding="utf-8")
        return built_lib, copying

    def fake_build_wheel(work_dir, private_python, expected_manifest):
        overlap_barrier.wait()
        wheel = work_dir / "avibe_os-3.2.13-py3-none-any.whl"
        wheel.write_bytes(b"wheel-bytes")
        return wheel

    def fake_stage_voice_codec(target_config, source, built, payload):
        events.append("stage_voice_codec")
        dest = payload.joinpath(*builder.VOICE_CODEC_DIR.parts)
        dest.mkdir(parents=True, exist_ok=True)
        (dest / "libopus.dylib").write_bytes(built[0].read_bytes())
        (payload / "licenses").mkdir(exist_ok=True)
        (payload / "licenses" / "opus-COPYING").write_bytes(built[1].read_bytes())

    def fake_sign_payload(target_config, payload, identity, keychain):
        events.append("sign_payload")
        assert (payload.joinpath(*builder.VOICE_CODEC_DIR.parts) / "libopus.dylib").is_file()
        assert (payload.joinpath(*builder.VOICE_CODEC_DIR.parts) / "voice-codec.json").is_file()
        assert (payload / "tools" / "bin" / "node").is_file()
        assert (payload / "licenses" / "opus-COPYING").is_file()
        assert (payload / "licenses" / "node-LICENSE").is_file()

    monkeypatch.setattr(builder, "download", fake_download)
    monkeypatch.setattr(builder, "extract_source", fake_extract)
    monkeypatch.setattr(builder, "prepare_node_toolchain", fake_prepare_node)
    monkeypatch.setattr(builder, "compile_voice_codec", fake_compile_voice_codec)
    monkeypatch.setattr(builder, "stage_voice_codec", fake_stage_voice_codec)
    monkeypatch.setattr(builder, "build_wheel", fake_build_wheel)
    monkeypatch.setattr(builder, "install_python_environment", lambda *a, **k: "3.2.13")
    monkeypatch.setattr(builder, "verify_python_runtime_excludes_agent_backends", lambda *a, **k: None)
    monkeypatch.setattr(builder, "write_inventory", lambda py, payload: (payload / "runtime-packages.json").write_text("{}"))
    monkeypatch.setattr(builder, "python_library", lambda py, payload: payload / "python" / "lib" / "python3.12")
    monkeypatch.setattr(builder, "install_program_layer_loader", lambda library: events.append("install_program_layer_loader"))
    monkeypatch.setattr(builder, "compile_payload", lambda *a, **k: events.append("compile_payload"))
    monkeypatch.setattr(builder, "sign_payload", fake_sign_payload)
    monkeypatch.setattr(builder, "verify_fetch_dependencies", lambda *a, **k: events.append("verify_fetch"))
    monkeypatch.setattr(builder, "verify_payload", lambda *a, **k: events.append("verify_payload"))

    assert builder.main() == 0
    assert events == ["install_program_layer_loader", "compile_payload", "stage_voice_codec", "sign_payload", "verify_fetch", "verify_payload"]
    archive = output_dir / "runtime.zip"
    with zipfile.ZipFile(archive) as zf:
        names = set(zf.namelist())
    assert {
        "bin/vibe",
        "licenses/avibe-LICENSE",
        "licenses/node-LICENSE",
        "licenses/npm-LICENSE",
        "licenses/opus-COPYING",
        "python/lib/avibe-voice-codec/libopus.dylib",
        "python/lib/avibe-voice-codec/voice-codec.json",
        "runtime-packages.json",
        "tools/bin/node",
        "tools/npm/bin/npm-cli.js",
    } <= names


def _published_wheel(monkeypatch, tmp_path, manifest, *, version="3.2.13", include_ui=True):
    wheel = tmp_path / "avibe_os-3.2.13-py3-none-any.whl"
    with zipfile.ZipFile(wheel, "w") as archive:
        archive.writestr("avibe_os-3.2.13.dist-info/METADATA", f"Name: avibe-os\nVersion: {version}\n")
        archive.writestr("vibe/show_runtime_manifest.json", manifest.read_bytes())
        if include_ui:
            archive.writestr("vibe/ui/dist/index.html", "Workbench")
    digest = hashlib.sha256(wheel.read_bytes()).hexdigest()
    monkeypatch.setenv("AVIBE_DESKTOP_WHEEL", str(wheel))
    monkeypatch.setenv("AVIBE_DESKTOP_WHEEL_SHA256", digest)
    monkeypatch.setenv("SETUPTOOLS_SCM_PRETEND_VERSION_FOR_AVIBE_OS", "3.2.13")
    return wheel, digest


@pytest.mark.parametrize("fault,error", [("missing", "Incomplete"), ("digest", "SHA-256"), ("version", "version"),
                                          ("show", "Show Runtime"), ("ui", "Workbench")])
def test_published_wheel_rejected_before_install(monkeypatch, tmp_path, fault, error):
    manifest = tmp_path / "show.json"
    manifest.write_bytes(b"verified")
    wheel, _ = _published_wheel(monkeypatch, tmp_path, manifest, version="3.2.12" if fault == "version" else "3.2.13",
                                include_ui=fault != "ui")
    if fault == "missing":
        monkeypatch.delenv("AVIBE_DESKTOP_WHEEL_SHA256")
    elif fault == "digest":
        wheel.write_bytes(b"changed")
    elif fault == "show":
        manifest.write_bytes(b"another release")
    with pytest.raises(SystemExit, match=error):
        builder.runtime_wheel(tmp_path, tmp_path / "python", manifest)


@pytest.mark.parametrize("published", [False, True])
def test_main_windows_overlaps_node_and_skips_voice_codec(monkeypatch, tmp_path, published):
    """Windows targets overlap Node preparation with Python assembly and never start libopus."""
    output_dir, manifest = _setup_main_harness(
        monkeypatch, tmp_path, target="x86_64-pc-windows-msvc"
    )
    overlap_barrier = threading.Barrier(2, timeout=5.0)
    codec_called = False

    def fake_download(source, cache_dir):
        path = cache_dir / Path(source["url"]).name
        path.write_bytes(b"archive")
        return path

    def fake_extract(archive, destination):
        python_dir = destination / "python"
        python_dir.mkdir(parents=True, exist_ok=True)
        (python_dir / "python.exe").write_bytes(b"python")
        site = python_dir / "Lib" / "site-packages" / "vibe"
        site.mkdir(parents=True, exist_ok=True)
        (site / "show_runtime_manifest.json").write_bytes(manifest.read_bytes())
        return python_dir

    def fake_prepare_node(target_config, node_source, cache_dir, work_dir, expected_npm, *, cancel_event=None):
        overlap_barrier.wait()
        staged = work_dir / "node-staged"
        staged.mkdir()
        return _populate_staged_node(staged, target_config)

    def fake_compile_voice_codec(*args, **kwargs):
        nonlocal codec_called
        codec_called = True
        return None

    def fake_build_wheel(work_dir, private_python, expected_manifest):
        overlap_barrier.wait()
        wheel = work_dir / "avibe_os-3.2.13-py3-none-any.whl"
        wheel.write_bytes(b"wheel-bytes")
        return wheel

    monkeypatch.setattr(builder, "download", fake_download)
    monkeypatch.setattr(builder, "extract_source", fake_extract)
    monkeypatch.setattr(builder, "prepare_node_toolchain", fake_prepare_node)
    monkeypatch.setattr(builder, "compile_voice_codec", fake_compile_voice_codec)
    monkeypatch.setattr(builder, "build_wheel", fake_build_wheel)
    monkeypatch.setattr(builder, "install_python_environment", lambda *a, **k: "3.2.13")
    monkeypatch.setattr(builder, "verify_python_runtime_excludes_agent_backends", lambda *a, **k: None)
    monkeypatch.setattr(builder, "write_inventory", lambda py, payload: (payload / "runtime-packages.json").write_text("{}"))
    monkeypatch.setattr(builder, "python_library", lambda py, payload: payload / "python" / "Lib")
    monkeypatch.setattr(builder, "install_program_layer_loader", lambda *a, **k: None)
    monkeypatch.setattr(builder, "compile_payload", lambda *a, **k: None)
    monkeypatch.setattr(builder, "verify_fetch_dependencies", lambda *a, **k: None)
    monkeypatch.setattr(builder, "verify_payload", lambda *a, **k: None)

    if published:
        wheel, digest = _published_wheel(monkeypatch, tmp_path, manifest)

        def install(python, selected, *args):
            assert selected == wheel
            overlap_barrier.wait()
            return "3.2.13"

        monkeypatch.setattr(builder, "install_python_environment", install)
    assert builder.main() == 0
    if published:
        record = json.loads((output_dir / "runtime-manifest.json").read_bytes())
        assert record["avibe_wheel"] == {"name": wheel.name, "sha256": digest}
    assert codec_called is False
    with zipfile.ZipFile(output_dir / "runtime.zip") as zf:
        names = set(zf.namelist())
    assert {"bin/vibe.cmd", "tools/bin/node.exe", "licenses/node-LICENSE"} <= names
    assert not any("opus" in name or "avibe-voice-codec" in name for name in names)


@pytest.mark.parametrize("failing_lane", ["main", "node", "voice_codec"])
def test_main_aborts_background_workers_and_propagates_root_failure(monkeypatch, tmp_path, failing_lane):
    """Any lane failure signals cancel_event to sibling workers and raises the root cause,
    never masking it behind _BuildCancelled.
    """
    _setup_main_harness(monkeypatch, tmp_path, target="aarch64-apple-darwin")
    sibling_cancelled = threading.Event()
    workers_started = threading.Barrier(3, timeout=5.0)

    def fake_download(source, cache_dir):
        path = cache_dir / Path(source["url"]).name
        path.write_bytes(b"archive")
        return path

    def fake_extract(archive, destination):
        python_dir = destination / "python"
        (python_dir / "bin").mkdir(parents=True, exist_ok=True)
        (python_dir / "bin" / "python3").write_bytes(b"python")
        return python_dir

    def wait_for_cancel(cancel_event: threading.Event | None) -> None:
        assert cancel_event is not None
        assert cancel_event.wait(timeout=5.0), "sibling worker was not signalled to cancel"
        sibling_cancelled.set()
        raise builder._BuildCancelled("cancelled by sibling")

    def fake_prepare_node(target_config, node_source, cache_dir, work_dir, expected_npm, *, cancel_event=None):
        workers_started.wait()
        if failing_lane == "node":
            raise SystemExit("node failure root cause")
        wait_for_cancel(cancel_event)

    def fake_compile_voice_codec(target_config, source, cache_dir, work_dir, *, cancel_event=None):
        workers_started.wait()
        if failing_lane == "voice_codec":
            raise SystemExit("voice codec failure root cause")
        wait_for_cancel(cancel_event)

    def fake_build_wheel(work_dir, private_python, expected_manifest):
        workers_started.wait()
        if failing_lane == "main":
            raise SystemExit("main failure root cause")
        wheel = work_dir / "avibe_os-3.2.13-py3-none-any.whl"
        wheel.write_bytes(b"wheel-bytes")
        return wheel

    monkeypatch.setattr(builder, "download", fake_download)
    monkeypatch.setattr(builder, "extract_source", fake_extract)
    monkeypatch.setattr(builder, "prepare_node_toolchain", fake_prepare_node)
    monkeypatch.setattr(builder, "compile_voice_codec", fake_compile_voice_codec)
    monkeypatch.setattr(builder, "build_wheel", fake_build_wheel)
    monkeypatch.setattr(builder, "install_python_environment", lambda *a, **k: "3.2.13")
    monkeypatch.setattr(builder, "verify_python_runtime_excludes_agent_backends", lambda *a, **k: None)

    expected_message = {
        "main": "main failure root cause",
        "node": "node failure root cause",
        "voice_codec": "voice codec failure root cause",
    }[failing_lane]
    with pytest.raises(SystemExit, match=expected_message):
        builder.main()
    assert sibling_cancelled.is_set()


@pytest.mark.skipif(os.name == "nt", reason="POSIX process-group teardown check")
def test_run_cancellable_terminates_process_group_without_orphans(tmp_path):
    """Cancelling _run_cancellable kills both the child and any grandchild in its process group."""
    pid_file = tmp_path / "grandchild.pid"
    script = (
        "import os, subprocess, sys, time\n"
        f"child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
        f"open({str(pid_file)!r}, 'w').write(str(child.pid))\n"
        "time.sleep(60)\n"
    )
    cancel_event = threading.Event()
    errors: list[BaseException] = []

    def worker() -> None:
        try:
            builder._run_cancellable(
                [sys.executable, "-c", script],
                cwd=tmp_path,
                cancel_event=cancel_event,
            )
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    thread = threading.Thread(target=worker)
    thread.start()
    deadline = time.monotonic() + 5.0
    while not pid_file.is_file() or not pid_file.read_text(encoding="utf-8").strip():
        assert time.monotonic() < deadline, "grandchild did not start in time"
        time.sleep(0.05)
    grandchild_pid = int(pid_file.read_text(encoding="utf-8").strip())

    cancel_event.set()
    thread.join(timeout=5.0)
    assert not thread.is_alive()
    assert len(errors) == 1 and isinstance(errors[0], builder._BuildCancelled)

    # Confirm the grandchild in the process group was also terminated (no orphan).
    reap_deadline = time.monotonic() + 3.0
    alive = True
    while time.monotonic() < reap_deadline:
        try:
            os.kill(grandchild_pid, 0)
        except ProcessLookupError:
            alive = False
            break
        time.sleep(0.05)
    assert not alive, f"grandchild pid {grandchild_pid} survived cancellation"

    # Pre-cancelled event refuses to spawn at all.
    sentinel = tmp_path / "should-not-exist"
    with pytest.raises(builder._BuildCancelled):
        builder._run_cancellable(
            [sys.executable, "-c", f"open({str(sentinel)!r}, 'w').write('x')"],
            cwd=tmp_path,
            cancel_event=cancel_event,
        )
    assert not sentinel.exists()

    # Non-zero exit still raises CalledProcessError.
    with pytest.raises(subprocess.CalledProcessError) as exc_info:
        builder._run_cancellable(
            [sys.executable, "-c", "raise SystemExit(7)"],
            cwd=tmp_path,
            cancel_event=threading.Event(),
        )
    assert exc_info.value.returncode == 7


def test_install_python_environment_retains_no_cache_and_require_hashes(monkeypatch, tmp_path):
    """Guardrail: both uv pip install invocations keep --no-cache and pinned requirements keep --require-hashes."""
    commands: list[list[str]] = []
    monkeypatch.setattr(builder, "run", lambda cmd, **_kwargs: commands.append(list(cmd)))
    monkeypatch.setattr(
        builder.subprocess,
        "run",
        lambda cmd, **_kwargs: subprocess.CompletedProcess(cmd, 0, stdout="3.2.13\n", stderr=""),
    )
    private_python = tmp_path / "python" / "bin" / "python3"
    wheel = tmp_path / "avibe_os-3.2.13-py3-none-any.whl"

    version = builder.install_python_environment(
        private_python, wheel, tmp_path, ["claude-agent-sdk", "http-ece"]
    )

    assert version == "3.2.13"
    assert len(commands) == 3
    export_cmd, deps_cmd, wheel_cmd = commands
    assert export_cmd[:3] == ["uv", "export", "--frozen"]
    assert deps_cmd[:3] == ["uv", "pip", "install"]
    assert {"--require-hashes", "--only-binary=:all:", "--no-cache"} <= set(deps_cmd)
    assert wheel_cmd == [
        "uv",
        "pip",
        "install",
        "--python",
        str(private_python),
        "--no-deps",
        "--no-cache",
        str(wheel),
    ]
