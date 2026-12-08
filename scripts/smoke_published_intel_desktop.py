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
    "app_notarization", "quarantine", "launch", "first_open", "health", "version", "quit",
)


class MissingAsset(Exception):
    pass


class DownloadError(Exception):
    pass


class Evidence:
    def __init__(self):
        self.data = {"mode": None, "version": None, "verdicts": dict.fromkeys(STAGES, "not_run"), "ms": {}}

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


# Lookup via LaunchServices, including a launch with App Translocation.
APP_PID = '''ObjC.import("AppKit");
const apps = $.NSRunningApplication.runningApplicationsWithBundleIdentifier("bot.avibe.desktop");
if (apps.count > 1) throw Error("multiple instances");
apps.count === 1 ? apps.objectAtIndex(0).processIdentifier : 0;'''

# The usual first-download acknowledgement is not a Gatekeeper override.
# Only the system process, Avibe's name, the download text and the normal
# two-button choice together permit a click. A denial or unknown UI stays red.
FIRST_OPEN = '''tell application "System Events"
    if not (exists application process "CoreServicesUIAgent") then return "not_present"
    tell application process "CoreServicesUIAgent"
        repeat with w in windows
            set alertText to ""
            try
                set alertText to name of w as text
            end try
            set buttonNames to {}
            set openButton to missing value
            repeat with uiItem in entire contents of w
                set elementRole to role of uiItem
                if elementRole is "AXStaticText" then
                    try
                        set alertText to alertText & " " & (value of uiItem as text)
                    end try
                else if elementRole is "AXButton" then
                    set buttonName to name of uiItem as text
                    set end of buttonNames to buttonName
                    if buttonName is "Open" then set openButton to contents of uiItem
                end if
            end repeat
            if alertText contains "could not verify" or alertText contains "will damage" ¬
                or alertText contains "cannot be opened" or alertText contains "can't be opened" ¬
                or alertText contains "cannot check" then return "denied"
            if alertText does not contain "Avibe" then return "unrecognized_app"
            if alertText does not contain "downloaded from the Internet" then return "unrecognized_text"
            -- Some macOS dialogs include a help button in addition to the two choices.
            if openButton is missing value or buttonNames does not contain "Cancel" ¬
                or buttonNames contains "Open Anyway" then return "unrecognized_buttons"
            click openButton
            return "standard_open_clicked"
        end repeat
    end tell
    return "not_present"
end tell'''

QUIT = '''on run argv
    set appPID to item 1 of argv as integer
    tell application "System Events"
        tell (first application process whose unix id is appPID)
            set frontmost to true
            keystroke "q" using command down
            repeat 15 times
                repeat with w in windows
                    if exists button "Quit and stop Runtime" of w then
                        click button "Quit and stop Runtime" of w
                        return
                    end if
                    if exists button "Quit and stop Runtime" of sheet 1 of w then
                        click button "Quit and stop Runtime" of sheet 1 of w
                        return
                    end if
                end repeat
                delay 1
            end repeat
        end tell
    end tell
    error "Quit confirmation unavailable"
end run'''


def app_pid() -> int:
    return int(command("/usr/bin/osascript", "-l", "JavaScript", "-e", APP_PID, timeout=8))


def open_quarantined(app: Path, options: list[str], evidence: Evidence) -> int:
    # `open` can wait for the very first-open prompt. Observe (and acknowledge
    # only the standard confirmation) while that LaunchServices request runs.
    proc = subprocess.Popen(["/usr/bin/open", "-n", *options, app],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def probe() -> int:
        status = proc.poll()
        require(status in (None, 0))
        pid = app_pid()
        if (pid and status == 0) or evidence.data["verdicts"]["first_open"] == "standard_open_clicked":
            return pid if status == 0 else 0
        try:
            result = command("/usr/bin/osascript", "-e", FIRST_OPEN, timeout=4).decode().strip()
        except (subprocess.SubprocessError, UnicodeError):
            result = "automation_unavailable"
        if result in {"standard_open_clicked", "denied", "unrecognized_app", "unrecognized_text",
                      "unrecognized_buttons", "automation_unavailable"}:
            evidence.data["verdicts"]["first_open"] = result
        require(result != "denied")
        return 0

    try:
        pid = wait_for(probe, 60)
        if evidence.data["verdicts"]["first_open"] != "standard_open_clicked":
            evidence.data["verdicts"]["first_open"] = "not_needed"
        return pid
    except TimeoutError:
        if evidence.data["verdicts"]["first_open"] == "not_run":
            evidence.data["verdicts"]["first_open"] = "not_present"
        raise
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)


def launch_smoke(dmg: Path, version: str, root: Path, evidence: Evidence) -> None:
    with evidence.stage("gui_session"):
        require(os.getuid() != 0 and Path("/dev/console").stat().st_uid == os.getuid())
        command("/bin/launchctl", "print", f"gui/{os.getuid()}")
        require(app_pid() == 0 and not occupied())
    # Model quarantine left by a browser download. Never clear it, approve an
    # override, disable Gatekeeper, or exec the Mach-O directly.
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
    pid = 0
    try:
        with evidence.stage("launch"):
            info = plistlib.loads((app / "Contents/Info.plist").read_bytes())
            manifest = json.loads((app / "Contents/Resources/runtime/runtime-manifest.json").read_bytes())
            runtime_id = manifest["archive_sha256"]
            require(re.fullmatch(r"[0-9a-f]{64}", runtime_id) is not None)
            require(info["CFBundleIdentifier"] == "bot.avibe.desktop")
            binary = app / "Contents/MacOS" / info["CFBundleExecutable"]
            require(command("/usr/bin/lipo", "-archs", binary).strip() == b"x86_64")
            env = {"HOME": root / "home", "AVIBE_HOME": root / "state", "TMPDIR": root / "tmp"}
            options = []
            for name, path in env.items():
                path.mkdir()
                options.extend(("--env", f"{name}={path}"))
            pid = open_quarantined(app, options, evidence)
        with evidence.stage("health"):
            wait_for(lambda: ready_runtime(runtime_id), 180)
            require(app_pid() == pid and (root / "state/runtime/service.lock").is_file())
        with evidence.stage("version"):
            running = local_json("/api/version")
            require(info["CFBundleShortVersionString"] == version
                    and running.get("managed_by") == "desktop" and running.get("current") == version)
            evidence.data["version"] = version
        with evidence.stage("quit"):
            command("/usr/bin/osascript", "-e", QUIT, str(pid), timeout=25)
            wait_for(lambda: app_pid() == 0 and not occupied(), 45)
    finally:
        # On failure only. The VM is disposable; never signal an unrecorded PID.
        if pid and app_pid() == pid:
            command("/bin/kill", "-TERM", str(pid))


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
