"""Regression guard: the autouse isolation fixture must redirect backend
credential homes to per-test tmp dirs.

Without this, auth-setup tests that drive ``apply_codex_auth`` /
``apply_claude_auth`` (notably the scenarios under
``tests/scenarios/auth_setup/``) rewrite the developer's real
``~/.codex/auth.json`` and ``~/.claude/settings.json``, silently dropping
``OPENAI_API_KEY`` and the ``ANTHROPIC_*`` env block. OpenCode resolves
``~/.local/share/opencode/auth.json`` from ``Path.home()`` in our helper
layer, so it needs the same default isolation even though the current
auth-setup scenarios mock its installer. This violates the AGENTS.md rule
that tests must never mutate live user state.
"""

from __future__ import annotations

import ast
import json
import os
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from tests.conftest import REAL_USER_HOME, _is_default_sqlite_call
from vibe import claude_config, codex_config, opencode_config


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ("api._vault_engine()", True),
        ("cli._open_vault_engine()", True),
        ("config_paths.get_sqlite_state_path()", True),
        ("storage.ensure_sqlite_state()", True),
        ("storage.ensure_sqlite_state(db_path=path)", False),
    ],
)
def test_sqlite_default_state_detector_handles_indirect_calls(source: str, expected: bool) -> None:
    call = next(node for node in ast.walk(ast.parse(source)) if isinstance(node, ast.Call))
    assert _is_default_sqlite_call(call) is expected


def test_backend_credential_homes_are_isolated_from_real_home() -> None:
    codex_home = codex_config.get_codex_home()
    claude_home = claude_config.get_claude_home()
    opencode_auth = opencode_config.get_opencode_auth_path()
    isolated_home = Path(os.environ["HOME"])

    # The autouse fixture must have pinned explicit backend homes where the
    # underlying tool supports them.
    assert os.environ.get("CODEX_HOME")
    assert os.environ.get("CLAUDE_CONFIG_DIR")
    assert os.environ.get("XDG_CONFIG_HOME") == str(isolated_home / ".config")
    assert os.environ.get("XDG_DATA_HOME") == str(isolated_home / ".local" / "share")
    assert os.environ.get("XDG_CACHE_HOME") == str(isolated_home / ".cache")
    assert os.environ.get("XDG_STATE_HOME") == str(isolated_home / ".local" / "state")

    # And the resolved homes must honour them rather than the real ~/.codex
    # / ~/.claude.
    assert codex_home == Path(os.environ["CODEX_HOME"]).expanduser()
    assert claude_home == Path(os.environ["CLAUDE_CONFIG_DIR"]).expanduser()
    assert codex_home != REAL_USER_HOME / ".codex"
    assert claude_home != REAL_USER_HOME / ".claude"

    # OpenCode has no env-var home override in our helpers, so the autouse
    # Path.home patch is its default isolation boundary.
    assert Path.home() != REAL_USER_HOME
    assert Path.home() == isolated_home
    assert os.path.expanduser("~") == str(isolated_home)
    assert opencode_auth == (
        Path.home() / ".local" / "share" / "opencode" / "auth.json"
    )
    assert opencode_auth != (
        REAL_USER_HOME / ".local" / "share" / "opencode" / "auth.json"
    )


def test_subprocess_home_and_xdg_paths_are_isolated() -> None:
    code = (
        "import json, os, pathlib; "
        "print(json.dumps({"
        "'home_env': os.environ.get('HOME'), "
        "'path_home': str(pathlib.Path.home()), "
        "'expanduser': os.path.expanduser('~'), "
        "'xdg_config': os.environ.get('XDG_CONFIG_HOME'), "
        "'xdg_data': os.environ.get('XDG_DATA_HOME'), "
        "'xdg_cache': os.environ.get('XDG_CACHE_HOME'), "
        "'xdg_state': os.environ.get('XDG_STATE_HOME')"
        "}))"
    )
    payload = subprocess.check_output([sys.executable, "-c", code], text=True)
    data = json.loads(payload)
    isolated_home = Path(os.environ["HOME"])

    assert data["home_env"] == str(isolated_home)
    assert data["path_home"] == str(isolated_home)
    assert data["expanduser"] == str(isolated_home)
    assert data["xdg_config"] == str(isolated_home / ".config")
    assert data["xdg_data"] == str(isolated_home / ".local" / "share")
    assert data["xdg_cache"] == str(isolated_home / ".cache")
    assert data["xdg_state"] == str(isolated_home / ".local" / "state")


