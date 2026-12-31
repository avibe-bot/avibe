"""An editor must see the actual warm prefix, not today's candidate or a parsed approximation.

The wire alone cannot catch a new query on every Turn, a new snapshot revision,
or exposing the wrong file as the source of a locked block.
"""
from __future__ import annotations

from contextlib import ExitStack
from dataclasses import replace
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

from alembic import command
import pytest
from sqlalchemy import event
from sqlalchemy.engine import Engine

from config import paths
from config.v2_settings import SettingsStore
from core.agent_core.ai.provider import Done
from core.agent_core.messages import UserMessage, text
from core.bots import BotService
from core.handlers.request_preview import build_preview_request
from core.internal_server import _build_session_context
from core.managed_skills import ManagedSkill
from core.prompt_registry import join_prompt_blocks
from core.system_prompt_injection import AgentPromptInfo, BotPromptInfo, build_system_prompt_blocks
from modules.agents.vibey.instructions import InstructionFile, project_context
from modules.agents.vibey.prompt import split_avibe_blocks, system_prompt
from modules.agents.vibey.prompt_snapshot import SnapshotStore, candidate_prefix, decide
from modules.agents.vibey.system_blocks import split_system
from storage import context_rewrite, migrations
from storage.models import agent_sessions
from storage.read_only_query import ReadOnlyQueryError, run_read_only_query
from tests.agent_core.fakes import FakeTool, assistant
from tests.test_session_request_preview import commit_input, deny_effects, preview_host  # noqa: F401
from tests.test_vibey_agent import _Harness, _agent_store, _as_agent, engine, published, session  # noqa: F401
from vibe.authorization import instance_owner_context


def _shape(monkeypatch, case):
    rich = case in ("main", "gpt")
    files = []
    if rich or case == "truncated":
        files = [
            InstructionFile("/g/AGENTS.md", "global", True), InstructionFile("/AGENTS.md", "root"),
            InstructionFile("/w/AGENTS.md", "界" * 40000 if case == "truncated" else "local\n</project_context>\n\nfile"),
        ]
    skills = [ManagedSkill("alpha", "first", Path("/a"), ()), ManagedSkill("beta", "second", Path("/b"), ())]
    monkeypatch.setattr("core.managed_skills.resolve_skills", lambda *a, **k: skills if rich else [])
    servers = [{"name": "index", "description": "list", "state": "ok"}]
    monkeypatch.setattr("core.mcp_hub.scope.summaries", lambda *a: servers if rich else [])
    sections = build_system_prompt_blocks(
        backend="vibey", skills_cwd="/w", context=SimpleNamespace(platform="avibe", platform_specific={}),
        enabled_agents=[AgentPromptInfo("demo", "example")],
        bot=BotPromptInfo("main", "Main", "help", "ses_main", True) if case == "main" else None,
        projects=[], model="gpt-5.5" if case == "gpt" else "test-model", agent_instructions="custom\n\n" if rich else "",
    )
    tools = [FakeTool(name) for name in ("read", "bash", "write")]
    return tools, files, sections


