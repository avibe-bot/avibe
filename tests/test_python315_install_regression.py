"""Safety/marker contracts for the real 3.15 install acceptance driver.

The live CI acceptance owns package resolution. These tests protect host isolation
and keep its independent marker-verification child executable on every platform.
"""
from pathlib import Path
from types import SimpleNamespace
import os
import sys

from scripts import python315_install_regression as acceptance


def test_acceptance_isolates_old_cli_launcher_and_package_manager_state(tmp_path, monkeypatch):
    monkeypatch.setenv("PATH", str(tmp_path / "owner-bin"))
    for key in ("AVIBE_UPGRADE_PACKAGE_SPEC", "VIBE_HOME", "UV_CONSTRAINT", "UV_PYTHON",
                "PIP_CONSTRAINT", "PYTHONPATH", "VIRTUAL_ENV"):
        monkeypatch.setenv(key, "must-not-leak")
    root = tmp_path / "fixture"
    uv = str(tmp_path / "uv-bin" / "uv")
    env = acceptance.isolated_env(root, uv)
    for key in ("AVIBE_UPGRADE_PACKAGE_SPEC", "VIBE_HOME", "UV_CONSTRAINT", "UV_PYTHON",
                "PIP_CONSTRAINT", "PYTHONPATH", "VIRTUAL_ENV"):
        assert key not in env
    assert env["PATH"].split(os.pathsep)[:3] == [str(root / "bin"), str(Path(sys.executable).parent), str(Path(uv).parent)]
    for key in ("HOME", "UV_TOOL_DIR", "UV_TOOL_BIN_DIR", "UV_PYTHON_INSTALL_DIR", "AVIBE_HOME"):
        assert Path(env[key]).is_relative_to(root)
    assert env["UV_PYTHON_DOWNLOADS"] == "never"


def test_windows_acceptance_exposes_base_python_without_sharing_managed_state(tmp_path, monkeypatch):
    from scripts import windows_launcher_upgrade_regression as windows

    root = tmp_path / "fixture"
    base = tmp_path / "installed-python" / "python.exe"
    monkeypatch.setattr(windows.sys, "_base_executable", str(base))
    monkeypatch.setenv("UV_PYTHON_INSTALL_DIR", str(tmp_path / "owner-managed-python"))
    env = windows.windows_env(root, str(tmp_path / "uv-bin" / "uv.exe"))
    assert env["PATH"].split(os.pathsep)[:2] == [str(root / "bin"), str(base.parent)]
    assert env["UV_PYTHON_INSTALL_DIR"] == str(root / "python")
    assert env["UV_PYTHON_DOWNLOADS"] == "never"


def test_windows_legacy_coverage_uses_the_unchanged_module_not_self_replacement(monkeypatch):
    python = Path("old-runtime-python")
    launcher = Path("stable-launcher")
    monkeypatch.setattr(acceptance, "os", SimpleNamespace(name="nt"))
    assert acceptance.legacy_upgrade_command(python, launcher) == [str(python), "-m", "vibe", "upgrade"]
    monkeypatch.setattr(acceptance, "os", SimpleNamespace(name="posix"))
    assert acceptance.legacy_upgrade_command(python, launcher) == [str(launcher), "upgrade"]


def test_constraint_verifier_child_is_valid_python():
    compile(acceptance.VERIFY, "<target-interpreter-verifier>", "exec")


def test_active_interpreter_follows_current_launcher_not_retained_old_tool(tmp_path):
    name = "vibe.exe" if os.name == "nt" else "vibe"
    python_name = "python.exe" if os.name == "nt" else "python"
    stable = tmp_path / "bin" / name
    stable.parent.mkdir()
    stable.write_bytes(b"candidate launcher with candidate interpreter path")
    for directory, payload in (("old", b"old launcher"), ("new", stable.read_bytes())):
        bin_dir = tmp_path / directory / "bin"
        bin_dir.mkdir(parents=True)
        (bin_dir / name).write_bytes(payload)
        (bin_dir / python_name).write_bytes(b"interpreter fixture")
    assert acceptance.active_python(tmp_path) == tmp_path / "new" / "bin" / python_name


def test_deferred_wait_does_not_execute_or_open_the_busy_launcher(tmp_path, monkeypatch):
    stable = acceptance.launcher(tmp_path)
    stable.parent.mkdir()
    marker = stable.parent / f".{stable.name}.avibe-generation"
    generation = tmp_path / "generation"
    generation.mkdir()
    original_read = Path.read_text

    def read_marker(path, *args, **kwargs):
        assert path == marker  # Reading the destination itself can block replace on Windows.
        return original_read(path, *args, **kwargs)

    def publish(_):
        marker.write_text(str(generation), encoding="utf-8")

    def no_execution(*args, **kwargs):
        raise AssertionError("Must not start the destination executable before activation")

    monkeypatch.setattr(Path, "read_text", read_marker)
    monkeypatch.setattr(acceptance.time, "sleep", publish)
    monkeypatch.setattr(acceptance, "run", no_execution)
    acceptance.wait_for_activation(tmp_path)


def test_legacy_bootstrap_constraints_drops_only_excluded_multiline_entries():
    sample = (
        "# Generated header\n"
        "cryptography==51.0.1 ; sys_platform != 'darwin' \\\n"
        "    --hash=sha256:" + "a" * 64 + "\n"
        "curl_cffi==0.17.1 ; platform_python_implementation == 'CPython' \\\n"
        "    --hash=sha256:" + "b" * 64 + " \\\n"
        "    --hash=sha256:" + "c" * 64 + "\n"
        "pycryptodome==4.8.0 \\\n"
        "    --hash=sha256:" + "d" * 64 + "\n"
    )
    filtered = acceptance.legacy_bootstrap_constraints(sample)
    assert "curl_cffi" not in filtered
    assert "b" * 64 not in filtered
    assert "c" * 64 not in filtered
    assert "cryptography==51.0.1" in filtered
    assert "pycryptodome==4.8.0" in filtered
    assert "d" * 64 in filtered
    # Ensure no orphaned --hash line follows a removed header.
    for line in filtered.splitlines():
        if line.lstrip().startswith("--hash="):
            assert ("a" * 64 in line) or ("d" * 64 in line)


def test_legacy_bootstrap_constraints_on_shipped_file_leaves_no_orphaned_hashes():
    shipped = (Path(__file__).resolve().parents[1] / "vibe" / "dependency_constraints.txt").read_text(encoding="utf-8")
    filtered = acceptance.legacy_bootstrap_constraints(shipped)
    assert "curl-cffi==" not in filtered
    assert "pycryptodome==" in filtered
    prev_continues = False
    for line in filtered.splitlines():
        stripped = line.strip()
        if stripped.startswith("--hash="):
            assert prev_continues, f"Orphaned hash line: {line}"
        prev_continues = stripped.endswith("\\")
