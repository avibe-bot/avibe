#!/usr/bin/env python3
"""Build one target-specific, offline Avibe desktop Runtime payload."""

from __future__ import annotations

import argparse
import concurrent.futures
from email.parser import BytesHeaderParser
import hashlib
import json
import os
import shlex
import shutil
import signal
import socket
import stat
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path, PurePosixPath
from runpy import run_path
from typing import Any


DESKTOP_DIR = Path(__file__).resolve().parents[1]
REPO_ROOT = DESKTOP_DIR.parent
SOURCES_PATH = DESKTOP_DIR / "runtime-sources.json"
DEFAULT_OUTPUT = DESKTOP_DIR / "src-tauri" / "resources" / "runtime"
COPY_CHUNK = 1024 * 1024
create_runtime_zip = run_path(str(Path(__file__).with_name("runtime_zip.py")))["create_runtime_zip"]
retry_urlopen = run_path(str(REPO_ROOT / "scripts" / "release_asset_download.py"))["retry_urlopen"]
CLI_BIN_DIR = "bin"  # Also prepended by RuntimeCommand::private in launcher.rs.

# Everything the probe Runtime records about its own startup, relative to the
# probe HOME. The process logs are the runtime directory's sink files; the
# application log is the service's own structured output.
PROBE_DIAGNOSTIC_FILES = (
    "runtime/service_stderr.log",
    "runtime/service_stdout.log",
    "runtime/ui_stderr.log",
    "runtime/ui_stdout.log",
    "runtime/status.json",
    "logs/vibe_remote.log",
)
PROBE_PID_FILES = (
    "runtime/vibe.pid",
    "runtime/vibe-ui.pid",
    "runtime/remote-access-cloudflared.pid",
)
PROBE_DIAGNOSTIC_TAIL_BYTES = 64 * 1024
WINDOWS_RENAME_RETRY_DELAYS = (0.25, 0.5, 1.0, 2.0, 4.0, 5.0, 5.0, 5.0)


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as file:
        for chunk in iter(lambda: file.read(COPY_CHUNK), b""):
            digest.update(chunk)
    return digest.hexdigest()


class _BuildCancelled(RuntimeError):
    """Internal signal used to stop background build workers after a sibling failure."""


def run(command: list[str], *, cwd: Path = REPO_ROOT, env: dict[str, str] | None = None) -> None:
    subprocess.run(command, cwd=cwd, env=env, check=True)


def _terminate_process(process: subprocess.Popen[Any]) -> None:
    """Terminate a cancellable worker subprocess and its children before reaping it."""
    if process.poll() is not None:
        return
    if os.name == "nt":
        subprocess.run(
            ["taskkill", "/F", "/T", "/PID", str(process.pid)],
            check=False,
            capture_output=True,
            timeout=30,
        )
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()
        return
    try:
        os.killpg(process.pid, signal.SIGTERM)
    except OSError:
        try:
            process.terminate()
        except OSError:
            pass
    try:
        process.wait(timeout=5)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except OSError:
            try:
                process.kill()
            except OSError:
                pass
        process.wait()


def _run_cancellable(
    command: list[str],
    *,
    cwd: Path = REPO_ROOT,
    env: dict[str, str] | None = None,
    cancel_event: threading.Event,
) -> None:
    """Run a command in its own process group so sibling failure can stop it cleanly."""
    if cancel_event.is_set():
        raise _BuildCancelled("Background runtime build step cancelled")
    popen_kwargs: dict[str, Any] = {"cwd": cwd, "env": env}
    if os.name != "nt":
        popen_kwargs["start_new_session"] = True
    process = subprocess.Popen(command, **popen_kwargs)
    try:
        while True:
            if cancel_event.is_set():
                _terminate_process(process)
                raise _BuildCancelled("Background runtime build step cancelled")
            try:
                returncode = process.wait(timeout=0.1)
            except subprocess.TimeoutExpired:
                continue
            if returncode != 0:
                raise subprocess.CalledProcessError(returncode, command)
            return
    except BaseException:
        if process.poll() is None:
            _terminate_process(process)
        raise


def rename_payload(
    source: Path,
    destination: Path,
) -> None:
    """Rename a built payload, tolerating transient Windows file locks."""

    total_attempts = len(WINDOWS_RENAME_RETRY_DELAYS) + 1
    for attempt in range(1, total_attempts + 1):
        try:
            source.rename(destination)
            return
        except OSError as error:
            winerror = getattr(error, "winerror", None)
            if os.name != "nt" or winerror not in {5, 32}:
                raise
            if attempt == total_attempts:
                print(
                    f"--- payload rename attempt {attempt}/{total_attempts} failed "
                    f"with WinError {winerror}; retry budget exhausted ---",
                    file=sys.stderr,
                    flush=True,
                )
                raise
            delay = WINDOWS_RENAME_RETRY_DELAYS[attempt - 1]
            print(
                f"--- payload rename attempt {attempt}/{total_attempts} failed "
                f"with WinError {winerror}; retrying in {delay:g}s ---",
                file=sys.stderr,
                flush=True,
            )
            time.sleep(delay)


def download(source: dict[str, str], cache_dir: Path) -> Path:
    url = source["url"]
    expected = source["sha256"]
    name = Path(urllib.parse.urlparse(url).path).name
    destination = cache_dir / name
    if destination.is_file() and sha256(destination) == expected:
        return destination

    partial = destination.with_suffix(destination.suffix + ".partial")
    partial.unlink(missing_ok=True)
    request = urllib.request.Request(url, headers={"User-Agent": "Avibe-Desktop-Builder/1"})

    def write_stream(response) -> None:
        try:
            with partial.open("wb") as output:
                shutil.copyfileobj(response, output, COPY_CHUNK)
        except Exception:
            partial.unlink(missing_ok=True)
            raise

    retry_urlopen(request, write_stream, timeout=120)
    if sha256(partial) != expected:
        partial.unlink(missing_ok=True)
        raise SystemExit(f"Downloaded asset failed SHA-256 verification: {url}")
    os.replace(partial, destination)
    return destination


def extract_source(archive: Path, destination: Path) -> Path:
    before = set(destination.iterdir()) if destination.exists() else set()
    destination.mkdir(parents=True, exist_ok=True)
    if archive.name.endswith(".zip"):
        with zipfile.ZipFile(archive) as source:
            for member in source.infolist():
                target = (destination / member.filename).resolve()
                if destination.resolve() not in target.parents and target != destination.resolve():
                    raise SystemExit(f"Unsafe source archive entry: {member.filename}")
            source.extractall(destination)
    else:
        with tarfile.open(archive, "r:gz") as source:
            source.extractall(destination, filter="data")
    created = [path for path in destination.iterdir() if path not in before]
    if len(created) != 1 or not created[0].is_dir():
        raise SystemExit(f"Expected one top-level directory in {archive.name}")
    return created[0]