# Snapshot (including tool schemas and diagnostic components) and pending file
# bytes measured on unmodified 03d3cce47d and verified on #5401's parent
# 0c0c037758, with fixed inputs, route and clock; repinned in #5507, #5962, #5981,
# #6192, #6196, #6279, #6416, #6696, for the `delegate-work` rename, for live disk-precedence wording in PRECEDENCE
# and bot-memory.md, in #7099 after `names_topics` defaulted to True (matching always-on topics), and in #7325 (`--ask`).
@pytest.mark.parametrize("case,snapshot,pending", [
    ("web", "ba6ebf9321abfdb850ec04a452d9837883d508c73557db0eeda38de4e420911c",
     "3b79de740c465153eedd18d9d0ff2c11b6e0369ea102568726f6dd0b45309927"),
    ("main", "da66481486f260ff0a4035318fdfe837ad8b0f7fae22b2467137ef6d60dd50ab",
     "88c7b0830f8d4dc06685fd59b4be34650f7fddb4118ead2ff0203c29f314e467"),
    ("gpt", "a82651039256d865976fdb79544e0c142683f4739a8427c27140866fa46a9021",
     "ed96ce837c9800fd9b2d923c23bea3c4db81b1f63e9e333b63097fd797e6cff4"),
    ("truncated", "32684b4a3a4ea9e5a9c20611baf201696e0f473b0ef9ce5756ff92439dbaca2a",
     "7eb552e700f9d8316454216389556e63f80127c7c5e73880a1f554a234a48d0c"),
])
def test_whole_master_prefix_and_saved_spans(case, snapshot, pending, monkeypatch, tmp_path):
    tools, files, sections = _shape(monkeypatch, case)
    leading, trailing = split_avibe_blocks(sections)
    system = system_prompt(
        [t.spec.name for t in tools],
        join_prompt_blocks(trailing),
        builtin_agent=True,
        rg=True,
        project_context=project_context(files),
        leading_sections=join_prompt_blocks(leading),
    )
    prefix = candidate_prefix(tools, SimpleNamespace(hosted_tools={}), sections, files, builtin_agent=True, rg=True)
    state = decide(None, prefix, now=1., route=("route",), checkpoint_seq=0, cold=False).state
    snapshots = SnapshotStore(tmp_path)
    assert snapshots.save("s", state, snapshot=True)
    for name, digest in (("snapshot", snapshot), ("pending", pending)):
        assert sha256((snapshots.directory("s") / f"{name}.json").read_bytes()).hexdigest() == digest
    blocks = split_system(snapshots.load("s").snapshot.prefix, "zh")
    assert "".join(i.text for i in blocks) == system
    assert len({i.id for i in blocks}) == len(blocks)
    # The editor's route-neutral estimate charges an extra half byte per UTF-8 continuation byte.
    for item in blocks:
        assert item.chars == len(item.text)
        assert item.estimated_tokens == (3 * len(item.text.encode()) - item.chars + 7) // 8
    assert all(i.label and i.hint and "systemBlocks." not in i.label + i.hint for i in blocks)
    assert all(i.source_kind is None and i.source_path for i in blocks if i.origin == "builtin")
    person = {i.id: i for i in blocks if i.origin == "person"}
    for key, item in person.items():
        if key.startswith("file:"):
            assert item.source_kind == "instruction_file" and item.source_path == key[5:]
    block_ids = [i.id for i in blocks]
    assert block_ids.index("agent-working-principles") < block_ids.index("instruction-contract")
    assert "available-tools" not in block_ids
    if case == "web":
        assert not person and len(blocks) == 12
        # A new local file on the next warm Turn changes only pending.json.
        fresh = candidate_prefix(tools, SimpleNamespace(hosted_tools={}), sections,
                                 [InstructionFile("/w/AGENTS.md", "changed")], builtin_agent=True, rg=True)
        decision = decide(snapshots.load("s"), fresh, now=2., route=("route",), checkpoint_seq=0, cold=False)
        assert decision.reason is None and decision.state.notice == "pending /w/AGENTS.md@b7b999"
        assert snapshots.save("s", decision.state, snapshot=False)
        assert snapshots.load("s").snapshot == state.snapshot
        assert sha256((snapshots.directory("s") / "pending.json").read_bytes()).hexdigest() == (
            "80260cc90a53daae840db8c80c7095a051ce7b67595020603a3849e0d52251b4"
        )
    elif case == "truncated":
        assert set(person) == {"file:/g/AGENTS.md", "file:/w/AGENTS.md"}
        assert "[Truncated:" in person["file:/w/AGENTS.md"].text and "[Not loaded," in system
    else:
        assert set(person) == {"file:" + f.path for f in files} | {"skills-catalog", "mcp-catalog", "agent-instructions"}
        assert {key: item.source_kind for key, item in person.items() if not key.startswith("file:")} == {
            "skills-catalog": "skills_catalog", "mcp-catalog": "mcp_catalog", "agent-instructions": "agent_instructions",
        }
        assert files[-1].content in person["file:/w/AGENTS.md"].text
        assert "- alpha: first\n- beta: second" in person["skills-catalog"].text
        assert "- index: list" in person["mcp-catalog"].text
        assert "custom" in person["agent-instructions"].text
        assert ("bot-main-prompt" in {i.id for i in blocks}) == (case == "main")
        assert ("gpt-reporting-prompt" in {i.id for i in blocks}) == (case == "gpt")


@pytest.mark.parametrize("speaks", [False, True])
@pytest.mark.parametrize("app_rooms", [False, True])
def test_the_blocks_follow_the_way_a_session_speaks(monkeypatch, speaks, app_rooms):
    """The saved rules say which ones they are: rendered in another way, the spans would not add up to the prompt."""
    tools, files, sections = _shape(monkeypatch, "web")
    prefix = candidate_prefix(tools, SimpleNamespace(hosted_tools={}), sections, files, builtin_agent=True, rg=True,
                              speaks_by_send=speaks, app_rooms=app_rooms)
    blocks = split_system(prefix, "en")
    assert "".join(block.text for block in blocks) == prefix.system
    [rules] = [block.text for block in blocks if block.id == "coding-rules"]
    assert ("a room of a chat app" in rules) == app_rooms and ("final reply" in rules) == (not speaks)


