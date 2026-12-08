"""Hosted-only, read-only launch test of a published Desktop DMG."""
from __future__ import annotations

from contextlib import contextmanager
import hashlib
from http.client import HTTPConnection, HTTPException
import json
import os
from pathlib import Path
import platform
import plistlib
import re
from runpy import run_path
import signal
import socket
import subprocess
from tempfile import TemporaryDirectory
import time

_mirror = run_path(str(Path(__file__).with_name("release_mirror_desktop.py")))
_producer = _mirror["_producer"]
_updater = _mirror["_updater"]
_verified_digests = _mirror["_verified_digests"]

REPO = "avibe-bot/avibe"
GH_API = f"https://api.github.com/repos/{REPO}"
GH_DOWNLOAD = f"https://github.com/{REPO}/releases/download"
KEY = Path(__file__).resolve().parents[1] / "desktop/updater/public-key.txt"
INTEL = "x86_64-apple-darwin"
ARM = "aarch64-apple-darwin"
LEGACY_TAG = "v3.2.11"
# Existing pre-signed-era pin, from the release mirror's frozen index.
LEGACY_DIGEST = "01332775c5a2a0974591492b3e45a3b63fe0955cbb6c04d36f87a92aebec2935"
PROOF_TAG = "gh-v3.2.12rc8"
STABLE = re.compile(r"v(?:0|[1-9][0-9]{0,5})(?:\.(?:0|[1-9][0-9]{0,5})){2}")
PORT = 5123  # Desktop's fresh-default loopback setup port; never use an existing listener.
STAGES = (
    "admission", "stage2_idle", "signed_controls", "signed_checksums", "dmg_checksum",
    "gui_session", "dmg_signature", "dmg_notarization", "install", "app_signature",
    "app_notarization", "quarantine", "launch", "health", "version", "quit",
)


class MissingAsset(Exception):
    pass


class DownloadError(Exception):
    pass


class Evidence:
    def __init__(self):
        self.data = {
            "mode": None,
            "version": None,
            "launch_mode": "direct_exec_after_assessment",
            "first_open_dialog": "not_exercised",
            "launch_reason": None,
            "verdicts": dict.fromkeys(STAGES, "not_run"),
            "ms": {},
        }

    @contextmanager
    def stage(self, name: str):
        started = time.monotonic()
        self.data["verdicts"][name] = "fail"
        try:
            yield
        except MissingAsset:
            self.data["verdicts"][name] = "missing_asset"
            raise
        else:
            self.data["verdicts"][name] = "pass"
        finally:
            self.data["ms"][name] = round((time.monotonic() - started) * 1000)


def require(condition: bool) -> None:
    if not condition:
        raise ValueError("Smoke assertion failed")


def command(*argv, timeout=30) -> bytes:
    return subprocess.run(argv, check=True, timeout=timeout, stdout=subprocess.PIPE,
                          stderr=subprocess.STDOUT).stdout


def download(url: str, path: Path, limit: int) -> None:
    # -q first: ignore curlrc. HTTPS only, no auth, bounded transfer; never emit diagnostics.
    result = subprocess.run(
        ["/usr/bin/curl", "-q", "-fsSL", "--proto", "=https", "--proto-redir", "=https",
         "--max-time", "90", "--connect-timeout", "10", "--max-filesize", str(limit),
         "--output", str(path), "--write-out", "%{http_code}", url],
        timeout=95, capture_output=True,
    )
    if result.stdout == b"404":
        raise MissingAsset
    if not (result.returncode == 0 and result.stdout == b"200" and 0 < path.stat().st_size <= limit):
        raise DownloadError


def api_json(path: str, root: Path) -> dict:
    dest = root / "github.json"
    download(f"{GH_API}/{path}", dest, 1024 * 1024)
    return json.loads(dest.read_bytes())