def stage_show_runtime_manifest(expected: Path) -> tuple[Path, bool]:
    destination = REPO_ROOT / "vibe" / "show_runtime_manifest.json"
    content = expected.read_bytes()
    if destination.is_file():
        if destination.read_bytes() != content:
            raise SystemExit("Existing vibe/show_runtime_manifest.json does not match the verified release manifest")
        return destination, False
    destination.write_bytes(content)
    return destination, True


def verify_archived_show_manifest(archive: Path, expected: Path) -> None:
    with zipfile.ZipFile(archive) as packaged:
        members = [name for name in packaged.namelist() if name.endswith("/site-packages/vibe/show_runtime_manifest.json")]
        if len(members) != 1 or packaged.read(members[0]) != expected.read_bytes():
            raise SystemExit("Packaged Show Runtime manifest does not match the verified release manifest")


def runtime_wheel(work_dir: Path, private_python: Path, expected_manifest: Path) -> Path:
    path = os.environ.get("AVIBE_DESKTOP_WHEEL")
    digest = os.environ.get("AVIBE_DESKTOP_WHEEL_SHA256")
    if path is None and digest is None:
        return build_wheel(work_dir, private_python, expected_manifest)
    version = os.environ.get("SETUPTOOLS_SCM_PRETEND_VERSION_FOR_AVIBE_OS")  # desktop_release.py prepare
    if not path or not digest or not version:
        raise SystemExit("Incomplete Desktop release wheel inputs")
    wheel = Path(path)
    if wheel.name != f"avibe_os-{version}-py3-none-any.whl" or sha256(wheel) != digest:
        raise SystemExit("Desktop release wheel name or SHA-256 mismatch")
    with zipfile.ZipFile(wheel) as archive:
        metadata = f"avibe_os-{version}.dist-info/METADATA"
        show = "vibe/show_runtime_manifest.json"
        names = archive.namelist()
        if [name for name in names if name.endswith(".dist-info/METADATA")] != [metadata]:
            raise SystemExit("Unexpected Desktop release wheel metadata")
        headers = BytesHeaderParser().parsebytes(archive.read(metadata))
        if headers.get_all("Name") != ["avibe-os"] or headers.get_all("Version") != [version]:
            raise SystemExit("Desktop release wheel package/version mismatch")
        if names.count(show) != 1 or archive.read(show) != expected_manifest.read_bytes():
            raise SystemExit("Desktop release wheel Show Runtime manifest mismatch")
        if names.count("vibe/ui/dist/index.html") != 1:
            raise SystemExit("Desktop release wheel requires a bundled Workbench")
    return wheel


def build_wheel(work_dir: Path, private_python: Path, expected_manifest: Path) -> Path:
    if not (REPO_ROOT / "ui" / "dist" / "index.html").is_file():
        raise SystemExit("ui/dist is missing; build the Workbench before the private Runtime")

    generated_manifest, remove_manifest = stage_show_runtime_manifest(expected_manifest)
    wheel_dir = work_dir / "wheel"
    wheel_dir.mkdir()
    try:
        run(
            [
                "uv",
                "build",
                "--wheel",
                "--out-dir",
                str(wheel_dir),
                "--no-create-gitignore",
                "--python",
                str(private_python),
            ]
        )
    finally:
        if remove_manifest:
            generated_manifest.unlink(missing_ok=True)
    wheels = list(wheel_dir.glob("*.whl"))
    if len(wheels) != 1:
        raise SystemExit(f"Expected one Avibe wheel, found {len(wheels)}")
    return wheels[0]


def install_python_environment(
    private_python: Path,
    wheel: Path,
    work_dir: Path,
    sdist_build_allowlist: list[str],
) -> str:
    requirements = work_dir / "requirements.txt"
    run(
        [
            "uv",
            "export",
            "--frozen",
            "--no-dev",
            "--no-emit-project",
            "--output-file",
            str(requirements),
            "--python",
            str(private_python),
            "--quiet",
        ]
    )
    install_command = [
        "uv",
        "pip",
        "install",
        "--python",
        str(private_python),
        "--require-hashes",
        "--only-binary=:all:",
        "--no-cache",
        "--requirements",
        str(requirements),
    ]
    for package in sdist_build_allowlist:
        install_command.extend(["--no-binary", package])
    run(install_command)
    run(
        [
            "uv",
            "pip",
            "install",
            "--python",
            str(private_python),
            "--no-deps",
            "--no-cache",
            str(wheel),
        ]
    )
    completed = subprocess.run(
        [
            str(private_python),
            "-I",
            "-c",
            "from importlib.metadata import version; print(version('avibe-os'))",
        ],
        cwd=work_dir,
        check=True,
        capture_output=True,
        text=True,
    )
    return completed.stdout.strip()


def verify_python_runtime_excludes_agent_backends(private_python: Path, work_dir: Path) -> None:
    """Reject Python dependencies that smuggle an Agent backend into the Runtime."""

    probe = """
from pathlib import Path
import claude_agent_sdk

bundled = Path(claude_agent_sdk.__file__).resolve().parent / "_bundled"
for name in ("claude", "claude.exe"):
    candidate = bundled / name
    if candidate.is_file() or candidate.is_symlink():
        raise SystemExit(f"Runtime contains bundled Agent backend: {candidate}")
""".strip()
    subprocess.run(
        [str(private_python), "-I", "-c", probe],
        cwd=work_dir,
        check=True,
    )


def verify_fetch_dependencies(private_python: Path, work_dir: Path, required_binary_wheels: list[str]) -> None:
    """Offline release gate on the relocated tree, before hashing/signing.

    Missing native wheels are release errors on our desktop matrix, not silently
    accepted degraded builds. Runtime import failure still has its safe fallback.
    """
    probe = r'''
import json
import sys
from importlib.metadata import distribution
from pathlib import Path
import certifi
import h2.connection
import pypdf
from core.web_fetch_worker.transport import native_available
from core.web_fetch_worker.extract import extract_page

for name in json.loads(sys.argv[1]):
    dist = distribution(name)
    wheel = dist.read_text("WHEEL") or ""
    if "Root-Is-Purelib: false" not in wheel or not any(
        str(path).endswith((".so", ".pyd", ".dylib", ".dll"))
        for path in (dist.files or ())
    ):
        raise SystemExit(f"Required binary wheel missing: {name}")
if not Path(certifi.where()).is_file() or "BEGIN CERTIFICATE" not in Path(certifi.where()).read_text():
    raise SystemExit("curl/httpx CA resources missing")
if native_available() != (True, None):
    raise SystemExit("Pinned curl_cffi/chrome150 native profile/codecs unavailable")
page = extract_page(b"<article><h1>Offline</h1><p>Readable bundled extraction fixture.</p></article>", "text/html", "https://example.com/")
assert "bundled extraction" in page.content
'''.strip()
    subprocess.run(
        [str(private_python), "-I", "-B", "-c", probe, json.dumps(required_binary_wheels)],
        cwd=work_dir, check=True,
    )


