"""Exercise Windows install preparation/staging without touching a live service.

The shell installer tests miss PowerShell's independent source-selection flow.
Stub only external commands, keep the real shared resolver for local wheels,
then prove failures do not activate or mutate the previous launcher.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import zipfile

import pytest

ROOT = Path(__file__).resolve().parents[1]
SHELLS = [shutil.which(name) for name in ("pwsh", "powershell") if shutil.which(name)]
SHELLS = SHELLS or [None]


def test_both_installers_embed_the_canonical_release_resolver():
    source = (ROOT / "vibe/release_dependencies.py").read_text(encoding="utf-8")
    for name in ("install.sh", "install.ps1"):
        text = (ROOT / name).read_text(encoding="utf-8")
        embedded = text.split("# BEGIN GENERATED RELEASE DEPENDENCIES\n", 1)[1].split(
            "# END GENERATED RELEASE DEPENDENCIES\n", 1)[0]
        assert embedded == source
    powershell = (ROOT / "install.ps1").read_text(encoding="utf-8")
    assert "pypi.tuna.tsinghua.edu.cn" not in powershell
    assert 'git+https://github.com/$REPO.git' not in powershell


@pytest.mark.parametrize("shell", SHELLS)
def test_native_diagnostics_do_not_abort_activation_or_change_protocol_stdout(tmp_path, shell):
    if shell is None or os.name != "nt":
        pytest.skip("Windows PowerShell is required")
    child = tmp_path / "native diagnostic.py"
    child.write_text(
        "import sys\n"
        "print('retention notice', file=sys.stderr, flush=True)\n"
        "print(sys.argv[1])\n"
        "sys.exit(int(sys.argv[2]))\n",
        encoding="utf-8",
    )
    source = (ROOT / "install.ps1").read_text(encoding="utf-8").split("\n# Each option means one thing", 1)[0]
    script = tmp_path / "native-test.ps1"
    script.write_text(
        source + r'''
foreach ($code in 7, 0) {
    $result = Invoke-NativeCommand -FilePath $env:TEST_PYTHON -Arguments @($env:TEST_CHILD, "2", "$code")
    if ($result.Success -ne ($code -eq 0) -or $result.ExitCode -ne $code) { throw "wrong status $($result.ExitCode)" }
    if ($result.Stdout -ne "2" -or $result.Stderr -ne "retention notice") { throw "mixed streams" }
    if ($ErrorActionPreference -ne "Stop") { throw "changed caller error handling" }
}
$missing = Invoke-NativeCommand -FilePath (Join-Path $PWD 'missing.exe') -Arguments @()
if ($missing.Success -or !$missing.ExitCode) { throw "failed launch reused a previous success" }
exit 0
''',
        encoding="utf-8-sig",
    )
    env = {k: v for k, v in os.environ.items() if k.upper() != "PSMODULEPATH"}
    env.update(TEST_PYTHON=sys.executable, TEST_CHILD=str(child), USERPROFILE=str(tmp_path), HOME=str(tmp_path))
    # Allow the same startup budget as the launcher tests below: 5.1 can be slow on Windows Arm.
    result = subprocess.run(
        [shell, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", str(script)],
        env=env, cwd=tmp_path, capture_output=True, text=True, timeout=90,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "retention notice" not in result.stdout + result.stderr


@pytest.mark.parametrize("shell", SHELLS)
@pytest.mark.parametrize("case", ["download", "locked-dependency", "custom-source", "arm64", "python-cdn-retry"])
def test_powershell_failure_preserves_launcher_and_has_no_implicit_source_fallback(tmp_path, shell, case):
    if shell is None:
        pytest.skip("PowerShell is required for executable installer coverage")
    home = tmp_path / "home"
    home.mkdir()
    runtime = home / ".avibe"
    runtime.mkdir()
    stable = home / "stable bin"
    stable.mkdir()
    launcher = stable / "vibe.exe"
    launcher.write_bytes(b"previous launcher - must remain byte-identical")
    marker = stable / ".vibe.exe.avibe-generation"
    marker.write_text("previous generation")
    wheel = tmp_path / "avibe_os-9.9.9-py3-none-any.whl"
    with zipfile.ZipFile(wheel, "w") as archive:
        archive.writestr("avibe_os-9.9.9.dist-info/METADATA", "Name: avibe-os\nVersion: 9.9.9\n")
        archive.writestr("vibe/dependency_constraints.txt", "anyio==4.16.0\n")
    log = tmp_path / "commands.jsonl"
    source = (ROOT / "install.ps1").read_text(encoding="utf-8").split("\n# Each option means one thing", 1)[0]
    harness = r'''
# Windows may replace PROCESSOR_ARCHITECTURE when starting a differently
# architected PowerShell process. Set the simulated hardware inside that
# process, and stub CIM below, so both host architectures run the same cases.
$env:PROCESSOR_ARCHITECTURE = if ($env:TEST_CASE -eq "arm64") { "ARM64" } else { "AMD64" }
$env:PROCESSOR_ARCHITEW6432 = ""
$originalNative = ${function:Invoke-NativeCommand}
function Get-CimInstance { throw "No host hardware access in this test" }
function Get-UvPythonInstallMirror {
    if ($env:TEST_CASE -eq "python-cdn-retry") { return $ASTRAL_PYTHON_INSTALL_MIRROR }
    return $null
}
function Invoke-NativeCommand {
    param([string]$FilePath, [string[]]$Arguments, [switch]$Heartbeat)
    $record = @{ file = $FilePath; arguments = @($Arguments); mirror = $env:UV_PYTHON_INSTALL_MIRROR; cwd = $PWD.Path }
    if ($FilePath -eq "uv" -and $Arguments[0] -eq "tool") {
        $constraintAt = [array]::IndexOf($Arguments, "--constraints")
        if ($constraintAt -ge 0) {
            $record.constraints = [System.IO.File]::ReadAllText($Arguments[$constraintAt + 1])
        }
    }
    Add-Content -LiteralPath $env:TEST_LOG -Value ($record | ConvertTo-Json -Compress -Depth 5)
    if ($FilePath -eq "uv" -and $Arguments[0] -eq "run") {
        if ($env:TEST_CASE -in @("download", "python-cdn-retry")) {
            return @{ Success = $false; ExitCode = 1; Output = "https://secret-user:secret-password@unreachable.example" }
        }
        $helper = [array]::IndexOf($Arguments, "python") + 1
        return & $originalNative -FilePath $env:TEST_PYTHON -Arguments $Arguments[$helper..($Arguments.Length - 1)]
    }
    if ($FilePath -eq "uv" -and $Arguments[0] -eq "tool") {
        # The locked version cannot be downloaded. Staging exists, but the
        # real owner must discard it before any activation call can happen.
        return @{ Success = $false; ExitCode = 1; Output = "https://secret-user:secret-password@unreachable.example" }
    }
    if ($Arguments[0] -eq "__activate-install" -and $Arguments[1] -eq "--protocol-version") {
        return @{ Success = $false; ExitCode = 1; Stdout = ""; Output = "legacy launcher" }
    }
    throw "Unexpected command reached after failure"
}
Install-Vibe
'''
    script = tmp_path / "installer-test.ps1"
    script.write_text(source + harness, encoding="utf-8-sig")
    environment = {
        name: value for name, value in os.environ.items()
        if name.upper() not in {"PSMODULEPATH", "AVIBE_INSTALL_PACKAGE_SPEC", "VIBE_INSTALL_PACKAGE_SPEC",
                                "UV_PYTHON_INSTALL_MIRROR", "UV_PYTHON_DOWNLOADS_JSON_URL"}
    }
    environment.update({
        "HOME": str(home), "USERPROFILE": str(home), "APPDATA": str(home / "appdata"),
        "AVIBE_HOME": str(runtime), "UV_TOOL_BIN_DIR": str(stable),
        "UV_TOOL_DIR": str(tmp_path / "original-tools"),
        "TEST_CASE": case, "TEST_LOG": str(log), "TEST_PYTHON": sys.executable,
        "HTTPS_PROXY": "http://secret-user:secret-password@127.0.0.1:7890",
        "UV_DEFAULT_INDEX": "https://secret-user:secret-password@trusted.example/simple",
        "DOTNET_CLI_HOME": str(home),
    })
    if case not in {"download", "python-cdn-retry"}:
        environment["AVIBE_INSTALL_PACKAGE_SPEC"] = (
            "git+https://github.com/example/explicit-development.git" if case == "custom-source" else wheel.name
        )
    result = subprocess.run(
        [shell, "-NoLogo", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", str(script)],
        env=environment, cwd=tmp_path, capture_output=True, text=True, timeout=90,
    )
    output = result.stdout + result.stderr
    assert result.returncode == 1, output
    assert launcher.read_bytes() == b"previous launcher - must remain byte-identical"
    assert marker.read_text() == "previous generation"
    assert not list((runtime / "runtime" / "install-generations").glob("*"))
    assert 'secret-user' not in output and 'secret-password' not in output
    assert '$env:HTTPS_PROXY="http://127.0.0.1:7890"' in output
    assert '$env:UV_DEFAULT_INDEX="https://your-trusted-index.example/simple"' in output
    assert "before rerunning" in output and "actual proxy or trusted" in output
    commands = [json.loads(line.lstrip("\ufeff")) for line in log.read_text(encoding="utf-8-sig").splitlines()]
    preparation = [item for item in commands if item["arguments"][0] == "run"]
    installs = [item for item in commands if item["arguments"][:2] == ["tool", "install"]]
    assert len(preparation) == (2 if case == "python-cdn-retry" else 1)
    for item in preparation:
        assert item["arguments"][1] == "--no-project"
        assert "--no-config" not in item["arguments"]
        assert item["arguments"][item["arguments"].index("python") + 1] == "-I"
        assert Path(item["cwd"]) == Path(item["arguments"][-1])
        # All helper/snapshot output is temporary and removed even on failure.
        assert not Path(item["arguments"][-1]).exists()
    if case in {"download", "python-cdn-retry"}:
        assert not installs
        assert all(item["arguments"][-2] == "avibe-os" for item in preparation)
    else:
        assert len(installs) == 1
        assert Path(installs[0]["cwd"]).resolve() == tmp_path.resolve()
        if case == "custom-source":
            assert "--constraints" not in installs[0]["arguments"]
            assert "git+https://github.com/example/explicit-development.git" in installs[0]["arguments"]
        else:
            assert installs[0]["constraints"].splitlines() == ["anyio==4.16.0"]
            assert str(wheel) in installs[0]["arguments"]
    if case == "arm64":
        assert "cpython-3.12-windows-x86_64-none" in preparation[0]["arguments"]
        assert "cpython-3.12-windows-x86_64-none" in installs[0]["arguments"]
    if case == "python-cdn-retry":
        assert preparation[0]["mirror"] == "https://releases.astral.sh/github/python-build-standalone/releases/download"
        assert not preparation[1]["mirror"]
    assert not any(item["arguments"][0] in {"stop", "restart", "start"} for item in commands)
    assert not any("--candidate" in item["arguments"] for item in commands)


@pytest.mark.parametrize("shell", SHELLS)
def test_powershell_heartbeat_slow_notice_redacts_password_and_stops_on_ctrlc(tmp_path, shell):
    """Verify Windows heartbeat, single 5-min notice, password hiding, $LASTEXITCODE, and Ctrl+C."""
    import time

    if shell is None or os.name != "nt":
        pytest.skip("Windows PowerShell is required for Windows heartbeat coverage")

    source = (ROOT / "install.ps1").read_text(encoding="utf-8").split("\n# Each option means one thing", 1)[0]
    assert "$interval = 30" in source and "$slowAfter = 300" in source
    fast_source = source.replace("$interval = 30", "$interval = 1", 1).replace("$slowAfter = 300", "$slowAfter = 2", 1)
    stub_py = tmp_path / "slow_uv_stub.py"
    stub_py.write_text(
        "import os, sys, time\n"
        "from pathlib import Path\n"
        "if os.environ.get('TEST_PID_FILE'):\n"
        "    Path(os.environ['TEST_PID_FILE']).write_text(str(os.getpid()), encoding='utf-8')\n"
        "sys.stdout.write('https://secret-user:secret-password@proxy.example\\n'); sys.stdout.flush()\n"
        "sys.stderr.write('https://secret-user:secret-password@index.example\\n'); sys.stderr.flush()\n"
        "time.sleep(float(sys.argv[1]))\n"
        "sys.exit(int(sys.argv[2]))\n",
        encoding="utf-8",
    )

    # Part 1: elapsed formatting, continuous timer + one-time 5-min notice across two
    # -Heartbeat calls (prepare + install / retry), $LASTEXITCODE propagation, and
    # zero secret stdout/stderr leakage on both success and failure.
    script = tmp_path / "heartbeat-test.ps1"
    script.write_text(
        fast_source + r'''
Write-Host ("FMT=" + (Format-InstallElapsed 30) + "|" + (Format-InstallElapsed 60) + "|" + (Format-InstallElapsed 90))
$script:InstallHeartbeatSw = [System.Diagnostics.Stopwatch]::StartNew()
$script:InstallHeartbeatNextTick = $null
$script:SlowNoticeShown = $false
$r = Invoke-NativeCommand -FilePath $env:TEST_PYTHON -Arguments @($env:TEST_STUB, "2.6", "0") -Heartbeat
if (-not $r.Success -or $LASTEXITCODE -ne 0 -or $r.Output -or $r.Stdout -or $r.Stderr) { throw "unexpected heartbeat success result: LASTEXITCODE=$LASTEXITCODE" }
$f = Invoke-NativeCommand -FilePath $env:TEST_PYTHON -Arguments @($env:TEST_STUB, "2.2", "1") -Heartbeat
if ($f.Success -or $f.ExitCode -ne 1 -or $LASTEXITCODE -ne 1 -or $f.Output -or $f.Stdout -or $f.Stderr) { throw "unexpected heartbeat failure result: LASTEXITCODE=$LASTEXITCODE" }
Write-Host ("LASTEXITCODE_AFTER_FAIL=" + $LASTEXITCODE)
''',
        encoding="utf-8-sig",
    )
    env = {k: v for k, v in os.environ.items() if k.upper() != "PSMODULEPATH"}
    env.update({
        "TEST_PYTHON": sys.executable,
        "TEST_STUB": str(stub_py),
    })
    res = subprocess.run(
        [shell, "-NoLogo", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", str(script)],
        env=env, cwd=tmp_path, capture_output=True, text=True, timeout=120,
    )
    out = res.stdout + res.stderr
    assert res.returncode == 0, out
    assert "FMT=30 s|1 min|1 min 30 s" in out
    assert "Still installing... (" in out
    slow_msg = (
        "This is taking longer than usual. If your network is slow or blocked, "
        "you can keep waiting, or press Ctrl+C and run the installer again."
    )
    assert out.count(slow_msg) == 1
    assert '$env:HTTPS_PROXY="http://127.0.0.1:7890"' in out
    assert '$env:UV_DEFAULT_INDEX="https://your-trusted-index.example/simple"' in out
    assert "LASTEXITCODE_AFTER_FAIL=1" in out
    assert "secret-user" not in out and "secret-password" not in out
    assert "Downloading and installing Avibe. This can take a few minutes." in source
    assert "Finishing the installation..." in source
    print(f"\n[{Path(shell).name}] heartbeat output (password hidden=True):\n{out.strip()}")

    # Part 2: real CTRL_C_EVENT stops the heartbeat immediately, kills stand-in process,
    # and emits zero later lines.
    ctrlc_source = source.replace("$interval = 30", "$interval = 1", 1).replace("$slowAfter = 300", "$slowAfter = 60", 1)
    ctrlc_ps1 = tmp_path / "heartbeat-ctrlc.ps1"
    ctrlc_ps1.write_text(
        ctrlc_source + '\n$null = Invoke-NativeCommand -FilePath $env:TEST_PYTHON -Arguments @($env:TEST_STUB, "45", "0") -Heartbeat\n',
        encoding="utf-8-sig",
    )
    driver = tmp_path / "win_ctrlc.py"
    driver.write_text(
        "import ctypes, json, subprocess, sys, time\n"
        "from pathlib import Path\n"
        "spec = json.loads(Path(sys.argv[1]).read_text(encoding='utf-8'))\n"
        "k32 = ctypes.windll.kernel32\n"
        "k32.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_bool, ctypes.c_uint32]\n"
        "k32.OpenProcess.restype = ctypes.c_void_p\n"
        "k32.WaitForSingleObject.argtypes = [ctypes.c_void_p, ctypes.c_uint32]\n"
        "k32.WaitForSingleObject.restype = ctypes.c_uint32\n"
        "k32.GetExitCodeProcess.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint32)]\n"
        "k32.GetExitCodeProcess.restype = ctypes.c_bool\n"
        "k32.CloseHandle.argtypes = [ctypes.c_void_p]\n"
        "out = Path(spec['out'])\n"
        "pid_file = Path(spec['pid_file'])\n"
        "with out.open('wb') as fh:\n"
        "    p = subprocess.Popen(spec['cmd'], env=spec['env'], stdin=subprocess.DEVNULL, stdout=fh, stderr=subprocess.STDOUT)\n"
        "    ht = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_uint)\n"
        "    ref = ht(lambda t: t == 0)\n"
        "    k32.SetConsoleCtrlHandler(ref, True)\n"
        "    t0 = time.monotonic()\n"
        "    pid_deadline = t0 + 90.0\n"
        "    stub_pid = None\n"
        "    while time.monotonic() < pid_deadline and p.poll() is None:\n"
        "        if pid_file.exists():\n"
        "            txt = pid_file.read_text(encoding='utf-8').strip()\n"
        "            if txt.isdigit():\n"
        "                stub_pid = int(txt)\n"
        "                break\n"
        "        time.sleep(0.1)\n"
        "    if stub_pid is None and pid_file.exists():\n"
        "        txt = pid_file.read_text(encoding='utf-8').strip()\n"
        "        if txt.isdigit(): stub_pid = int(txt)\n"
        "    pid_wait_sec = round(time.monotonic() - t0, 3)\n"
        "    still_running_after_pid = (p.poll() is None)\n"
        "    t1 = time.monotonic()\n"
        "    line_deadline = t1 + 20.0\n"
        "    seen = False\n"
        "    while stub_pid is not None and time.monotonic() < line_deadline and p.poll() is None:\n"
        "        if 'Still installing...' in out.read_text(encoding='utf-8', errors='replace'):\n"
        "            seen = True\n"
        "            break\n"
        "        time.sleep(0.1)\n"
        "    line_wait_sec = round(time.monotonic() - t1, 3)\n"
        "    ps_exit_before_ctrlc = p.poll()\n"
        "    still_running_before_ctrlc = (ps_exit_before_ctrlc is None)\n"
        "    t2 = time.monotonic()\n"
        "    ok = bool(k32.GenerateConsoleCtrlEvent(0, 0)) if seen and still_running_before_ctrlc else False\n"
        "    killed = False\n"
        "    if ok:\n"
        "        try: p.wait(timeout=15)\n"
        "        except subprocess.TimeoutExpired:\n"
        "            killed = True\n"
        "            p.kill()\n"
        "            p.wait(timeout=5)\n"
        "    elif p.poll() is None:\n"
        "        killed = True\n"
        "        p.kill()\n"
        "        p.wait(timeout=5)\n"
        "    ctrlc_wait_sec = round(time.monotonic() - t2, 3)\n"
        "    ps_returncode = p.returncode\n"
        "    k32.SetConsoleCtrlHandler(ref, False)\n"
        "stub_alive = None\n"
        "if stub_pid:\n"
        "    h = k32.OpenProcess(0x00101000, False, stub_pid)\n"
        "    if not h:\n"
        "        stub_alive = False\n"
        "    else:\n"
        "        k32.WaitForSingleObject(h, 5000)\n"
        "        code = ctypes.c_uint32(0)\n"
        "        k32.GetExitCodeProcess(h, ctypes.byref(code))\n"
        "        k32.CloseHandle(h)\n"
        "        stub_alive = (code.value == 259)\n"
        "Path(spec['res']).write_text(json.dumps({\n"
        "    'seen': seen,\n"
        "    'ok': ok,\n"
        "    'stub_pid': stub_pid,\n"
        "    'stub_alive': stub_alive,\n"
        "    'pid_wait_sec': pid_wait_sec,\n"
        "    'line_wait_sec': line_wait_sec,\n"
        "    'ctrlc_wait_sec': ctrlc_wait_sec,\n"
        "    'still_running_after_pid': still_running_after_pid,\n"
        "    'still_running_before_ctrlc': still_running_before_ctrlc,\n"
        "    'ps_exit_before_ctrlc': ps_exit_before_ctrlc,\n"
        "    'ps_returncode': ps_returncode,\n"
        "    'killed': killed,\n"
        "}), encoding='utf-8')\n",
        encoding="utf-8",
    )
    ctrlc_out = tmp_path / "ctrlc.out"
    ctrlc_res = tmp_path / "ctrlc.res.json"
    ctrlc_spec = tmp_path / "ctrlc.spec.json"
    stub_pid_file = tmp_path / "stub.pid"
    ctrlc_env = dict(env)
    ctrlc_env["TEST_PID_FILE"] = str(stub_pid_file)
    ctrlc_spec.write_text(
        json.dumps({
            "cmd": [shell, "-NoLogo", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", str(ctrlc_ps1)],
            "env": ctrlc_env,
            "out": str(ctrlc_out),
            "res": str(ctrlc_res),
            "pid_file": str(stub_pid_file),
        }),
        encoding="utf-8",
    )
    subprocess.run(
        [sys.executable, "-I", str(driver), str(ctrlc_spec)],
        creationflags=subprocess.CREATE_NEW_CONSOLE,
        timeout=150,
        check=True,
    )
    info = json.loads(ctrlc_res.read_text(encoding="utf-8"))
    ctrlc_text = ctrlc_out.read_text(encoding="utf-8", errors="replace") if ctrlc_out.exists() else ""
    assert (
        info["seen"]
        and info["ok"]
        and info["stub_pid"]
        and info["stub_alive"] is False
        and not info["killed"]
    ), f"{info}\n--- captured output ---\n{ctrlc_text!r}"
    count_at_exit = ctrlc_text.count("Still installing...")
    time.sleep(2.4)
    count_later = ctrlc_out.read_text(encoding="utf-8", errors="replace").count("Still installing...")
    assert count_later == count_at_exit, ctrlc_out.read_text(encoding="utf-8", errors="replace")
    print(
        f"[{Path(shell).name}] ctrlc ended cleanly: stub_pid={info['stub_pid']} "
        f"stub_alive={info['stub_alive']} pid_wait={info['pid_wait_sec']}s "
        f"line_wait={info['line_wait_sec']}s ctrlc_wait={info['ctrlc_wait_sec']}s "
        f"ps_rc={info['ps_returncode']} lines_at_exit={count_at_exit} lines_later={count_later}\n"
        f"{ctrlc_text.strip()}"
    )


@pytest.fixture(scope="module")
def _windows_generation_fixture(tmp_path_factory):
    if os.name != "nt":
        pytest.skip("Windows PowerShell is required")
    # Skipped in the dependency-free --no-project CI job; runs in the full Windows test job.
    try:
        import vibe.runtime  # noqa: F401
    except ImportError:
        pytest.skip("vibe.runtime dependencies are required to exercise real verified_service_running")

    import site

    gen_root = tmp_path_factory.mktemp("win-gen") / "gen-test"
    gen_bin = gen_root / "bin"
    gen_venv = gen_root / "uv" / "tools" / "avibe-os"
    gen_bin.mkdir(parents=True)
    subprocess.run(
        [sys.executable, "-m", "venv", "--without-pip", "--system-site-packages", str(gen_venv)],
        check=True,
    )
    site_packages = gen_venv / "Lib" / "site-packages"
    (site_packages / "_avibe_test_desktop_hook.py").write_text(
        "import os\n"
        "if os.environ.get('VIBE_TEST_DESKTOP_REFUSE') == '1':\n"
        "    import vibe.restart_supervisor as _rs\n"
        "    def _refuse(launcher=None):\n"
        "        log = os.environ.get('TEST_DESKTOP_PLAN_LOG')\n"
        "        if log:\n"
        "            with open(log, 'a', encoding='utf-8') as fh:\n"
        "                fh.write(str(launcher) + '\\n')\n"
        "        return None, 'desktop refused'\n"
        "    _rs.desktop_restart_plan = _refuse\n",
        encoding="utf-8",
    )
    pth_lines = [str(ROOT), *site.getsitepackages(), "import _avibe_test_desktop_hook"]
    (site_packages / "avibe_repo.pth").write_text("\n".join(pth_lines) + "\n", encoding="utf-8")

    gen_python = gen_venv / "Scripts" / "python.exe"
    # Prove the staged venv's python.exe -I -B can actually import both interfaces
    # so negative cases below can never pass by accidental import failure.
    probe = subprocess.run(
        [
            str(gen_python),
            "-I",
            "-B",
            "-c",
            (
                "from vibe.runtime import verified_service_running; "
                "from vibe.restart_supervisor import desktop_restart_plan; "
                "assert callable(verified_service_running) and callable(desktop_restart_plan)"
            ),
        ],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert probe.returncode == 0, probe.stdout + probe.stderr

    candidate = gen_bin / "vibe.exe"
    candidate.write_bytes(b"candidate launcher bytes")
    return candidate


@pytest.mark.parametrize("shell", SHELLS)
@pytest.mark.parametrize(
    "case",
    [
        "running",
        "running-old-path",
        "running-custom-home",
        "fresh",
        "stale-lock",
        "starting-phase",
        "other-home",
        "switched-launcher",
        "desktop-refused",
    ],
)
def test_powershell_running_service_restart_prompt(tmp_path, shell, case, _windows_generation_fixture):
    if shell is None or os.name != "nt":
        pytest.skip("Windows PowerShell is required")
    import msvcrt

    home = tmp_path / "home"
    home.mkdir()
    custom = case == "running-custom-home"
    runtime_home = home / ("chosen ' $x" if custom else ".avibe")
    runtime_home.mkdir()
    other_home = tmp_path / "other-home"
    other_home.mkdir()
    desktop_plan_log = tmp_path / "desktop-plan.log"

    candidate = _windows_generation_fixture
    stable_bin = home / ("tools ' $x" if custom else ".local") / "bin"
    stable_bin.mkdir(parents=True)
    stable_launcher = stable_bin / "vibe.exe"
    if case == "switched-launcher":
        stable_launcher.write_bytes(b"unrelated launcher bytes")
    else:
        stable_launcher.write_bytes(b"candidate launcher bytes")

    running_cases = {"running", "running-old-path", "running-custom-home"}
    original_bin = stable_bin
    if case == "running-old-path":
        original_bin = home / "old"
        original_bin.mkdir()
        (original_bin / "vibe.exe").write_bytes(b"old launcher")
    lock_fh = None
    locked = False
    try:
        if case in running_cases | {"starting-phase", "other-home", "switched-launcher", "desktop-refused"}:
            (runtime_home / "runtime").mkdir(parents=True, exist_ok=True)
            phase = "starting" if case == "starting-phase" else "running"
            lock_fh = (runtime_home / "runtime" / "service.lock").open("a+", encoding="utf-8")
            lock_fh.seek(0)
            lock_fh.truncate()
            lock_fh.write(json.dumps({"pid": os.getpid(), "phase": phase}))
            lock_fh.flush()
            os.lseek(lock_fh.fileno(), 1 << 30, os.SEEK_SET)
            msvcrt.locking(lock_fh.fileno(), msvcrt.LK_NBLCK, 1)
            locked = True
        elif case == "stale-lock":
            (runtime_home / "runtime").mkdir(parents=True, exist_ok=True)
            (runtime_home / "runtime" / "service.lock").write_text(
                json.dumps({"pid": 999999, "phase": "running"}),
                encoding="utf-8",
            )

        source = (ROOT / "install.ps1").read_text(encoding="utf-8").split("\n# Each option means one thing", 1)[0]
        script = tmp_path / "restart-prompt-test.ps1"
        script.write_text(
            source + r'''
$script:ActivatedCandidate = $env:TEST_CANDIDATE
$script:ActivatedLauncher = $env:TEST_LAUNCHER
# Installation changes this process's PATH, not the caller's.
$env:Path = (Split-Path -Parent $script:ActivatedLauncher) + ";" + $env:Path
Write-NextSteps
exit 0
''',
            encoding="utf-8-sig",
        )

        env = {k: v for k, v in os.environ.items() if k.upper() != "PSMODULEPATH"}
        env.update(
            USERPROFILE=str(home),
            HOME=str(home),
            TEST_CANDIDATE=str(candidate),
            TEST_LAUNCHER=str(stable_launcher),
            TEST_DESKTOP_PLAN_LOG=str(desktop_plan_log),
            PYTHONPATH=str(tmp_path / "ignored-pythonpath"),
            VIRTUAL_ENV=r"C:\should\be\cleared",
        )
        env["PATH"] = str(original_bin) + os.pathsep + env.get("PATH", "")
        env.pop("AVIBE_DESKTOP_MANAGED_RUNTIME", None)
        env.pop("PYTHONHOME", None)
        env.pop("VIBE_TEST_DESKTOP_REFUSE", None)
        if case == "desktop-refused":
            env["VIBE_TEST_DESKTOP_REFUSE"] = "1"
        if custom:
            env["AVIBE_HOME"] = str(runtime_home.relative_to(tmp_path))
        elif case == "other-home":
            env["AVIBE_HOME"] = str(other_home)
        else:
            env.pop("AVIBE_HOME", None)

        result = subprocess.run(
            [shell, "-NoLogo", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", str(script)],
            env=env,
            cwd=tmp_path,
            capture_output=True,
            text=True,
            timeout=90,
        )
    finally:
        if lock_fh is not None:
            if locked:
                os.lseek(lock_fh.fileno(), 1 << 30, os.SEEK_SET)
                msvcrt.locking(lock_fh.fileno(), msvcrt.LK_UNLCK, 1)
            lock_fh.close()

    combined = result.stdout + result.stderr
    assert result.returncode == 0, combined
    # PowerShell 5.1 wraps long Write-Warning lines at console width; normalize whitespace.
    normalized = " ".join(combined.split())
    command = "'vibe restart'"
    if case == "running-old-path" or custom:
        launcher = str(stable_launcher).replace("'", "''")
        command = f"& '{launcher}' restart"
        if custom:
            chosen_home = str(runtime_home).replace("'", "''")
            command = f"$env:AVIBE_HOME = '{chosen_home}'; {command}"
    notice = (
        f"Avibe is still running. Run {command} to switch to the newly installed version. "
        "This restarts Avibe once and briefly interrupts your tasks."
    )
    if case in running_cases:
        assert normalized.count(notice) == 1, combined
        assert "Run 'vibe' to start the setup wizard" not in normalized, combined
        assert "Configure your Slack app tokens" not in normalized, combined
        assert "Quick commands:" in normalized, combined
    else:
        assert "Avibe is still running." not in normalized, combined
        assert "vibe restart" not in normalized, combined
        assert "Run 'vibe' to start the setup wizard" in normalized, combined
        assert "Configure your Slack app tokens" in normalized, combined
        if case == "desktop-refused":
            assert desktop_plan_log.read_text(encoding="utf-8").splitlines() == [str(stable_launcher)]
        if case == "fresh":
            assert not (runtime_home / "runtime" / "service.lock").exists()
        if case == "other-home":
            assert not (other_home / "runtime" / "service.lock").exists()
