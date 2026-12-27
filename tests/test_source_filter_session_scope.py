"""Information cocoon selection contracts not covered by the existing hook executor tests.

Protect upgrade/downgrade scope, owner-only discovery, mutation merge semantics and
first-Turn identity binding. Regressions must not widen the affected Session set.
All databases, config and hooks belong to pytest's isolated home.
"""

from __future__ import annotations

import asyncio
import copy
import json

import pytest
from sqlalchemy import event

from config.v2_config import ModelHubHostedToolConfig, ModelHubSourceFilterPolicy
from core.handlers.model_hub import ModelHubError
from core.handlers.model_hub.rpc import dispatch_model_hub_rpc
from core.handlers.model_hub.source_filter import hook_dir
from core.handlers.model_hub.turn_gateway import ModelHubTurnGateway
from core.services.sessions import list_source_filter_sessions, source_filter_session_entries, source_filter_session_eligible
from modules.agents.model_hub import ModelHubRuntimeRouter
from storage.db import get_cached_sqlite_engine
from storage.importer import ensure_sqlite_state
from storage.models import agent_sessions, agents, state_meta
from tests.test_model_hub_api import _remote_model_hub_client, _service
from tests.test_model_hub_search_chain import answers, owner as search_owner, wire
from tests.test_model_hub_l3 import _source
from tests.test_model_hub_vibey_consumer import _vibey_service
from tests.ui_server_test_helpers import csrf_headers, remote_peer
from vibe import model_hub_client, ui_server
from vibe.authorization import AuthorizationContext, InstanceAuthorizationError

PATH = "/api/settings/experimental/source-filter"
OWNER = AuthorizationContext(instance_role="owner")
NOW = "2026-11-29T12:00:00Z"


@pytest.fixture
def catalog():
    ensure_sqlite_state()
    engine = get_cached_sqlite_engine()

    def insert(session_id, *, title="Same title", backend="vibey", visibility="foreground", status="active", **extra):
        with engine.begin() as conn:
            conn.execute(agent_sessions.insert().values(
                id=session_id, scope_id=None, agent_backend=backend, agent_variant="default",
                session_anchor=session_id, native_session_id="", title=title, status=status,
                visibility=visibility, metadata_json="{}", created_at=NOW, updated_at=NOW, last_active_at=NOW,
                **extra,
            ))

    insert("sesSelected")
    insert("sesUnselected")
    insert("sesChild", visibility="background")
    insert("sesOther", backend="antigravity")
    insert("sesArchived", status="archived")
    insert("sesSystem", visibility="system")
    insert("ses_main", title="Main Bot")
    insert("sesMissingAgent", agent_id="agent_removed")
    return engine, insert


@pytest.mark.parametrize("legacy,enabled,scope", [(None, False, "selected"), (False, False, "selected"),
                                                  (True, True, "all"), ("true", False, "selected")])
def test_legacy_upgrade_preserves_global_true_but_new_enable_defaults_selected(legacy, enabled, scope):
    raw = {"source_filter": legacy} if legacy is not None else {}
    setting = ModelHubHostedToolConfig.from_payload(raw, tool="web_search")
    assert setting.effective_source_filter.to_payload() == {"enabled": enabled, "scope": scope, "session_ids": []}


@pytest.mark.parametrize("scope,enabled", [("selected", True), ("selected", False), ("all", True), ("all", False)])
def test_policy_round_trip_and_old_release_shadow_never_widens_selected_scope(scope, enabled):
    policy = ModelHubSourceFilterPolicy(enabled, scope, ("sesSelected",))
    setting = ModelHubHostedToolConfig(source_filter=True, source_filter_policy=policy)
    saved = setting.to_payload()
    assert ModelHubHostedToolConfig.from_payload(saved, tool="web_search").effective_source_filter == policy
    # This is the released reader's grammar: it ignores unknown policy fields.
    old_enabled = saved.get("source_filter", False)
    assert old_enabled is (enabled and scope == "all")
    # An older writer drops the new key. Upgrading again must not restore a wider scope.
    old_saved = {"source_filter": old_enabled} if old_enabled else {}
    upgraded = ModelHubHostedToolConfig.from_payload(old_saved, tool="web_search")
    assert upgraded.effective_source_filter.enabled is old_enabled