def install_runtime_cli(target_config: dict[str, Any], payload: Path) -> None:
    """Replace build-machine console scripts with one relocatable CLI.

    Python dependencies are consumed as modules. Their generated console
    scripts embed the build interpreter's path and cannot survive relocation.
    Keep the interpreter binaries, but do not ship these unusable launchers.
    """
    for scripts in (payload / "python" / "bin", payload / "python" / "Scripts"):
        if not scripts.is_dir():
            continue
        for path in scripts.iterdir():
            if path.is_symlink() or not path.is_file():
                continue
            with path.open("rb") as source:
                is_script = source.read(2) == b"#!"
            if is_script or (scripts.name == "Scripts" and path.suffix.lower() in {".exe", ".py", ".pyw"}):
                path.unlink()

    cli_dir = payload / CLI_BIN_DIR
    cli_dir.mkdir()
    interpreter = PurePosixPath(target_config["python_entrypoint"])
    if target_config["os"] == "windows":
        relative_python = "\\".join(interpreter.parts)
        (cli_dir / "vibe.cmd").write_bytes(
            f'@echo off\r\n"%~dp0..\\{relative_python}" -I -B -m vibe %*\r\n'.encode("utf-8")
        )
    else:
        cli = cli_dir / "vibe"
        cli.write_text(
            '#!/bin/sh\n'
            'here=$(CDPATH= cd -- "${0%/*}" && pwd -P) || exit 1\n'
            f'exec "$here/../{interpreter.as_posix()}" -I -B -m vibe "$@"\n',
            encoding="utf-8",
        )
        cli.chmod(0o755)


def install_node_toolchain(
    target_config: dict[str, Any],
    node_archive: Path,
    payload: Path,
    work_dir: Path,
    expected_npm_version: str,
) -> None:
    node_root = extract_source(node_archive, work_dir / "node-source")
    node_source = node_root / target_config["node_source"]
    node_destination = payload / target_config["node_entrypoint"]
    if not node_source.is_file():
        raise SystemExit(f"Node distribution is missing {target_config['node_source']}")
    node_destination.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(node_source, node_destination)

    npm_source = node_root / target_config["npm_source"]
    npm_destination = payload / "tools" / "npm"
    if not npm_source.is_dir():
        raise SystemExit(f"Node distribution is missing npm at {target_config['npm_source']}")
    _validate_npm_links(npm_source)
    shutil.copytree(npm_source, npm_destination)
    if any(path.is_symlink() for path in npm_destination.rglob("*")):
        raise SystemExit("Private Runtime npm must not contain symlinks")

    npm_entrypoint = payload / target_config["npm_entrypoint"]
    npm_package = npm_destination / "package.json"
    npm_license = npm_destination / "LICENSE"
    if not npm_entrypoint.is_file() or not npm_package.is_file() or not npm_license.is_file():
        raise SystemExit("Node distribution contains an incomplete npm package")
    npm_metadata = json.loads(npm_package.read_text(encoding="utf-8"))
    if npm_metadata.get("version") != expected_npm_version:
        raise SystemExit(
            f"Node distribution contains npm {npm_metadata.get('version')}, expected {expected_npm_version}"
        )
    tools_root = payload / "tools"
    if {path.name for path in tools_root.iterdir()} != {"bin", "npm"}:
        raise SystemExit("Private Runtime tools must contain only Node.js and npm")
    if {path.name for path in node_destination.parent.iterdir()} != {node_destination.name}:
        raise SystemExit("Private Runtime tools/bin must contain only the Node.js executable")

    licenses = payload / "licenses"
    licenses.mkdir()
    for source, name in [
        (node_root / "LICENSE", "node-LICENSE"),
        (REPO_ROOT / "LICENSE", "avibe-LICENSE"),
        (npm_license, "npm-LICENSE"),
    ]:
        if not source.is_file():
            raise SystemExit(f"Required Runtime license is missing: {source}")
        shutil.copy2(source, licenses / name)

    if target_config["os"] != "windows":
        node_destination.chmod(node_destination.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)

    completed = subprocess.run(
        [str(node_destination), str(npm_entrypoint), "--version"],
        cwd=work_dir,
        check=True,
        capture_output=True,
        text=True,
    )
    if completed.stdout.strip() != expected_npm_version:
        raise SystemExit("Private npm entrypoint returned an unexpected version")


def prepare_node_toolchain(
    target_config: dict[str, Any],
    node_source: dict[str, str],
    cache_dir: Path,
    work_dir: Path,
    expected_npm_version: str,
    *,
    cancel_event: threading.Event | None = None,
) -> Path:
    """Download, extract, validate, and stage Node.js + npm outside the Runtime payload."""
    if cancel_event is not None and cancel_event.is_set():
        raise _BuildCancelled("Node toolchain preparation cancelled")
    node_archive = download(node_source, cache_dir)
    if cancel_event is not None and cancel_event.is_set():
        raise _BuildCancelled("Node toolchain preparation cancelled")
    staged = work_dir / "node-staged"
    staged.mkdir()
    install_node_toolchain(
        target_config,
        node_archive,
        staged,
        work_dir,
        expected_npm_version,
    )
    return staged


def stage_node_toolchain(staged: Path, payload: Path) -> None:
    """Move a verified staged Node.js + npm tree into the Runtime payload."""
    rename_payload(staged / "tools", payload / "tools")
    licenses = payload / "licenses"
    licenses.mkdir(exist_ok=True)
    for item in sorted((staged / "licenses").iterdir()):
        os.replace(item, licenses / item.name)


def _validate_npm_links(npm_source: Path) -> None:
    """Allow only npm's contained file links, which copytree dereferences."""

    root = npm_source.resolve(strict=True)
    for link in npm_source.rglob("*"):
        if not link.is_symlink():
            continue
        try:
            target = link.resolve(strict=True)
            target.relative_to(root)
        except (OSError, ValueError) as exc:
            raise SystemExit(f"Bundled npm link escapes its package: {link}") from exc
        if not target.is_file():
            raise SystemExit(f"Bundled npm link must target a regular file: {link}")


