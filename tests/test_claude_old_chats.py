"""A start of Claude Code by Avibe deletes no conversation that nobody used for a while."""

from __future__ import annotations

import ast
import asyncio
import json
import os
import re
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

import modules.claude_sdk_compat as compat
from core import folder_health
from modules import claude_old_chats
from modules.claude_old_chats import KEEP_DAYS, days_to_keep

ROOT = Path(__file__).resolve().parents[1]
ALL = ["user", "project", "local"]


@pytest.fixture
def person(tmp_path, monkeypatch):
    """A person's home and a repository with a linked worktree, both his Projects."""
    for name in ("CLAUDE_CONFIG_DIR", "GIT_DIR", "GIT_WORK_TREE"):
        monkeypatch.delenv(name, raising=False)
    home, repo, tree = tmp_path / "home", tmp_path / "repo", tmp_path / "tree"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    git = ["git", "-c", "user.name=x", "-c", "user.email=x@example.invalid"]
    subprocess.run([*git, "init", "-q", str(repo)], check=True)
    subprocess.run([*git, "-C", str(repo), "commit", "-q", "--allow-empty", "-m", "x"], check=True)
    subprocess.run([*git, "-C", str(repo), "worktree", "add", "-q", str(tree)], check=True, capture_output=True)
    (repo / "sub").mkdir()
    return {
        "home": home, "repo": repo, "tree": tree, "sub": repo / "sub",
        "user": home / ".claude" / "settings.json",
        "project": repo / ".claude" / "settings.json",
        "local": repo / ".claude" / "settings.local.json",
        "sub-local": repo / "sub" / ".claude" / "settings.local.json",
        "tree-project": tree / ".claude" / "settings.json",
    }


def _write(path, content):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content if isinstance(content, str) else json.dumps(content))


def _days(value):
    return {"model": "opus", "cleanupPeriodDays": value}


@pytest.mark.asyncio
@pytest.mark.parametrize("files, folder, expected", [
    ({}, "repo", KEEP_DAYS),
    ({"user": {"model": "opus"}}, "repo", KEEP_DAYS),
    ({"user": _days(7)}, "repo", 7),
    ({"user": _days(9999)}, "repo", 9999),
    ({"user": _days(7), "project": _days(60)}, "repo", 60),
    ({"project": _days(60), "local": _days(1)}, "repo", 1),
    ({"local": _days(12)}, "sub", 12),
    ({"local": _days(12), "sub-local": _days(5)}, "sub", 12),
    ({"sub-local": _days(5)}, "sub", 5),
    ({"local": _days(12)}, "tree", 12),
    ({"project": _days(60)}, "tree", KEEP_DAYS),
    ({"tree-project": _days(8)}, "tree", 8),
    # What cannot be told may have been a longer time.
    ({"user": "{broken"}, "repo", KEEP_DAYS),
    ({"user": "[]"}, "repo", KEEP_DAYS),
    ({"user": _days(7), "local": "{broken"}, "repo", KEEP_DAYS),
    ({"user": _days(0)}, "repo", KEEP_DAYS),
    ({"user": _days("7")}, "repo", KEEP_DAYS),
    ({"user": _days(True)}, "repo", KEEP_DAYS),
    ({"user": _days(90.0)}, "repo", 90),
    # Claude Code skips such a file and takes the next: a longer time there is not shortened.
    ({"user": _days(9999), "project": "{broken"}, "repo", 9999),
    ({"user": _days(9999), "local": _days(0)}, "repo", 9999),
    ({"project": _days(9999), "local": "{broken", "user": _days(7)}, "repo", 9999),
], ids=str)
async def test_the_time_a_person_set_stands_and_else_a_long_one(person, files, folder, expected):
    for name, content in files.items():
        _write(person[name], content)
    before = {name: person[name].read_bytes() for name in files}
    assert await days_to_keep(person[folder], {}, ALL) == expected
    assert {name: person[name].read_bytes() for name in files} == before