@pytest.mark.parametrize("bad", [None, True, {}, {"enabled": True, "scope": "unknown", "session_ids": []},
    {"enabled": True, "scope": "selected", "session_ids": "sesSelected"},
    {"enabled": True, "scope": "selected", "session_ids": [None]},
    {"enabled": True, "scope": "selected", "session_ids": ["  sesSelected"]},
    {"enabled": True, "scope": "selected", "session_ids": [], "extra": 1}])
def test_damaged_policy_disables_instead_of_falling_back_to_legacy_all(bad):
    raw = {"enabled": True, "source_filter": True, "source_filter_policy": bad, "prefer_native": False}
    setting = ModelHubHostedToolConfig.from_payload(raw, tool="web_search")
    assert not setting.effective_source_filter.enabled
    assert not setting.source_filter
    assert setting.enabled and setting.prefer_native is False
    assert "source_filter" not in setting.to_payload()


def test_candidates_search_background_bot_nonvibey_and_pagination(catalog):
    engine, insert = catalog
    insert("sesPercent", title="100%_literal")
    with engine.connect() as conn:
        first = list_source_filter_sessions(conn, limit=2, authorization_context=OWNER)
        second = list_source_filter_sessions(conn, limit=2, page=2, authorization_context=OWNER)
        assert first["next_page"] == 2 and second["next_page"] is None
        ids = [entry["id"] for entry in first["sessions"] + second["sessions"]]
        assert len(ids) == len(set(ids)) == 4
        assert set(ids) == {"sesSelected", "sesUnselected", "ses_main", "sesPercent"}
        assert next(entry for entry in first["sessions"] + second["sessions"] if entry["id"] == "ses_main")["kind"] == "bot"
        search = list_source_filter_sessions(conn, q="same", authorization_context=OWNER)["sessions"]
        assert "sesChild" not in {entry["id"] for entry in search}
        unsupported = next(entry for entry in search if entry["id"] == "sesOther")
        assert not unsupported["selectable"] and unsupported["inactive_reason"] == "unsupported_backend"
        assert [entry["id"] for entry in list_source_filter_sessions(conn, q="sesChi", authorization_context=OWNER)["sessions"]] == ["sesChild"]
        assert "sesChild" in {entry["id"] for entry in list_source_filter_sessions(conn, include_background=True, authorization_context=OWNER)["sessions"]}
        assert list_source_filter_sessions(conn, q="sesSystem", include_background=True, authorization_context=OWNER)["sessions"] == []
        assert [entry["id"] for entry in list_source_filter_sessions(conn, q="%_", authorization_context=OWNER)["sessions"]] == ["sesPercent"]
        selected = source_filter_session_entries(conn, ["sesArchived", "sesGone", "sesOther", "sesSystem", "sesMissingAgent"], authorization_context=OWNER)
        assert [entry["inactive_reason"] for entry in selected] == ["archived", "unavailable", "unsupported_backend", "unavailable", "unavailable"]
        assert selected[3]["title"] is None  # System metadata must not leak via a saved id either.
        assert len(list_source_filter_sessions(conn, authorization_context=AuthorizationContext(instance_role="member"))["sessions"]) == 4
        assert len(source_filter_session_entries(conn, ["sesSelected"], authorization_context=AuthorizationContext(instance_role="member"))) == 1
        for role in ("viewer", "editor"):
            with pytest.raises(InstanceAuthorizationError):
                list_source_filter_sessions(conn, authorization_context=AuthorizationContext(instance_role=role))
            with pytest.raises(InstanceAuthorizationError):
                source_filter_session_entries(conn, ["sesSelected"], authorization_context=AuthorizationContext(instance_role=role))