# Where the Runtime ships the voice hardware codec; core/voice_codec_runtime.py reads the same place.
VOICE_CODEC_DIR = PurePosixPath("python/lib/avibe-voice-codec")


# The build needs a compiler and the system tools, nothing else from the host.
_VOICE_CODEC_ENV = ("PATH", "TMPDIR", "TMP", "TEMP", "HOME", "USER", "LANG", "LC_ALL", "SDKROOT")
_VOICE_CODEC_INSTALL_NAME = "@rpath/libopus.dylib"
_VOICE_CODEC_ALLOWED_LINKS = {"/usr/lib/libSystem.B.dylib"}


def _voice_codec_build_env(arch: str, minimum: str) -> dict[str, str]:
    """A minimal environment plus the target flags: no inherited CFLAGS, CC or library paths."""
    flags = f"-arch {arch} -mmacosx-version-min={minimum}"
    return {
        **{name: os.environ[name] for name in _VOICE_CODEC_ENV if os.environ.get(name)},
        "CFLAGS": f"{flags} -O2",
        "LDFLAGS": f"{flags} -Wl,-install_name,{_VOICE_CODEC_INSTALL_NAME}",
    }


def _macho_info(tool: str, *arguments: str) -> str:
    return subprocess.run([tool, *arguments], capture_output=True, text=True, check=True).stdout


def _voice_codec_verified(library: Path, *, arch: str, minimum: str, version: str) -> None:
    """Refuse the built library unless the file itself is what was asked for.

    libtool sets its own install name at link time, so the flag passed to configure is not the
    answer; the file is. It must be a single architecture, carry the install name the host loads,
    link only the system library, be built for the minimum macOS, and load and report the version.
    """
    install_name = _macho_info("otool", "-D", str(library)).splitlines()[-1].strip()
    if install_name != _VOICE_CODEC_INSTALL_NAME:
        raise SystemExit(f"Voice codec install name is {install_name}, not {_VOICE_CODEC_INSTALL_NAME}")
    linked = [line.split()[0] for line in _macho_info("otool", "-L", str(library)).splitlines()[1:]
              if line.startswith("	")]
    unexpected = set(linked) - _VOICE_CODEC_ALLOWED_LINKS - {_VOICE_CODEC_INSTALL_NAME}
    if unexpected:
        raise SystemExit(f"Voice codec links libraries it must not: {sorted(unexpected)}")
    if _macho_info("lipo", "-info", str(library)).strip() != f"Non-fat file: {library} is architecture: {arch}":
        raise SystemExit(f"Voice codec is not a single {arch} binary")
    if f"minos {minimum}" not in _macho_info("otool", "-l", str(library)):
        raise SystemExit(f"Voice codec was not built for macOS {minimum}")
    loaded = subprocess.run(
        [sys.executable, "-c",
         "import ctypes,sys;lib=ctypes.CDLL(sys.argv[1]);"
         "lib.opus_get_version_string.restype=ctypes.c_char_p;"
         "print(lib.opus_get_version_string().decode())", str(library)],
        capture_output=True, text=True, check=False)
    if loaded.returncode != 0 or loaded.stdout.strip() != f"libopus {version}":
        raise SystemExit(f"Voice codec did not load and report {version}")


def compile_voice_codec(
    target_config: dict[str, Any],
    source: dict[str, str],
    cache_dir: Path,
    work_dir: Path,
    *,
    cancel_event: threading.Event | None = None,
) -> tuple[Path, Path] | None:
    """Build libopus from the pinned Xiph source into an isolated prefix (macOS only)."""
    if target_config["os"] != "macos":
        return None
    if cancel_event is not None and cancel_event.is_set():
        raise _BuildCancelled("Voice codec build cancelled")
    arch = {"aarch64": "arm64", "x86_64": "x86_64"}[target_config["arch"]]
    minimum = target_config["voice_codec_minimum_macos"]
    archive = download(source, cache_dir)
    if cancel_event is not None and cancel_event.is_set():
        raise _BuildCancelled("Voice codec build cancelled")
    tree = extract_source(archive, work_dir / "voice-codec-source")
    # A binary build must be redistributed with its licence and the patent notices in COPYING.
    # Checked before anything is built, so nothing can enter the bundle without it.
    copying = tree / "COPYING"
    if not copying.is_file():
        raise SystemExit("Opus source has no COPYING; refusing to ship the library without its licence")
    prefix = work_dir / "voice-codec-prefix"
    env = _voice_codec_build_env(arch, minimum)

    def run_step(command: list[str]) -> None:
        if cancel_event is not None:
            _run_cancellable(command, cwd=tree, env=env, cancel_event=cancel_event)
        else:
            run(command, cwd=tree, env=env)

    run_step(
        [
            "./configure",
            f"--host={arch.replace('arm64', 'aarch64')}-apple-darwin",
            "--disable-static",
            "--enable-shared",
            "--disable-doc",
            "--disable-extra-programs",
            f"--prefix={prefix}",
        ]
    )
    run_step(["make", f"-j{os.cpu_count() or 2}"])
    run_step(["make", "install"])
    return prefix / "lib" / "libopus.0.dylib", copying


def stage_voice_codec(
    target_config: dict[str, Any],
    source: dict[str, str],
    built: tuple[Path, Path],
    payload: Path,
) -> None:
    """Normalize, ad-hoc sign, verify, and place the built libopus into the Runtime."""
    built_library, copying = built
    arch = {"aarch64": "arm64", "x86_64": "x86_64"}[target_config["arch"]]
    minimum = target_config["voice_codec_minimum_macos"]
    destination = payload.joinpath(*VOICE_CODEC_DIR.parts)
    destination.mkdir(parents=True, exist_ok=True)
    library = destination / "libopus.dylib"
    shutil.copyfile(built_library, library)
    # libtool appends its own prefix-qualified install name after LDFLAGS. Normalize the copied
    # library before the verifier reads it and before any signature is applied.
    run(["install_name_tool", "-id", _VOICE_CODEC_INSTALL_NAME, str(library)])
    # Normalize first, then establish the ad-hoc signature the load probe needs. Nothing mutates the
    # Mach-O after this point; the release (or acceptance) signer replaces this signature later.
    run(["codesign", "--force", "--sign", "-", str(library)])
    _voice_codec_verified(library, arch=arch, minimum=minimum, version=source["version"])
    licenses = payload / "licenses"
    licenses.mkdir(exist_ok=True)
    shutil.copy2(copying, licenses / "opus-COPYING")


