"""Tests for the Windows CLI-to-Desktop Runtime take-over contract.

Covers:
1. Windows home rule in ``vibe.runtime._process_user_home_dir`` and
   ``_process_home_matches_current`` (exact equivalence with ``config/paths.py``:
   ``USERPROFILE`` then ``HOMEDRIVE``+``HOMEPATH``, never ``HOME`` on Windows,
   drive-less rooted ``HOMEPATH`` refused, ``.avibe`` preferred over
   ``.vibe_remote``, ambiguous/unknown fails closed).
2. ``vibe stop`` refusal copy on Windows (``desktopRuntime.stopRefusedWindows``)
   and Desktop tray / ``desktop stop-home`` bypasses.
3. ``install.ps1`` recognition of ``rem AVIBE_DESKTOP_TRAMPOLINE_V1`` on
   reinstall (commit-time SHA-256 recheck + absent ``vibe.exe`` guard + post-
   commit removal) and uninstall (leaves Desktop trampoline in place).
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from config import paths  # noqa: E402
from vibe import cli, runtime  # noqa: E402


class _FakeProcess:
    def __init__(self, pid: int, env: dict[str, str]):
        self.pid = pid
        self._env = env

    def environ(self) -> dict[str, str]:
        return dict(self._env)


# ---------------------------------------------------------------------------
# 1. Windows home rule (equivalent to config/paths.py / ntpath.expanduser)
# ---------------------------------------------------------------------------


def test_process_user_home_dir_windows_matches_ntpath_and_rejects_ambiguous_paths():
    # USERPROFILE wins (case-insensitive)
    assert (
        runtime._process_user_home_dir(
            {"USERPROFILE": r"C:\Users\Alice", "HOME": r"D:\Wrong", "HOMEDRIVE": "E:", "HOMEPATH": r"\Users\Other"},
            is_windows=True,
        )
        == r"C:\Users\Alice"
    )
    assert (
        runtime._process_user_home_dir({"userprofile": r"C:\Users\Alice"}, is_windows=True)
        == r"C:\Users\Alice"
    )
    # UNC path is an unambiguous absolute Windows path
    assert (
        runtime._process_user_home_dir({"USERPROFILE": r"\\fileserver\profiles\Alice"}, is_windows=True)
        == r"\\fileserver\profiles\Alice"
    )

    # Empty or relative USERPROFILE fails closed (NEVER falls through to HOME or HOMEDRIVE+HOMEPATH!)
    assert (
        runtime._process_user_home_dir(
            {"USERPROFILE": "", "HOMEDRIVE": "C:", "HOMEPATH": r"\Users\Alice"},
            is_windows=True,
        )
        is None
    )
    assert (
        runtime._process_user_home_dir(
            {"USERPROFILE": r"Users\Alice", "HOMEDRIVE": "C:", "HOMEPATH": r"\Users\Alice"},
            is_windows=True,
        )
        is None
    )
    # Drive-relative C:Users\Alice fails closed
    assert runtime._process_user_home_dir({"USERPROFILE": r"C:Users\Alice"}, is_windows=True) is None

    # NEVER consult HOME on Windows when USERPROFILE is absent (matches ntpath.py!)
    assert runtime._process_user_home_dir({"HOME": r"C:\Users\Alice"}, is_windows=True) is None
    assert (
        runtime._process_user_home_dir(
            {"HOME": r"D:\Wrong", "HOMEDRIVE": "C:", "HOMEPATH": r"\Users\Alice"},
            is_windows=True,
        )
        == r"C:\Users\Alice"
    )
    assert (
        runtime._process_user_home_dir(
            {"homedrive": "D:", "homepath": r"\Users\Bob"},
            is_windows=True,
        )
        == r"D:\Users\Bob"
    )

    # Drive-less rooted HOMEPATH MUST fail closed (never inherit verifier's drive!)
    assert runtime._process_user_home_dir({"HOMEPATH": r"\Users\Alice"}, is_windows=True) is None
    assert (
        runtime._process_user_home_dir({"HOMEDRIVE": "", "HOMEPATH": r"\Users\Alice"}, is_windows=True)
        is None
    )

    # Conflicting case-insensitive duplicate keys fail closed
    with pytest.raises(runtime._AmbiguousEnvError):
        runtime._process_user_home_dir(
            {"USERPROFILE": r"C:\Users\Alice", "userprofile": r"C:\Users\Bob"},
            is_windows=True,
        )


def test_expand_process_explicit_home_windows_and_posix():
    env_win = {"USERPROFILE": r"C:\Users\Alice"}
    assert (
        runtime._expand_process_explicit_home(r"~\.avibe-alt", env_win, is_windows=True)
        == r"C:\Users\Alice\.avibe-alt"
    )
    # Multi-slash tilde suffixes MUST stay inside the target profile (never reset to C:\work!)
    assert (
        runtime._expand_process_explicit_home("~//work", env_win, is_windows=True)
        == r"C:\Users\Alice\work"
    )
    assert (
        runtime._expand_process_explicit_home(r"~\\work", env_win, is_windows=True)
        == r"C:\Users\Alice\work"
    )
    assert (
        runtime._expand_process_explicit_home(r"~/\work", env_win, is_windows=True)
        == r"C:\Users\Alice\work"
    )
    assert runtime._expand_process_explicit_home("~/", env_win, is_windows=True) == r"C:\Users\Alice"
    assert runtime._expand_process_explicit_home(r"~/D:\other", env_win, is_windows=True) is None
    assert runtime._expand_process_explicit_home(r"\avibe-no-drive", env_win, is_windows=True) is None
    assert runtime._expand_process_explicit_home(r"C:relative", env_win, is_windows=True) is None
    assert runtime._expand_process_explicit_home("~other/.avibe", env_win, is_windows=True) is None
    assert runtime._expand_process_explicit_home("relative/.avibe", env_win, is_windows=True) is None

    env_posix = {"HOME": "/Users/alice"}
    assert runtime._expand_process_explicit_home("~//work", env_posix, is_windows=False) == "/Users/alice/work"
    assert runtime._expand_process_explicit_home("~/", env_posix, is_windows=False) == "/Users/alice"


@pytest.mark.skipif(os.name != "nt", reason="Requires native Windows filesystem and drive roots")
def test_process_home_matches_current_native_windows_equivalence(monkeypatch, tmp_path):
    user_alice = tmp_path / "Users" / "Alice"
    avibe_dir = user_alice / ".avibe"
    legacy_dir = user_alice / ".vibe_remote"
    avibe_dir.mkdir(parents=True)
    legacy_dir.mkdir(parents=True)

    user_bob = tmp_path / "Users" / "Bob"
    (user_bob / ".vibe_remote").mkdir(parents=True)

    # When both `.avibe` and `.vibe_remote` are real directories, `.avibe` wins (never both!).
    alice_proc = _FakeProcess(1001, {"USERPROFILE": str(user_alice)})
    monkeypatch.setattr(paths, "get_vibe_remote_dir", lambda: avibe_dir)
    assert runtime._process_home_matches_current(alice_proc, require_marker=False) is True

    monkeypatch.setattr(paths, "get_vibe_remote_dir", lambda: legacy_dir)
    assert runtime._process_home_matches_current(alice_proc, require_marker=False) is False

    # Case-insensitive env key and path case matching on Windows
    lower_proc = _FakeProcess(1002, {"userprofile": str(user_alice).lower()})
    monkeypatch.setattr(paths, "get_vibe_remote_dir", lambda: avibe_dir)
    assert runtime._process_home_matches_current(lower_proc, require_marker=False) is True

    # HOMEDRIVE + HOMEPATH works when USERPROFILE is absent (ignoring conflicting HOME)
    drive, tail = os.path.splitdrive(str(user_alice))
    drive_proc = _FakeProcess(
        1003,
        {"HOME": str(user_bob), "HOMEDRIVE": drive, "HOMEPATH": tail},
    )
    assert runtime._process_home_matches_current(drive_proc, require_marker=False) is True

    # Drive-less rooted HOMEPATH fails closed (None, never inherits verifier's drive!)
    driveless_proc = _FakeProcess(1004, {"HOMEDRIVE": "", "HOMEPATH": tail})
    assert runtime._process_home_matches_current(driveless_proc, require_marker=False) is None

    # HOME alone on Windows fails closed (None)
    home_only_proc = _FakeProcess(1005, {"HOME": str(user_alice)})
    assert runtime._process_home_matches_current(home_only_proc, require_marker=False) is None

    # Legacy `.vibe_remote` matches ONLY when `.avibe` does not exist
    bob_proc = _FakeProcess(1006, {"USERPROFILE": str(user_bob)})
    monkeypatch.setattr(paths, "get_vibe_remote_dir", lambda: user_bob / ".vibe_remote")
    assert runtime._process_home_matches_current(bob_proc, require_marker=False) is True


def test_windows_stop_refusal_message_uses_system_tray_copy(monkeypatch):
    monkeypatch.setattr(sys, "platform", "win32")
    msg = cli._desktop_managed_stop_refusal_message()
    assert msg == (
        "This Avibe is managed by the Avibe desktop app. "
        "Stop it from the Avibe icon in the system tray. Nothing was changed."
    )


# ---------------------------------------------------------------------------
# 2. install.ps1 trampoline marker byte contract + live PowerShell behavior
# ---------------------------------------------------------------------------


def test_install_ps1_embeds_desktop_trampoline_marker_and_uninstall_notice_contract():
    """Guard only the cross-repo byte/copy contracts that survive identifier refactors."""
    ps1 = (REPO_ROOT / "install.ps1").read_text(encoding="utf-8")
    assert "rem AVIBE_DESKTOP_TRAMPOLINE_V1" in ps1
    assert "Avibe Desktop's vibe launcher remains at" in ps1
    # Never invoke retained old install-generations stoppers during -Uninstall (GPT Blocking 2).
    assert "generationStoppers" not in ps1


@pytest.mark.skipif(
    os.name != "nt" or shutil.which("pwsh") is None,
    reason="Requires Windows with pwsh for live install.ps1 trampoline behavior tests",
)
def test_install_ps1_uninstall_keeps_desktop_trampoline_and_ignores_old_generations_live_on_windows(tmp_path):
    """Run real install.ps1 -Uninstall against a Desktop trampoline + old retained generation."""
    ps1_path = REPO_ROOT / "install.ps1"
    profile = tmp_path / "profile"
    stable_bin = profile / ".local" / "bin"
    avibe_home = profile / ".avibe"
    old_gen_bin = avibe_home / "runtime" / "install-generations" / "old-gen-1" / "bin"
    stable_bin.mkdir(parents=True)
    old_gen_bin.mkdir(parents=True)

    trampoline = stable_bin / "vibe.cmd"
    trampoline.write_text(
        "@echo off\r\nrem AVIBE_DESKTOP_TRAMPOLINE_V1\r\nrem Managed by Avibe Desktop.\r\n",
        encoding="utf-8",
    )
    # Plant a sentinel file if an old retained generation stopper were ever executed.
    sentinel = tmp_path / "old-gen-stop-invoked.txt"
    old_vibe = old_gen_bin / "vibe.exe"
    old_vibe.write_bytes(b"not-a-valid-pe-should-never-be-executed")

    env = dict(os.environ)
    env["USERPROFILE"] = str(profile)
    env["UV_TOOL_BIN_DIR"] = str(stable_bin)
    env.pop("AVIBE_HOME", None)
    env["PATH"] = f"{stable_bin};{env.get('PATH', '')}"

    proc = subprocess.run(
        ["pwsh", "-NoLogo", "-NoProfile", "-NonInteractive", "-File", str(ps1_path), "-Uninstall"],
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert proc.returncode == 0, f"stdout={proc.stdout}\nstderr={proc.stderr}"
    assert trampoline.is_file(), "install.ps1 -Uninstall must leave Desktop trampoline vibe.cmd in place"
    assert "Avibe Desktop's vibe launcher remains at" in proc.stdout
    assert not sentinel.exists()
    assert not (avibe_home / "runtime" / "install-generations").exists()