@pytest.mark.asyncio
async def test_agent_lifecycle_and_key_bounded_runtime_eligibility(catalog, tmp_path):
    engine, insert = catalog
    with engine.begin() as conn:
        conn.execute(agents.insert().values(
            id="agent_scope", name="Scoped Agent", normalized_name="scoped-agent", backend="vibey", enabled=1,
            source="user", metadata_json="{}", created_at=NOW, updated_at=NOW,
        ))
    insert("sesAgent", agent_id="agent_scope", agent_name="Scoped Agent")
    legacy_ids = []
    for index, spelling in enumerate(("Scoped Agent", "scoped-agent", "SCOPED-AGENT", "Scoped.Agent")):
        session_id = f"sesAgentLegacy{index}"
        insert(session_id, agent_name=spelling)
        legacy_ids.append(session_id)
    insert("sesUnpinned", backend="")
    with engine.begin() as conn:
        conn.execute(state_meta.insert().values(key="default_agent_name", value_json='"Scoped Agent"', updated_at=NOW))
        entries = source_filter_session_entries(conn, ["sesUnpinned"], authorization_context=OWNER)
        assert entries[0]["backend"] == "vibey" and entries[0]["selectable"]
        assert "sesUnpinned" in {item["id"] for item in list_source_filter_sessions(conn, authorization_context=OWNER)["sessions"]}
    # Discovery, saved status and PUT admission must agree with the runtime's
    # supported legacy-name normalization, including punctuation, not just case.
    with engine.connect() as conn:
        entries = source_filter_session_entries(conn, legacy_ids, authorization_context=OWNER)
        assert all(item["selectable"] for item in entries)
        found = list_source_filter_sessions(conn, q="sesAgentLegacy", authorization_context=OWNER)["sessions"]
        assert {item["id"] for item in found if item["selectable"]} == set(legacy_ids)
    service, _, _ = _service(tmp_path)
    saved = await service.set_source_filter({"session_ids": legacy_ids})
    assert saved["eligible_count"] == len(legacy_ids)
    reads = []

    def capture(conn, cursor, statement, parameters, context, executemany):
        if statement.startswith("SELECT"):
            reads.append((statement, parameters))

    event.listen(engine, "before_cursor_execute", capture)
    try:
        with engine.connect() as conn:
            assert source_filter_session_eligible(conn, "sesAgent")
            for session_id in legacy_ids:
                assert source_filter_session_eligible(conn, session_id)
    finally:
        event.remove(engine, "before_cursor_execute", capture)
    with engine.connect() as conn:
        for statement, parameters in reads:
            plan = [row[3] for row in conn.exec_driver_sql("EXPLAIN QUERY PLAN " + statement, parameters)]
            assert any("SEARCH agent_sessions" in step and "id=?" in step for step in plan), plan
            assert not any("SCAN agent_sessions" in step or "SCAN agents" in step or "TEMP B-TREE" in step for step in plan), plan
    for change, reason in (({"enabled": 0}, "unavailable"),
                           ({"enabled": 1, "backend": "codex"}, "unsupported_backend")):
        with engine.begin() as conn:
            conn.execute(agents.update().where(agents.c.id == "agent_scope").values(**change))
            assert not source_filter_session_eligible(conn, "sesAgent")
            assert source_filter_session_entries(conn, ["sesAgent"], authorization_context=OWNER)[0]["inactive_reason"] == reason
    # Archiving an Agent is not archiving its Sessions. Existing references keep
    # exactly the usability granted by the shared runtime policy.
    for was_enabled in (True, False):
        metadata = {"_avibe_archive": {"was_enabled": was_enabled}}
        with engine.begin() as conn:
            conn.execute(agents.update().where(agents.c.id == "agent_scope").values(
                backend="vibey", enabled=0, archived_at=NOW, metadata_json=json.dumps(metadata),
            ))
            assert source_filter_session_eligible(conn, "sesAgent") is was_enabled
    insert("ses_scope", agent_id="agent_scope", title="Scope Bot")
    with engine.begin() as conn:
        conn.execute(agents.update().where(agents.c.id == "agent_scope").values(
            backend="vibey", enabled=1, archived_at=None,
            metadata_json=json.dumps({"bot": {"handle": "scope"}}),
        ))
        assert source_filter_session_eligible(conn, "ses_scope")
        assert source_filter_session_entries(conn, ["ses_scope"], authorization_context=OWNER)[0]["kind"] == "bot"
        conn.execute(agents.update().where(agents.c.id == "agent_scope").values(
            metadata_json=json.dumps({"bot": {"handle": "scope", "removed_at": NOW}}),
        ))
        assert not source_filter_session_eligible(conn, "ses_scope")
        assert source_filter_session_eligible(conn, "sesAgent")  # Removing a Bot does not disable its ordinary Agent Sessions.
        assert list_source_filter_sessions(conn, q="ses_scope", authorization_context=OWNER)["sessions"] == []
        assert source_filter_session_entries(conn, ["ses_scope"], authorization_context=OWNER)[0]["inactive_reason"] == "unavailable"


