"""The use-source-filter-hooks Skill: gated on source-filter availability and aligned with live hook contracts."""

from __future__ import annotations

import json
import re
import shutil
import sqlite3
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from config import paths
from core.agent_core.ai.provider import Done
from core.bots import BotService
from core.handlers.model_hub import source_filter
from core.managed_skills import (
    BUILTIN_SKILLS_ROOT_ENV,
    CATALOG_DESCRIPTION_MAX_CHARS,
    catalog_page,
    load_skill,
    parse_skill_file,
    publish_builtin_skills,
    resolve_skills,
)
from core.system_prompt_injection import BotPromptInfo, build_system_prompt_injection
from modules.agents.catalog import AGENT_BACKENDS
from modules.im import MessageContext
from storage import context_rewrite, restore_points
from storage.db import create_sqlite_engine
from tests.agent_core.fakes import FakeTool, assistant
from tests.test_vibey_agent import _Harness, _agent_store, _as_agent, engine, published, session  # noqa: F401
from vibe import cli, ui_server


ROOT = Path(__file__).resolve().parents[1]
SKILL = ROOT / "skills" / "use-source-filter-hooks" / "SKILL.md"
EXAMPLES = ROOT / "examples" / "source-filter"


def _write_config(payload: object) -> Path:
    path = paths.get_config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(payload, (bytes, bytearray)):
        path.write_bytes(payload)
    elif isinstance(payload, str):
        path.write_text(payload, encoding="utf-8")
    else:
        path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def _publish_pair(tmp_path: Path) -> tuple[Path, Path]:
    """Return (with_skill, master_baseline_without_skill) published built-in catalogs."""
    with_skill = publish_builtin_skills(source_root=ROOT / "skills", destination_root=tmp_path / "builtin-with")
    baseline = tmp_path / "builtin-baseline"
    shutil.copytree(with_skill, baseline)
    shutil.rmtree(baseline / "use-source-filter-hooks")
    return with_skill, baseline


def _context(session_id: str = "sesfixture01") -> MessageContext:
    return MessageContext(
        user_id="fixture-user",
        channel_id="fixture-channel",
        platform="avibe",
        platform_specific={"agent_session_id": session_id},
    )


