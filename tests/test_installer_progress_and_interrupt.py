"""Cross-platform proofs for installer progress, 3-minute stall notice, credential
redaction, and Ctrl+C interrupt cleanup (before and after launcher switch).

Runs under both pytest (Linux/macOS/Windows) and stdlib unittest (Windows smoke
runners without pytest). All runs are isolated in TemporaryDirectory and never
touch the live user home, ~/.avibe, or real network.
"""
from __future__ import annotations

import hashlib
import io
import json
import os
from pathlib import Path
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
import unittest
import zipfile

REPO_ROOT = Path(__file__).resolve().parents[1]
INSTALL_SH = REPO_ROOT / "install.sh"
INSTALL_PS1 = REPO_ROOT / "install.ps1"

START_MESSAGE = (
    "Downloading and installing Avibe. This can take a few minutes. "
    "The download is smaller than the disk space used."
)
FINISH_MESSAGE = "Finishing the installation..."
STALL_MESSAGE = (
    "No progress for 3 minutes. The network may be slow or blocked. "
    "You can keep waiting, or press Ctrl+C and run the installer again."
)
STOPPED_UNCHANGED = "Stopped. Your installed version is unchanged."
STOPPED_NOTHING = "Stopped. Nothing was installed."
STOPPED_ALREADY = "Stopped. The new version is already installed."

INDEX_SECRET_URL = "https://idx-secret-user:idx-secret-pass@trusted.invalid/simple"
PROXY_SECRET_URL = "http://proxy-secret-user:proxy-secret-pass@127.0.0.1:7890"
CREDENTIAL_SENTINELS = (
    "idx-secret-user",
    "idx-secret-pass",
    "proxy-secret-user",
    "proxy-secret-pass",
    "trusted.invalid",
)

UV_STUB_SOURCE = r'''
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import time


def emit_credential_noise(extra_error=""):
    idx = os.environ.get("UV_DEFAULT_INDEX", "")
    proxy = os.environ.get("HTTPS_PROXY", "")
    print(f"uv stdout debug index={idx} proxy={proxy}", flush=True)
    msg = f"error: failed request index={idx} proxy={proxy}"
    if extra_error:
        msg += f" {extra_error}"
    print(msg, file=sys.stderr, flush=True)


def write_bytes(path: Path, size: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("wb") as fh:
        fh.write(b"A" * size)
        fh.flush()


def spawn_sleeper() -> int:
    proc = subprocess.Popen(
        [sys.executable, "-I", "-c", "import time; time.sleep(180)"],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    return proc.pid


def wait_for_file(path_str: str, timeout: float = 45.0) -> bool:
    target = Path(path_str)
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if target.exists():
            return True
        time.sleep(0.1)
    return False


def create_candidate_launcher(bin_dir: Path, cfg: dict) -> None:
    bin_dir.mkdir(parents=True, exist_ok=True)
    tool_dir = Path(os.environ["UV_TOOL_DIR"]) / "avibe-os"
    tool_dir.mkdir(parents=True, exist_ok=True)
    write_bytes(tool_dir / "payload.bin", 256 * 1024)
    gen_name = bin_dir.parent.name
    if os.name == "nt":
        template = Path(cfg["win_launcher_template"]).read_bytes()
        payload = f"{sys.executable}\n{cfg['candidate_script']}\n{gen_name}".encode("utf-8")
        (bin_dir / "vibe.exe").write_bytes(template + b"AVIBE_TEST_STUB_CFG_V1:" + payload)
    else:
        module_dir = bin_dir / "test-module" / "vibe"
        module_dir.mkdir(parents=True, exist_ok=True)
        (module_dir / "__init__.py").write_text("", encoding="utf-8")
        (module_dir / "cli.py").write_text(
            "import runpy, sys\n"
            "def main():\n"
            "    try:\n"
            f"        runpy.run_path({cfg['candidate_script']!r}, run_name='__main__')\n"
            "    except SystemExit as exc:\n"
            "        return exc.code if isinstance(exc.code, int) else (0 if exc.code is None else 1)\n"
            "    return 0\n",
            encoding="utf-8",
        )
        candidate = bin_dir / "vibe"
        candidate.write_text(
            f"#!{sys.executable}\n"
            "import sys\n"
            "from pathlib import Path\n"
            "sys.path.insert(0, str(Path(__file__).resolve().parent / 'test-module'))\n"
            "from vibe.cli import main\n"
            "if __name__ == '__main__':\n"
            "    sys.exit(main())\n",
            encoding="utf-8",
        )
        candidate.chmod(candidate.stat().st_mode | stat.S_IEXEC)


def main() -> int:
    args = sys.argv[1:]
    if args and args[0] == "--version":
        print("uv 0.14.0")
        return 0
    if "--show-settings" in args:
        return 1

    cfg = json.loads(Path(os.environ["AVIBE_TEST_UV_CFG"]).read_text(encoding="utf-8"))
    color_never = False
    while len(args) >= 2 and args[0] == "--color":
        color_never = args[1] == "never"
        args = args[2:]

    def emit_dir_reply(target: str) -> None:
        out = target
        if not color_never and (os.environ.get("FORCE_COLOR") or os.environ.get("CLICOLOR_FORCE")):
            out = f"\x1b[32m{target}\x1b[0m"
        sys.stdout.buffer.write((out + "\n").encode("utf-8"))
        sys.stdout.buffer.flush()

    if args[:2] == ["cache", "dir"]:
        target = cfg.get("uv_cache_dir_reply")
        if target:
            emit_dir_reply(target)
            return 0
        return 1
    if args[:2] == ["python", "dir"]:
        target = cfg.get("uv_python_dir_reply")
        if target:
            emit_dir_reply(target)
            return 0
        return 1

    emit_credential_noise(cfg.get("fail_stderr", ""))

    if args and args[0] == "run":
        spec = args[-2]
        destination = Path(args[-1])
        mode = cfg.get("prepare_mode", "ok")
        if mode == "fail":
            return int(cfg.get("fail_exit_code", 1))
        if mode == "progress":
            write_bytes(destination / "download-1.part", 512 * 1024)
            wait_for_file(cfg["prepare_release_gate"])
            write_bytes(destination / "download-2.part", 1024 * 1024)
        elif mode == "stall_then_recover":
            if cfg.get("ready_file"):
                Path(cfg["ready_file"]).write_text(json.dumps({"uv_pid": os.getpid()}), encoding="utf-8")
            wait_for_file(cfg["prepare_release_gate"])
            write_bytes(destination / "download-after-stall.part", 512 * 1024)
        elif mode == "ctrl_c_hang":
            grandchild = spawn_sleeper()
            Path(cfg["ready_file"]).write_text(
                json.dumps({"uv_pid": os.getpid(), "grandchild_pid": grandchild}),
                encoding="utf-8",
            )
            time.sleep(180)
            return 1
        (destination / "package-spec").write_text(spec, encoding="utf-8")
        (destination / "constraints-path").write_text("", encoding="utf-8")
        return 0

    if len(args) >= 2 and args[0] == "tool" and args[1] == "install":
        mode = cfg.get("install_mode", "ok")
        tool_dir = Path(os.environ["UV_TOOL_DIR"]) / "avibe-os"
        bin_dir = Path(os.environ["UV_TOOL_BIN_DIR"])
        cache_dir = Path(cfg.get("write_cache_dir") or os.environ.get("UV_CACHE_DIR") or str(tool_dir))
        if mode == "fail":
            write_bytes(tool_dir / "partial.bin", 128 * 1024)
            return int(cfg.get("fail_exit_code", 1))
        if mode == "progress":
            write_bytes(cache_dir / "wheel-1.bin", 512 * 1024)
            write_bytes(tool_dir / "stage-1.bin", 512 * 1024)
            wait_for_file(cfg["install_release_gate"])
            write_bytes(tool_dir / "stage-2.bin", 1024 * 1024)
            create_candidate_launcher(bin_dir, cfg)
            return 0
        if mode == "slow_active":
            # Write ONLY into cache_dir so this also proves symlinked / `uv cache dir` detection.
            for i in range(6):
                write_bytes(cache_dir / f"chunk-{i}.bin", 256 * 1024)
                time.sleep(0.8)
            create_candidate_launcher(bin_dir, cfg)
            return 0
        if mode == "silent_wait_then_ok":
            time.sleep(float(cfg.get("silent_wait_sec", 3.5)))
            create_candidate_launcher(bin_dir, cfg)
            return 0
        if mode == "stall_then_recover":
            if cfg.get("ready_file"):
                Path(cfg["ready_file"]).write_text(json.dumps({"uv_pid": os.getpid()}), encoding="utf-8")
            wait_for_file(cfg["install_release_gate"])
            write_bytes(tool_dir / "after-stall.bin", 512 * 1024)
            create_candidate_launcher(bin_dir, cfg)
            return 0
        if mode == "ctrl_c_hang":
            write_bytes(tool_dir / "half-written.bin", 512 * 1024)
            grandchild = spawn_sleeper()
            Path(cfg["ready_file"]).write_text(
                json.dumps({"uv_pid": os.getpid(), "grandchild_pid": grandchild}),
                encoding="utf-8",
            )
            time.sleep(180)
            return 1
        create_candidate_launcher(bin_dir, cfg)
        return 0

    return 1


if __name__ == "__main__":
    sys.exit(main())
'''