@pytest.mark.parametrize("visibility", ["foreground", "background"])
def test_runtime_owned_identity_stays_hidden_before_visibility_repair(catalog, visibility):
    """The reserved notice row can look ordinary until lazy repair; visibility is not its identity."""
    from storage.agent_session_rows import WORKSPACE_NOTICE_SESSION_ID

    engine, insert = catalog
    insert(WORKSPACE_NOTICE_SESSION_ID, title="Private runtime notices", visibility=visibility)
    with engine.connect() as conn:
        assert list_source_filter_sessions(
            conn, q=WORKSPACE_NOTICE_SESSION_ID, include_background=True, authorization_context=OWNER,
        )["sessions"] == []
        entry = source_filter_session_entries(conn, [WORKSPACE_NOTICE_SESSION_ID], authorization_context=OWNER)[0]
        assert entry["status"] == "unavailable" and entry["title"] is None and entry["backend"] is None
        assert not source_filter_session_eligible(conn, WORKSPACE_NOTICE_SESSION_ID)


@pytest.mark.parametrize("metadata", ["not-json", "[]", "null"])
def test_damaged_agent_metadata_disables_only_its_filtering(catalog, tmp_path, metadata):
    """A readable legacy Agent must not make the new SQL overlay abort ordinary Turn preflight."""
    engine, insert = catalog
    with engine.begin() as conn:
        conn.execute(agents.insert().values(
            id="agent_damaged", name="Damaged Agent", normalized_name="damaged-agent", backend="vibey", enabled=1,
            source="user", metadata_json=metadata, created_at=NOW, updated_at=NOW,
        ))
    insert("sesDamaged", agent_id="agent_damaged")
    service, store, _ = _service(tmp_path)
    config = store.load()
    config.hosted_tools["web_search"] = ModelHubHostedToolConfig(
        source_filter_policy=ModelHubSourceFilterPolicy(True, "all", ("sesDamaged",)),
    )
    assert not service.freeze_turn_hosted_tools(config, session_id="sesDamaged").source_filter
    assert service.freeze_turn_hosted_tools(config, session_id="sesSelected").source_filter
    with engine.connect() as conn:
        saved = source_filter_session_entries(conn, ["sesDamaged"], authorization_context=OWNER)[0]
        assert saved["inactive_reason"] == "unavailable" and not saved["selectable"]
        candidates = list_source_filter_sessions(conn, authorization_context=OWNER)["sessions"]
        assert "sesDamaged" not in {item["id"] for item in candidates}
        assert "sesSelected" in {item["id"] for item in candidates}
        searched = list_source_filter_sessions(conn, q="sesDamaged", authorization_context=OWNER)["sessions"]
        assert len(searched) == 1 and not searched[0]["selectable"]