def install_voice_codec(target_config: dict[str, Any], source: dict[str, str], cache_dir: Path,
                        payload: Path, work_dir: Path) -> None:
    """Build libopus from the pinned Xiph source into the Runtime (macOS only).

    It is signed with the rest of the tree, so the hardened-runtime Python's library validation
    accepts it; the host checks that signature (whole file, same signer as its interpreter) before
    every load, since library validation alone does not catch altered pages at load time.
    """
    built = compile_voice_codec(target_config, source, cache_dir, work_dir)
    if built is not None:
        stage_voice_codec(target_config, source, built, payload)


def record_voice_codec(payload: Path, version: str) -> None:
    """Name the shipped codec's version. Its integrity is its code signature (re-signing changes
    its bytes, so no build-time hash could survive the release or acceptance signer)."""
    library = payload.joinpath(*VOICE_CODEC_DIR.parts) / "libopus.dylib"
    if library.is_file():
        (library.parent / "voice-codec.json").write_text(
            json.dumps({"opus_version": version}, sort_keys=True) + "\n", encoding="utf-8")


def write_inventory(private_python: Path, payload: Path) -> None:
    program = """
import importlib.metadata
import json
items = sorted(
    ({"name": item.metadata["Name"], "version": item.version} for item in importlib.metadata.distributions()),
    key=lambda item: (item["name"].lower(), item["version"]),
)
print(json.dumps({"schema_version": 1, "python_packages": items}, indent=2, sort_keys=True))
"""
    completed = subprocess.run(
        [str(private_python), "-I", "-c", program],
        check=True,
        capture_output=True,
        text=True,
    )
    (payload / "runtime-packages.json").write_text(completed.stdout, encoding="utf-8")


def reserve_loopback_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        listener.bind(("127.0.0.1", 0))
        return int(listener.getsockname()[1])


def collect_probe_diagnostics(
    probe_home: Path,
    *,
    tail_bytes: int = PROBE_DIAGNOSTIC_TAIL_BYTES,
) -> str:
    """Render what the probe Runtime recorded about itself, for the job log.

    The probe runs with its whole HOME inside a temporary directory, so the
    service and UI logs that explain a startup failure are written and then
    deleted without ever reaching the job output. Whoever reads the job is left
    holding an exception about the probe rather than about the process that
    died. Every file is optional: the point is to report whatever exists.
    """
    sections = [f"--- Private Runtime probe diagnostics: {probe_home} ---"]
    for relative in PROBE_DIAGNOSTIC_FILES:
        path = probe_home.joinpath(*relative.split("/"))
        try:
            raw = path.read_bytes()
        except FileNotFoundError:
            sections.append(f"--- {relative}: absent ---")
            continue
        except OSError as error:
            sections.append(f"--- {relative}: unreadable: {error} ---")
            continue
        kept = f"last {tail_bytes} of {len(raw)} bytes" if len(raw) > tail_bytes else f"{len(raw)} bytes"
        sections.append(f"--- {relative} ({kept}) ---")
        sections.append(raw[-tail_bytes:].decode("utf-8", "replace").strip() or "(empty)")
    return "\n".join(sections)


def terminate_probe_processes(probe_home: Path) -> None:
    """Take down whatever the probe's pid files still name.

    `vibe stop` is the supported path and has already run; this covers only what
    it could not. A UI process that failed its health checks is still recorded
    and left running, and the log handles it holds make the temporary
    directory's removal fail on Windows, so a cleanup error ends up replacing
    the real one. A survivor would also still hold the reserved port.
    """
    for relative in PROBE_PID_FILES:
        path = probe_home.joinpath(*relative.split("/"))
        try:
            pid = int(path.read_text(encoding="utf-8").strip())
        except (OSError, ValueError):
            continue
        if pid <= 0:
            continue
        print(f"--- terminating leftover probe process {relative} pid={pid} ---", file=sys.stderr, flush=True)
        if os.name == "nt":
            # /T carries the inherited log sinks with it, and without /F a
            # process already wedged enough to reach here will not go.
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(pid)],
                check=False,
                capture_output=True,
                timeout=30,
            )
            continue
        try:
            os.kill(pid, signal.SIGTERM)
        except OSError:
            continue
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            try:
                os.kill(pid, 0)
            except OSError:
                break
            time.sleep(0.1)
        else:
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass


def verify_payload(
    target_config: dict[str, Any],
    payload: Path,
    work_dir: Path,
    expected_npm_version: str,
) -> None:
    # Keep AVIBE_HOME short on macOS: its absolute state path is embedded in the
    # AF_UNIX dispatch address, whose platform limit is much smaller than a
    # typical CI checkout path.
    #
    # Cleanup errors are ignored because a process that outlived the failure
    # path holds handles here on Windows, and the resulting PermissionError
    # would be the exception the job reports instead of the one that matters.
    with tempfile.TemporaryDirectory(prefix="avibe-probe-", ignore_cleanup_errors=True) as probe_home:
        home = Path(probe_home)
        try:
            _verify_payload_with_home(
                target_config,
                payload,
                work_dir,
                home,
                expected_npm_version,
            )
        except BaseException:
            # SystemExit is how this script reports verification failures, so
            # this has to catch BaseException to see them at all. The probe HOME
            # is about to be removed and takes the only account of the failure
            # with it, so report it here, and leave nothing running.
            terminate_probe_processes(home)
            # The log sinks are separate processes that exit once the pipe they
            # hold closes; give them a moment to drain before reading.
            time.sleep(1.0)
            sys.stdout.flush()
            print(collect_probe_diagnostics(home), file=sys.stderr, flush=True)
            raise


def private_probe_environment(probe_home: Path, node: Path, npm_cli: Path, payload: Path) -> dict[str, str]:
    inherited_path = os.environ.get("PATH", "")
    retained_env = {
        name: value
        for name, value in os.environ.items()
        if name
        in {
            "COMSPEC",
            "LANG",
            "LC_ALL",
            "PATHEXT",
            "SYSTEMROOT",
            "TEMP",
            "TMP",
            "TMPDIR",
            "WINDIR",
        }
    }
    return {
        **retained_env,
        "HOME": str(probe_home),
        "ZDOTDIR": str(probe_home),
        "USERPROFILE": str(probe_home),
        "APPDATA": str(probe_home / "appdata"),
        "LOCALAPPDATA": str(probe_home / "local-appdata"),
        "XDG_CACHE_HOME": str(probe_home / "cache"),
        "XDG_CONFIG_HOME": str(probe_home / "config"),
        "XDG_DATA_HOME": str(probe_home / "data"),
        "XDG_STATE_HOME": str(probe_home / "state"),
        "CODEX_HOME": str(probe_home / "codex"),
        "AVIBE_HOME": str(probe_home),
        "PATH": os.pathsep.join(
            part
            for part in (
                str(payload / CLI_BIN_DIR),
                inherited_path,
            )
            if part
        ),
        "VIBE_SHOW_RUNTIME_NODE_BIN": str(node),
        "AVIBE_DESKTOP_NPM_CLI": str(npm_cli),
        "AVIBE_DESKTOP_BACKENDS_ROOT": str(probe_home / "backends"),
        "AVIBE_DESKTOP_MANAGED_RUNTIME": "1",
        "AVIBE_DESKTOP_RUNTIME_ROOT": str(payload),
        "AVIBE_DESKTOP_RUNTIME_ID": hashlib.sha256(
            f"avibe-probe:{probe_home}:{payload}".encode("utf-8")
        ).hexdigest(),
        "VIBE_INSTALL_SKIP_SHOW_RUNTIME": "1",
        "VIBE_INSTALL_SKIP_ASKILL": "1",
        "VIBE_ASKILL_AUTO_UPDATE": "0",
        "VIBE_MODEL_HUB_ENABLED": "0",
        "PYTHONDONTWRITEBYTECODE": "1",
    }