@pytest.mark.asyncio
async def test_only_the_files_of_this_start_count(person, tmp_path):
    _write(person["project"], _days(60))
    _write(person["local"], _days(1))
    assert await days_to_keep(person["repo"], {}, ["user"]) == KEEP_DAYS
    _write(tmp_path / "moved" / "settings.json", _days(5))
    _write(person["user"], _days(7))
    assert await days_to_keep(person["repo"], {"CLAUDE_CONFIG_DIR": str(tmp_path / "moved")}, ["user"]) == 5
    # Where a repository is the home folder itself, Claude Code reads no local file at its root for a folder below.
    assert await days_to_keep(person["sub"], {"HOME": str(person["repo"])}, ["local"]) == KEEP_DAYS


@pytest.mark.asyncio
@pytest.mark.parametrize("disk", ["refused", "silent"])
async def test_a_look_that_fails_keeps_and_holds_no_start_up(person, monkeypatch, disk):
    _write(person["user"], _days(7))
    answers, real = threading.Event(), claude_old_chats._own_days

    def look(path):
        if disk == "silent" and path == str(person["user"]):
            answers.wait(30)
        return real(path)

    monkeypatch.setattr(claude_old_chats, "_own_days", look)
    if disk == "refused":
        person["user"].chmod(0)
        if os.access(person["user"], os.R_OK):
            pytest.skip("this account reads everything")
    began = time.monotonic()
    try:
        assert await days_to_keep(person["repo"], {}, ALL) == KEEP_DAYS
    finally:
        answers.set()
    assert time.monotonic() - began < 3


@pytest.mark.asyncio
@pytest.mark.parametrize("slow", [0.6, 1.6, 2.4])
async def test_a_slow_disk_is_not_a_dead_one(person, monkeypatch, slow):
    """The project's disk answers after ``slow`` seconds. Somebody else reads the same Project meanwhile."""
    project, real, told = person["repo"], claude_old_chats._own_days, []

    def look(path):
        if path == str(person["project"]):
            time.sleep(slow)
        return real(path)

    monkeypatch.setattr(claude_old_chats, "_own_days", look)
    folder_health.on_folder_change(lambda key, state: told.append((key, state)))

    async def other():
        await asyncio.sleep(0.3)
        return await folder_health.read_folder(project, lambda: "read")

    async def command():
        await asyncio.sleep(1.2)
        return folder_health.command_silence(str(project), "ls")

    async def start():
        began = time.monotonic()
        return await days_to_keep(project, {}, ALL), time.monotonic() - began

    try:
        (days, waited), read, held = await asyncio.gather(start(), other(), command())
        await asyncio.sleep(max(0, slow - 1.2) + 0.2)
        assert (days, read, held, told) == (KEEP_DAYS, "read", None, [])
        assert waited < 1.5
    finally:
        folder_health.on_folder_change(None)


@pytest.mark.asyncio
async def test_a_look_that_cannot_begin_fails_no_start(person, monkeypatch):
    def no_thread(*_args, **_kwargs):
        raise RuntimeError("can't start new thread")

    monkeypatch.setattr(claude_old_chats, "read_folder", no_thread)
    assert await days_to_keep(person["repo"], {}, ALL) == KEEP_DAYS


@pytest.mark.skipif(not compat.CLAUDE_SDK_AVAILABLE, reason="claude_agent_sdk is not installed")
@pytest.mark.asyncio
@pytest.mark.parametrize("settings", [None, '{"autoMemoryEnabled":false}', '{"env":{"ANTHROPIC_AUTH_TOKEN":"fixture"}}'])
async def test_every_start_is_told_and_the_next_one_looks_again(person, monkeypatch, settings):
    from claude_agent_sdk._internal.transport.subprocess_cli import SubprocessCLITransport

    told = []

    async def connect(client, prompt=None):
        argv = SubprocessCLITransport(prompt="", options=client.options)._build_command()
        given = argv[argv.index("--settings") + 1]
        given = json.loads(given if given.startswith("{") else Path(given).read_text())
        told.append(given.pop("cleanupPeriodDays"))
        assert given == json.loads(settings or "{}")

    async def disconnect(_client):
        pass

    monkeypatch.setattr(compat._ClaudeSDKClient, "connect", connect)
    monkeypatch.setattr(compat._ClaudeSDKClient, "disconnect", disconnect)
    client = compat.ClaudeSDKClient(options=compat.ClaudeAgentOptions(
        cwd=person["repo"], settings=settings, setting_sources=ALL, cli_path="/fixture/claude"))
    await client.connect()
    await client.disconnect()
    _write(person["user"], _days(7))
    await client.connect()
    await client.disconnect()
    assert told == [KEEP_DAYS, 7]