def test_apply_auth_writes_land_under_isolated_home() -> None:
    """End-to-end: the no-``home`` arg write path used by the live service
    (and exercised by the auth-setup scenarios) must land under the
    isolated home, never the real one."""
    codex_config.apply_codex_auth(
        auth_mode="api_key", api_key="sk-isolation-test", base_url=None
    )
    isolated_auth = codex_config.get_codex_home() / "auth.json"
    assert isolated_auth.exists()
    assert isolated_auth != REAL_USER_HOME / ".codex" / "auth.json"

    claude_config.apply_claude_auth(auth_mode="oauth", api_key=None, base_url=None)
    isolated_settings = claude_config.get_claude_settings_path()
    assert isolated_settings.exists()
    assert isolated_settings != REAL_USER_HOME / ".claude" / "settings.json"

    opencode_auth = opencode_config.get_opencode_auth_path()
    opencode_auth.parent.mkdir(parents=True, exist_ok=True)
    opencode_auth.write_text(
        '{"opencode":{"type":"api","key":"sk-isolation-test"}}\n',
        encoding="utf-8",
    )
    assert opencode_auth.exists()
    assert opencode_auth != (
        REAL_USER_HOME / ".local" / "share" / "opencode" / "auth.json"
    )


@pytest.mark.parametrize("attempt", ["discovery", "exec", "home", "child_home"])
def test_pytest_isolates_ambient_avault_before_collection(tmp_path, attempt):
    # Model a developer home without involving any part of the real account.
    ambient = tmp_path / "ambient"
    bin_dir = ambient / ".local" / "bin"
    bin_dir.mkdir(parents=True)
    binary = bin_dir / ("avault.exe" if os.name == "nt" else "avault")
    sentinel = ambient / "executed"
    binary.write_text('#!/bin/sh\nprintf ran > "${0%/*}/../../executed"\n', encoding="utf-8")
    binary.chmod(0o700)
    other_bin = tmp_path / "ambient-tools"
    other_bin.mkdir()
    other_binary = other_bin / binary.name
    other_binary.write_bytes(binary.read_bytes())
    other_binary.chmod(0o700)
    startup_temp = tmp_path / "startup-temp"
    startup_temp.mkdir()
    probe = tmp_path / "test_probe.py"
    probe.write_text(textwrap.dedent(f"""\
        import os
        import shutil
        import subprocess
        import sys
        import tempfile
        from pathlib import Path

        from core.avault_verification import iter_passive_avault_candidates

        ambient = Path({str(ambient)!r})
        binary = Path({str(binary)!r})
        assert Path.home() != ambient
        assert os.environ["HOME"] == str(Path.home())
        assert Path(os.environ["AVIBE_HOME"]).is_relative_to(Path.home())
        assert Path(os.environ["AVAULT_HOME"]).is_relative_to(Path.home())
        assert Path(tempfile.gettempdir()) == Path(os.environ["TMPDIR"]) == Path.home()
        assert shutil.which(binary.name) is None
        assert {str(other_bin)!r} not in os.get_exec_path()
        assert not iter_passive_avault_candidates(str(binary), path_env=str(binary.parent))
        assert not iter_passive_avault_candidates()

        def test_probe():
            code = "import shutil, sys; assert shutil.which(sys.argv[1]) is None"
            subprocess.run([sys.executable, "-c", code, binary.name], check=True)
            if {attempt!r} == "exec":
                subprocess.run([str(binary), "system", "seal"], check=True)
            if {attempt!r} == "home":
                os.environ["HOME"] = str(ambient)
            if {attempt!r} == "child_home":
                subprocess.run([sys.executable, "-c", "pass"], env={{"HOME": str(ambient)}}, check=True)
        """), encoding="utf-8")

    env = {
        name: os.environ[name]
        for name in ("SYSTEMROOT", "WINDIR", "COMSPEC", "PATHEXT")
        if name in os.environ
    }
    env.update(
        HOME=str(ambient), USERPROFILE=str(ambient),
        AVIBE_HOME=str(ambient / ".avibe"), AVAULT_HOME=str(ambient / ".avault"),
        PATH=os.pathsep.join((str(bin_dir), str(other_bin), os.environ["PATH"])),
        TMPDIR=str(startup_temp), TMP=str(startup_temp), TEMP=str(startup_temp),
        PYTEST_DISABLE_PLUGIN_AUTOLOAD="1",
    )
    child = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "tests.conftest", str(probe)],
        cwd=Path(__file__).resolve().parents[1], env=env, capture_output=True, text=True, timeout=45,
    )
    output = child.stdout + child.stderr
    assert not sentinel.exists()
    if attempt == "discovery":
        assert child.returncode == 0, output
    else:
        assert child.returncode == pytest.ExitCode.TESTS_FAILED, output
        assert "refused access to ambient credentials" in output
        assert "test_probe.py" in output