def _decode_stop_stream(stream: Any) -> str | None:
    """Normalize a captured stream that may have skipped `text=True` decoding.

    `subprocess.run` decodes its streams on the completion path, which a timeout
    never reaches: `TimeoutExpired` carries whatever was captured before the
    deadline as raw bytes even when the call asked for text, and an unwritten
    stream as `None`. Formatting those bytes would raise a `TypeError` out of
    the `finally` that calls this, masking the probe failure this whole path
    exists to report. Decode the way the probe diagnostics do, so an undecodable
    byte is reported rather than raised.
    """
    if isinstance(stream, bytes):
        return stream.decode("utf-8", "replace")
    return stream


def _stop_report(outcome: str, stdout: str | None, stderr: str | None) -> str:
    lines = [f"--- vibe stop ({outcome}) ---"]
    for name, stream in (("stdout", stdout), ("stderr", stderr)):
        text = (stream or "").strip()
        if text:
            lines.append(f"--- vibe stop {name} ---")
            lines.append(text)
    return "\n".join(lines)


def stop_private_runtime(command: list[str], work_dir: Path, env: dict[str, str]) -> tuple[bool, str]:
    """Stop the probe Runtime, reporting the outcome instead of raising it.

    This is called from a `finally`, where a timeout raised here would replace
    the exception that explains why the probe failed; sending the streams to
    DEVNULL would discard the stop's own account of what it found, which is the
    other half of the same problem. Both are captured and handed back.
    """
    runtime_id = env.get("AVIBE_DESKTOP_RUNTIME_ID", "").strip()
    stop_args = ["stop", "--expect-runtime-id", runtime_id] if runtime_id else ["stop"]
    try:
        result = subprocess.run(
            [*command, *stop_args],
            cwd=work_dir,
            env=env,
            check=False,
            capture_output=True,
            text=True,
            timeout=60,
        )
    except subprocess.TimeoutExpired as error:
        return False, _stop_report(
            "timed out after 60s",
            _decode_stop_stream(error.stdout),
            _decode_stop_stream(error.stderr),
        )
    except OSError as error:
        return False, _stop_report(f"could not run: {error}", None, None)
    return result.returncode == 0, _stop_report(f"exit {result.returncode}", result.stdout, result.stderr)


