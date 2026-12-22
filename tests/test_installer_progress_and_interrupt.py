"""Cross-platform proofs for installer progress, 3-minute stall notice, credential
redaction, and Ctrl+C interrupt cleanup across download, generation staging, and
activation.

Runs under both pytest (Linux/macOS/Windows) and stdlib unittest (Windows smoke
runners without pytest). All runs are fully isolated in TemporaryDirectory and
never touch the live user home, ~/.avibe, or real network.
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

START_MESSAGE = "Downloading and installing Avibe. This can take a few minutes."
STALL_MESSAGE = (
    "No progress for 3 minutes. The network may be slow or blocked. "
    "You can keep waiting, or press Ctrl+C and run the installer again."
)

INDEX_SECRET_URL = "https://idx-secret-user:idx-secret-pass@trusted.invalid/simple"
PROXY_SECRET_URL = "http://proxy-secret-user:proxy-secret-pass@127.0.0.1:7890"
CREDENTIAL_SENTINELS = (
    "idx-secret-user",
    "idx-secret-pass",
    "proxy-secret-user",
    "proxy-secret-pass",
    "trusted.invalid",
)

# Shared Python stand-in for `uv` used on Linux, macOS, and Windows.
UV_STUB_SOURCE = r'''
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import time


def emit_credential_noise():
    idx = os.environ.get("UV_DEFAULT_INDEX", "")
    proxy = os.environ.get("HTTPS_PROXY", "")
    print(f"uv stdout debug index={idx} proxy={proxy}", flush=True)
    print(f"error: failed request index={idx} proxy={proxy}", file=sys.stderr, flush=True)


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
        marker = b"AVIBE_TEST_STUB_CFG_V1:"
        payload = f"{sys.executable}\n{cfg['candidate_script']}\n{gen_name}".encode("utf-8")
        candidate = bin_dir / "vibe.exe"
        candidate.write_bytes(template + marker + payload)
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
    emit_credential_noise()

    if args and args[0] == "run":
        spec = args[-2]
        destination = Path(args[-1])
        mode = cfg.get("prepare_mode", "ok")
        if mode == "fail":
            return 1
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
        cache_dir = Path(os.environ.get("UV_CACHE_DIR", str(tool_dir)))
        if mode == "fail":
            write_bytes(tool_dir / "partial.bin", 128 * 1024)
            return 1
        if mode == "progress":
            write_bytes(cache_dir / "wheel-1.bin", 512 * 1024)
            write_bytes(tool_dir / "stage-1.bin", 512 * 1024)
            wait_for_file(cfg["install_release_gate"])
            write_bytes(tool_dir / "stage-2.bin", 1024 * 1024)
            create_candidate_launcher(bin_dir, cfg)
            return 0
        if mode == "slow_active":
            for i in range(6):
                write_bytes(tool_dir / f"chunk-{i}.bin", 256 * 1024)
                time.sleep(0.8)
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

# Candidate / old vibe launcher stub: supports `version`, `--help`, and `__activate-install`.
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
                    target = p.resolve()
                    print(str(target.parent.parent))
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
        if cfg.get("activation_mode") == "ctrl_c_hang":
            grandchild = subprocess.Popen(
                [sys.executable, "-I", "-c", "import time; time.sleep(180)"],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            Path(cfg["ready_file"]).write_text(
                json.dumps({"act_pid": os.getpid(), "grandchild_pid": grandchild.pid}),
                encoding="utf-8",
            )
            time.sleep(180)
            return 1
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
        return 0
    return 0


if __name__ == "__main__":
    sys.exit(main())
'''

# Tiny C# PE-overlay launcher compiled once on Windows so uv.exe and vibe.exe
# are real native Windows executables (no cmd.exe quoting interference).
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

# Runs in its own isolated Windows console (CREATE_NEW_CONSOLE) so sending a
# real CTRL_C_EVENT to PowerShell never affects the pytest runner's console.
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

    # Spawn the child BEFORE registering our Ctrl+C handler: SetConsoleCtrlHandler(None, True)
    # is inherited by child processes on Windows, which would make PowerShell ignore CTRL_C_EVENT.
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
                text = out_path.read_text(encoding="utf-8", errors="replace")
                if wait_for_text in text:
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

        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259
        k32 = ctypes.windll.kernel32
        handle = k32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            return False
        try:
            code = ctypes.c_ulong(0)
            if not k32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return False
            return code.value == STILL_ACTIVE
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
            raw = proc_stat.read_text(encoding="utf-8", errors="replace")
            after_comm = raw.rsplit(")", 1)[-1].lstrip()
            if after_comm and after_comm[0] in ("Z", "X"):
                return False
        except OSError:
            return False
        return True
    try:
        ps = subprocess.run(
            ["ps", "-o", "stat=", "-p", str(pid)],
            capture_output=True,
            text=True,
            timeout=5,
        )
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
                subprocess.run(
                    ["taskkill.exe", "/T", "/F", "/PID", str(pid)],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=5,
                )
            else:
                os.kill(pid, signal.SIGKILL)
        except OSError:
            pass


def _find_csc() -> str:
    found = shutil.which("csc")
    if found:
        return found
    windir = os.environ.get("SystemRoot", r"C:\Windows")
    for rel in (
        r"Microsoft.NET\Framework64\v4.0.30319\csc.exe",
        r"Microsoft.NET\Framework\v4.0.30319\csc.exe",
    ):
        candidate = Path(windir) / rel
        if candidate.is_file():
            return str(candidate)
    raise RuntimeError("csc.exe not found on Windows runner")


def _windows_shells() -> list[str]:
    shells = [shutil.which(name) for name in ("pwsh", "powershell") if shutil.which(name)]
    return shells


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

            def fake_urlopen(request, timeout=None):
                return ChunkedResponse(wheel_bytes, wheel_url)

            release.urllib.request.urlopen = fake_urlopen
            try:
                resolved, constraints = release.prepare_release(f"{wheel_url}#sha256={digest}", dest)
            finally:
                release.urllib.request.urlopen = orig_urlopen

            self.assertTrue(Path(resolved).is_file())
            self.assertIsNotNone(constraints)
            self.assertTrue(any(size >= 64 * 1024 for size in observed_part_sizes), observed_part_sizes)
            self.assertFalse(part_file.exists())


@unittest.skipIf(os.name == "nt", "POSIX install.sh tests run on Linux and macOS")
class PosixInstallerProgressAndInterruptTests(unittest.TestCase):
    def _make_workspace(self, tmp: Path, *, with_existing_old: bool) -> dict:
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
            old_vibe = old_bin / "vibe"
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
        body = INSTALL_SH.read_text(encoding="utf-8").split("\n# Run main\nmain \"$@\"", 1)[0]
        # Pin launcher selection to the test-owned directory so root or PATH order
        # can never write into /usr/local/bin or fake-bin.
        escaped_bin = str(stable_bin).replace("'", "'\\''")
        override = (
            f"\nROOT_TOOL_BIN_DIR='{escaped_bin}'\n"
            f"INSTALLER_LAUNCHER_DIRS=('{escaped_bin}')\n"
            f"VIBE_TOOL_BIN_DIR='{escaped_bin}'\n"
            f"choose_tool_bin_dir() {{ printf '%s\\n' '{escaped_bin}'; }}\n"
            'install_vibe "${1:-180}"\n'
        )
        harness.write_text(body + override, encoding="utf-8")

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
            "home": home,
            "runtime": runtime,
            "stable_bin": stable_bin,
            "temp_dir": temp_dir,
            "cfg_path": cfg_path,
            "candidate_script": candidate_script,
            "harness": harness,
            "env": env,
            "old_gen": old_gen,
        }

    def _assert_no_credentials(self, output: str) -> None:
        for secret in CREDENTIAL_SENTINELS:
            self.assertNotIn(secret, output, f"Leaked credential sentinel {secret!r} in:\n{output}")

    def test_posix_normal_progress_streams_live_and_hides_credentials(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            ws = self._make_workspace(Path(td), with_existing_old=False)
            prep_gate = ws["tmp"] / "prep.go"
            inst_gate = ws["tmp"] / "inst.go"
            ws["cfg_path"].write_text(
                json.dumps({
                    "prepare_mode": "progress",
                    "install_mode": "progress",
                    "prepare_release_gate": str(prep_gate),
                    "install_release_gate": str(inst_gate),
                    "candidate_script": str(ws["candidate_script"]),
                }),
                encoding="utf-8",
            )
            out_file = ws["tmp"] / "stdout.log"
            with out_file.open("wb") as out_fh:
                proc = subprocess.Popen(
                    ["bash", str(ws["harness"]), "5"],
                    env=ws["env"],
                    cwd=ws["tmp"],
                    stdout=out_fh,
                    stderr=subprocess.STDOUT,
                )
                try:
                    # Wait until live progress from step 1 appears BEFORE releasing prep_gate.
                    deadline = time.monotonic() + 25.0
                    saw_prep_live = False
                    while time.monotonic() < deadline and proc.poll() is None:
                        text = out_file.read_text(encoding="utf-8", errors="replace")
                        if "Preparing release..." in text:
                            saw_prep_live = True
                            break
                        time.sleep(0.1)
                    self.assertTrue(saw_prep_live, out_file.read_text(encoding="utf-8", errors="replace"))
                    self.assertIsNone(proc.poll(), "Progress must appear while release preparation is still running")
                    prep_gate.write_text("go", encoding="utf-8")

                    # Wait until live progress from step 2 appears BEFORE releasing inst_gate.
                    deadline = time.monotonic() + 25.0
                    saw_inst_live = False
                    while time.monotonic() < deadline and proc.poll() is None:
                        text = out_file.read_text(encoding="utf-8", errors="replace")
                        if "Installing Avibe..." in text:
                            saw_inst_live = True
                            break
                        time.sleep(0.1)
                    self.assertTrue(saw_inst_live, out_file.read_text(encoding="utf-8", errors="replace"))
                    self.assertIsNone(proc.poll(), "Progress must appear while uv tool install is still running")
                    inst_gate.write_text("go", encoding="utf-8")

                    rc = proc.wait(timeout=30)
                finally:
                    if proc.poll() is None:
                        proc.kill()
                        proc.wait(timeout=5)

            output = out_file.read_text(encoding="utf-8", errors="replace")
            self.assertEqual(rc, 0, output)
            self.assertIn(START_MESSAGE, output)
            self.assertLess(output.index(START_MESSAGE), output.index("Preparing release..."))
            self.assertLess(output.index("Preparing release..."), output.index("Installing Avibe..."))
            self.assertNotIn(STALL_MESSAGE, output)
            self._assert_no_credentials(output)
            self.assertEqual(list(ws["temp_dir"].iterdir()), [])
            ver = subprocess.run(
                [str(ws["stable_bin"] / "vibe"), "version"], capture_output=True, text=True, timeout=15
            )
            self.assertEqual(ver.returncode, 0, ver.stdout + ver.stderr)
            self.assertIn("avibe-os 2.0.0-new", ver.stdout)

    def test_posix_slow_active_transfer_does_not_trigger_stall_notice(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            ws = self._make_workspace(Path(td), with_existing_old=False)
            ws["cfg_path"].write_text(
                json.dumps({
                    "prepare_mode": "ok",
                    "install_mode": "slow_active",
                    "candidate_script": str(ws["candidate_script"]),
                }),
                encoding="utf-8",
            )
            res = subprocess.run(
                ["bash", str(ws["harness"]), "3"],
                env=ws["env"],
                cwd=ws["tmp"],
                capture_output=True,
                text=True,
                timeout=30,
            )
            output = res.stdout + res.stderr
            self.assertEqual(res.returncode, 0, output)
            self.assertIn("Installing Avibe...", output)
            self.assertNotIn(STALL_MESSAGE, output)
            self._assert_no_credentials(output)

    def test_posix_stall_notice_once_then_recovers_for_both_steps(self) -> None:
        for step in ("prepare", "tool_install"):
            with self.subTest(step=step), tempfile.TemporaryDirectory() as td:
                ws = self._make_workspace(Path(td), with_existing_old=False)
                gate = ws["tmp"] / "release.go"
                ws["cfg_path"].write_text(
                    json.dumps({
                        "prepare_mode": "stall_then_recover" if step == "prepare" else "ok",
                        "install_mode": "stall_then_recover" if step == "tool_install" else "ok",
                        "prepare_release_gate": str(gate),
                        "install_release_gate": str(gate),
                        "candidate_script": str(ws["candidate_script"]),
                    }),
                    encoding="utf-8",
                )
                out_file = ws["tmp"] / "stdout.log"
                with out_file.open("wb") as out_fh:
                    proc = subprocess.Popen(
                        ["bash", str(ws["harness"]), "2"],
                        env=ws["env"],
                        cwd=ws["tmp"],
                        stdout=out_fh,
                        stderr=subprocess.STDOUT,
                    )
                    try:
                        deadline = time.monotonic() + 25.0
                        saw_stall = False
                        while time.monotonic() < deadline and proc.poll() is None:
                            text = out_file.read_text(encoding="utf-8", errors="replace")
                            if STALL_MESSAGE in text and "export UV_DEFAULT_INDEX=" in text:
                                saw_stall = True
                                break
                            time.sleep(0.1)
                        self.assertTrue(saw_stall, out_file.read_text(encoding="utf-8", errors="replace"))
                        # Wait another stall window to confirm the notice prints only ONCE and never times out.
                        time.sleep(3.0)
                        self.assertIsNone(proc.poll(), "Installer must keep waiting after the stall notice")
                        gate.write_text("go", encoding="utf-8")
                        rc = proc.wait(timeout=30)
                    finally:
                        if proc.poll() is None:
                            proc.kill()
                            proc.wait(timeout=5)

                output = out_file.read_text(encoding="utf-8", errors="replace")
                self.assertEqual(rc, 0, output)
                self.assertEqual(output.count(STALL_MESSAGE), 1, output)
                self.assertIn("export HTTPS_PROXY=http://127.0.0.1:7890", output)
                self.assertIn("export UV_DEFAULT_INDEX=https://your-trusted-index.example/simple", output)
                self.assertLess(output.index(STALL_MESSAGE), output.index("export HTTPS_PROXY=http://127.0.0.1:7890"))
                self._assert_no_credentials(output)
                self.assertEqual(list(ws["temp_dir"].iterdir()), [])

    def test_posix_failure_preserves_order_and_hides_credentials(self) -> None:
        for step in ("prepare", "tool_install"):
            with self.subTest(step=step), tempfile.TemporaryDirectory() as td:
                ws = self._make_workspace(Path(td), with_existing_old=True)
                ws["cfg_path"].write_text(
                    json.dumps({
                        "prepare_mode": "fail" if step == "prepare" else "ok",
                        "install_mode": "fail" if step == "tool_install" else "ok",
                        "candidate_script": str(ws["candidate_script"]),
                    }),
                    encoding="utf-8",
                )
                res = subprocess.run(
                    ["bash", str(ws["harness"]), "5"],
                    env=ws["env"],
                    cwd=ws["tmp"],
                    capture_output=True,
                    text=True,
                    timeout=30,
                )
                output = res.stdout + res.stderr
                self.assertNotEqual(res.returncode, 0, output)
                self.assertIn("export HTTPS_PROXY=http://127.0.0.1:7890", output)
                self.assertIn("Failed to install avibe-os from all sources", output)
                self.assertLess(
                    output.index("export HTTPS_PROXY=http://127.0.0.1:7890"),
                    output.index("Failed to install avibe-os from all sources"),
                )
                self._assert_no_credentials(output)
                self.assertEqual(list(ws["temp_dir"].iterdir()), [])
                gens = list((ws["runtime"] / "runtime" / "install-generations").iterdir())
                self.assertEqual(gens, [ws["old_gen"]])

    def _run_posix_ctrl_c_case(self, *, moment: str, with_existing_old: bool) -> None:
        with tempfile.TemporaryDirectory() as td:
            ws = self._make_workspace(Path(td), with_existing_old=with_existing_old)
            ready_file = ws["tmp"] / "ready.json"
            ws["cfg_path"].write_text(
                json.dumps({
                    "prepare_mode": "ctrl_c_hang" if moment == "download" else "ok",
                    "install_mode": "ctrl_c_hang" if moment == "write_generation" else "ok",
                    "activation_mode": "ctrl_c_hang" if moment == "activation" else "ok",
                    "ready_file": str(ready_file),
                    "candidate_script": str(ws["candidate_script"]),
                }),
                encoding="utf-8",
            )
            out_file = ws["tmp"] / "ctrlc.log"
            pids_to_check: list[int] = []
            with out_file.open("wb") as out_fh:
                proc = subprocess.Popen(
                    ["bash", str(ws["harness"]), "2"],
                    env=ws["env"],
                    cwd=ws["tmp"],
                    stdout=out_fh,
                    stderr=subprocess.STDOUT,
                    start_new_session=True,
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
                    if need_stall:
                        self.assertIn(STALL_MESSAGE, out_file.read_text(encoding="utf-8", errors="replace"))

                    # Deliver real terminal Ctrl+C (SIGINT to the installer's process group).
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
            self.assertEqual(list(ws["temp_dir"].iterdir()), [], f"Scratch left after Ctrl+C at {moment}")

            gens_root = ws["runtime"] / "runtime" / "install-generations"
            remaining_gens = list(gens_root.iterdir()) if gens_root.is_dir() else []
            launcher = ws["stable_bin"] / "vibe"
            if with_existing_old:
                self.assertEqual(remaining_gens, [ws["old_gen"]], remaining_gens)
                ver = subprocess.run([str(launcher), "version"], capture_output=True, text=True, timeout=15)
                self.assertEqual(ver.returncode, 0, ver.stdout + ver.stderr)
                self.assertIn("avibe-os 1.0.0-old", ver.stdout)
            else:
                self.assertFalse(launcher.exists() or launcher.is_symlink(), f"Half launcher left at {launcher}")
                self.assertEqual(remaining_gens, [], remaining_gens)

            # Second run must succeed cleanly.
            ws["cfg_path"].write_text(
                json.dumps({
                    "prepare_mode": "ok",
                    "install_mode": "ok",
                    "activation_mode": "ok",
                    "candidate_script": str(ws["candidate_script"]),
                }),
                encoding="utf-8",
            )
            second = subprocess.run(
                ["bash", str(ws["harness"]), "180"],
                env=ws["env"],
                cwd=ws["tmp"],
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual(second.returncode, 0, second.stdout + second.stderr)
            ver2 = subprocess.run([str(launcher), "version"], capture_output=True, text=True, timeout=15)
            self.assertEqual(ver2.returncode, 0, ver2.stdout + ver2.stderr)
            self.assertIn("avibe-os 2.0.0-new", ver2.stdout)

    def test_posix_ctrl_c_preserves_existing_install_at_all_three_moments(self) -> None:
        for moment in ("download", "write_generation", "activation"):
            with self.subTest(moment=moment):
                self._run_posix_ctrl_c_case(moment=moment, with_existing_old=True)

    def test_posix_ctrl_c_on_fresh_machine_leaves_nothing_at_all_three_moments(self) -> None:
        for moment in ("download", "write_generation", "activation"):
            with self.subTest(moment=moment):
                self._run_posix_ctrl_c_case(moment=moment, with_existing_old=False)

    def test_posix_launcher_points_to_generation_canonicalizes_symlinked_parents(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            real_home = tmp / "real-home"
            link_home = tmp / "link-home"
            gen = real_home / "runtime" / "install-generations" / "gen-1"
            cand = gen / "bin" / "vibe"
            cand.parent.mkdir(parents=True, exist_ok=True)
            cand.write_text("#!/bin/sh\necho ok\n", encoding="utf-8")
            cand.chmod(cand.stat().st_mode | stat.S_IEXEC)
            link_home.symlink_to(real_home)
            launcher = tmp / "stable-bin" / "vibe"
            launcher.parent.mkdir(parents=True, exist_ok=True)
            # Point launcher through the symlinked parent alias while checking against real path.
            launcher.symlink_to(link_home / "runtime" / "install-generations" / "gen-1" / "bin" / "vibe")

            body = INSTALL_SH.read_text(encoding="utf-8").split("\n# Run main\nmain \"$@\"", 1)[0]
            probe = tmp / "check_points.sh"
            probe.write_text(
                body + '\nlauncher_points_to_generation "$1" "$2"\n',
                encoding="utf-8",
            )
            res = subprocess.run(
                ["bash", str(probe), str(launcher), str(gen)],
                capture_output=True,
                text=True,
                timeout=15,
            )
            self.assertEqual(res.returncode, 0, res.stdout + res.stderr)

            # Hardlink and regular copy fallbacks must also be recognized as committed.
            hardlink_launcher = tmp / "stable-bin" / "vibe-hardlink"
            os.link(cand, hardlink_launcher)
            res_hl = subprocess.run(
                ["bash", str(probe), str(hardlink_launcher), str(gen)],
                capture_output=True,
                text=True,
                timeout=15,
            )
            self.assertEqual(res_hl.returncode, 0, res_hl.stdout + res_hl.stderr)

            copy_launcher = tmp / "stable-bin" / "vibe-copy"
            shutil.copy2(cand, copy_launcher)
            res_cp = subprocess.run(
                ["bash", str(probe), str(copy_launcher), str(gen)],
                capture_output=True,
                text=True,
                timeout=15,
            )
            self.assertEqual(res_cp.returncode, 0, res_cp.stdout + res_cp.stderr)

            other_launcher = tmp / "stable-bin" / "vibe-other"
            other_launcher.write_text("#!/bin/sh\necho old\n", encoding="utf-8")
            other_launcher.chmod(other_launcher.stat().st_mode | stat.S_IEXEC)
            res_other = subprocess.run(
                ["bash", str(probe), str(other_launcher), str(gen)],
                capture_output=True,
                text=True,
                timeout=15,
            )
            self.assertNotEqual(res_other.returncode, 0, res_other.stdout + res_other.stderr)


@unittest.skipIf(os.name != "nt", "Windows install.ps1 tests run on Windows runners")
class WindowsInstallerProgressAndInterruptTests(unittest.TestCase):
    _template_dir: tempfile.TemporaryDirectory[str] | None = None
    _launcher_template: Path | None = None

    @classmethod
    def setUpClass(cls) -> None:
        shells = _windows_shells()
        if not shells:
            raise unittest.SkipTest("PowerShell is required for Windows installer tests")
        cls._template_dir = tempfile.TemporaryDirectory()
        td = Path(cls._template_dir.name)
        cs_path = td / "StubLauncher.cs"
        cs_path.write_text(WIN_LAUNCHER_CS, encoding="utf-8")
        exe_path = td / "StubLauncher.exe"
        csc = _find_csc()
        res = subprocess.run(
            [csc, "/nologo", "/target:exe", f"/out:{exe_path}", str(cs_path)],
            capture_output=True,
            text=True,
            timeout=60,
        )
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
        template = self._launcher_template.read_bytes()
        payload = f"{sys.executable}\n{script}\n{tag}".encode("utf-8")
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(template + b"AVIBE_TEST_STUB_CFG_V1:" + payload)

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
            source
            + "\nfunction Get-UvPythonInstallMirror { return $null }\n"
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
            "HOME": str(home),
            "USERPROFILE": str(home),
            "APPDATA": str(appdata),
            "LOCALAPPDATA": str(localappdata),
            "TEMP": str(temp_dir),
            "TMP": str(temp_dir),
            "AVIBE_HOME": str(runtime),
            "UV_TOOL_BIN_DIR": str(stable_bin),
            "UV_CACHE_DIR": str(uv_cache),
            "UV_PYTHON_INSTALL_DIR": str(uv_python),
            "UV_DEFAULT_INDEX": INDEX_SECRET_URL,
            "HTTPS_PROXY": PROXY_SECRET_URL,
            "AVIBE_TEST_UV_CFG": str(cfg_path),
            "DOTNET_CLI_HOME": str(home),
            "PATH": os.pathsep.join([str(fake_bin), str(stable_bin), env.get("PATH", "")]),
        })
        return {
            "tmp": tmp,
            "home": home,
            "runtime": runtime,
            "stable_bin": stable_bin,
            "temp_dir": temp_dir,
            "cfg_path": cfg_path,
            "candidate_script": candidate_script,
            "harness": harness,
            "env": env,
            "old_gen": old_gen,
        }

    def _assert_no_credentials(self, output: str) -> None:
        for secret in CREDENTIAL_SENTINELS:
            self.assertNotIn(secret, output, f"Leaked credential sentinel {secret!r} in:\n{output}")

    def _assert_no_release_scratch(self, temp_dir: Path) -> None:
        leftovers = [p for p in temp_dir.iterdir() if p.name.startswith("avibe-release-")]
        self.assertEqual(leftovers, [], f"Leftover release scratch dirs: {leftovers}")

    def test_windows_normal_progress_streams_live_and_hides_credentials(self) -> None:
        shell = _windows_shells()[0]
        with tempfile.TemporaryDirectory() as td:
            ws = self._make_workspace(Path(td), with_existing_old=False, stall_seconds=5)
            prep_gate = ws["tmp"] / "prep.go"
            inst_gate = ws["tmp"] / "inst.go"
            ws["cfg_path"].write_text(
                json.dumps({
                    "prepare_mode": "progress",
                    "install_mode": "progress",
                    "prepare_release_gate": str(prep_gate),
                    "install_release_gate": str(inst_gate),
                    "candidate_script": str(ws["candidate_script"]),
                    "win_launcher_template": str(self._launcher_template),
                }),
                encoding="utf-8",
            )
            out_file = ws["tmp"] / "stdout.log"
            with out_file.open("wb") as out_fh:
                proc = subprocess.Popen(
                    [shell, "-NoLogo", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", str(ws["harness"])],
                    env=ws["env"],
                    cwd=ws["tmp"],
                    stdout=out_fh,
                    stderr=subprocess.STDOUT,
                )
                try:
                    deadline = time.monotonic() + 30.0
                    saw_prep = False
                    while time.monotonic() < deadline and proc.poll() is None:
                        text = out_file.read_text(encoding="utf-8", errors="replace")
                        if "Preparing release..." in text:
                            saw_prep = True
                            break
                        time.sleep(0.1)
                    self.assertTrue(saw_prep, out_file.read_text(encoding="utf-8", errors="replace"))
                    self.assertIsNone(proc.poll())
                    prep_gate.write_text("go", encoding="utf-8")

                    deadline = time.monotonic() + 30.0
                    saw_inst = False
                    while time.monotonic() < deadline and proc.poll() is None:
                        text = out_file.read_text(encoding="utf-8", errors="replace")
                        if "Installing Avibe..." in text:
                            saw_inst = True
                            break
                        time.sleep(0.1)
                    self.assertTrue(saw_inst, out_file.read_text(encoding="utf-8", errors="replace"))
                    self.assertIsNone(proc.poll())
                    inst_gate.write_text("go", encoding="utf-8")

                    rc = proc.wait(timeout=45)
                finally:
                    if proc.poll() is None:
                        proc.kill()
                        proc.wait(timeout=10)

            output = out_file.read_text(encoding="utf-8", errors="replace")
            self.assertEqual(rc, 0, output)
            self.assertIn(START_MESSAGE, output)
            self.assertLess(output.index(START_MESSAGE), output.index("Preparing release..."))
            self.assertLess(output.index("Preparing release..."), output.index("Installing Avibe..."))
            self.assertNotIn(STALL_MESSAGE, output)
            self._assert_no_credentials(output)
            self._assert_no_release_scratch(ws["temp_dir"])
            ver = subprocess.run(
                [str(ws["stable_bin"] / "vibe.exe"), "version"], capture_output=True, text=True, timeout=15
            )
            self.assertEqual(ver.returncode, 0, ver.stdout + ver.stderr)
            self.assertIn("avibe-os 2.0.0-new", ver.stdout)

    def test_windows_slow_active_transfer_does_not_trigger_stall_notice(self) -> None:
        shell = _windows_shells()[0]
        with tempfile.TemporaryDirectory() as td:
            ws = self._make_workspace(Path(td), with_existing_old=False, stall_seconds=3)
            ws["cfg_path"].write_text(
                json.dumps({
                    "prepare_mode": "ok",
                    "install_mode": "slow_active",
                    "candidate_script": str(ws["candidate_script"]),
                    "win_launcher_template": str(self._launcher_template),
                }),
                encoding="utf-8",
            )
            res = subprocess.run(
                [shell, "-NoLogo", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", str(ws["harness"])],
                env=ws["env"],
                cwd=ws["tmp"],
                capture_output=True,
                text=True,
                timeout=45,
            )
            output = res.stdout + res.stderr
            self.assertEqual(res.returncode, 0, output)
            self.assertIn("Installing Avibe...", output)
            self.assertNotIn(STALL_MESSAGE, output)
            self._assert_no_credentials(output)

    def test_windows_stall_notice_once_then_recovers_for_both_steps(self) -> None:
        shell = _windows_shells()[0]
        for step in ("prepare", "tool_install"):
            with self.subTest(step=step), tempfile.TemporaryDirectory() as td:
                ws = self._make_workspace(Path(td), with_existing_old=False, stall_seconds=2)
                gate = ws["tmp"] / "release.go"
                ws["cfg_path"].write_text(
                    json.dumps({
                        "prepare_mode": "stall_then_recover" if step == "prepare" else "ok",
                        "install_mode": "stall_then_recover" if step == "tool_install" else "ok",
                        "prepare_release_gate": str(gate),
                        "install_release_gate": str(gate),
                        "candidate_script": str(ws["candidate_script"]),
                        "win_launcher_template": str(self._launcher_template),
                    }),
                    encoding="utf-8",
                )
                out_file = ws["tmp"] / "stdout.log"
                with out_file.open("wb") as out_fh:
                    proc = subprocess.Popen(
                        [shell, "-NoLogo", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", str(ws["harness"])],
                        env=ws["env"],
                        cwd=ws["tmp"],
                        stdout=out_fh,
                        stderr=subprocess.STDOUT,
                    )
                    try:
                        deadline = time.monotonic() + 30.0
                        saw_stall = False
                        while time.monotonic() < deadline and proc.poll() is None:
                            text = out_file.read_text(encoding="utf-8", errors="replace")
                            if STALL_MESSAGE in text and '$env:UV_DEFAULT_INDEX=' in text:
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
                self.assertIn('$env:HTTPS_PROXY="http://127.0.0.1:7890"', output)
                self.assertIn('$env:UV_DEFAULT_INDEX="https://your-trusted-index.example/simple"', output)
                self.assertLess(output.index(STALL_MESSAGE), output.index('$env:HTTPS_PROXY="http://127.0.0.1:7890"'))
                self._assert_no_credentials(output)
                self._assert_no_release_scratch(ws["temp_dir"])

    def test_windows_failure_preserves_order_and_hides_credentials(self) -> None:
        shell = _windows_shells()[0]
        for step in ("prepare", "tool_install"):
            with self.subTest(step=step), tempfile.TemporaryDirectory() as td:
                ws = self._make_workspace(Path(td), with_existing_old=True, stall_seconds=5)
                ws["cfg_path"].write_text(
                    json.dumps({
                        "prepare_mode": "fail" if step == "prepare" else "ok",
                        "install_mode": "fail" if step == "tool_install" else "ok",
                        "candidate_script": str(ws["candidate_script"]),
                        "win_launcher_template": str(self._launcher_template),
                    }),
                    encoding="utf-8",
                )
                res = subprocess.run(
                    [shell, "-NoLogo", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", str(ws["harness"])],
                    env=ws["env"],
                    cwd=ws["tmp"],
                    capture_output=True,
                    text=True,
                    timeout=45,
                )
                output = res.stdout + res.stderr
                self.assertEqual(res.returncode, 1, output)
                self.assertIn('$env:HTTPS_PROXY="http://127.0.0.1:7890"', output)
                self.assertIn("[ERROR]", output)
                self.assertLess(output.index('$env:HTTPS_PROXY="http://127.0.0.1:7890"'), output.index("[ERROR]"))
                self._assert_no_credentials(output)
                self._assert_no_release_scratch(ws["temp_dir"])
                gens = list((ws["runtime"] / "runtime" / "install-generations").iterdir())
                self.assertEqual(gens, [ws["old_gen"]])

    def _run_windows_ctrl_c_case(self, *, shell: str, moment: str, with_existing_old: bool) -> None:
        with tempfile.TemporaryDirectory() as td:
            ws = self._make_workspace(Path(td), with_existing_old=with_existing_old, stall_seconds=2)
            ready_file = ws["tmp"] / "ready.json"
            ws["cfg_path"].write_text(
                json.dumps({
                    "prepare_mode": "ctrl_c_hang" if moment == "download" else "ok",
                    "install_mode": "ctrl_c_hang" if moment == "write_generation" else "ok",
                    "activation_mode": "ctrl_c_hang" if moment == "activation" else "ok",
                    "ready_file": str(ready_file),
                    "candidate_script": str(ws["candidate_script"]),
                    "win_launcher_template": str(self._launcher_template),
                }),
                encoding="utf-8",
            )
            driver_path = ws["tmp"] / "win_ctrlc_driver.py"
            driver_path.write_text(WIN_CTRLC_DRIVER_SOURCE, encoding="utf-8")
            stdout_file = ws["tmp"] / "ctrlc-stdout.log"
            stderr_file = ws["tmp"] / "ctrlc-stderr.log"
            result_file = ws["tmp"] / "ctrlc-result.json"
            spec_file = ws["tmp"] / "ctrlc-spec.json"
            need_stall = moment in ("download", "write_generation")
            spec_file.write_text(
                json.dumps({
                    "command": [
                        shell, "-NoLogo", "-NoProfile", "-NonInteractive",
                        "-ExecutionPolicy", "Bypass", "-File", str(ws["harness"]),
                    ],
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
            driver = subprocess.run(
                [sys.executable, "-I", str(driver_path), str(spec_file)],
                creationflags=subprocess.CREATE_NEW_CONSOLE,
                timeout=90,
            )
            self.assertEqual(driver.returncode, 0)
            result = json.loads(result_file.read_text(encoding="utf-8"))
            output = (
                (stdout_file.read_text(encoding="utf-8", errors="replace") if stdout_file.is_file() else "")
                + (stderr_file.read_text(encoding="utf-8", errors="replace") if stderr_file.is_file() else "")
            )
            ready_data = json.loads(ready_file.read_text(encoding="utf-8")) if ready_file.is_file() else {}
            pids = [int(v) for v in ready_data.values()]
            survivors = _wait_pids_dead(pids, timeout=8.0)
            if survivors:
                _force_kill_pids(survivors)

            self.assertTrue(result["ready_seen"], f"Stand-in never reached {moment}:\n{output}")
            self.assertTrue(result["text_seen"], f"Stall notice missing before Ctrl+C at {moment}:\n{output}")
            self.assertTrue(result["ctrl_c_ok"], f"GenerateConsoleCtrlEvent failed ({result['ctrl_c_err']}):\n{output}")
            self.assertFalse(result["timed_out"], f"Installer hung after Ctrl+C at {moment}:\n{output}")
            self.assertNotEqual(result["returncode"], 0, output)
            self.assertEqual(survivors, [], f"Orphan child process(es) left after Ctrl+C at {moment}: {survivors}")
            self._assert_no_credentials(output)
            self._assert_no_release_scratch(ws["temp_dir"])

            gens_root = ws["runtime"] / "runtime" / "install-generations"
            remaining_gens = list(gens_root.iterdir()) if gens_root.is_dir() else []
            launcher = ws["stable_bin"] / "vibe.exe"
            if with_existing_old:
                self.assertEqual(remaining_gens, [ws["old_gen"]], remaining_gens)
                ver = subprocess.run([str(launcher), "version"], capture_output=True, text=True, timeout=15)
                self.assertEqual(ver.returncode, 0, ver.stdout + ver.stderr)
                self.assertIn("avibe-os 1.0.0-old", ver.stdout)
            else:
                self.assertFalse(launcher.exists(), f"Half launcher left at {launcher}")
                self.assertEqual(remaining_gens, [], remaining_gens)

            # Second run must succeed cleanly.
            ws["cfg_path"].write_text(
                json.dumps({
                    "prepare_mode": "ok",
                    "install_mode": "ok",
                    "activation_mode": "ok",
                    "candidate_script": str(ws["candidate_script"]),
                    "win_launcher_template": str(self._launcher_template),
                }),
                encoding="utf-8",
            )
            second = subprocess.run(
                [shell, "-NoLogo", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", str(ws["harness"])],
                env=ws["env"],
                cwd=ws["tmp"],
                capture_output=True,
                text=True,
                timeout=45,
            )
            self.assertEqual(second.returncode, 0, second.stdout + second.stderr)
            ver2 = subprocess.run([str(launcher), "version"], capture_output=True, text=True, timeout=15)
            self.assertEqual(ver2.returncode, 0, ver2.stdout + ver2.stderr)
            self.assertIn("avibe-os 2.0.0-new", ver2.stdout)

    def test_windows_ctrl_c_preserves_existing_install_at_all_three_moments(self) -> None:
        for shell in _windows_shells():
            for moment in ("download", "write_generation", "activation"):
                with self.subTest(shell=Path(shell).name, moment=moment):
                    self._run_windows_ctrl_c_case(shell=shell, moment=moment, with_existing_old=True)

    def test_windows_ctrl_c_on_fresh_machine_leaves_nothing_at_all_three_moments(self) -> None:
        for shell in _windows_shells():
            for moment in ("download", "write_generation", "activation"):
                with self.subTest(shell=Path(shell).name, moment=moment):
                    self._run_windows_ctrl_c_case(shell=shell, moment=moment, with_existing_old=False)


if __name__ == "__main__":
    unittest.main()