def require_idle_stage2(root: Path) -> None:
    # Public equivalent of native_update/guard.py's fixed-origin check. An
    # observation, not a lease: unreadable and active runs both fail closed.
    for status in ("in_progress", "queued", "requested", "waiting", "pending"):
        body = api_json(f"actions/workflows/desktop-release.yml/runs?status={status}&per_page=1", root)
        require(type(body.get("total_count")) is int and body["total_count"] == 0 and body.get("workflow_runs") == [])


def approved_mode(tag: str, event: str) -> str:
    require(STABLE.fullmatch(tag) is not None)
    if event == "pull_request" and tag == LEGACY_TAG:
        return "pinned_pre_signed_era"
    require(event == "workflow_dispatch")
    return "signed"


def tag_commit(tag: str, root: Path) -> str:
    obj = api_json(f"git/ref/tags/{tag}", root)["object"]
    if obj["type"] == "tag":
        require(re.fullmatch(r"[0-9a-f]{40}", obj["sha"]) is not None)
        obj = api_json(f"git/tags/{obj['sha']}", root)["object"]
    require(obj["type"] == "commit" and re.fullmatch(r"[0-9a-f]{40}", obj["sha"]) is not None)
    return obj["sha"]


def signed_digest(tag: str, target: str, root: Path, *, tamper=False) -> str:
    version = _producer["desktop_version_from_tag"](tag)
    dmg_name, *_, sums_name = _producer["asset_names"](version, target)

    def read(name: str, limit: int) -> bytes:
        dest = root / name
        if not tamper:
            download(f"{GH_DOWNLOAD}/{tag}/{name}", dest, limit)
        data = dest.read_bytes()
        # Negative control reuses the already fetched, verified RC bytes.
        if tamper and name == sums_name + ".sig":
            data = (b"A" if data[:1] != b"A" else b"B") + data[1:]
        return data

    # Same trust root, filename/comment and provenance checks as the release mirror.
    return _verified_digests(tag, tag_commit(tag, root), version, target, _updater["checksum_entries"](version, target),
                             sums_name, read, KEY.read_text(encoding="ascii"))[dmg_name]


def verified_dmg(tag: str, target: str, digest: str, root: Path) -> Path:
    name = _producer["asset_names"](_producer["desktop_version_from_tag"](tag), target)[0]
    path = root / name
    download(f"{GH_DOWNLOAD}/{tag}/{name}", path, 1024**3)
    with path.open("rb") as stream:
        require(hashlib.file_digest(stream, "sha256").hexdigest() == digest)
    return path


def signed_controls(root: Path) -> None:
    verified_dmg(PROOF_TAG, ARM, signed_digest(PROOF_TAG, ARM, root), root)
    for tag, target, tamper, rejection in (
        (PROOF_TAG, ARM, True, ValueError), (LEGACY_TAG, INTEL, False, MissingAsset),
    ):
        try:
            signed_digest(tag, target, root, tamper=tamper)
        except rejection:
            continue
        raise ValueError("Signed verifier accepted a negative control")


def quarantine(path: Path, attribute: str) -> None:
    command("/usr/bin/xattr", "-w", "com.apple.quarantine", attribute, path)
    require(command("/usr/bin/xattr", "-p", "com.apple.quarantine", path).strip() == attribute.encode())


def notarized(path: Path, kind: str) -> None:
    command("/usr/bin/xcrun", "stapler", "validate", path, timeout=60)
    options = ["--context", "context:primary-signature"] if kind == "open" else []
    verdict = command("/usr/sbin/spctl", "--assess", "--type", kind, "--ignore-cache", "--no-cache", "-vvv",
                      *options, path, timeout=60)
    require(b"source=Notarized Developer ID" in verdict)


def occupied() -> bool:
    with socket.socket() as sock:
        sock.settimeout(1)
        return sock.connect_ex(("127.0.0.1", PORT)) == 0


def local_json(path: str) -> dict:
    # Direct HTTP, no proxies, redirects, application output or auth tokens.
    conn = HTTPConnection("127.0.0.1", PORT, timeout=2)
    try:
        conn.request("GET", path)
        response = conn.getresponse()
        if response.status == 200:
            body = json.loads(response.read(65536))
            if isinstance(body, dict):
                return body
    except (OSError, HTTPException, ValueError):
        pass
    finally:
        conn.close()
    return {}