def test_feature_off_keeps_catalog_and_prompts_identical_to_master_while_loadable_by_name(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    """When Information cocoon is off, no catalogue row or prompt byte changes, yet exact-name load still works."""
    with_skill, baseline = _publish_pair(tmp_path)
    project = tmp_path / "project"
    project.mkdir()
    monkeypatch.setenv("AVIBE_SKILL_WORKING_DIR", str(project))
    monkeypatch.chdir(project)

    # Check both missing config.json and explicit enabled=False.
    for payload in (None, {"model_hub": {"hosted_tools": {"web_search": {
        "source_filter": False,
        "source_filter_policy": {"enabled": False, "scope": "selected", "session_ids": []},
    }}}}):
        if payload is not None:
            _write_config(payload)

        monkeypatch.setenv(BUILTIN_SKILLS_ROOT_ENV, str(baseline))
        baseline_entries, baseline_next = catalog_page(resolve_skills(project), 1)
        baseline_prompts = {}
        for bot in (None, BotPromptInfo("main", "Main", "help", "ses_main", True)):
            for backend in AGENT_BACKENDS:
                baseline_prompts[(backend, bot is not None)] = build_system_prompt_injection(
                    backend=backend, context=_context(), skills_cwd=project, bot=bot,
                )

        monkeypatch.setenv(BUILTIN_SKILLS_ROOT_ENV, str(with_skill))
        current_entries, current_next = catalog_page(resolve_skills(project), 1)
        assert [(s.name, s.description) for s in current_entries] == [
            (s.name, s.description) for s in baseline_entries
        ]
        assert current_next == baseline_next
        assert all(s.name != "use-source-filter-hooks" for s in current_entries)

        for bot in (None, BotPromptInfo("main", "Main", "help", "ses_main", True)):
            for backend in AGENT_BACKENDS:
                prompt = build_system_prompt_injection(
                    backend=backend, context=_context(), skills_cwd=project, bot=bot,
                )
                assert prompt == baseline_prompts[(backend, bot is not None)], (backend, bot is not None)
                assert "use-source-filter-hooks" not in prompt

        assert cli.cmd_skill(cli.build_parser().parse_args(["skill", "list"])) == 0
        listed = json.loads(capsys.readouterr().out)
        assert all(row["name"] != "use-source-filter-hooks" for row in listed["skills"])

        assert cli.cmd_skill(cli.build_parser().parse_args(["skill", "load", "--", "use-source-filter-hooks"])) == 0
        loaded_out = capsys.readouterr().out
        assert '<skill_content name="use-source-filter-hooks"' in loaded_out
        assert "examples/source-filter/run_hook.py" in loaded_out

        loaded = load_skill("use-source-filter-hooks", project)
        assert loaded is not None and loaded.directory == with_skill / "use-source-filter-hooks"


@pytest.mark.asyncio
async def test_feature_off_detached_request_wire_bytes_match_master_for_ordinary_and_bot_sessions(
    engine, session, published, tmp_path: Path, monkeypatch
) -> None:
    """Detached preview wire bytes stay byte-identical to master when off, and gain one row when enabled."""
    with_skill, baseline = _publish_pair(tmp_path)
    monkeypatch.setattr("core.mcp_hub.scope.summaries", lambda *a, **k: [])
    monkeypatch.setattr("modules.agents.vibey.agent.load_instruction_files", lambda *a, **k: [])
    monkeypatch.setattr("modules.agents.vibey.agent.current_environment", lambda *a, **k: {"os": "fixture OS", "shell": "/bin/sh"})

    store = _agent_store(engine)
    try:
        bot = BotService(store).create_bot(handle="research", display_name="Research")

        async def _preview_bytes(target_session: str, *, is_bot: bool, catalog_root: Path, snapshot_dir: Path) -> bytes:
            monkeypatch.setenv(BUILTIN_SKILLS_ROOT_ENV, str(catalog_root))
            tools = [FakeTool(name) for name in ("read", "bash", "write")]
            h = _Harness(engine, snapshot_dir, "avibe", [], session_id=target_session, tools=tools)
            h.controller.vibe_agent_store = store
            h.controller.model_hub_runtime.describe_vibey_request = AsyncMock(
                return_value=await h.controller._resolve("vibey", "test-model")
            )
            monkeypatch.setattr(h.agent, "_turn_environment", lambda *a: {"PATH": ""})
            req = h.request("hello")
            if is_bot:
                req = _as_agent(req, bot.agent)
                req.working_path = str(bot.directory)
            preview = await h.agent.preview_request(target_session, req, context_seq=1)
            assert preview.status == "ready" and preview.wire.body
            return preview.wire.body

        # Commit one real Turn for both ordinary and Bot sessions so detached preview runs against real state.
        monkeypatch.setenv(BUILTIN_SKILLS_ROOT_ENV, str(baseline))
        for target_session, is_bot in ((session, False), (bot.session_id, True)):
            h_init = _Harness(engine, tmp_path / f"init-{target_session}", "avibe", [[Done(assistant("Done"))]], session_id=target_session)
            h_init.controller.vibe_agent_store = store
            h_init.controller.model_hub_runtime.describe_vibey_request = AsyncMock(
                return_value=await h_init.controller._resolve("vibey", "test-model")
            )
            req_init = h_init.request("hello")
            if is_bot:
                req_init = _as_agent(req_init, bot.agent)
                req_init.working_path = str(bot.directory)
            await h_init.agent.handle_message(req_init)

        # Feature OFF: detached wire bytes match master baseline identically for ordinary and Bot sessions.
        for target_session, is_bot in ((session, False), (bot.session_id, True)):
            wire_baseline = await _preview_bytes(
                target_session, is_bot=is_bot, catalog_root=baseline, snapshot_dir=tmp_path / f"base-{target_session}",
            )
            wire_with_skill_off = await _preview_bytes(
                target_session, is_bot=is_bot, catalog_root=with_skill, snapshot_dir=tmp_path / f"off-{target_session}",
            )
            assert wire_with_skill_off == wire_baseline
            assert b"use-source-filter-hooks" not in wire_with_skill_off

        # Feature ON: the Skill row appears in the detached preview wire bytes.
        _write_config({"model_hub": {"hosted_tools": {"web_search": {
            "source_filter_policy": {"enabled": True, "scope": "selected", "session_ids": [], "mode": "simple"},
        }}}})
        for target_session, is_bot in ((session, False), (bot.session_id, True)):
            wire_on = await _preview_bytes(
                target_session, is_bot=is_bot, catalog_root=with_skill, snapshot_dir=tmp_path / f"on-{target_session}",
            )
            assert b"- use-source-filter-hooks:" in wire_on
    finally:
        store.close()


@pytest.mark.parametrize("web_search_cfg", [
    {"source_filter": True},
    {"source_filter_policy": {"enabled": True, "scope": "selected", "session_ids": [], "mode": "simple"}},
    {"source_filter_policy": {
        "enabled": True, "scope": "all", "session_ids": [], "mode": "simple",
        "simple": {"tools": ["web_search"], "model": "menu-alias", "effort": None, "prompt": "Rewrite.", "on_failure": "block"},
    }},
    {"source_filter_policy": {"enabled": True, "scope": "selected", "session_ids": ["sesabc123"], "mode": "scripts"}},
    {"source_filter_policy": {"enabled": True, "scope": "all", "session_ids": [], "mode": "scripts"}},
])
def test_feature_on_advertises_skill_across_backends_and_cli_for_any_mode_or_scope(
    tmp_path: Path, monkeypatch, capsys, web_search_cfg: dict
) -> None:
    """Any enabled Information cocoon policy advertises use-source-filter-hooks in every catalog."""
    with_skill, _ = _publish_pair(tmp_path)
    project = tmp_path / "project"
    project.mkdir()
    monkeypatch.setenv(BUILTIN_SKILLS_ROOT_ENV, str(with_skill))
    monkeypatch.setenv("AVIBE_SKILL_WORKING_DIR", str(project))
    monkeypatch.chdir(project)
    _write_config({"model_hub": {"hosted_tools": {"web_search": web_search_cfg}}})

    entries, _ = catalog_page(resolve_skills(project), 1)
    assert any(skill.name == "use-source-filter-hooks" for skill in entries)

    for backend in AGENT_BACKENDS:
        prompt = build_system_prompt_injection(backend=backend, context=_context(), skills_cwd=project)
        line = next(row for row in prompt.splitlines() if row.startswith("- use-source-filter-hooks: "))
        assert "Information cocoon" in line and "信息茧房" in line, backend
        assert "Context rewrite" in line and "Restore points" in line, backend

    assert cli.cmd_skill(cli.build_parser().parse_args(["skill", "list"])) == 0
    listed = json.loads(capsys.readouterr().out)
    assert any(row["name"] == "use-source-filter-hooks" for row in listed["skills"])


@pytest.mark.parametrize("raw_config", [
    "{not valid json",
    b"\xff\xfe",
    [],
    {"model_hub": "broken"},
    {"model_hub": {"hosted_tools": "broken"}},
    {"model_hub": {"hosted_tools": {"web_search": "broken"}}},
    {"model_hub": {"hosted_tools": {"web_search": {"source_filter": "true"}}}},
    {"model_hub": {"hosted_tools": {"web_search": {
        "source_filter": True,
        "source_filter_policy": {"enabled": False, "scope": "all", "session_ids": []},
    }}}},
    {"model_hub": {"hosted_tools": {"web_search": {
        "source_filter": True,
        "source_filter_policy": {"enabled": True, "scope": "bogus", "session_ids": []},
    }}}},
    {"model_hub": {"hosted_tools": {"web_search": {
        "source_filter": True,
        "source_filter_policy": None,
    }}}},
])
def test_predicate_failure_modes_never_advertise_or_write_disk(tmp_path: Path, monkeypatch, raw_config: object) -> None:
    """Damaged or unreadable config never advertises the Skill, never raises, and writes no recovery backups."""
    with_skill, _ = _publish_pair(tmp_path)
    project = tmp_path / "project"
    project.mkdir()
    monkeypatch.setenv(BUILTIN_SKILLS_ROOT_ENV, str(with_skill))
    config_path = _write_config(raw_config)
    before_files = sorted(p.name for p in config_path.parent.iterdir())

    entries, _ = catalog_page(resolve_skills(project), 1)
    assert all(skill.name != "use-source-filter-hooks" for skill in entries)
    assert sorted(p.name for p in config_path.parent.iterdir()) == before_files


def test_predicate_exception_hides_skill_without_breaking_resolution(tmp_path: Path, monkeypatch) -> None:
    """An unexpected exception in the availability predicate fails closed (unadvertised, still loadable)."""
    with_skill, _ = _publish_pair(tmp_path)
    project = tmp_path / "project"
    project.mkdir()
    monkeypatch.setenv(BUILTIN_SKILLS_ROOT_ENV, str(with_skill))
    monkeypatch.setattr(paths, "get_config_path", lambda: (_ for _ in ()).throw(RuntimeError("boom")))

    skills = resolve_skills(project)
    entries, _ = catalog_page(skills, 1)
    assert all(skill.name != "use-source-filter-hooks" for skill in entries)
    assert any(skill.name == "use-source-filter-hooks" for skill in skills)


def test_source_filter_hooks_skill_matches_hook_names_and_example_artifacts() -> None:
    """The skill names every real hook file and references the real offline runner, schemas, and samples."""
    text = SKILL.read_text(encoding="utf-8")
    assert len(text.splitlines()) <= 150

    for hook in source_filter.HOOK_NAMES:
        assert f"`{hook}.py`" in text, hook
        assert (EXAMPLES / "schemas" / f"{hook}.request.schema.json").is_file()
        assert (EXAMPLES / "schemas" / f"{hook}.response.schema.json").is_file()
        assert (EXAMPLES / "samples" / f"{hook}.request.json").is_file()

    assert (EXAMPLES / "run_hook.py").is_file()
    for hook, variant in (
        ("after_search", "failed"),
        ("after_fetch", "failed"),
        ("after_read", "image"),
        ("after_bash", "error"),
    ):
        assert f"--variant {variant}" in text or variant in text
        assert (EXAMPLES / "samples" / f"{hook}.request.{variant}.json").is_file()


@pytest.mark.parametrize(
    ("sf_on", "rp_on", "cr_on"),
    [
        (False, False, False),
        (True, False, False),
        (False, True, False),
        (False, False, True),
        (True, True, False),
        (True, False, True),
        (False, True, True),
        (True, True, True),
    ],
)
def test_cocoon_capability_advertises_skill_iff_any_of_three_switches_is_on(
    tmp_path: Path, monkeypatch, capsys, sf_on: bool, rp_on: bool, cr_on: bool
) -> None:
    """The Skill is advertised iff at least one of source-filter, restore-points, or context-rewrite is on."""
    with_skill, _ = _publish_pair(tmp_path)
    project = tmp_path / "project"
    project.mkdir()
    monkeypatch.setenv(BUILTIN_SKILLS_ROOT_ENV, str(with_skill))
    monkeypatch.setenv("AVIBE_SKILL_WORKING_DIR", str(project))
    monkeypatch.chdir(project)

    _write_config({"model_hub": {"hosted_tools": {"web_search": {
        "source_filter": False,
        "source_filter_policy": {"enabled": sf_on, "scope": "selected", "session_ids": [], "mode": "simple"},
    }}}})

    db_path = paths.get_sqlite_state_path()
    db_path.parent.mkdir(parents=True, exist_ok=True)
    db_engine = create_sqlite_engine(db_path)
    try:
        with db_engine.begin() as conn:
            restore_points.set_enabled(conn, rp_on)
            context_rewrite.set_enabled(conn, cr_on)
    finally:
        db_engine.dispose()

    expected = sf_on or rp_on or cr_on
    entries, _ = catalog_page(resolve_skills(project), 1)
    assert any(skill.name == "use-source-filter-hooks" for skill in entries) is expected

    assert cli.cmd_skill(cli.build_parser().parse_args(["skill", "list"])) == 0
    listed = json.loads(capsys.readouterr().out)
    assert any(row["name"] == "use-source-filter-hooks" for row in listed["skills"]) is expected


@pytest.mark.parametrize("db_mode", ["garbage", "empty", "missing_table"])
def test_damaged_sqlite_fails_closed_without_writing_disk(tmp_path: Path, monkeypatch, db_mode: str) -> None:
    """Damaged or schema-less vibe.sqlite fails closed for cocoon capability without mutating state dir."""
    with_skill, _ = _publish_pair(tmp_path)
    project = tmp_path / "project"
    project.mkdir()
    monkeypatch.setenv(BUILTIN_SKILLS_ROOT_ENV, str(with_skill))

    db_path = paths.get_sqlite_state_path()
    db_path.parent.mkdir(parents=True, exist_ok=True)
    for stale in (db_path, Path(f"{db_path}-wal"), Path(f"{db_path}-shm")):
        stale.unlink(missing_ok=True)
    if db_mode == "garbage":
        db_path.write_bytes(b"not-a-sqlite-database\x00\xff")
    elif db_mode == "empty":
        db_path.write_bytes(b"")
    else:
        conn = sqlite3.connect(db_path)
        try:
            conn.execute("CREATE TABLE unrelated (id INTEGER PRIMARY KEY)")
            conn.commit()
        finally:
            conn.close()

    before_files = sorted(p.name for p in db_path.parent.iterdir())
    entries, _ = catalog_page(resolve_skills(project), 1)
    assert all(skill.name != "use-source-filter-hooks" for skill in entries)
    assert sorted(p.name for p in db_path.parent.iterdir()) == before_files


def test_sqlite_path_exception_fails_closed_without_breaking_resolution(tmp_path: Path, monkeypatch) -> None:
    """Unexpected exception reading sqlite state path hides the Skill cleanly."""
    with_skill, _ = _publish_pair(tmp_path)
    project = tmp_path / "project"
    project.mkdir()
    monkeypatch.setenv(BUILTIN_SKILLS_ROOT_ENV, str(with_skill))
    monkeypatch.setattr(paths, "get_sqlite_state_path", lambda: (_ for _ in ()).throw(RuntimeError("boom")))

    skills = resolve_skills(project)
    entries, _ = catalog_page(skills, 1)
    assert all(skill.name != "use-source-filter-hooks" for skill in entries)
    assert any(skill.name == "use-source-filter-hooks" for skill in skills)


def test_skill_catalog_row_and_operate_by_api_section_and_live_routes() -> None:
    """Catalog row length, API section content/limits, and every documented endpoint match live routes."""
    skill = parse_skill_file(SKILL, priority=(0, 0, 0))
    assert skill is not None
    assert skill.requires == "cocoon"
    expected_desc = (
        "Write, debug, test, explain, or operate through the local API Avibe's Information cocoon (信息茧房) "
        "for Vibey: Simple rewriter, Advanced Python hooks (web, read, bash), the rewrite log; also Context "
        "rewrite (edit what a session's model reads) and Restore points (save a conversation's context, return to it)."
    )
    assert skill.description == expected_desc
    assert len(skill.description) == 304
    catalog_row = f"- {skill.name}: {skill.description}"
    assert len(catalog_row) == 331
    assert len(skill.description) <= CATALOG_DESCRIPTION_MAX_CHARS

    text = SKILL.read_text(encoding="utf-8")
    section_match = re.search(r"(^## Operate it by API[^\n]*\n.*?)(?=\n## |\Z)", text, flags=re.M | re.S)
    assert section_match is not None, "Missing '## Operate it by API' section"
    section = section_match.group(1).strip()
    assert len(section.splitlines()) <= 15

    # Required guidance and exact final caveat bullet; no stale 'save only on yes' wording.
    assert "scripts/vibe_api.py" in section
    assert "vibe agent models vibey" in section
    assert "403 not_owner" in section
    assert "editable: true" in section
    assert "`save_present` is required: `true`" in section
    assert "do not edit a different conversation instead" in section
    assert "409 busy" in section
    assert (
        "Change a conversation only when the user asked for that change. Then do it, and tell them in one or "
        "two sentences what you changed and that a restore point was saved first (it is the way back). If they "
        "wanted something gone for good, say that this hides it and does not erase it. System-prompt blocks are "
        "read-only; a return restores the conversation, not the instructions. The preview shows what the next "
        "Turn will cost: mention it only when it is large."
    ) in section
    assert "save only on the user's yes" not in text
    assert "Say this before a save" not in text

    # Every (method, path) documented in the API section must exist in live ui_server.app.routes.
    def _normalize_path(raw: str) -> str:
        return re.sub(r"<[^>]+>|\{[^}]+\}", "{param}", raw)

    registered: set[tuple[str, str]] = set()
    for route in ui_server.app.routes:
        path = getattr(route, "path", None)
        methods = getattr(route, "methods", None)
        if not path or not methods:
            continue
        norm = _normalize_path(path)
        for method in methods:
            registered.add((method.upper(), norm))

    documented: set[tuple[str, str]] = set()
    for match in re.finditer(r"`((?:GET|PUT|POST|PATCH|DELETE)(?:\|(?:GET|PUT|POST|PATCH|DELETE))*)\s+(/api/[^`\s]+)`", section):
        methods = match.group(1).split("|")
        raw_path = match.group(2)
        brace = re.search(r"\{([a-z0-9,-]+)\}", raw_path)
        if brace and "," in brace.group(1):
            expanded_paths = [
                raw_path[: brace.start()] + part + raw_path[brace.end() :]
                for part in brace.group(1).split(",")
            ]
        else:
            expanded_paths = [raw_path]
        for method in methods:
            for path in expanded_paths:
                documented.add((method, _normalize_path(path)))

    assert len(documented) >= 18, f"Expected all cocoon/context-rewrite/restore-points endpoints, got {documented}"
    missing = documented - registered
    assert not missing, f"Documented endpoints missing from ui_server.app.routes: {sorted(missing)}"