VIBE_STUB_SOURCE = r'''
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time


def parse_flag(args, name):
    if name in args:
        idx = args.index(name)
        if idx + 1 < len(args):
            return args[idx + 1]
    return None


def publish_launcher(launcher: Path, candidate: Path) -> None:
    launcher.parent.mkdir(parents=True, exist_ok=True)
    tmp_link = launcher.parent / f".{launcher.name}.tmp-{os.getpid()}"
    if tmp_link.exists() or tmp_link.is_symlink():
        tmp_link.unlink()
    if os.name == "nt":
        shutil.copy2(candidate, tmp_link)
        os.replace(tmp_link, launcher)
        (launcher.parent / ".test-active-generation").write_text(
            str(candidate.parent.parent), encoding="utf-8"
        )
    else:
        tmp_link.symlink_to(candidate)
        os.replace(tmp_link, launcher)


def hang_with_grandchild(ready_file: str) -> None:
    grandchild = subprocess.Popen(
        [sys.executable, "-I", "-c", "import time; time.sleep(180)"],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    Path(ready_file).write_text(
        json.dumps({"act_pid": os.getpid(), "grandchild_pid": grandchild.pid}),
        encoding="utf-8",
    )
    time.sleep(180)


def main() -> int:
    version = __VIBE_VERSION__
    mode_cfg_path = __ACTIVATE_CFG_PATH__
    args = sys.argv[1:]
    if not args or args[0] == "--help":
        print(f"vibe stub {version}")
        return 0
    if args[0] == "version":
        print(f"avibe-os {version}")
        return 0
    if args[0] == "__activate-install":
        if "--protocol-version" in args:
            print("2")
            return 0
        if "--snapshot" in args:
            launcher = parse_flag(args, "--launcher")
            if launcher:
                p = Path(launcher)
                if p.is_symlink():
                    print(str(p.resolve().parent.parent))
                    return 0
                gen_hint = p.parent / ".test-active-generation"
                if gen_hint.is_file():
                    print(gen_hint.read_text(encoding="utf-8").strip())
                    return 0
            return 0
        launcher = Path(parse_flag(args, "--launcher"))
        candidate = Path(parse_flag(args, "--candidate"))
        cfg = {}
        if mode_cfg_path and Path(mode_cfg_path).is_file():
            cfg = json.loads(Path(mode_cfg_path).read_text(encoding="utf-8"))
        act_mode = cfg.get("activation_mode")
        if act_mode == "ctrl_c_hang":
            hang_with_grandchild(cfg["ready_file"])
            return 1
        publish_launcher(launcher, candidate)
        if act_mode == "ctrl_c_after_commit":
            hang_with_grandchild(cfg["ready_file"])
            return 1
        return 0
    return 0


if __name__ == "__main__":
    sys.exit(main())
'''

WIN_LAUNCHER_CS = r'''
using System;
using System.Diagnostics;
using System.IO;
using System.Reflection;
using System.Text;

class StubLauncher {
    static string QuoteArg(string arg) {
        if (string.IsNullOrEmpty(arg)) return "\"\"";
        bool need = false;
        foreach (char c in arg) {
            if (char.IsWhiteSpace(c) || c == '"') { need = true; break; }
        }
        if (!need) return arg;
        var sb = new StringBuilder();
        sb.Append('"');
        int bs = 0;
        foreach (char c in arg) {
            if (c == '\\') { bs++; }
            else if (c == '"') { sb.Append('\\', bs * 2 + 1); sb.Append('"'); bs = 0; }
            else { if (bs > 0) { sb.Append('\\', bs); bs = 0; } sb.Append(c); }
        }
        if (bs > 0) sb.Append('\\', bs * 2);
        sb.Append('"');
        return sb.ToString();
    }

    static int Main(string[] args) {
        string self = Assembly.GetExecutingAssembly().Location;
        byte[] raw = File.ReadAllBytes(self);
        byte[] marker = Encoding.UTF8.GetBytes("AVIBE_TEST_STUB_CFG_V1:");
        int pos = -1;
        for (int i = raw.Length - marker.Length; i >= 0; i--) {
            bool match = true;
            for (int j = 0; j < marker.Length; j++) {
                if (raw[i + j] != marker[j]) { match = false; break; }
            }
            if (match) { pos = i + marker.Length; break; }
        }
        if (pos < 0) return 99;
        string cfg = Encoding.UTF8.GetString(raw, pos, raw.Length - pos);
        string[] lines = cfg.Split(new[] { '\n' }, StringSplitOptions.None);
        string pythonExe = lines[0].Trim();
        string scriptPath = lines[1].Trim();
        var argBuilder = new StringBuilder();
        argBuilder.Append("-I ").Append(QuoteArg(scriptPath));
        foreach (string a in args) {
            argBuilder.Append(' ').Append(QuoteArg(a));
        }
        var psi = new ProcessStartInfo(pythonExe, argBuilder.ToString());
        psi.UseShellExecute = false;
        var proc = Process.Start(psi);
        proc.WaitForExit();
        return proc.ExitCode;
    }
}
'''

WIN_CTRLC_DRIVER_SOURCE = r'''
import ctypes
import json
from pathlib import Path
import subprocess
import sys
import time


def main() -> int:
    spec = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
    k32 = ctypes.windll.kernel32
    out_path = Path(spec["stdout_file"])
    err_path = Path(spec["stderr_file"])
    ready_path = Path(spec["ready_file"])
    wait_for_text = spec.get("wait_for_text")

    with out_path.open("wb") as out_fh, err_path.open("wb") as err_fh:
        proc = subprocess.Popen(
            spec["command"],
            cwd=spec["cwd"],
            env=spec["env"],
            stdin=subprocess.DEVNULL,
            stdout=out_fh,
            stderr=err_fh,
        )
        handler_type = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_uint)

        def _handle_ctrl(ctrl_type: int) -> bool:
            return ctrl_type == 0

        handler_ref = handler_type(_handle_ctrl)
        k32.SetConsoleCtrlHandler(handler_ref, True)

        deadline = time.monotonic() + 30.0
        ready_seen = False
        text_seen = wait_for_text is None
        while time.monotonic() < deadline and proc.poll() is None:
            if not ready_seen and ready_path.is_file():
                try:
                    json.loads(ready_path.read_text(encoding="utf-8"))
                    ready_seen = True
                except ValueError:
                    pass
            if not text_seen and out_path.is_file():
                if wait_for_text in out_path.read_text(encoding="utf-8", errors="replace"):
                    text_seen = True
            if ready_seen and text_seen:
                break
            time.sleep(0.1)

        ctrl_c_ok = False
        ctrl_c_err = 0
        if ready_seen and text_seen and proc.poll() is None:
            ok = k32.GenerateConsoleCtrlEvent(0, 0)
            ctrl_c_ok = bool(ok)
            if not ok:
                ctrl_c_err = int(k32.GetLastError())

        timed_out = False
        try:
            proc.wait(timeout=20)
        except subprocess.TimeoutExpired:
            timed_out = True
            proc.kill()
            proc.wait(timeout=10)
        k32.SetConsoleCtrlHandler(handler_ref, False)

    Path(spec["result_file"]).write_text(
        json.dumps({
            "returncode": proc.returncode,
            "ready_seen": ready_seen,
            "text_seen": text_seen,
            "ctrl_c_ok": ctrl_c_ok,
            "ctrl_c_err": ctrl_c_err,
            "timed_out": timed_out,
        }),
        encoding="utf-8",
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
'''