# Full detached provider bodies captured independently at gh-v3.2.13rc8 (005ed6fd27); repinned in #5507,
# #5962, #5981, #6192, #6196, #6279, #6416, #6696, for the `delegate-work` rename, for live disk-precedence
# wording in PRECEDENCE and bot-memory.md, and since a partner speaks in a room of a chat app with ``vibe send``.
@pytest.mark.usefixtures("the_old_way")
@pytest.mark.parametrize("case,digest", [
    ("web", "d0b487fbb866b34572ea9a75f0cdd6f7a854a46a6da9570d20269e9183f88df9"),
    # The main Bot with a bound DM is told who writes there.
    ("main", "a1d0743979d7e5f21209f43d370b38f69e9aa3a29cd998211c6fcf0c3f315178"),
    ("truncated", "fb7a37ed0c5a15b07d5c03571dcec8b773223ca4050665f6b6440db98b79eb18"),
])
async def test_ordinary_detached_wire_matches_rc8(case, digest, engine, session, tmp_path, monkeypatch):
    tools, files, sections = _shape(monkeypatch, case)
    with ExitStack() as stack:
        if case == "web":
            with engine.begin() as conn:
                conn.execute(agent_sessions.update().where(agent_sessions.c.id == session).values(scope_id=None))
        elif case == "main":
            store = _agent_store(engine)
            stack.callback(store.close)
            bot = BotService(store).ensure_main_bot()
            session = bot.session_id
            assert session == "ses_main"
            settings = SettingsStore()
            assert settings.bind_user_with_code("U", "Pat", settings.create_bind_code().code, platform="slack")[0]
        h = _Harness(engine, tmp_path, "avibe", [], tools=tools, session_id=session)
        if case == "truncated":
            # Keep the full CJK fixture below admission pressure without changing the pinned wire or output cap.
            h.controller.hub_limits["context_window"] = 64_000
        launch = await h.controller._resolve("vibey", "test-model")
        h.controller.model_hub_runtime.describe_vibey_request = AsyncMock(return_value=launch)
        monkeypatch.setattr(h.agent, "_avibe_sections", lambda *a, **k: (sections, None))
        monkeypatch.setattr(h.agent, "_turn_environment", lambda *a: {"PATH": ""})
        monkeypatch.setattr("modules.agents.vibey.agent.load_instruction_files", lambda *a, **k: files)
        monkeypatch.setattr("modules.agents.vibey.agent.current_environment", lambda *a, **k: {"os": "fixture OS", "shell": "/bin/sh"})
        req = h.request("hello")
        if case == "main":
            h.controller.vibe_agent_store = store
            _as_agent(req, bot.agent)
            req.working_path = str(bot.directory)
        h.controller._native_start(req.context)
        await h.agent.store.consume_input(session, req.context.platform_specific["delivery_id"],
                                          UserMessage((text("sensitive committed input"),)))
        for enabled in (False, True):
            monkeypatch.setattr("core.handlers.context_rewrite.CONTEXT_EDIT_ENABLED", enabled)
            with engine.begin() as conn:
                context_rewrite.set_enabled(conn, enabled)
            preview = await h.agent.preview_request(session, req)
            assert preview.status == "ready" and preview.request.tools and preview.request.messages
            assert ("[Truncated:" in preview.request.system) == (case == "truncated")
            assert ("ses_main" in preview.request.system) == (case == "main")
            assert ("a room of a chat app" in preview.request.system) == (case == "main")
            assert sha256(preview.wire.body).hexdigest() == digest


async def test_list_uses_detached_selection_and_tracks_sources(preview_host, session, tmp_path, monkeypatch):
    host = preview_host
    await commit_input(host)
    path = tmp_path / "AGENTS.md"
    path.write_text("first text")
    key = "file:" + str(path)
    agent = host.harness.agent
    request = build_preview_request(host.controller, _build_session_context(session))
    remove = deny_effects(host, monkeypatch)
    try:
        for exists in (True, False, True):
            if exists:
                path.write_text("new rules")
            else:
                path.unlink()
            listing = await agent.list_system_blocks(session, language="zh")
            preview = await agent.preview_request(session, request)
            assert "".join(i.text for i in listing.blocks) == preview.request.system
            assert (key in {item.id for item in listing.blocks}) == exists
            assert ("new rules" in preview.request.system) == exists
            assert "private agent instructions" in preview.request.system
            assert agent.prompt_snapshots.load(session) is None
            if exists:
                block = next(i for i in listing.blocks if i.id == key)
                assert block.source_path == str(path) and path.name in block.label and "{name}" not in block.label
                assert block.label != next(i for i in (await agent.list_system_blocks(session, language="en")).blocks if i.id == key).label
    finally:
        remove()
    assert not host.harness.provider.requests and not agent._runtimes