def ready_runtime(runtime_id: str) -> bool:
    ready = local_json("/ready")
    return (ready.get("product") == "avibe" and ready.get("ready") is True
            and ready.get("desktop_runtime_id") == runtime_id and local_json("/health").get("status") == "ok")


def wait_for(probe, seconds):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if result := probe():
            return result
        time.sleep(1)
    raise TimeoutError


def stop_bundled_runtime(home: Path, manifest: dict, env: dict[str, str]) -> None:
    # Mirror the Desktop host's private tree and scope the same stop verb to
    # the identity that answered readiness. Never call a PATH-installed CLI.
    runtime_root = home / "Library/Application Support/bot.avibe.desktop/runtime/trees.noindex"
    runtime_id = manifest["archive_sha256"]
    version_dir = runtime_root / manifest["runtime_version"]
    require(version_dir.resolve().is_relative_to(runtime_root.resolve()))
    candidates = []
    for slot in (runtime_id[:16], runtime_id[:16] + "-repair"):
        tree = (version_dir / slot).resolve()
        python = (tree / manifest["python_entrypoint"]).resolve()
        if (tree.is_relative_to(runtime_root.resolve()) and python.is_relative_to(tree)
                and python.is_file() and (tree / ".avibe-runtime.json").is_file()
                and json.loads((tree / ".avibe-runtime.json").read_bytes()) == manifest):
            candidates.append(python)
    require(len(candidates) == 1)
    subprocess.run(
        [candidates[0], "-I", "-B", "-m", "vibe", "stop", "--expect-runtime-id", runtime_id],
        env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True, timeout=60,
    )


def launch_smoke(dmg: Path, version: str, root: Path, evidence: Evidence) -> None:
    with evidence.stage("gui_session"):
        require(os.getuid() != 0 and Path("/dev/console").stat().st_uid == os.getuid())
        command("/bin/launchctl", "print", f"gui/{os.getuid()}")
        require(not occupied())
    # Keep browser-style quarantine in place for both assessment and exec.
    # Direct exec after a successful assessment does not test Finder's dialog.
    attribute = f"0081;{int(time.time()):x};Safari;"
    with evidence.stage("dmg_signature"):
        quarantine(dmg, attribute)
        command("/usr/bin/codesign", "--verify", "--strict", dmg)
    with evidence.stage("dmg_notarization"):
        require(command("/usr/sbin/spctl", "--status").strip() == b"assessments enabled")
        notarized(dmg, "open")
    mount = root / "mount"
    mount.mkdir()
    app = root / "Avibe.app"
    with evidence.stage("install"):
        command("/usr/bin/hdiutil", "attach", "-nobrowse", "-readonly", "-noautoopen", "-mountpoint", mount, dmg)
        try:
            command("/usr/bin/ditto", mount / "Avibe.app", app, timeout=90)
        finally:
            command("/usr/bin/hdiutil", "detach", mount)
    with evidence.stage("app_signature"):
        command("/usr/bin/codesign", "--verify", "--deep", "--strict", app, timeout=90)
    with evidence.stage("app_notarization"):
        quarantine(app, attribute)
        notarized(app, "exec")
    with evidence.stage("quarantine"):
        require(command("/usr/bin/xattr", "-p", "com.apple.quarantine", app).strip() == attribute.encode())
    proc = None
    try:
        with evidence.stage("launch"):
            info = plistlib.loads((app / "Contents/Info.plist").read_bytes())
            manifest = json.loads((app / "Contents/Resources/runtime/runtime-manifest.json").read_bytes())
            runtime_id = manifest["archive_sha256"]
            require(re.fullmatch(r"[0-9a-f]{64}", runtime_id) is not None)
            require(info["CFBundleIdentifier"] == "bot.avibe.desktop")
            executable = info["CFBundleExecutable"]
            require(re.fullmatch(r"[A-Za-z0-9_-]+", executable) is not None)
            binary = app / "Contents/MacOS" / executable
            require(command("/usr/bin/lipo", "-archs", binary).strip() == b"x86_64")
            home = root / "home"
            state = root / "state"
            env = {key: os.environ[key] for key in ("PATH", "LANG", "LOGNAME", "USER") if key in os.environ}
            for name, path in {"HOME": home, "AVIBE_HOME": state, "TMPDIR": root / "tmp"}.items():
                path.mkdir()
                env[name] = str(path)
            try:
                proc = subprocess.Popen([binary], env=env, cwd=root, stdin=subprocess.DEVNULL,
                                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            except PermissionError:
                evidence.data["launch_reason"] = "exec_permission_denied"
                raise
            except OSError:
                evidence.data["launch_reason"] = "exec_failed"
                raise

        def health_ready() -> bool:
            status = proc.poll()
            if status is not None:
                evidence.data["launch_reason"] = "app_signaled" if status < 0 else "app_exited"
                raise ValueError("App stopped before readiness")
            return ready_runtime(runtime_id)

        with evidence.stage("health"):
            try:
                wait_for(health_ready, 180)
            except TimeoutError:
                evidence.data["launch_reason"] = "runtime_not_ready" if occupied() else "runtime_not_listening"
                raise
            require(proc.poll() is None and (state / "runtime/service.lock").is_file())
        with evidence.stage("version"):
            running = local_json("/api/version")
            require(info["CFBundleShortVersionString"] == version
                    and running.get("managed_by") == "desktop" and running.get("current") == version)
            evidence.data["version"] = version
        with evidence.stage("quit"):
            # No GUI scripting. Terminate only our foreground child, and stop
            # the Runtime behind it with the same identity-scoped verb as the app.
            require(proc.poll() is None)
            proc.terminate()
            require(proc.wait(timeout=15) in (0, -signal.SIGTERM))
            stop_bundled_runtime(home, manifest, env)
            wait_for(lambda: not occupied(), 30)
    finally:
        if proc is not None and proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)