def _verify_payload_with_home(
    target_config: dict[str, Any],
    payload: Path,
    work_dir: Path,
    probe_home: Path,
    expected_npm_version: str,
) -> None:
    python = payload / target_config["python_entrypoint"]
    node = payload / target_config["node_entrypoint"]
    npm_cli = payload / target_config["npm_entrypoint"]
    config_dir = probe_home / "config"
    config_dir.mkdir(parents=True)
    port = reserve_loopback_port()
    config_path = config_dir / "config.json"
    env = private_probe_environment(probe_home, node, npm_cli, payload)
    command = [str(python), "-I", "-B", "-m", "vibe"]
    agent_cwd = probe_home / "workspace"
    agent_cwd.mkdir()

    def agent_cli(*args: str) -> subprocess.CompletedProcess[str]:
        # Use the same login-shell shape as macOS agents, not a direct Python
        # module call that bypasses command discovery and the packaged shim.
        shell_command = (
            [env.get("COMSPEC", "cmd.exe"), "/d", "/c", "vibe", *args]
            if target_config["os"] == "windows"
            else ["/bin/zsh", "-lc", shlex.join(["vibe", *args])]
        )
        result = subprocess.run(shell_command, cwd=agent_cwd, env=env, check=False, capture_output=True, text=True)
        if result.returncode != 0:
            raise SystemExit(
                f"Bundled CLI {shlex.join(args)} exited {result.returncode}\n"
                f"--- stdout ---\n{result.stdout}\n--- stderr ---\n{result.stderr}"
            )
        return result

    for skill in ("use-avibe", "use-avibe-vault"):
        loaded = agent_cli("skill", "load", "--", skill)
        if f'<skill_content name="{skill}"' not in loaded.stdout:
            raise SystemExit(f"Bundled CLI did not load {skill}")
    endpoint = subprocess.run(
        [*command, "desktop", "endpoint", "--json"],
        cwd=work_dir,
        env=env,
        check=True,
        capture_output=True,
        text=True,
    )
    descriptor = json.loads(endpoint.stdout)
    seeded = json.loads(config_path.read_text(encoding="utf-8"))
    if (
        descriptor.get("schema_version") != 1
        or seeded.get("setup_completed") is not False
        or (seeded.get("platforms") or {}).get("enabled") != []
        or (seeded.get("platforms") or {}).get("primary") != "avibe"
    ):
        raise SystemExit("Private Runtime did not seed a fresh Workbench onboarding config")

    # Keep the seeded first-run shape intact; only move this isolated probe off
    # the product's default port so a developer build cannot collide with an
    # Avibe Runtime already running on the host.
    seeded["ui"]["setup_host"] = "127.0.0.1"
    seeded["ui"]["setup_port"] = port
    seeded["ui"]["open_browser"] = False
    config_path.write_text(json.dumps(seeded), encoding="utf-8")
    endpoint = subprocess.run(
        [*command, "desktop", "endpoint", "--json"],
        cwd=work_dir,
        env=env,
        check=True,
        capture_output=True,
        text=True,
    )
    descriptor = json.loads(endpoint.stdout)
    if descriptor != {"schema_version": 1, "origin": f"http://127.0.0.1:{port}"}:
        raise SystemExit("Private Runtime did not honor the isolated desktop endpoint")

    run([str(node), "--version"], cwd=work_dir, env=env)
    npm_version = subprocess.run(
        [str(node), str(npm_cli), "--version"],
        cwd=work_dir,
        env=env,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    if npm_version != expected_npm_version:
        raise SystemExit("Private Runtime npm version does not match runtime-sources.json")

    ready_url = f"http://127.0.0.1:{port}/ready"
    try:
        run([*command, "start", "--no-open-browser"], cwd=work_dir, env=env)
        deadline = time.monotonic() + 90
        last_error: Exception | None = None
        while time.monotonic() < deadline:
            try:
                request = urllib.request.Request(ready_url, headers={"Host": f"127.0.0.1:{port}"})
                with urllib.request.urlopen(request, timeout=2) as response:
                    readiness = json.loads(response.read(4097))
                if (
                    readiness.get("schema_version") == 1
                    and readiness.get("product") == "avibe"
                    and readiness.get("ready") is True
                ):
                    break
            except Exception as error:
                last_error = error
            time.sleep(0.25)
        else:
            raise SystemExit(f"Private Runtime did not become ready: {last_error}")
    finally:
        stopped, stop_report = stop_private_runtime(command, work_dir, env)
        print(stop_report, file=sys.stderr, flush=True)
    if not stopped:
        raise SystemExit("Private Runtime failed to stop cleanly")

    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        try:
            urllib.request.urlopen(ready_url, timeout=1).close()
        except Exception:
            break
        time.sleep(0.25)
    else:
        raise SystemExit("Private Runtime remained reachable after stop")


def prune_payload(payload: Path) -> None:
    for directory in sorted(payload.rglob("__pycache__"), reverse=True):
        shutil.rmtree(directory)
    for file in payload.rglob("*.pyc"):
        file.unlink()


def python_library(private_python: Path, payload: Path) -> Path:
    """Return the payload directory the Runtime imports its Python from.

    Only this directory is compiled. Other `.py` files in the tree are not
    imported, and some are not Python: the Windows interpreter ships Tix
    preference files under `tcl/` that compileall rejects.
    """
    completed = subprocess.run(
        [
            str(private_python),
            "-I",
            "-B",
            "-c",
            "import sysconfig; print(sysconfig.get_path('stdlib')); print(sysconfig.get_path('purelib'))",
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    stdlib, purelib = (Path(line).resolve() for line in completed.stdout.splitlines())
    if not purelib.is_relative_to(stdlib):
        raise SystemExit(f"Runtime site-packages is outside its standard library: {purelib}")
    # Under the payload path compileall is given, so `-s` matches its paths.
    return payload / stdlib.relative_to(payload.resolve())


def install_program_layer_loader(library: Path) -> None:
    """Let a later program lie over the sealed one: docs/plans/program-layer.md.

    Installed before the bytecode, the signatures and the tree hash, which all
    cover it. It does nothing until a pointer beside the installed Runtime names
    a layer.
    """
    source = REPO_ROOT / "desktop" / "program-layer"
    site_packages = library / "site-packages"
    for name, installed in (
        ("_avibe_program_layer.py", "_avibe_program_layer.py"),
        ("avibe_program_layer.pth", "avibe_program_layer.pth"),
        ("roots.json", "_avibe_program_layer_roots.json"),
    ):
        destination = site_packages / installed
        if destination.exists():
            raise SystemExit(f"A dependency already ships {installed}")
        shutil.copyfile(source / name, destination)


def compile_payload(private_python: Path, library: Path) -> None:
    """Ship the Runtime's bytecode inside its verified tree.

    The installed Runtime runs with `-B`: a `.pyc` written at run time would
    fail `verify_installed_tree`. Without shipped bytecode, every Runtime
    process therefore recompiles every module it imports. Unchecked-hash
    bytecode stays valid wherever the tree is extracted, since it records no
    source mtime, and the tree hash already binds each `.pyc` to its source.
    """
    run(
        [
            str(private_python),
            "-I",
            # compileall writes every file explicitly; `-B` only keeps its own
            # imports from leaving timestamp bytecode that it then skips as current.
            "-B",
            "-m",
            "compileall",
            "-q",
            "-j",
            "0",
            "--invalidation-mode",
            "unchecked-hash",
            # Record paths relative to the library, not this build's work dir.
            # The import system rewrites them to the installed location on load.
            "-s",
            str(library),
            str(library),
        ]
    )
    # A Runtime that quietly compiles at run time again is the cost this step
    # removes, and nothing downstream would notice it, so check what shipped.
    sources = {source.parent / source.stem for source in library.rglob("*.py")}
    compiled = set()
    for bytecode in library.rglob("__pycache__/*.pyc"):
        with bytecode.open("rb") as header:
            # The flags word follows the magic number; 1 is unchecked-hash.
            if int.from_bytes(header.read(8)[4:], "little") != 1:
                raise SystemExit(f"Runtime bytecode is not unchecked-hash: {bytecode}")
        compiled.add(bytecode.parent.parent / bytecode.name.rsplit(".", 2)[0])
    if missing := sorted(sources - compiled):
        raise SystemExit(f"{len(missing)} Runtime sources have no bytecode, including {missing[0]}.py")


def sign_payload(target_config: dict[str, Any], payload: Path, identity: str, keychain: str | None) -> None:
    """Sign every Mach-O in the payload before anything hashes or archives it.

    Signing rewrites each binary, so it precedes the probe that runs the
    shipped tree, the archive, and the tree hash. CI runners do not enforce
    library validation or the JIT restriction, so the probe proves the signed
    tree still runs, not that its entitlements suffice (see entitlements/).
    """
    if target_config["os"] != "macos":
        raise SystemExit("Only macOS Runtime payloads are code signed here")
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import macos_signing

    try:
        count = macos_signing.sign_runtime(
            payload,
            arch=target_config["arch"],
            python_executable=payload / target_config["python_entrypoint"],
            node_executable=payload / target_config["node_entrypoint"],
            identity=identity,
            keychain=keychain,
        )
    except macos_signing.SigningError as error:
        raise SystemExit(f"Runtime code signing failed: {error}") from None
    print(f"--- signed {count} Runtime Mach-O files ---", file=sys.stderr, flush=True)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--target", required=True)
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
    parser.add_argument("--cache", type=Path, default=DESKTOP_DIR / "target" / "runtime-cache")
    # A signed packaging run exports these after importing its Developer ID.
    parser.add_argument(
        "--codesign-identity",
        default=os.environ.get("AVIBE_CODESIGN_IDENTITY"),
        help="macOS: sign every Runtime Mach-O with this Developer ID identity before archiving",
    )
    parser.add_argument(
        "--codesign-keychain",
        default=os.environ.get("AVIBE_CODESIGN_KEYCHAIN"),
        help="keychain that holds --codesign-identity",
    )
    args = parser.parse_args()

    sources = json.loads(SOURCES_PATH.read_text(encoding="utf-8"))
    if sources.get("schema_version") != 2:
        raise SystemExit("Unsupported runtime-sources.json schema")
    required_binary_wheels = sources["required_binary_wheels"]
    if set(required_binary_wheels) & set(sources.get("sdist_build_allowlist", [])):
        raise SystemExit("Required binary wheels cannot be sdist exceptions")
    try:
        target_config = sources["targets"][args.target]
    except KeyError:
        raise SystemExit(f"Unsupported target: {args.target}") from None

    args.cache.mkdir(parents=True, exist_ok=True)

    work_parent = DESKTOP_DIR / "target"
    work_parent.mkdir(exist_ok=True)
    # Same reason as the probe HOME: a leftover Windows handle on the payload's
    # own DLLs must not turn into the exception the job reports. The stale
    # directory under desktop/target/ is the cheaper of the two outcomes.
    with tempfile.TemporaryDirectory(
        prefix=f"runtime-{args.target}-",
        dir=work_parent,
        ignore_cleanup_errors=True,
    ) as temporary:
        work_dir = Path(temporary)
        payload = work_dir / "payload"
        cancel_event = threading.Event()

        def cancel_on_failure(future: concurrent.futures.Future[Any]) -> None:
            if future.cancelled() or future.exception() is not None:
                cancel_event.set()

        # Overlap independent asset preparation (Node.js + npm staging and, on
        # macOS, the libopus source build) with Python extraction, wheel build,
        # dependency install, and bytecode compilation. Every background worker
        # writes only to its own subdirectory of work_dir and joins before
        # signing, probing, and archiving.
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            node_future = pool.submit(
                prepare_node_toolchain,
                target_config,
                target_config["node"],
                args.cache,
                work_dir,
                sources["npm_version"],
                cancel_event=cancel_event,
            )
            node_future.add_done_callback(cancel_on_failure)
            voice_codec_future: concurrent.futures.Future[tuple[Path, Path] | None] | None = None
            if target_config["os"] == "macos":
                voice_codec_future = pool.submit(
                    compile_voice_codec,
                    target_config,
                    sources["voice_codec"],
                    args.cache,
                    work_dir,
                    cancel_event=cancel_event,
                )
                voice_codec_future.add_done_callback(cancel_on_failure)

            try:
                python_archive = download(target_config["python"], args.cache)
                python_root = extract_source(python_archive, payload)
                if python_root.name != "python":
                    raise SystemExit(f"Unexpected Python archive root: {python_root.name}")
                private_python = payload / target_config["python_entrypoint"]
                staged_manifest = os.environ.get("AVIBE_DESKTOP_SHOW_MANIFEST")
                if staged_manifest is not None:
                    expected_manifest = Path(staged_manifest)
                else:
                    # Untagged local builds follow the ordinary local wheel's stable-release policy.
                    expected_manifest = work_dir / "show-runtime-manifest.json"
                    run(
                        [
                            sys.executable,
                            str(REPO_ROOT / "scripts" / "prepare_local_show_runtime_manifest.py"),
                            "--output",
                            str(expected_manifest),
                        ]
                    )
                wheel = runtime_wheel(work_dir, private_python, expected_manifest)
                runtime_version = install_python_environment(
                    private_python,
                    wheel,
                    work_dir,
                    sources.get("sdist_build_allowlist", []),
                )
                verify_python_runtime_excludes_agent_backends(private_python, work_dir)
                install_runtime_cli(target_config, payload)
                try:
                    staged_node = node_future.result()
                except _BuildCancelled:
                    if voice_codec_future is not None:
                        voice_codec_future.result()
                    raise
                stage_node_toolchain(staged_node, payload)
                write_inventory(private_python, payload)
                # The installed location differs from the build location and commonly
                # contains spaces (Application Support / AppData). Probe that boundary
                # before hashing the payload, so no install-time repair is necessary.
                installed_payload = work_dir / "relocated runtime"
                rename_payload(payload, installed_payload)
                payload = installed_payload
                prune_payload(payload)
                private_python = payload / target_config["python_entrypoint"]
                if voice_codec_future is not None and voice_codec_future.done():
                    # Surface an already-failed codec build before running compileall.
                    voice_codec_future.result()
                library = python_library(private_python, payload)
                install_program_layer_loader(library)
                compile_payload(private_python, library)
                if voice_codec_future is not None:
                    built_voice_codec = voice_codec_future.result()
                    if built_voice_codec is not None:
                        stage_voice_codec(target_config, sources["voice_codec"], built_voice_codec, payload)
                        record_voice_codec(payload, sources["voice_codec"]["version"])
            except BaseException:
                cancel_event.set()
                raise
        if args.codesign_identity:
            sign_payload(target_config, payload, args.codesign_identity, args.codesign_keychain)
        # Probe the tree as it ships, bytecode and signatures included, with no
        # network calls.
        verify_fetch_dependencies(private_python, work_dir, required_binary_wheels)
        verify_payload(target_config, payload, work_dir, sources["npm_version"])

        output_parent = args.output.parent
        output_parent.mkdir(parents=True, exist_ok=True)
        staged_output = Path(tempfile.mkdtemp(prefix=".runtime-output-", dir=output_parent))
        try:
            archive = staged_output / "runtime.zip"
            unpacked_size, entry_count, tree_sha256 = create_runtime_zip(payload, archive)
            verify_archived_show_manifest(archive, expected_manifest)
            wheel_digest = sha256(wheel)
            manifest = {
                "schema_version": 2,
                "runtime_version": runtime_version,
                "os": target_config["os"],
                "arch": target_config["arch"],
                "archive": archive.name,
                "archive_sha256": sha256(archive),
                "archive_size": archive.stat().st_size,
                "unpacked_size": unpacked_size,
                "entry_count": entry_count,
                "tree_sha256": tree_sha256,
                "python_entrypoint": target_config["python_entrypoint"],
                "node_entrypoint": target_config["node_entrypoint"],
                "npm_entrypoint": target_config["npm_entrypoint"],
                "python_distribution": target_config["python"],
                "node_distribution": target_config["node"],
                "npm_version": sources["npm_version"],
                "avibe_wheel": {"name": wheel.name, "sha256": wheel_digest},
            }
            (staged_output / "runtime-manifest.json").write_text(
                json.dumps(manifest, indent=2, sort_keys=True) + "\n",
                encoding="utf-8",
            )
            args.output.mkdir(parents=True, exist_ok=True)
            for name in ["runtime.zip", "runtime-manifest.json"]:
                os.replace(staged_output / name, args.output / name)
        finally:
            if staged_output.exists():
                shutil.rmtree(staged_output)

    print(json.dumps({"ok": True, "target": args.target, "output": str(args.output)}, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