def test_the_first_look_of_a_process_loads_nothing_inside_its_second():
    code = ("import sys, asyncio, modules.claude_sdk_runtime\n"
            "from modules.claude_old_chats import days_to_keep\n"
            "before = set(sys.modules)\n"
            "asyncio.run(days_to_keep('.', {}, None))\n"
            "print(sorted(m for m in set(sys.modules) - before if m.startswith(('core', 'modules', 'storage', 'vibe'))))")
    done = subprocess.run([sys.executable, "-c", code], cwd=ROOT, capture_output=True, text=True, timeout=60)
    assert done.stdout.strip() == "[]", done.stderr


def _python_files():
    for folder in ("core", "modules", "vibe", "storage", "config"):
        yield from (ROOT / folder).rglob("*.py")


# Words after a program that is no Claude Code, or not only: each was looked at. A new one is a start to look at.
OTHER_PROGRAMS = {"bash", "brew_path", "str(brew)", "curl", "powershell", "npm", "npm_path", "str(npm_path)", "uv_path",
                  "python_exe", "vibe_path", "executable", "codex_path", "candidate"}


def test_no_start_of_claude_code_goes_past_the_one_place():
    """A conversation starts only through ``modules.claude_sdk_compat``. The bare command is run only for what begins
    none, and so clears nothing: measured with 2.1.285 and 2.1.350."""
    clients, commands = set(), set()
    for path in _python_files():
        source = path.read_text(encoding="utf-8")
        if "claude" not in source:
            continue
        name = path.relative_to(ROOT).as_posix()
        clients |= {(name, word) for word in ("import claude_agent_sdk", "SubprocessCLITransport(") if word in source}
        for node in ast.walk(ast.parse(source)):
            words = []
            if isinstance(node, ast.ImportFrom) and (node.module or "").startswith("claude_agent_sdk"):
                clients |= {(name, item.name) for item in node.names if item.name in {"ClaudeSDKClient", "query"}}
            elif isinstance(node, ast.List):
                words = node.elts
            elif isinstance(node, ast.Call) and ast.unparse(node.func).endswith(("create_subprocess_exec", "_run_utility_command")):
                words = node.args
            if len(words) > 1 and isinstance(words[1], ast.Constant) and re.fullmatch(r"-{0,2}[a-z][a-z-]*", str(words[1].value)):
                if not isinstance(words[0], (ast.Constant, ast.Starred)) and ast.unparse(words[0]) not in OTHER_PROGRAMS:
                    commands.add((name, words[1].value))
    assert clients == {
        ("modules/claude_sdk_runtime.py", "ClaudeSDKClient"),
        ("core/native_inventory_refresh.py", "SubprocessCLITransport("),  # Only to find the binary; it starts nothing.
    }
    assert commands == {
        ("core/agent_auth_service.py", "auth"),  # ``status`` and ``logout``
        ("vibe/api.py", "source"),  # Verified avault's keyless source helper capability probe.
        ("vibe/api.py", "update"),
        ("vibe/api.py", "--version"),
        ("vibe/cli_health.py", "--version"),
        ("vibe/desktop_backends.py", "--version"),
        # Codex and OpenCode.
        ("core/agent_auth_service.py", "login"),
        ("core/agent_auth_service.py", "logout"),
        ("modules/agents/direct_inventory.py", "debug"),
        ("vibe/backend_model_catalog.py", "debug"),
        ("vibe/api.py", "upgrade"),
    }