def run(evidence: Evidence, root: Path) -> None:
    tag = os.environ.get("RELEASE_TAG", "")
    with evidence.stage("admission"):
        require(os.environ.get("GITHUB_ACTIONS") == "true" and os.environ.get("RUNNER_ENVIRONMENT") == "github-hosted"
                and os.environ.get("GITHUB_REPOSITORY") == REPO
                and platform.system() == "Darwin" and platform.machine() == "x86_64")
        mode = approved_mode(tag, os.environ.get("GITHUB_EVENT_NAME", ""))
        evidence.data["mode"] = mode
    with evidence.stage("stage2_idle"):
        require_idle_stage2(root)
    if mode == "pinned_pre_signed_era":
        evidence.data["verdicts"]["signed_checksums"] = "not_available"
        with evidence.stage("signed_controls"):
            signed_controls(root)
        digest = LEGACY_DIGEST
    else:
        with evidence.stage("signed_checksums"):
            digest = signed_digest(tag, INTEL, root)
    with evidence.stage("dmg_checksum"):
        dmg = verified_dmg(tag, INTEL, digest, root)
    launch_smoke(dmg, tag.removeprefix("v"), root, evidence)


def main() -> int:
    if os.environ.get("GITHUB_ACTIONS") != "true" or "RUNNER_TEMP" not in os.environ:
        return 1
    temp = Path(os.environ["RUNNER_TEMP"]).resolve()
    evidence = Evidence()
    try:
        with TemporaryDirectory(prefix="intel-smoke-", dir=temp) as directory:
            run(evidence, Path(directory))
    except Exception:
        # Exceptions, HTTP, subprocess and state can contain paths or PII.
        return 1
    finally:
        text = json.dumps(evidence.data, indent=2) + "\n"
        (temp / "published-intel-desktop-smoke.json").write_text(text, encoding="utf-8")
        print(text, end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