def _pid_is_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        import ctypes

        k32 = ctypes.windll.kernel32
        handle = k32.OpenProcess(0x1000, False, pid)
        if not handle:
            return False
        try:
            code = ctypes.c_ulong(0)
            if not k32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return False
            return code.value == 259
        finally:
            k32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    proc_stat = Path(f"/proc/{pid}/stat")
    if proc_stat.is_file():
        try:
            after_comm = proc_stat.read_text(encoding="utf-8", errors="replace").rsplit(")", 1)[-1].lstrip()
            if after_comm and after_comm[0] in ("Z", "X"):
                return False
        except OSError:
            return False
        return True
    try:
        ps = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True, timeout=5)
        state = ps.stdout.strip()
        if not state or state.startswith("Z"):
            return False
    except OSError:
        pass
    return True


def _wait_pids_dead(pids: list[int], timeout: float = 8.0) -> list[int]:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        alive = [p for p in pids if _pid_is_alive(p)]
        if not alive:
            return []
        time.sleep(0.1)
    return [p for p in pids if _pid_is_alive(p)]


def _force_kill_pids(pids: list[int]) -> None:
    for pid in pids:
        if not _pid_is_alive(pid):
            continue
        try:
            if os.name == "nt":
                subprocess.run(["taskkill.exe", "/T", "/F", "/PID", str(pid)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5)
            else:
                os.kill(pid, signal.SIGKILL)
        except OSError:
            pass


def _find_csc() -> str:
    found = shutil.which("csc")
    if found:
        return found
    windir = os.environ.get("SystemRoot", r"C:\Windows")
    for rel in (r"Microsoft.NET\Framework64\v4.0.30319\csc.exe", r"Microsoft.NET\Framework\v4.0.30319\csc.exe"):
        candidate = Path(windir) / rel
        if candidate.is_file():
            return str(candidate)
    raise RuntimeError("csc.exe not found on Windows runner")


def _windows_shells() -> list[str]:
    return [shutil.which(name) for name in ("pwsh", "powershell") if shutil.which(name)]


class ReleaseDependenciesStreamingTests(unittest.TestCase):
    def test_release_dependencies_streams_chunks_to_part_file_during_download(self) -> None:
        from vibe import release_dependencies as release

        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            wheel_path = tmp / "source.whl"
            with zipfile.ZipFile(wheel_path, "w") as zf:
                zf.writestr("avibe_os-3.2.16.dist-info/METADATA", "Name: avibe-os\nVersion: 3.2.16\n")
                zf.writestr(release.CONSTRAINT_MEMBER, "anyio==4.16.0\n")
                zf.writestr("vibe/payload.bin", b"X" * (160 * 1024))
            wheel_bytes = wheel_path.read_bytes()
            digest = hashlib.sha256(wheel_bytes).hexdigest()
            dest = tmp / "scratch"
            part_file = dest / ".release-download.part"
            observed_part_sizes: list[int] = []

            class ChunkedResponse:
                def __init__(self, data: bytes, url: str):
                    self._stream = io.BytesIO(data)
                    self.url = url

                def read(self, size: int = -1) -> bytes:
                    if part_file.is_file():
                        observed_part_sizes.append(part_file.stat().st_size)
                    return self._stream.read(size)

                def __enter__(self):
                    return self

                def __exit__(self, *exc):
                    return False

            wheel_url = "https://dl.avibe.bot/releases/v3.2.16/avibe_os-3.2.16-py3-none-any.whl"
            orig_urlopen = release.urllib.request.urlopen
            release.urllib.request.urlopen = lambda request, timeout=None: ChunkedResponse(wheel_bytes, wheel_url)
            try:
                resolved, constraints = release.prepare_release(f"{wheel_url}#sha256={digest}", dest)
            finally:
                release.urllib.request.urlopen = orig_urlopen

            self.assertTrue(Path(resolved).is_file())
            self.assertIsNotNone(constraints)
            self.assertTrue(any(size >= 64 * 1024 for size in observed_part_sizes), observed_part_sizes)
            self.assertFalse(part_file.exists())


class _InstallerProgressSharedMixin:
    """Shared cross-platform assertions driven by POSIX and Windows test subclasses."""

    proxy_advice_marker: str
    index_advice_marker: str
    failure_tail_marker: str

    def _assert_no_credentials(self, output: str) -> None:
        for secret in CREDENTIAL_SENTINELS:
            self.assertNotIn(secret, output, f"Leaked credential sentinel {secret!r} in:\n{output}")

    def _write_cfg(self, ws: dict, cfg: dict) -> None:
        merged = {**ws["base_cfg"], **cfg}
        ws["cfg_path"].write_text(json.dumps(merged), encoding="utf-8")

    def test_normal_progress_streams_live_and_hides_credentials(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            ws = self._make_workspace(Path(td), with_existing_old=False, stall_seconds=5)
            prep_gate = ws["tmp"] / "prep.go"
            inst_gate = ws["tmp"] / "inst.go"
            self._write_cfg(ws, {
                "prepare_mode": "progress",
                "install_mode": "progress",
                "prepare_release_gate": str(prep_gate),
                "install_release_gate": str(inst_gate),
            })
            out_file = ws["tmp"] / "stdout.log"
            with out_file.open("wb") as out_fh:
                proc = subprocess.Popen(
                    self._installer_cmd(ws), env=ws["env"], cwd=ws["tmp"],
                    stdout=out_fh, stderr=subprocess.STDOUT,
                )
                try:
                    for marker, gate in (("Preparing release...", prep_gate), ("Installing Avibe...", inst_gate)):
                        deadline = time.monotonic() + 30.0
                        seen = False
                        while time.monotonic() < deadline and proc.poll() is None:
                            if marker in out_file.read_text(encoding="utf-8", errors="replace"):
                                seen = True
                                break
                            time.sleep(0.1)
                        self.assertTrue(seen, out_file.read_text(encoding="utf-8", errors="replace"))
                        self.assertIsNone(proc.poll(), f"Progress marker {marker!r} must stream live")
                        gate.write_text("go", encoding="utf-8")
                    rc = proc.wait(timeout=45)
                finally:
                    if proc.poll() is None:
                        proc.kill()
                        proc.wait(timeout=10)

            output = out_file.read_text(encoding="utf-8", errors="replace")
            self.assertEqual(rc, 0, output)
            self.assertIn(START_MESSAGE, output)
            self.assertIn("written to disk", output)
            self.assertIn(FINISH_MESSAGE, output)
            self.assertLess(output.index(START_MESSAGE), output.index("Preparing release..."))
            self.assertLess(output.index("Preparing release..."), output.index("Installing Avibe..."))
            self.assertLess(output.index("Installing Avibe..."), output.index(FINISH_MESSAGE))
            self.assertNotIn(STALL_MESSAGE, output)
            self._assert_no_credentials(output)
            self._assert_no_scratch(ws)
            ver = subprocess.run([str(ws["launcher"]), "version"], capture_output=True, text=True, timeout=15)
            self.assertEqual(ver.returncode, 0, ver.stdout + ver.stderr)
            self.assertIn("avibe-os 2.0.0-new", ver.stdout)

    def test_slow_active_transfer_honors_uv_cache_dir_and_avoids_false_stall(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            ws = self._make_workspace(Path(td), with_existing_old=False, stall_seconds=3)
            real_custom_cache = ws["tmp"] / "custom-uv-cache-real"
            real_custom_cache.mkdir()
            reported_cache = real_custom_cache
            if os.name != "nt":
                # Also exercise symlinked cache path on POSIX (`du -skH`).
                reported_cache = ws["tmp"] / "custom-uv-cache-link"
                reported_cache.symlink_to(real_custom_cache)
            self._write_cfg(ws, {
                "prepare_mode": "ok",
                "install_mode": "slow_active",
                "uv_cache_dir_reply": str(reported_cache),
                "write_cache_dir": str(real_custom_cache),
            })
            env = {**ws["env"], "FORCE_COLOR": "1", "CLICOLOR_FORCE": "1"}
            res = subprocess.run(
                self._installer_cmd(ws), env=env, cwd=ws["tmp"],
                capture_output=True, text=True, timeout=45,
            )
            output = res.stdout + res.stderr
            self.assertEqual(res.returncode, 0, output)
            self.assertIn("Installing Avibe...", output)
            self.assertIn("written to disk", output)
            self.assertNotIn(STALL_MESSAGE, output)
            self._assert_no_credentials(output)

    def test_uv_no_cache_suppresses_stall_notice(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            ws = self._make_workspace(Path(td), with_existing_old=False, stall_seconds=2)
            self._write_cfg(ws, {
                "prepare_mode": "ok",
                "install_mode": "silent_wait_then_ok",
                "silent_wait_sec": 3.5,
            })
            env = {**ws["env"], "UV_NO_CACHE": "1"}
            res = subprocess.run(
                self._installer_cmd(ws), env=env, cwd=ws["tmp"],
                capture_output=True, text=True, timeout=45,
            )
            output = res.stdout + res.stderr
            self.assertEqual(res.returncode, 0, output)
            self.assertNotIn(STALL_MESSAGE, output)
            self._assert_no_credentials(output)

    def test_stall_notice_once_then_recovers_for_both_steps(self) -> None:
        for step in ("prepare", "tool_install"):
            with self.subTest(step=step), tempfile.TemporaryDirectory() as td:
                ws = self._make_workspace(Path(td), with_existing_old=False, stall_seconds=2)
                gate = ws["tmp"] / "release.go"
                self._write_cfg(ws, {
                    "prepare_mode": "stall_then_recover" if step == "prepare" else "ok",
                    "install_mode": "stall_then_recover" if step == "tool_install" else "ok",
                    "prepare_release_gate": str(gate),
                    "install_release_gate": str(gate),
                })
                out_file = ws["tmp"] / "stdout.log"
                with out_file.open("wb") as out_fh:
                    proc = subprocess.Popen(
                        self._installer_cmd(ws), env=ws["env"], cwd=ws["tmp"],
                        stdout=out_fh, stderr=subprocess.STDOUT,
                    )
                    try:
                        deadline = time.monotonic() + 30.0
                        saw_stall = False
                        while time.monotonic() < deadline and proc.poll() is None:
                            text = out_file.read_text(encoding="utf-8", errors="replace")
                            if STALL_MESSAGE in text and self.index_advice_marker in text:
                                saw_stall = True
                                break
                            time.sleep(0.1)
                        self.assertTrue(saw_stall, out_file.read_text(encoding="utf-8", errors="replace"))
                        time.sleep(3.0)
                        self.assertIsNone(proc.poll(), "Installer must keep waiting after the stall notice")
                        gate.write_text("go", encoding="utf-8")
                        rc = proc.wait(timeout=45)
                    finally:
                        if proc.poll() is None:
                            proc.kill()
                            proc.wait(timeout=10)

                output = out_file.read_text(encoding="utf-8", errors="replace")
                self.assertEqual(rc, 0, output)
                self.assertEqual(output.count(STALL_MESSAGE), 1, output)
                self.assertIn(self.proxy_advice_marker, output)
                self.assertLess(output.index(STALL_MESSAGE), output.index(self.proxy_advice_marker))
                self._assert_no_credentials(output)
                self._assert_no_scratch(ws)

    def test_failure_preserves_order_and_hides_credentials(self) -> None:
        for step in ("prepare", "tool_install"):
            with self.subTest(step=step), tempfile.TemporaryDirectory() as td:
                ws = self._make_workspace(Path(td), with_existing_old=True, stall_seconds=5)
                self._write_cfg(ws, {
                    "prepare_mode": "fail" if step == "prepare" else "ok",
                    "install_mode": "fail" if step == "tool_install" else "ok",
                    "fail_exit_code": 9,
                    "fail_stderr": "OSError: [Errno 28] No space left on device",
                })
                res = subprocess.run(
                    self._installer_cmd(ws), env=ws["env"], cwd=ws["tmp"],
                    capture_output=True, text=True, timeout=45,
                )
                output = res.stdout + res.stderr
                self.assertNotEqual(res.returncode, 0, output)
                self.assertIn("(exit code 9)", output)
                self.assertIn(self.proxy_advice_marker, output)
                self.assertIn(self.failure_tail_marker, output)
                self.assertLess(output.index(self.proxy_advice_marker), output.index(self.failure_tail_marker))
                if os.name != "nt":
                    self.assertIn("Not enough free disk space to complete the installation.", output)
                self._assert_no_credentials(output)
                self._assert_no_scratch(ws)
                gens = list((ws["runtime"] / "runtime" / "install-generations").iterdir())
                self.assertEqual(gens, [ws["old_gen"]])


@unittest.skipIf(os.name == "nt", "POSIX install.sh tests run on Linux and macOS")
class PosixInstallerProgressAndInterruptTests(_InstallerProgressSharedMixin, unittest.TestCase):
    proxy_advice_marker = "export HTTPS_PROXY=http://127.0.0.1:7890"
    index_advice_marker = "export UV_DEFAULT_INDEX=https://your-trusted-index.example/simple"
    failure_tail_marker = "Failed to install avibe-os from all sources"

    def _make_workspace(self, tmp: Path, *, with_existing_old: bool, stall_seconds: int = 2) -> dict:
        home = tmp / "home"
        runtime = home / ".avibe"
        stable_bin = home / "stable-bin"
        fake_bin = tmp / "fake-bin"
        uv_cache = tmp / "uv-cache"
        uv_python = tmp / "uv-python"
        temp_dir = tmp / "temp"
        for d in (home, runtime, stable_bin, fake_bin, uv_cache, uv_python, temp_dir):
            d.mkdir(parents=True, exist_ok=True)

        cfg_path = tmp / "uv-cfg.json"
        candidate_script = tmp / "candidate_vibe.py"
        candidate_script.write_text(
            VIBE_STUB_SOURCE.replace("__VIBE_VERSION__", repr("2.0.0-new")).replace(
                "__ACTIVATE_CFG_PATH__", repr(str(cfg_path))
            ),
            encoding="utf-8",
        )
        uv_script = tmp / "uv_stub.py"
        uv_script.write_text(UV_STUB_SOURCE, encoding="utf-8")
        uv_exe = fake_bin / "uv"
        uv_exe.write_text(
            f"#!{sys.executable}\nimport runpy\nrunpy.run_path({str(uv_script)!r}, run_name='__main__')\n",
            encoding="utf-8",
        )
        uv_exe.chmod(uv_exe.stat().st_mode | stat.S_IEXEC)

        old_gen: Path | None = None
        if with_existing_old:
            old_gen = runtime / "runtime" / "install-generations" / "old-100"
            old_bin = old_gen / "bin"
            old_bin.mkdir(parents=True, exist_ok=True)
            old_script = old_gen / "old_vibe.py"
            old_script.write_text(
                VIBE_STUB_SOURCE.replace("__VIBE_VERSION__", repr("1.0.0-old")).replace(
                    "__ACTIVATE_CFG_PATH__", repr("")
                ),
                encoding="utf-8",
            )
            old_mod = old_bin / "test-module" / "vibe"
            old_mod.mkdir(parents=True, exist_ok=True)
            (old_mod / "__init__.py").write_text("", encoding="utf-8")
            (old_mod / "cli.py").write_text(
                "import runpy, sys\n"
                "def main():\n"
                "    try:\n"
                f"        runpy.run_path({str(old_script)!r}, run_name='__main__')\n"
                "    except SystemExit as exc:\n"
                "        return exc.code if isinstance(exc.code, int) else (0 if exc.code is None else 1)\n"
                "    return 0\n",
                encoding="utf-8",
            )
            old_vibe = old_bin / "vibe"
            old_vibe.write_text(
                f"#!{sys.executable}\n"
                "import sys\n"
                "from pathlib import Path\n"
                "sys.path.insert(0, str(Path(__file__).resolve().parent / 'test-module'))\n"
                "from vibe.cli import main\n"
                "if __name__ == '__main__':\n"
                "    sys.exit(main())\n",
                encoding="utf-8",
            )
            old_vibe.chmod(old_vibe.stat().st_mode | stat.S_IEXEC)
            (stable_bin / "vibe").symlink_to(old_vibe)

        harness = tmp / "run_install_vibe.sh"
        body = INSTALL_SH.read_text(encoding="utf-8").split('\n# Run main\nmain "$@"', 1)[0]
        escaped_bin = str(stable_bin).replace("'", "'\\''")
        harness.write_text(
            body
            + f"\nROOT_TOOL_BIN_DIR='{escaped_bin}'\n"
            + f"INSTALLER_LAUNCHER_DIRS=('{escaped_bin}')\n"
            + f"VIBE_TOOL_BIN_DIR='{escaped_bin}'\n"
            + f"choose_tool_bin_dir() {{ printf '%s\\n' '{escaped_bin}'; }}\n"
            + 'install_vibe "${1:-180}"\n',
            encoding="utf-8",
        )
        env = {
            "HOME": str(home),
            "AVIBE_HOME": str(runtime),
            "TMPDIR": str(temp_dir),
            "UV_CACHE_DIR": str(uv_cache),
            "UV_PYTHON_INSTALL_DIR": str(uv_python),
            "UV_DEFAULT_INDEX": INDEX_SECRET_URL,
            "HTTPS_PROXY": PROXY_SECRET_URL,
            "AVIBE_TEST_UV_CFG": str(cfg_path),
            "PATH": os.pathsep.join([str(fake_bin), str(stable_bin), "/usr/bin", "/bin"]),
        }
        return {
            "tmp": tmp,
            "runtime": runtime,
            "stable_bin": stable_bin,
            "launcher": stable_bin / "vibe",
            "temp_dir": temp_dir,
            "cfg_path": cfg_path,
            "harness": harness,
            "stall_seconds": stall_seconds,
            "env": env,
            "old_gen": old_gen,
            "base_cfg": {"candidate_script": str(candidate_script)},
        }

    def _installer_cmd(self, ws: dict, stall_seconds: int | None = None) -> list[str]:
        return ["bash", str(ws["harness"]), str(ws["stall_seconds"] if stall_seconds is None else stall_seconds)]

    def _assert_no_scratch(self, ws: dict) -> None:
        self.assertEqual(list(ws["temp_dir"].iterdir()), [])

    def _run_posix_ctrl_c_case(self, *, moment: str, with_existing_old: bool, verify_rerun: bool = False) -> None:
        with tempfile.TemporaryDirectory() as td:
            ws = self._make_workspace(Path(td), with_existing_old=with_existing_old, stall_seconds=2)
            ready_file = ws["tmp"] / "ready.json"
            self._write_cfg(ws, {
                "prepare_mode": "ctrl_c_hang" if moment == "download" else "ok",
                "install_mode": "ctrl_c_hang" if moment == "write_generation" else "ok",
                "activation_mode": (
                    "ctrl_c_hang" if moment == "activation"
                    else ("ctrl_c_after_commit" if moment == "after_commit" else "ok")
                ),
                "ready_file": str(ready_file),
            })
            out_file = ws["tmp"] / "ctrlc.log"
            pids_to_check: list[int] = []
            with out_file.open("wb") as out_fh:
                proc = subprocess.Popen(
                    self._installer_cmd(ws), env=ws["env"], cwd=ws["tmp"],
                    stdout=out_fh, stderr=subprocess.STDOUT, start_new_session=True,
                )
                try:
                    deadline = time.monotonic() + 30.0
                    ready_data = None
                    need_stall = moment in ("download", "write_generation")
                    while time.monotonic() < deadline and proc.poll() is None:
                        if ready_data is None and ready_file.is_file():
                            try:
                                ready_data = json.loads(ready_file.read_text(encoding="utf-8"))
                            except ValueError:
                                pass
                        text = out_file.read_text(encoding="utf-8", errors="replace")
                        if ready_data is not None and (not need_stall or STALL_MESSAGE in text):
                            break
                        time.sleep(0.1)
                    self.assertIsNotNone(ready_data, out_file.read_text(encoding="utf-8", errors="replace"))
                    pids_to_check = [int(v) for v in ready_data.values()]
                    os.killpg(proc.pid, signal.SIGINT)
                    rc = proc.wait(timeout=20)
                finally:
                    if proc.poll() is None:
                        try:
                            os.killpg(proc.pid, signal.SIGKILL)
                        except OSError:
                            proc.kill()
                        proc.wait(timeout=5)
                    survivors = _wait_pids_dead(pids_to_check, timeout=6.0)
                    if survivors:
                        _force_kill_pids(survivors)

            output = out_file.read_text(encoding="utf-8", errors="replace")
            self.assertNotEqual(rc, 0, output)
            self.assertEqual(survivors, [], f"Orphan child process(es) left after Ctrl+C at {moment}: {survivors}")
            self._assert_no_credentials(output)
            self._assert_no_scratch(ws)

            gens_root = ws["runtime"] / "runtime" / "install-generations"
            remaining_gens = list(gens_root.iterdir()) if gens_root.is_dir() else []
            launcher = ws["launcher"]
            if moment == "after_commit":
                self.assertIn(STOPPED_ALREADY, output)
                ver = subprocess.run([str(launcher), "version"], capture_output=True, text=True, timeout=15)
                self.assertEqual(ver.returncode, 0, ver.stdout + ver.stderr)
                self.assertIn("avibe-os 2.0.0-new", ver.stdout)
                return
            if with_existing_old:
                self.assertIn(STOPPED_UNCHANGED, output)
                self.assertEqual(remaining_gens, [ws["old_gen"]], remaining_gens)
                ver = subprocess.run([str(launcher), "version"], capture_output=True, text=True, timeout=15)
                self.assertEqual(ver.returncode, 0, ver.stdout + ver.stderr)
                self.assertIn("avibe-os 1.0.0-old", ver.stdout)
            else:
                self.assertIn(STOPPED_NOTHING, output)
                self.assertFalse(launcher.exists() or launcher.is_symlink(), f"Half launcher left at {launcher}")
                self.assertEqual(remaining_gens, [], remaining_gens)

            if verify_rerun:
                self._write_cfg(ws, {"prepare_mode": "ok", "install_mode": "ok", "activation_mode": "ok"})
                second = subprocess.run(
                    self._installer_cmd(ws, stall_seconds=180), env=ws["env"], cwd=ws["tmp"],
                    capture_output=True, text=True, timeout=30,
                )
                self.assertEqual(second.returncode, 0, second.stdout + second.stderr)
                ver2 = subprocess.run([str(launcher), "version"], capture_output=True, text=True, timeout=15)
                self.assertEqual(ver2.returncode, 0, ver2.stdout + ver2.stderr)
                self.assertIn("avibe-os 2.0.0-new", ver2.stdout)

    def test_posix_ctrl_c_at_all_moments_existing_and_fresh(self) -> None:
        for with_old in (True, False):
            for moment in ("download", "write_generation", "activation"):
                with self.subTest(existing=with_old, moment=moment):
                    self._run_posix_ctrl_c_case(
                        moment=moment,
                        with_existing_old=with_old,
                        verify_rerun=(with_old and moment == "write_generation"),
                    )

    def test_posix_ctrl_c_after_launcher_switch_preserves_committed_generation(self) -> None:
        self._run_posix_ctrl_c_case(moment="after_commit", with_existing_old=True)

    def test_posix_launcher_identity_recognizes_symlink_hardlink_and_copy(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            real_home = tmp / "real-home"
            link_home = tmp / "link-home"
            gen = real_home / "runtime" / "install-generations" / "gen-1"
            cand = gen / "bin" / "vibe"
            cand.parent.mkdir(parents=True, exist_ok=True)
            cand.write_text("#!/bin/sh\necho new\n", encoding="utf-8")
            cand.chmod(cand.stat().st_mode | stat.S_IEXEC)
            link_home.symlink_to(real_home)
            sbin = tmp / "stable-bin"
            sbin.mkdir()
            sym = sbin / "vibe-sym"
            sym.symlink_to(link_home / "runtime" / "install-generations" / "gen-1" / "bin" / "vibe")
            hl = sbin / "vibe-hl"
            os.link(cand, hl)
            cp = sbin / "vibe-cp"
            shutil.copy2(cand, cp)
            other = sbin / "vibe-other"
            other.write_text("#!/bin/sh\necho old\n", encoding="utf-8")

            body = INSTALL_SH.read_text(encoding="utf-8").split('\n# Run main\nmain "$@"', 1)[0]
            probe = tmp / "check_points.sh"
            probe.write_text(body + '\nlauncher_points_to_generation "$1" "$2"\n', encoding="utf-8")
            for target, expect_zero in ((sym, True), (hl, True), (cp, True), (other, False)):
                res = subprocess.run(["bash", str(probe), str(target), str(gen)], capture_output=True, text=True, timeout=15)
                self.assertEqual(res.returncode == 0, expect_zero, f"{target.name}: {res.stdout}{res.stderr}")

    def test_posix_slow_baseline_du_is_bounded_and_cleaned_up(self) -> None:
        """P2-C: baseline cache `du` runs bounded (5s cap, aborted early if uv finishes)."""
        for label, install_mode, max_elapsed, expect_no_stall in (
            ("fast_install_does_not_wait_for_slow_du", "ok", 8.0, True),
            ("long_install_caps_baseline_du_at_5s", "silent_wait_then_ok", 18.0, True),
        ):
            with self.subTest(case=label), tempfile.TemporaryDirectory() as td:
                ws = self._make_workspace(Path(td), with_existing_old=False, stall_seconds=2)
                slow_cache = ws["tmp"] / "slow-cache"
                slow_cache.mkdir()
                du_pid_file = ws["tmp"] / "du.pid"
                fake_du = ws["tmp"] / "fake-bin" / "du"
                real_du = shutil.which("du") or "/usr/bin/du"
                fake_du.write_text(
                    "#!/bin/sh\n"
                    f'case "$*" in *"{slow_cache}"*) echo "$$" >> "{du_pid_file}"; exec sleep 30 ;; esac\n'
                    f'exec "{real_du}" "$@"\n',
                    encoding="utf-8",
                )
                fake_du.chmod(fake_du.stat().st_mode | stat.S_IEXEC)
                self._write_cfg(ws, {
                    "prepare_mode": "ok",
                    "install_mode": install_mode,
                    "silent_wait_sec": 7.0,
                    "uv_cache_dir_reply": str(slow_cache),
                })
                t0 = time.monotonic()
                res = subprocess.run(
                    self._installer_cmd(ws), env=ws["env"], cwd=ws["tmp"],
                    capture_output=True, text=True, timeout=30,
                )
                elapsed = time.monotonic() - t0
                output = res.stdout + res.stderr
                self.assertEqual(res.returncode, 0, output)
                self.assertLess(elapsed, max_elapsed, f"{label} took {elapsed:.1f}s:\n{output}")
                if expect_no_stall:
                    self.assertNotIn(STALL_MESSAGE, output)
                if du_pid_file.is_file():
                    pids = [int(p) for p in du_pid_file.read_text(encoding="utf-8").split() if p.isdigit()]
                    self.assertGreater(len(pids), 0, "Fake slow du was never invoked")
                    self.assertEqual(_wait_pids_dead(pids, timeout=5.0), [], f"Slow du leaked: {pids}")
                self._assert_no_scratch(ws)

    def test_posix_failure_cause_word_boundary_and_per_attempt_reset(self) -> None:
        """P3-2 & P3-4: 'access ... not found' is not a compiler error; failure cause resets per attempt."""
        with tempfile.TemporaryDirectory() as td:
            ws = self._make_workspace(Path(td), with_existing_old=False, stall_seconds=180)
            self._write_cfg(ws, {
                "prepare_mode": "ok",
                "install_mode": "fail",
                "fail_exit_code": 1,
                "fail_stderr": "error: access to package metadata not found",
            })
            res = subprocess.run(
                self._installer_cmd(ws), env=ws["env"], cwd=ws["tmp"],
                capture_output=True, text=True, timeout=30,
            )
            output = res.stdout + res.stderr
            self.assertNotEqual(res.returncode, 0)
            self.assertNotIn("missing build tools or compiler", output)

            # Real compiler missing still matches cleanly.
            self._write_cfg(ws, {
                "prepare_mode": "ok",
                "install_mode": "fail",
                "fail_exit_code": 1,
                "fail_stderr": "error: cc: command not found",
            })
            res2 = subprocess.run(
                self._installer_cmd(ws), env=ws["env"], cwd=ws["tmp"],
                capture_output=True, text=True, timeout=30,
            )
            self.assertIn("missing build tools or compiler", res2.stdout + res2.stderr)


@unittest.skipIf(os.name != "nt", "Windows install.ps1 tests run on Windows runners")
class WindowsInstallerProgressAndInterruptTests(_InstallerProgressSharedMixin, unittest.TestCase):
    proxy_advice_marker = '$env:HTTPS_PROXY="http://127.0.0.1:7890"'
    index_advice_marker = '$env:UV_DEFAULT_INDEX="https://your-trusted-index.example/simple"'
    failure_tail_marker = "[ERROR]"
    _template_dir: tempfile.TemporaryDirectory[str] | None = None
    _launcher_template: Path | None = None

    @classmethod
    def setUpClass(cls) -> None:
        if not _windows_shells():
            raise unittest.SkipTest("PowerShell is required for Windows installer tests")
        cls._template_dir = tempfile.TemporaryDirectory()
        td = Path(cls._template_dir.name)
        cs_path = td / "StubLauncher.cs"
        cs_path.write_text(WIN_LAUNCHER_CS, encoding="utf-8")
        exe_path = td / "StubLauncher.exe"
        res = subprocess.run([_find_csc(), "/nologo", "/target:exe", f"/out:{exe_path}", str(cs_path)], capture_output=True, text=True, timeout=60)
        if res.returncode != 0 or not exe_path.is_file():
            raise RuntimeError(f"Failed to compile Windows test launcher stub: {res.stdout}\n{res.stderr}")
        cls._launcher_template = exe_path

    @classmethod
    def tearDownClass(cls) -> None:
        if cls._template_dir is not None:
            cls._template_dir.cleanup()
            cls._template_dir = None

    def _write_win_stub_exe(self, target: Path, script: Path, tag: str) -> None:
        assert self._launcher_template is not None
        payload = f"{sys.executable}\n{script}\n{tag}".encode("utf-8")
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(self._launcher_template.read_bytes() + b"AVIBE_TEST_STUB_CFG_V1:" + payload)

    def _make_workspace(self, tmp: Path, *, with_existing_old: bool, stall_seconds: int = 2) -> dict:
        home = tmp / "home"
        runtime = home / ".avibe"
        stable_bin = home / "stable bin"
        fake_bin = tmp / "fake-bin"
        uv_cache = tmp / "uv-cache"
        uv_python = tmp / "uv-python"
        temp_dir = tmp / "temp"
        appdata = home / "appdata"
        localappdata = home / "localappdata"
        for d in (home, runtime, stable_bin, fake_bin, uv_cache, uv_python, temp_dir, appdata, localappdata):
            d.mkdir(parents=True, exist_ok=True)

        cfg_path = tmp / "uv-cfg.json"
        candidate_script = tmp / "candidate_vibe.py"
        candidate_script.write_text(
            VIBE_STUB_SOURCE.replace("__VIBE_VERSION__", repr("2.0.0-new")).replace(
                "__ACTIVATE_CFG_PATH__", repr(str(cfg_path))
            ),
            encoding="utf-8",
        )
        uv_script = tmp / "uv_stub.py"
        uv_script.write_text(UV_STUB_SOURCE, encoding="utf-8")
        self._write_win_stub_exe(fake_bin / "uv.exe", uv_script, "uv-stub")

        old_gen: Path | None = None
        if with_existing_old:
            old_gen = runtime / "runtime" / "install-generations" / "old-100"
            old_bin = old_gen / "bin"
            old_bin.mkdir(parents=True, exist_ok=True)
            old_script = old_gen / "old_vibe.py"
            old_script.write_text(
                VIBE_STUB_SOURCE.replace("__VIBE_VERSION__", repr("1.0.0-old")).replace(
                    "__ACTIVATE_CFG_PATH__", repr("")
                ),
                encoding="utf-8",
            )
            old_vibe = old_bin / "vibe.exe"
            self._write_win_stub_exe(old_vibe, old_script, "old-1.0.0")
            shutil.copy2(old_vibe, stable_bin / "vibe.exe")
            (stable_bin / ".test-active-generation").write_text(str(old_gen), encoding="utf-8")

        source = INSTALL_PS1.read_text(encoding="utf-8").split("\n# Each option means one thing", 1)[0]
        harness = tmp / "run_install_vibe.ps1"
        harness.write_text(
            source + "\nfunction Get-UvPythonInstallMirror { return $null }\n"
            + f"Install-Vibe -StallNoticeSeconds {stall_seconds}\n",
            encoding="utf-8-sig",
        )
        env = {
            k: v for k, v in os.environ.items()
            if k.upper() not in {
                "PSMODULEPATH", "AVIBE_INSTALL_PACKAGE_SPEC", "VIBE_INSTALL_PACKAGE_SPEC",
                "UV_PYTHON_INSTALL_MIRROR", "UV_PYTHON_DOWNLOADS_JSON_URL", "UV_TOOL_DIR",
            }
        }
        env.update({
            "HOME": str(home), "USERPROFILE": str(home), "APPDATA": str(appdata), "LOCALAPPDATA": str(localappdata),
            "TEMP": str(temp_dir), "TMP": str(temp_dir), "AVIBE_HOME": str(runtime),
            "UV_TOOL_BIN_DIR": str(stable_bin), "UV_CACHE_DIR": str(uv_cache), "UV_PYTHON_INSTALL_DIR": str(uv_python),
            "UV_DEFAULT_INDEX": INDEX_SECRET_URL, "HTTPS_PROXY": PROXY_SECRET_URL,
            "AVIBE_TEST_UV_CFG": str(cfg_path), "DOTNET_CLI_HOME": str(home),
            "PATH": os.pathsep.join([str(fake_bin), str(stable_bin), env.get("PATH", "")]),
        })
        return {
            "tmp": tmp,
            "runtime": runtime,
            "stable_bin": stable_bin,
            "launcher": stable_bin / "vibe.exe",
            "temp_dir": temp_dir,
            "cfg_path": cfg_path,
            "harness": harness,
            "env": env,
            "old_gen": old_gen,
            "base_cfg": {
                "candidate_script": str(candidate_script),
                "win_launcher_template": str(self._launcher_template),
            },
        }

    def _installer_cmd(self, ws: dict, shell: str | None = None, *, script_block: bool = False) -> list[str]:
        exe = shell or _windows_shells()[0]
        if script_block:
            # Exercises the documented `irm ... | iex` / script-block invocation shape (no -File).
            escaped = str(ws["harness"]).replace("'", "''")
            cmd = f"& ([scriptblock]::Create((Get-Content -LiteralPath '{escaped}' -Raw)))"
            return [exe, "-NoLogo", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-Command", cmd]
        return [exe, "-NoLogo", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", str(ws["harness"])]

    def _assert_no_scratch(self, ws: dict) -> None:
        leftovers = [p for p in ws["temp_dir"].iterdir() if p.name.startswith("avibe-release-")]
        self.assertEqual(leftovers, [], f"Leftover release scratch dirs: {leftovers}")

    def _run_windows_ctrl_c_case(
        self, *, shell: str, moment: str, with_existing_old: bool,
        verify_rerun: bool = False, script_block: bool = False,
    ) -> None:
        with tempfile.TemporaryDirectory() as td:
            ws = self._make_workspace(Path(td), with_existing_old=with_existing_old, stall_seconds=2)
            ready_file = ws["tmp"] / "ready.json"
            self._write_cfg(ws, {
                "prepare_mode": "ctrl_c_hang" if moment == "download" else "ok",
                "install_mode": "ctrl_c_hang" if moment == "write_generation" else "ok",
                "activation_mode": (
                    "ctrl_c_hang" if moment == "activation"
                    else ("ctrl_c_after_commit" if moment == "after_commit" else "ok")
                ),
                "ready_file": str(ready_file),
            })
            driver_path = ws["tmp"] / "win_ctrlc_driver.py"
            driver_path.write_text(WIN_CTRLC_DRIVER_SOURCE, encoding="utf-8")
            stdout_file = ws["tmp"] / "ctrlc-stdout.log"
            stderr_file = ws["tmp"] / "ctrlc-stderr.log"
            result_file = ws["tmp"] / "ctrlc-result.json"
            spec_file = ws["tmp"] / "ctrlc-spec.json"
            need_stall = moment in ("download", "write_generation")
            spec_file.write_text(
                json.dumps({
                    "command": self._installer_cmd(ws, shell=shell, script_block=script_block),
                    "cwd": str(ws["tmp"]),
                    "env": ws["env"],
                    "stdout_file": str(stdout_file),
                    "stderr_file": str(stderr_file),
                    "ready_file": str(ready_file),
                    "result_file": str(result_file),
                    "wait_for_text": STALL_MESSAGE if need_stall else None,
                }),
                encoding="utf-8",
            )
            driver = subprocess.run([sys.executable, "-I", str(driver_path), str(spec_file)], creationflags=subprocess.CREATE_NEW_CONSOLE, timeout=90)
            self.assertEqual(driver.returncode, 0)
            result = json.loads(result_file.read_text(encoding="utf-8"))
            output = (
                (stdout_file.read_text(encoding="utf-8", errors="replace") if stdout_file.is_file() else "")
                + (stderr_file.read_text(encoding="utf-8", errors="replace") if stderr_file.is_file() else "")
            )
            ready_data = json.loads(ready_file.read_text(encoding="utf-8")) if ready_file.is_file() else {}
            survivors = _wait_pids_dead([int(v) for v in ready_data.values()], timeout=8.0)
            if survivors:
                _force_kill_pids(survivors)

            self.assertTrue(result["ready_seen"], f"Stand-in never reached {moment}:\n{output}")
            self.assertTrue(result["text_seen"], f"Stall notice missing before Ctrl+C at {moment}:\n{output}")
            self.assertTrue(result["ctrl_c_ok"], f"GenerateConsoleCtrlEvent failed ({result['ctrl_c_err']}):\n{output}")
            self.assertFalse(result["timed_out"], f"Installer hung after Ctrl+C at {moment}:\n{output}")
            if script_block:
                # Script-block / iex mode must NOT call Environment.Exit(130) (which would close a user's shell);
                # PowerShell 5.1 exits -Command with 1 (pwsh with 0) after PipelineStoppedException cleanup.
                self.assertNotEqual(result["returncode"], 130, output)
                self.assertIn(result["returncode"], (0, 1), output)
            else:
                self.assertEqual(result["returncode"], 130, output)
            self.assertEqual(survivors, [], f"Orphan child process(es) left after Ctrl+C at {moment}: {survivors}")
            self._assert_no_credentials(output)
            self._assert_no_scratch(ws)

            gens_root = ws["runtime"] / "runtime" / "install-generations"
            remaining_gens = list(gens_root.iterdir()) if gens_root.is_dir() else []
            launcher = ws["launcher"]
            if moment == "after_commit":
                self.assertIn(STOPPED_ALREADY, output)
                ver = subprocess.run([str(launcher), "version"], capture_output=True, text=True, timeout=15)
                self.assertEqual(ver.returncode, 0, ver.stdout + ver.stderr)
                self.assertIn("avibe-os 2.0.0-new", ver.stdout)
                return
            if with_existing_old:
                self.assertIn(STOPPED_UNCHANGED, output)
                self.assertEqual(remaining_gens, [ws["old_gen"]], remaining_gens)
                ver = subprocess.run([str(launcher), "version"], capture_output=True, text=True, timeout=15)
                self.assertEqual(ver.returncode, 0, ver.stdout + ver.stderr)
                self.assertIn("avibe-os 1.0.0-old", ver.stdout)
            else:
                self.assertIn(STOPPED_NOTHING, output)
                self.assertFalse(launcher.exists(), f"Half launcher left at {launcher}")
                self.assertEqual(remaining_gens, [], remaining_gens)

            if verify_rerun:
                self._write_cfg(ws, {"prepare_mode": "ok", "install_mode": "ok", "activation_mode": "ok"})
                second = subprocess.run(self._installer_cmd(ws, shell=shell), env=ws["env"], cwd=ws["tmp"], capture_output=True, text=True, timeout=45)
                self.assertEqual(second.returncode, 0, second.stdout + second.stderr)
                ver2 = subprocess.run([str(launcher), "version"], capture_output=True, text=True, timeout=15)
                self.assertEqual(ver2.returncode, 0, ver2.stdout + ver2.stderr)
                self.assertIn("avibe-os 2.0.0-new", ver2.stdout)

    def test_windows_ctrl_c_at_all_moments_existing_and_fresh(self) -> None:
        shells = _windows_shells()
        for shell in shells:
            for with_old in (True, False):
                for moment in ("download", "write_generation", "activation"):
                    with self.subTest(shell=Path(shell).name, existing=with_old, moment=moment):
                        self._run_windows_ctrl_c_case(
                            shell=shell,
                            moment=moment,
                            with_existing_old=with_old,
                            verify_rerun=(shell == shells[0] and with_old and moment == "write_generation"),
                        )

    def test_windows_ctrl_c_after_launcher_switch_preserves_committed_generation(self) -> None:
        self._run_windows_ctrl_c_case(shell=_windows_shells()[0], moment="after_commit", with_existing_old=True)

    def test_windows_powershell_51_script_block_ctrl_c_cleans_up(self) -> None:
        ps51 = shutil.which("powershell")
        if not ps51:
            self.skipTest("Windows PowerShell 5.1 is required")
        self._run_windows_ctrl_c_case(
            shell=ps51, moment="write_generation", with_existing_old=False, script_block=True
        )

    def test_windows_noexit_file_and_script_f_flag_do_not_exit_host(self) -> None:
        """P2-A: `-NoExit -File` windows and script-owned `-f` args must not trigger Environment.Exit(130)."""
        shell = _windows_shells()[0]
        with tempfile.TemporaryDirectory() as td:
            ws = self._make_workspace(Path(td), with_existing_old=False, stall_seconds=2)
            ready_file = ws["tmp"] / "ready.json"
            self._write_cfg(ws, {"prepare_mode": "ok", "install_mode": "ctrl_c_hang", "ready_file": str(ready_file)})
            # Host opened with `-NoExit -File init.ps1` running the installer via script block (irm|iex inside a NoExit session).
            init_ps1 = ws["tmp"] / "init.ps1"
            escaped_harness = str(ws["harness"]).replace("'", "''")
            init_ps1.write_text(
                f"& ([scriptblock]::Create((Get-Content -LiteralPath '{escaped_harness}' -Raw)))\n",
                encoding="utf-8-sig",
            )
            driver_path = ws["tmp"] / "win_ctrlc_driver.py"
            driver_path.write_text(WIN_CTRLC_DRIVER_SOURCE, encoding="utf-8")
            stdout_file = ws["tmp"] / "noexit-stdout.log"
            stderr_file = ws["tmp"] / "noexit-stderr.log"
            result_file = ws["tmp"] / "noexit-result.json"
            spec_file = ws["tmp"] / "noexit-spec.json"
            spec_file.write_text(
                json.dumps({
                    "command": [shell, "-NoLogo", "-NoProfile", "-NoExit", "-ExecutionPolicy", "Bypass", "-File", str(init_ps1)],
                    "cwd": str(ws["tmp"]),
                    "env": ws["env"],
                    "stdout_file": str(stdout_file),
                    "stderr_file": str(stderr_file),
                    "ready_file": str(ready_file),
                    "result_file": str(result_file),
                    "wait_for_text": STALL_MESSAGE,
                }),
                encoding="utf-8",
            )
            driver = subprocess.run([sys.executable, "-I", str(driver_path), str(spec_file)], creationflags=subprocess.CREATE_NEW_CONSOLE, timeout=90)
            self.assertEqual(driver.returncode, 0)
            result = json.loads(result_file.read_text(encoding="utf-8"))
            output = (
                (stdout_file.read_text(encoding="utf-8", errors="replace") if stdout_file.is_file() else "")
                + (stderr_file.read_text(encoding="utf-8", errors="replace") if stderr_file.is_file() else "")
            )
            ready_data = json.loads(ready_file.read_text(encoding="utf-8")) if ready_file.is_file() else {}
            survivors = _wait_pids_dead([int(v) for v in ready_data.values()], timeout=8.0)
            if survivors:
                _force_kill_pids(survivors)
            self.assertTrue(result["ready_seen"], output)
            self.assertFalse(result["timed_out"], output)
            self.assertNotEqual(result["returncode"], 130, f"-NoExit -File must not call Environment.Exit(130):\n{output}")
            self.assertEqual(survivors, [], f"Orphans left: {survivors}")
            self.assertIn(STOPPED_NOTHING, output)
            self._assert_no_scratch(ws)

            # Script's own `-f` argument after `-Command` must not set IsFileInvocation.
            source_head = INSTALL_PS1.read_text(encoding="utf-8").split("\n# Configuration", 1)[0]
            probe_ps1 = ws["tmp"] / "probe_is_file.ps1"
            probe_ps1.write_text(source_head + "\nWrite-Output \"IS_FILE=$($script:IsFileInvocation)\"\n", encoding="utf-8-sig")
            escaped_probe = str(probe_ps1).replace("'", "''")
            probe_res = subprocess.run(
                [shell, "-NoLogo", "-NoProfile", "-NonInteractive", "-Command", f"& '{escaped_probe}' -f"],
                capture_output=True, text=True, timeout=30,
            )
            self.assertEqual(probe_res.returncode, 0, probe_res.stdout + probe_res.stderr)
            self.assertIn("IS_FILE=False", probe_res.stdout)

    def test_windows_chinese_cache_path_and_nonexistent_fallback(self) -> None:
        """P2-B + P3-1: Chinese UTF-8 `uv cache dir` path under non-UTF-8 console encoding preserves progress."""
        with tempfile.TemporaryDirectory() as td:
            ws = self._make_workspace(Path(td), with_existing_old=False, stall_seconds=3)
            chinese_cache = ws["tmp"] / "用户_测试" / "uv-cache"
            chinese_cache.mkdir(parents=True)
            # Force a non-UTF-8 Console.OutputEncoding (OEM 437, garbles UTF-8 CJK bytes identically to CP936)
            # before running Install-Vibe; with UTF-8 pipe decoding + `--color never`, progress still tracks.
            source = INSTALL_PS1.read_text(encoding="utf-8").split("\n# Each option means one thing", 1)[0]
            ws["harness"].write_text(
                source
                + "\ntry { [Console]::OutputEncoding = [System.Text.Encoding]::GetEncoding(437) } catch {}\n"
                + "function Get-UvPythonInstallMirror { return $null }\n"
                + "Install-Vibe -StallNoticeSeconds 3\n",
                encoding="utf-8-sig",
            )
            self._write_cfg(ws, {
                "prepare_mode": "ok",
                "install_mode": "slow_active",
                "uv_cache_dir_reply": str(chinese_cache),
                "write_cache_dir": str(chinese_cache),
            })
            env = {**ws["env"], "FORCE_COLOR": "1", "CLICOLOR_FORCE": "1"}
            res = subprocess.run(self._installer_cmd(ws), env=env, cwd=ws["tmp"], capture_output=True, text=True, timeout=45)
            output = res.stdout + res.stderr
            self.assertEqual(res.returncode, 0, output)
            self.assertIn("Installing Avibe...", output)
            self.assertIn("written to disk", output)
            self.assertNotIn(STALL_MESSAGE, output)
            self._assert_no_credentials(output)

            # Non-existent directory reported by `uv cache dir` falls back to $env:UV_CACHE_DIR.
            fallback_cache = ws["tmp"] / "uv-cache"
            self._write_cfg(ws, {
                "prepare_mode": "ok",
                "install_mode": "slow_active",
                "uv_cache_dir_reply": str(ws["tmp"] / "does-not-exist-cache"),
                "write_cache_dir": str(fallback_cache),
            })
            res2 = subprocess.run(self._installer_cmd(ws), env=env, cwd=ws["tmp"], capture_output=True, text=True, timeout=45)
            output2 = res2.stdout + res2.stderr
            self.assertEqual(res2.returncode, 0, output2)
            self.assertNotIn(STALL_MESSAGE, output2)

    def test_windows_unknown_commit_sentence_matches_product_copy(self) -> None:
        """P3-6: Unreadable launcher/candidate keeps generation and prints Product's exact sentence."""
        text = INSTALL_PS1.read_text(encoding="utf-8")
        self.assertIn(
            "[INFO] Avibe couldn't check whether the new version is installed. Run the installer again to be sure.",
            text,
        )


if __name__ == "__main__":
    unittest.main()