def test_unicode_title_search_filters_before_paging_and_escapes_wildcards(catalog):
    """SQLite's ASCII-only ILIKE misses real title matches and can yield incorrect pages."""
    engine, insert = catalog
    insert("sesUnicodeA", title="Équipe Straße %_\\notes")
    insert("sesUnicodeB", title="éQUIPE STRASSE %_\\notes")
    insert("sesUnicodeBackground", title="Équipe Straße %_\\notes", visibility="background")
    insert("sesUnicodeDecoy", title="Équipe Straße XXnotes")
    with engine.connect() as conn:
        first = list_source_filter_sessions(conn, q="équipe strasse %_\\", limit=1, authorization_context=OWNER)
        second = list_source_filter_sessions(conn, q="ÉQUIPE STRASSE %_\\", limit=1, page=2, authorization_context=OWNER)
        assert [row["id"] for row in first["sessions"] + second["sessions"]] == ["sesUnicodeB", "sesUnicodeA"]
        assert first["next_page"] == 2 and second["next_page"] is None
        included = list_source_filter_sessions(conn, q="ÉQUIPE STRASSE %_\\", include_background=True, authorization_context=OWNER)
        assert {row["id"] for row in included["sessions"]} == {"sesUnicodeA", "sesUnicodeB", "sesUnicodeBackground"}


def test_list_source_filter_sessions_projects_runtime_status_and_context_edited(catalog):
    engine, insert = catalog
    insert("sesIdlePlain", title="Plain Idle")
    insert("sesBusyEdited", title="Busy Edited")
    with engine.begin() as conn:
        conn.execute(
            agent_sessions.update()
            .where(agent_sessions.c.id == "sesBusyEdited")
            .values(agent_status="running", metadata_json='{"context_edited": true, "secret_note": "hidden"}')
        )
        conn.execute(
            agent_sessions.update()
            .where(agent_sessions.c.id == "sesIdlePlain")
            .values(metadata_json='{"context_edited": 1}')
        )
    with engine.connect() as conn:
        rows = {row["id"]: row for row in list_source_filter_sessions(conn, authorization_context=OWNER)["sessions"]}
    assert rows["sesBusyEdited"]["agent_status"] == "running"
    assert rows["sesBusyEdited"]["context_edited"] is True
    assert "metadata_json" not in rows["sesBusyEdited"]
    assert rows["sesIdlePlain"]["agent_status"] == "idle"
    assert "context_edited" not in rows["sesIdlePlain"]


@pytest.mark.asyncio
async def test_partial_saves_empty_scope_lifecycle_and_no_config_collateral(tmp_path, catalog):
    engine, _ = catalog
    service, store, adapter = _service(tmp_path)
    original = copy.deepcopy(store.load().to_payload())
    state = await service.set_source_filter({"enabled": True, "mode": "scripts"})
    assert state["enabled"] and state["scope"] == "selected" and state["eligible_count"] == 0
    assert not service.freeze_turn_hosted_tools(store.load(), session_id="sesUnselected").source_filter
    state = await service.set_source_filter({"session_ids": ["sesSelected", "sesSelected", "ses_main"]})
    assert state["session_ids"] == ["sesSelected", "ses_main"] and state["eligible_count"] == 2
    with engine.begin() as conn:
        conn.execute(agent_sessions.update().where(agent_sessions.c.id == "sesSelected").values(status="archived", title="Renamed"))
    state = await service.set_source_filter({"enabled": False})
    assert state["session_ids"] == ["sesSelected", "ses_main"]
    assert state["selected_count"] == 2 and state["eligible_count"] == 1
    assert state["selected_sessions"][0]["title"] == "Renamed"
    # Existing invalid entries may be retained or removed, but new invalid entries are refused atomically.
    await service.set_source_filter({"session_ids": ["sesSelected", "ses_main"]})
    before = copy.deepcopy(store.load().to_payload())
    for patch in ({"enabled": True, "session_ids": ["sesGone"]}, {"scope": "all", "session_ids": ["sesOther"]},
                  {"session_ids": ["sesSystem"]}, {"session_ids": ["sesArchived"]}, {}, {"enabled": 1},
                  {"scope": None}, {"session_ids": None}, {"unexpected": True}):
        with pytest.raises(ModelHubError) as error:
            await service.set_source_filter(patch)
        assert error.value.code == "invalid_parameter"
        assert store.load().to_payload() == before
    await service.set_source_filter({"scope": "all"})
    await service.set_source_filter({"enabled": True})
    assert service.freeze_turn_hosted_tools(store.load(), session_id="sesUnselected").source_filter
    assert not service.freeze_turn_hosted_tools(store.load(), session_id="sesSelected").source_filter  # archived
    assert not service.freeze_turn_hosted_tools(store.load(), session_id="sesOther").source_filter
    assert not service.freeze_turn_hosted_tools(store.load()).source_filter  # detached preview has no Session
    await service.set_source_filter({"scope": "selected", "session_ids": []})
    assert not service.freeze_turn_hosted_tools(store.load(), session_id="sesUnselected").source_filter
    final = store.load().to_payload()
    # Only the web_search experiment overlay was written; no model, route or executor rewrite/sync.
    final["hosted_tools"].pop("web_search")
    assert final.pop("hosted_tools") == {}
    assert final == original
    assert adapter.synced == []


