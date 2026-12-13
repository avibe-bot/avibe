"""An editor must see the actual warm prefix, not today's candidate or a parsed approximation.

The old snapshot tests only checked freshness, not block boundaries, edit persistence,
transaction ownership or isolation from the read-only query surface.
"""
from __future__ import annotations

from dataclasses import replace
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

from alembic import command
import pytest
from sqlalchemy import select

from config import paths
from core.agent_core.ai.provider import Done
from core.handlers.request_preview import build_preview_request
from core.internal_server import _build_session_context
from core.managed_skills import ManagedSkill
from core.prompt_registry import join_prompt_blocks
from core.system_prompt_injection import AgentPromptInfo, BotPromptInfo, build_system_prompt_blocks
from modules.agents.vibey.instructions import InstructionFile, project_context
from modules.agents.vibey.prompt import system_prompt
from modules.agents.vibey.prompt_snapshot import SnapshotStore, candidate_prefix, decide
from modules.agents.vibey.system_blocks import split_system
from storage import context_rewrite, migrations, prompt_overrides as store
from storage.models import agent_sessions
from storage.read_only_query import ReadOnlyQueryError, run_read_only_query
from storage.sessions_service import RECLAIM_PAUSE, _delete_agent_session_rows
from tests.agent_core.fakes import FakeTool, assistant
from tests.test_session_request_preview import commit_input, deny_effects, preview_host  # noqa: F401
from tests.test_vibey_agent import _Harness, _SCOPES, _insert_session, engine, published, session  # noqa: F401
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
# bytes measured on unmodified 03d3cce47d, with fixed inputs, route and clock.
@pytest.mark.parametrize("case,snapshot,pending", [
    ("web", "eb88750dafafc84a093d49f61dbb32104a4d9459e3795177a6f6fa04d24a738b",
     "bb4d3f73cda41a38ab5cad675adfe9e81e86f3e5d043b40c50c379ef6525bad8"),
    ("main", "7e51d16bef4c469cdec387333aa81de856f1ac0a8abd620638d6d5bed15b548f",
     "3d2f4c2da84ac803e42bca8be24a60839fbc5c3f0d28d0e7336586d2e53b8477"),
    ("gpt", "71dc7d74baf44b00549f828c5b7c23fd3766cdf2f41a47d904411cbb7fc72652",
     "cb8da4e1200f991abc704ed5fb51608d65e7ef4ceb8177e98e0bc34d1d00f193"),
    ("truncated", "20c53dbe327948ba95cd3d86e872b6b6d89adfcd4a6d2a9bbc7d233b8735de56",
     "cc78b834844b83a42b2de171bec7b09573b5784c3cb2a84f522bca00519c4d1f"),
])
def test_whole_master_prefix_and_saved_spans(case, snapshot, pending, monkeypatch, tmp_path):
    tools, files, sections = _shape(monkeypatch, case)
    system = system_prompt([t.spec.name for t in tools], join_prompt_blocks(sections), builtin_agent=True,
                           rg=True, project_context=project_context(files))
    prefix = candidate_prefix(tools, SimpleNamespace(hosted_tools={}), sections, files, builtin_agent=True, rg=True)
    state = decide(None, prefix, now=1., route=("route",), checkpoint_seq=0, cold=False).state
    snapshots = SnapshotStore(tmp_path)
    assert snapshots.save("s", state, snapshot=True)
    for name, digest in (("snapshot", snapshot), ("pending", pending)):
        assert sha256((snapshots.directory("s") / f"{name}.json").read_bytes()).hexdigest() == digest
    blocks = split_system(snapshots.load("s").snapshot.prefix, "zh")
    assert "".join(i.text for i in blocks) == system
    assert len({i.id for i in blocks}) == len(blocks)
    assert all(i.chars == len(i.text) and i.estimated_tokens == (len(i.text.encode()) + 3) // 4 for i in blocks)
    assert all(i.label and i.hint and "systemBlocks." not in i.label + i.hint for i in blocks)
    assert all(i.edit_text is None and i.source_path for i in blocks if i.origin == "builtin")
    person = {i.id: i for i in blocks if i.origin == "person"}
    if case == "web":
        assert not person and len(blocks) == 13
    elif case == "truncated":
        assert set(person) == {"file:/g/AGENTS.md", "file:/w/AGENTS.md"}
        assert "[Truncated:" in person["file:/w/AGENTS.md"].text and "[Not loaded," in system
    else:
        assert set(person) == {"file:" + f.path for f in files} | {"skills-catalog", "mcp-catalog", "agent-instructions"}
        assert person["file:/w/AGENTS.md"].edit_text == files[-1].content
        assert person["skills-catalog"].edit_text == "- alpha: first\n- beta: second"
        assert person["mcp-catalog"].edit_text == "- index: list"
        assert person["agent-instructions"].edit_text == "custom\n\n"
        assert ("bot-main-prompt" in {i.id for i in blocks}) == (case == "main")
        assert ("gpt-reporting-prompt" in {i.id for i in blocks}) == (case == "gpt")


async def test_ordinary_detached_wire_matches_master(engine, session, tmp_path, monkeypatch):
    tools, files, sections = _shape(monkeypatch, "web")
    h = _Harness(engine, tmp_path, "avibe", [], tools=tools)
    h.controller.model_hub_runtime.describe_vibey_request = AsyncMock(return_value=await h.controller._resolve("vibey", "test-model"))
    monkeypatch.setattr(h.agent, "_avibe_sections", AsyncMock(return_value=(sections, None)))
    monkeypatch.setattr(h.agent, "_turn_environment", lambda *a: {"PATH": ""})
    monkeypatch.setattr("modules.agents.vibey.agent.load_instruction_files", lambda *a, **k: files)
    monkeypatch.setattr("modules.agents.vibey.agent.current_environment", lambda *a, **k: {"os": "fixture OS", "shell": "/bin/sh"})
    req = h.request("hello")
    h.controller._native_start(req.context)
    await commit_input(SimpleNamespace(harness=h, request=req))
    # Full master provider body, including tools, instructions and committed input.
    # Enabling the editor alone must not opt a Session into a different request.
    for enabled in (False, True):
        monkeypatch.setattr('core.handlers.context_rewrite.CONTEXT_EDIT_ENABLED', enabled)
        with engine.begin() as conn:
            context_rewrite.set_enabled(conn, enabled)
        preview = await h.agent.preview_request(session, req)
        assert sha256(preview.wire.body).hexdigest() == "8b18ac9b377af546860f305ca303faf6d694f3cf133ec70838fd36ecf94ab455"


async def test_list_uses_detached_selection_and_reports_absent_sources(preview_host, engine, session, tmp_path, monkeypatch):
    host = preview_host
    await commit_input(host)
    path = tmp_path / "AGENTS.md"
    path.write_text("first text")
    key = "file:" + str(path)
    agent = host.harness.agent
    request = build_preview_request(host.controller, _build_session_context(session))
    with engine.begin() as conn:
        store.set_override(conn, session, key, "replace", "local text")
        store.set_override(conn, session, "agent-instructions", "remove")
    remove = deny_effects(host, monkeypatch)
    try:
        for exists in (True, False, True):
            if exists:
                path.write_text("new rules")
            else:
                path.unlink()
            listing = await agent.list_system_blocks(session, language="zh")
            preview = await agent.preview_request(session, request)
            assert len(listing.overrides) == 2 and listing.inert_ids == (set() if exists else {key})
            assert "".join(i.text for i in listing.blocks) == preview.request.system
            assert ("local text" in preview.request.system) == exists
            assert "new rules" not in preview.request.system and "private agent instructions" not in preview.request.system
            assert agent.prompt_snapshots.load(session) is None
            if exists:
                block = next(i for i in listing.blocks if i.id == key)
                assert block.source_path == str(path) and path.name in block.label and "{name}" not in block.label
                assert block.label != next(i for i in (await agent.list_system_blocks(session, language="en")).blocks if i.id == key).label
    finally:
        remove()
    assert not host.harness.provider.requests and not agent._runtimes


async def test_warm_turn_refresh_restart_clear_and_missing_store(engine, session, published, tmp_path, monkeypatch, caplog):
    monkeypatch.setattr("modules.agents.vibey.agent.cache_cold", lambda *args, **kwargs: False)
    path = tmp_path / "AGENTS.md"
    key = "file:" + str(path)
    path.write_text("old rules")
    h = _Harness(engine, tmp_path, "avibe", [[Done(assistant("done"))] for _ in range(8)])
    h.controller.model_hub_runtime.describe_vibey_request = AsyncMock(return_value=await h.controller._resolve("vibey", "test-model"))

    async def turn():
        await h.agent.handle_message(h.request("continue"))
        return h.provider.requests[-1].system

    original = await turn()
    path.write_text("pending rules")
    assert await turn() == original
    saved = h.agent.prompt_snapshots.load(session)
    assert saved.pending and "old rules" in "".join(b.text for b in split_system(saved.snapshot.prefix, "en"))
    with engine.begin() as conn:
        store.set_override(conn, session, key, "replace", "pinned rules")
    h.new_agent()
    req = h.request("continue")
    preview = await h.agent.preview_request(session, req, context_seq=1)
    assert "pinned rules" in preview.request.system and h.agent.prompt_snapshots.load(session) == saved
    await h.agent.handle_message(req)
    pinned = h.provider.requests[-1].system
    assert pinned == preview.request.system and "pending rules" not in pinned
    path.write_text("third rules")
    h.new_agent()
    assert await turn() == pinned and not h.agent.prompt_snapshots.load(session).pending
    with engine.begin() as conn:
        store.clear_override(conn, session, key)
    assert "third rules" in await turn()
    with engine.begin() as conn:
        store.set_override(conn, session, key, "remove")
    assert str(path) not in await turn()
    with engine.begin() as conn:
        conn.exec_driver_sql("DROP TABLE session_prompt_overrides")
    assert migrations.background_tables_ready()
    h.new_agent()
    assert "third rules" in await turn()
    assert "prompt overrides unavailable" in caplog.text
    with engine.begin() as conn:
        conn.exec_driver_sql("CREATE TABLE session_prompt_overrides (unreadable TEXT)")
    assert "third rules" in await turn() and len(h.provider.requests) == 8


def test_store_transaction_privacy_and_tier_one_even_when_system_is_equal(engine, session, monkeypatch):
    tools, files, sections = _shape(monkeypatch, "gpt")
    with engine.begin() as conn:
        _insert_session(conn, "ses_other", _SCOPES["avibe"])
        for key in ("agent-identity", "instruction-contract", "bot-identity-prompt", "skills-more-notice", "unknown"):
            with pytest.raises(ValueError, match="locked_block"):
                store.set_override(conn, session, key, "remove")
        for action, text in (("replace", ""), ("remove", "x"), ("unknown", None)):
            with pytest.raises(ValueError, match="invalid_change"):
                store.set_override(conn, session, "agent-instructions", action, text)
    with engine.connect() as conn:
        store.set_override(conn, session, "agent-instructions", "remove")
        conn.rollback()
        assert not store.list_overrides(conn, session)
    with engine.begin() as conn:
        def build():
            return candidate_prefix(tools, SimpleNamespace(hosted_tools={}), sections, files, builtin_agent=True, rg=True,
                                    catalog={"source": "live"}, overrides=store.list_overrides(conn, session))

        original = build()
        store.set_override(conn, session, "agent-instructions", "replace", "custom")
        pinned = build()
        assert original.system == pinned.system
        state = decide(None, original, now=1., route=(), checkpoint_seq=0, cold=False).state
        assert decide(state, pinned, now=2., route=(), checkpoint_seq=0, cold=False).reason == "tier1"
        store.set_override(conn, session, "agent-instructions", "replace", "alternate")
        store.set_override(conn, session, "skills-catalog", "replace", "- changed")
        store.set_override(conn, session, "mcp-catalog", "remove")
        edited = build()
        assert edited.catalog is None and "- changed" in edited.system and "- alpha: first" not in edited.system
        assert "- index: list" not in edited.system and edited.system.endswith("# Agent\n\nalternate")
        assert "".join(i.text for i in split_system(edited, "en")) == edited.system
        assert not store.list_overrides(conn, "ses_other")
        assert len(store.list_overrides(conn, session)) == 3
    with pytest.raises(ReadOnlyQueryError):
        run_read_only_query("SELECT text FROM session_prompt_overrides", page_request=None,
                            db_path=paths.get_sqlite_state_path(), user_context=instance_owner_context())
    with engine.begin() as conn:
        query = select(agent_sessions.c.id).where(agent_sessions.c.id == session)
        _delete_agent_session_rows(conn, query, reclaim_mode=RECLAIM_PAUSE, reclaim_reason=None)
        assert not store.list_overrides(conn, session)


def test_oversubscribed_replacement_is_inert_with_real_omission_size():
    # A partial edit would direct the model to read a file containing different text.
    local = InstructionFile("/w/AGENTS.md", "original")
    edit = store.Override("file:" + local.path, "replace", "edited" * 1000, "now")

    def build(size):
        files = [InstructionFile("/g/AGENTS.md", "g" * size, True), local]
        return candidate_prefix((), SimpleNamespace(hosted_tools={}), [], files,
                                builtin_agent=True, rg=False, overrides=[edit])

    for size in (60000, 70000):
        prefix = build(size)
        assert prefix.inert_ids == {edit.block_id}
        assert edit.block_id not in {b.id for b in split_system(prefix, "en")}
        assert "/w/AGENTS.md (8 bytes)" in prefix.system and "edited" not in prefix.system
    prefix = build(20)
    assert not prefix.inert_ids and edit.text in prefix.system


def test_override_write_validation_and_archival(engine, session):
    with engine.begin() as conn:
        for key in (None, 4, [], "file:/a\x00b", "file:/a\udc00"):
            with pytest.raises(ValueError, match="^invalid_change$"):
                store.set_override(conn, session, key, "remove")
            with pytest.raises(ValueError, match="^invalid_change$"):
                store.clear_override(conn, session, key)
        for body in (None, 4, "a\x00b", "a\ud800"):
            with pytest.raises(ValueError, match="^invalid_change$"):
                store.set_override(conn, session, "skills-catalog", "replace", body)
        with pytest.raises(ValueError, match="^limit$"):
            store.set_override(conn, session, "skills-catalog", "replace", "é" * 32769)
        with pytest.raises(ValueError, match="^limit$"):
            store.set_override(conn, session, "file:/" + "d" * 65536, "remove")
        store.set_override(conn, session, "skills-catalog", "replace", "é" * 32768)
        conn.execute(agent_sessions.update().where(agent_sessions.c.id == session).values(status="archived"))
        with pytest.raises(ValueError, match="^archived$"):
            store.set_override(conn, session, "skills-catalog", "remove")
        with pytest.raises(ValueError, match="^archived$"):
            store.clear_override(conn, session, "skills-catalog")
        assert store.list_overrides(conn, session)[0].text == "é" * 32768


def test_unrecognized_snapshot_boundaries_fail_closed(monkeypatch):
    tools, files, sections = _shape(monkeypatch, "web")
    prefix = candidate_prefix(tools, SimpleNamespace(hosted_tools={}), sections, files, builtin_agent=True, rg=True)
    for key in ("agent-identity", "tool-environment", "quick-replies-prompt"):
        components = tuple(replace(item, id="unknown") if item.id == key else item for item in prefix.components)
        with pytest.raises(ValueError, match="^unavailable$"):
            split_system(replace(prefix, components=components), "en")


def test_migration_and_turn_query_plan(tmp_path):
    from storage.db import create_sqlite_engine

    path = tmp_path / "vibe.sqlite"
    previous, current = "20261213_0112", "20261213_0113"
    migrations.run_migrations(path, revision=previous)
    assert migrations.preflight_database(path, revision=current).backup_omitted
    migrations.run_migrations(path, revision=current)
    db = create_sqlite_engine(path)
    try:
        with db.begin() as conn:
            plan = " ".join(row[3] for row in conn.exec_driver_sql("EXPLAIN QUERY PLAN " + store._LIST, ("s",)))
            assert "SEARCH" in plan and "session_id=?" in plan and "SCAN " not in plan and "TEMP B-TREE" not in plan
            conn.exec_driver_sql("INSERT INTO session_prompt_overrides VALUES ('s','skills-catalog','remove',NULL,'now')")
        config = migrations.alembic_config(path)
        command.downgrade(config, previous)
        with db.connect() as conn:
            assert not conn.exec_driver_sql("SELECT 1 FROM sqlite_master WHERE name='session_prompt_overrides'").first()
            assert conn.exec_driver_sql("SELECT version_num FROM alembic_version").scalar_one() == previous
        command.upgrade(config, current)
        with db.connect() as conn:
            assert not store.list_overrides(conn, "s")
    finally:
        db.dispose()