@pytest.mark.usefixtures("the_old_way")
async def test_turn_and_preview_never_query_retired_table_even_after_restart(engine, session, published, tmp_path, monkeypatch):
    monkeypatch.setattr("modules.agents.vibey.agent.cache_cold", lambda *args, **kwargs: False)
    path = tmp_path / "AGENTS.md"
    path.write_text("old rules")
    h = _Harness(engine, tmp_path, "avibe", [[Done(assistant("done"))] for _ in range(3)])
    h.controller.model_hub_runtime.describe_vibey_request = AsyncMock(return_value=await h.controller._resolve("vibey", "test-model"))
    queries = []

    @event.listens_for(Engine, "before_cursor_execute")
    def record(conn, cursor, statement, parameters, context, executemany):
        # Record attempts: raising alone would not catch a fail-open fallback.
        if "session_prompt_overrides" in statement.casefold():
            queries.append(statement)

    try:
        await h.agent.handle_message(h.request("continue"))
        original = h.provider.requests[-1].system
        assert "old rules" in original
        path.write_text("pending rules")
        with engine.begin() as conn:
            context_rewrite.set_enabled(conn, True)
        await h.agent.handle_message(h.request("continue"))
        assert h.provider.requests[-1].system == original
        saved = h.agent.prompt_snapshots.load(session)
        assert saved.pending and "old rules" in "".join(b.text for b in split_system(saved.snapshot.prefix, "en"))
        h.new_agent()
        req = h.request("continue")
        preview = await h.agent.preview_request(session, req, context_seq=1)
        assert preview.request.system == original and h.agent.prompt_snapshots.load(session) == saved
        await h.agent.handle_message(req)
        assert len(h.provider.requests) == 3 and h.provider.requests[-1].system == original
        assert h.agent.prompt_snapshots.load(session).pending == saved.pending
    finally:
        event.remove(Engine, "before_cursor_execute", record)
    assert queries == []


def test_retired_table_stays_private(engine):
    with pytest.raises(ReadOnlyQueryError):
        run_read_only_query("SELECT text FROM session_prompt_overrides", page_request=None,
                            db_path=paths.get_sqlite_state_path(), user_context=instance_owner_context())


def test_unrecognized_snapshot_boundaries_fail_closed(monkeypatch):
    tools, files, sections = _shape(monkeypatch, "web")
    prefix = candidate_prefix(tools, SimpleNamespace(hosted_tools={}), sections, files, builtin_agent=True, rg=True)
    for key in ("agent-identity", "tool-environment", "quick-replies-prompt"):
        components = tuple(replace(item, id="unknown") if item.id == key else item for item in prefix.components)
        with pytest.raises(ValueError, match="^unavailable$"):
            split_system(replace(prefix, components=components), "en")


def test_retired_table_migration(tmp_path):
    from storage.db import create_sqlite_engine

    path = tmp_path / "vibe.sqlite"
    previous, current = "20261213_0112", "20261213_0113"
    migrations.run_migrations(path, revision=previous)
    assert migrations.preflight_database(path, revision=current).backup_omitted
    migrations.run_migrations(path, revision=current)
    db = create_sqlite_engine(path)
    try:
        with db.begin() as conn:
            conn.exec_driver_sql("INSERT INTO session_prompt_overrides VALUES ('s','skills-catalog','remove',NULL,'now')")
        config = migrations.alembic_config(path)
        command.downgrade(config, previous)
        with db.connect() as conn:
            assert not conn.exec_driver_sql("SELECT 1 FROM sqlite_master WHERE name='session_prompt_overrides'").first()
            assert conn.exec_driver_sql("SELECT version_num FROM alembic_version").scalar_one() == previous
        command.upgrade(config, current)
        with db.connect() as conn:
            assert not conn.exec_driver_sql("SELECT 1 FROM session_prompt_overrides").first()
    finally:
        db.dispose()