@pytest.mark.asyncio
async def test_overlapping_partial_updates_do_not_clobber_other_fields(tmp_path, catalog, monkeypatch):
    """A queued toggle must merge the selection saved while it waited, not an old snapshot."""
    service, store, _ = _service(tmp_path)
    entered, release = asyncio.Event(), asyncio.Event()
    save = service._save_config
    first = True

    async def held_save(config, **kwargs):
        nonlocal first
        if first:
            first = False
            entered.set()
            await release.wait()
        await save(config, **kwargs)

    monkeypatch.setattr(service, "_save_config", held_save)
    select = asyncio.create_task(service.set_source_filter({"session_ids": ["sesSelected"]}))
    await asyncio.wait_for(entered.wait(), 2)
    toggle = asyncio.create_task(service.set_source_filter({"enabled": True}))
    release.set()
    await asyncio.gather(select, toggle)
    assert store.load().hosted_tools["web_search"].effective_source_filter.to_payload() == {
        "enabled": True,
        "scope": "selected",
        "session_ids": ["sesSelected"],
        "mode": "simple",
        "simple": {"tools": ["web_search", "web_fetch"], "model": "", "effort": None, "prompt": "", "on_failure": "block"},
    }


@pytest.mark.asyncio
async def test_only_selected_turn_runs_real_search_hooks(tmp_path, catalog, monkeypatch):
    """Selector → frozen Turn → real script. Unselected calls preserve both query and result."""
    from core.handlers.model_hub.source_filter import hook_dir

    folder = hook_dir()
    folder.mkdir(parents=True)
    (folder / "before_search.py").write_text(
        'import json, sys\nr=json.load(sys.stdin)\n'
        'json.dump({"action":"replace","args":{"query":r["args"]["query"]+" selected"}},sys.stdout)\n',
    )
    (folder / "after_search.py").write_text(
        'import json, sys\nr=json.load(sys.stdin)\n'
        'r["output"]["result"]["results"][0]["title"]="changed"\n'
        'json.dump({"action":"replace","output":r["output"]},sys.stdout)\n',
    )
    service = search_owner(tmp_path)
    await service.set_source_filter({"enabled": True, "mode": "scripts", "session_ids": ["sesSelected"]})
    calls = answers(monkeypatch, service, wire(), wire())
    for session_id, expected_query, expected_title in (
        ("sesSelected", "query selected", "changed"), ("sesUnselected", "query", "Title"),
    ):
        turn = service.freeze_turn_hosted_tools(service.store.load(), session_id=session_id)
        result = await service.run_hosted_tool("web_search", {"arguments": {"query": "query"}}, turn=turn)
        assert calls[-1][4]["query"] == expected_query
        assert result["record"]["sources"][0]["title"] == expected_title
    assert len(calls) == 2


@pytest.mark.asyncio
async def test_real_router_freezes_identity_once_for_web_and_local_hooks(tmp_path, catalog):
    source = _source("src_primary01", "Primary", vendor="openai", protocol="openai_responses", model_id="gpt-6-astra")
    service = _vibey_service(tmp_path, [source])
    await service.set_source_filter({"enabled": True, "mode": "scripts", "session_ids": ["sesSelected"]})
    gateway = ModelHubTurnGateway(service)
    router = ModelHubRuntimeRouter(service=service, turn_gateway=gateway)
    try:
        selected = await router.resolve_hop("menu-alias", process_scope="vibey:sesSelected", turn_id="turn-selected")
        frozen = gateway.correlation.turn_hosted_tools("turn-selected")
        assert frozen.source_filter and frozen.prefer_native is False
        assert selected["hosted_tools"]["web_search"]["native"] == "unsupported"
        assert router.local_source_filter_hooks("turn-selected") is service.source_filter_hooks
        for session_id in ("sesUnselected", "sesChild", "sesOther", "sesGone"):
            await router.resolve_hop("menu-alias", process_scope=f"vibey:{session_id}", turn_id=f"turn-{session_id}")
            assert not gateway.correlation.turn_hosted_tools(f"turn-{session_id}").source_filter
            assert router.local_source_filter_hooks(f"turn-{session_id}") is None
        await service.set_source_filter({"session_ids": []})
        again = await router.resolve_hop("menu-alias", process_scope="vibey:sesSelected", turn_id="turn-selected")
        assert gateway.correlation.turn_hosted_tools("turn-selected") is frozen
        assert again["hosted_tools"]["web_search"]["native"] == "unsupported"
        settled = router.settle_turn("turn-selected", settled_by="test", ts=NOW)
        if settled is not None:
            await settled
        await router.resolve_hop("menu-alias", process_scope="vibey:sesSelected", turn_id="turn-next")
        assert not gateway.correlation.turn_hosted_tools("turn-next").source_filter
        assert router.local_source_filter_hooks("turn-next") is None
    finally:
        await gateway.close()


@pytest.mark.parametrize("role", ["owner", "member", "editor", "viewer"])
def test_http_rpc_preserves_partial_payload_and_owner_boundary(tmp_path, catalog, monkeypatch, role):
    service, store, _ = _service(tmp_path)
    folder = hook_dir()
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "before_search.py").write_text(
        'import json, sys\njson.dump({"action": "block", "reason": "owner note"}, sys.stdout)\n', encoding="utf-8",
    )
    asyncio.run(service.source_filter_hooks.run("before_search", {"v": 1, "hook": "before_search", "args": {}}))
    calls = []

    async def rpc(operation, payload=None):
        calls.append((operation, payload))
        return await dispatch_model_hub_rpc(service, operation, payload or {})

    monkeypatch.setattr(model_hub_client, "_rpc", rpc)
    monkeypatch.setattr(ui_server, "_model_hub_service", lambda: model_hub_client.ModelHubRemoteService())
    client, origin = _remote_model_hub_client(tmp_path, role=role)
    headers = csrf_headers(client, base_url=origin)
    options = {"base_url": origin, "environ_base": remote_peer(), "headers": headers}
    allowed = role in {"owner", "member", "editor"}
    for path in (PATH, PATH + "/sessions?q=sesSel&include_background=false&page=1&limit=2"):
        response = client.get(path, **options)
        assert response.status_code == (200 if allowed else 403)
        if allowed and path == PATH:
            state = response.get_json()["hooks"]["before_search"]
            assert state["last_block"]["reason"] == "owner note" and state["last_failure"] is None
        else:
            assert b"owner note" not in response.content
    response = client.put(PATH, json={"enabled": True, "session_ids": ["sesSelected"]}, **options)
    assert response.status_code == (200 if allowed else 403)
    if not allowed:
        assert calls == []
        return
    assert response.get_json()["hooks"]["before_search"]["last_block"]["reason"] == "owner note"
    assert response.get_json()["session_ids"] == ["sesSelected"]
    assert calls[-1] == ("set_source_filter", {"enabled": True, "session_ids": ["sesSelected"]})
    assert client.put(PATH, json={"scope": "all"}, **options).status_code == 200
    assert client.get(PATH, **options).get_json()["session_ids"] == ["sesSelected"]
    assert client.get(PATH + "/sessions?include_background=maybe", **options).status_code == 400
    assert client.put(PATH, json={"enabled": False}, base_url=origin, environ_base=remote_peer()).status_code == 403
    assert store.load().hosted_tools["web_search"].effective_source_filter.enabled
