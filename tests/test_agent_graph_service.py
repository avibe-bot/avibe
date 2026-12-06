"""Unit tests for ``core.services.agent_graph`` (the run-graph assembly).

Seeds a real SQLite state DB with a spawn chain, a callback, task/watch
triggers, a standalone session, an ended session, and an out-of-window
session, then asserts the frozen contract §3 payload
(``docs/plans/agents-run-graph-contract.md``): node status/liveness, scope vs
标准 standalone bucketing, spawn/callback/trigger edge aggregation, window
filter, project filter, live-only mode, node cap + truncation, and
visibility emission + background filtering.
"""

from __future__ import annotations

import json
import sqlite3
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core.services import agent_graph
from core.vibe_agents import VibeAgentStore
from storage.db import create_sqlite_engine
from storage.importer import ensure_sqlite_state
from storage.models import agent_runs, agent_sessions, run_definitions, scope_settings, scopes

NOW = datetime(2026, 7, 23, 2, 0, 0, tzinfo=timezone.utc)
PROJECT_ID = "proj_x"
PROJECT_SCOPE = f"avibe::project::{PROJECT_ID}"


def _z(dt: datetime) -> str:
    """Session-style timestamp: ``…Z`` second granularity."""
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def _run_iso(dt: datetime) -> str:
    """Run-style timestamp: ``.isoformat()`` with ``+00:00`` (mixed-format DB)."""
    return dt.isoformat()


@pytest.fixture()
def isolated_state(monkeypatch, tmp_path):
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    ensure_sqlite_state()
    yield tmp_path


def _insert_scope(conn) -> None:
    conn.execute(
        scopes.insert().values(
            id=PROJECT_SCOPE,
            platform="avibe",
            scope_type="project",
            native_id=PROJECT_ID,
            parent_scope_id=None,
            display_name="vibe-remote",
            native_type="project",
            is_private=0,
            supports_threads=1,
            metadata_json="{}",
            first_seen_at=_z(NOW - timedelta(days=10)),
            last_seen_at=_z(NOW),
            updated_at=_z(NOW),
        )
    )


def _insert_session(conn, session_id, *, scope_id, backend="claude", title=None,
                    created=None, last_active=None, status="active",
                    visibility="foreground") -> None:
    created = created or (NOW - timedelta(hours=2))
    conn.execute(
        agent_sessions.insert().values(
            id=session_id,
            scope_id=scope_id,
            agent_id=None,
            agent_name=backend,
            agent_backend=backend,
            agent_variant="default",
            model="claude-fable-5" if backend == "claude" else "gpt-5.3-codex",
            reasoning_effort="high",
            session_anchor=session_id,
            workdir=f"/tmp/{session_id}",
            native_session_id=session_id,
            title=title,
            status=status,
            agent_status="idle",
            visibility=visibility,
            metadata_json="{}",
            created_at=_z(created),
            updated_at=_z(last_active or created),
            last_active_at=_z(last_active or created),
        )
    )


def _insert_run(conn, run_id, *, session_id, status="succeeded", run_type="agent",
                created=None, source_kind=None, source_actor=None, definition_id=None,
                callback_session_id=None, callback_status=None, started=None, completed=None,
                parent_run_id=None, callback_run_id=None, metadata=None) -> None:
    created = created or (NOW - timedelta(hours=1))
    conn.execute(
        agent_runs.insert().values(
            id=run_id,
            definition_id=definition_id,
            run_type=run_type,
            status=status,
            source_kind=source_kind,
            source_actor=source_actor,
            parent_run_id=parent_run_id,
            agent_name=None,
            agent_id=None,
            agent_backend=None,
            model=None,
            reasoning_effort=None,
            session_policy=None,
            session_id=session_id,
            legacy_session_key=None,
            post_to=None,
            deliver_key=None,
            prompt=None,
            message=None,
            message_payload_json=None,
            result_text=None,
            result_payload_json=None,
            message_ids_json=None,
            callback_session_id=callback_session_id,
            callback_status=callback_status,
            callback_error=None,
            callback_run_id=callback_run_id,
            callback_completed_at=None,
            cancel_requested=0,
            cancel_requested_at=None,
            pid=None,
            exit_code=None,
            error=None,
            stdout=None,
            stderr=None,
            created_at=_run_iso(created),
            started_at=_run_iso(started or created),
            completed_at=_run_iso(completed) if completed else None,
            # Mirror production: updated_at is bumped to the latest transition
            # time (start, then completion), never left at creation time.
            updated_at=_run_iso(completed or started or created),
            metadata_json=json.dumps(metadata or {}),
        )
    )


def test_graph_uses_definition_then_each_visible_bindings_own_snapshot(isolated_state):
    from storage import assistant_history, configured_assistants as registry

    store = VibeAgentStore()
    try:
        with store.engine.begin() as conn:
            route = registry.create(conn, name="At binding", verified=registry.CheckedCommand("peer", False, []))
            for sid in ("ses_direct", "ses_worker", "ses_legacy"):
                _insert_session(conn, sid, scope_id=None, backend=route)
                _insert_run(conn, "run_" + sid, session_id=sid)
            conn.execute(agent_sessions.update().where(agent_sessions.c.id == "ses_worker").values(agent_name="Worker"))
            for sid in ("ses_direct", "ses_worker"):
                assistant_history.remember_binding(conn, sid)
            registry.change(conn, route, name="Renamed", enabled=False)

        def graph():
            return _nodes_by_id(agent_graph.build_graph(live_agents=[], now=NOW, engine=store.engine))

        nodes = graph()
        assert nodes["ses_direct"]["agent_display_name"] == "Renamed"
        assert nodes["ses_worker"]["backend_display_name"] == "Renamed"
        with store.engine.begin() as conn:
            registry.remove(conn, route)
        nodes = graph()
        assert nodes["ses_direct"]["agent_display_name"] == "At binding"
        assert nodes["ses_direct"]["agent_name"] == route
        assert nodes["ses_worker"]["agent_display_name"] == "Worker"
        assert nodes["ses_worker"]["backend_display_name"] == "At binding"
        assert nodes["ses_legacy"]["agent_display_name"] is None
        assert nodes["ses_legacy"]["agent_display_state"] == "removed"
        assert all("metadata_json" not in node for node in nodes.values())
    finally:
        store.close()


def test_graph_projects_archived_agent_display_name(isolated_state) -> None:
    store = VibeAgentStore()
    try:
        original = store.create(name="pm", backend="claude")
        store.create(name="zz-fallback", backend="claude")
        archived = store.archive(original.name)
        assert archived is not None
        with store.engine.begin() as conn:
            _insert_session(conn, "ses_archived_agent", scope_id=None)
            conn.execute(
                agent_sessions.update()
                .where(agent_sessions.c.id == "ses_archived_agent")
                .values(
                    agent_id=original.id,
                    agent_name=archived.archived_name,
                )
            )
            _insert_run(
                conn,
                "run_archived_agent",
                session_id="ses_archived_agent",
                created=NOW - timedelta(minutes=5),
            )

        payload = agent_graph.build_graph(live_agents=[], now=NOW, engine=store.engine)

        node = _nodes_by_id(payload)["ses_archived_agent"]
        assert node["agent_name"] == archived.archived_name
        assert node["agent_display_name"] == "pm"
    finally:
        store.close()


def _insert_definition(conn, definition_id, *, definition_type="scheduled",
                       name=None, cron=None, run_at=None, enabled=1) -> None:
    conn.execute(
        run_definitions.insert().values(
            id=definition_id,
            definition_type=definition_type,
            name=name,
            agent_name=None,
            session_policy=None,
            session_id=None,
            legacy_session_key=None,
            prompt=None,
            message=None,
            message_payload_json=None,
            schedule_type="cron" if cron else ("at" if run_at else None),
            cron=cron,
            run_at=run_at,
            timezone="UTC",
            command_json=None,
            shell_command=None,
            prefix=None,
            cwd=None,
            mode=None,
            timeout_seconds=None,
            lifetime_timeout_seconds=None,
            retry_exit_codes_json=None,
            retry_delay_seconds=None,
            post_to=None,
            deliver_key=None,
            enabled=enabled,
            deleted_at=None,
            created_at=_run_iso(NOW - timedelta(days=1)),
            updated_at=_run_iso(NOW - timedelta(days=1)),
            last_started_at=None,
            last_finished_at=None,
            last_event_at=None,
            last_run_at=None,
            last_error=None,
            last_exit_code=None,
            last_run_id=None,
            metadata_json="{}",
        )
    )


@pytest.fixture()
def seeded(isolated_state):
    """A representative graph:

    - ses_root (project, live active) spawns ses_child_a (live idle, 2 runs)
      and ses_child_b (ended, succeeded).
    - ses_child_a reports back to ses_root (callback pending).
    - ses_standalone (scope NULL, ended failed) — a root of its own.
    - ses_triggered (project, ended) fired by scheduled task def_daily (2 runs).
    - ses_old (project) has a run 3 days ago — outside the 24h window.
    """
    engine = create_sqlite_engine()
    with engine.begin() as conn:
        _insert_scope(conn)
        _insert_session(conn, "ses_root", scope_id=PROJECT_SCOPE, backend="claude", title="Root PM")
        _insert_session(conn, "ses_child_a", scope_id=PROJECT_SCOPE, backend="codex", title="Backend lane")
        _insert_session(conn, "ses_child_b", scope_id=PROJECT_SCOPE, backend="claude", title="Frontend lane")
        _insert_session(conn, "ses_standalone", scope_id=None, backend="codex", title="Standalone")
        _insert_session(conn, "ses_triggered", scope_id=PROJECT_SCOPE, backend="claude", title="Daily draft")
        _insert_session(conn, "ses_queued", scope_id=PROJECT_SCOPE, backend="claude", title="Queued lane")
        _insert_session(conn, "ses_old", scope_id=PROJECT_SCOPE, backend="claude", title="Old",
                        created=NOW - timedelta(days=3), last_active=NOW - timedelta(days=3))

        _insert_definition(conn, "def_daily", name="Daily draft", cron="17 10 * * *")

        # spawn ses_root → ses_child_a (2 runs); the latest also callbacks to root
        _insert_run(conn, "run_a1", session_id="ses_child_a", source_kind="agent",
                    source_actor="ses_root", created=NOW - timedelta(minutes=40))
        _insert_run(conn, "run_a2", session_id="ses_child_a", source_kind="agent",
                    source_actor="ses_root", callback_session_id="ses_root",
                    callback_status="pending", created=NOW - timedelta(minutes=20))
        # spawn ses_root → ses_child_b (1 run); it also *routes* a callback to root
        # but with NULL callback_status (sync-delegated) — A4 ⇒ no callback edge.
        _insert_run(conn, "run_b1", session_id="ses_child_b", source_kind="agent",
                    source_actor="ses_root", status="succeeded", callback_session_id="ses_root",
                    callback_status=None, created=NOW - timedelta(minutes=30),
                    completed=NOW - timedelta(minutes=18))
        # queued (accepted-but-not-started) non-live run — A5 ⇒ shows in Active.
        _insert_run(conn, "run_q1", session_id="ses_queued", status="queued",
                    created=NOW - timedelta(minutes=5))
        # standalone root, its own failed run
        _insert_run(conn, "run_s1", session_id="ses_standalone", status="failed",
                    created=NOW - timedelta(minutes=50))
        # scheduled trigger def_daily → ses_triggered (2 runs)
        _insert_run(conn, "run_t1", session_id="ses_triggered", run_type="scheduled",
                    definition_id="def_daily", created=NOW - timedelta(hours=6))
        _insert_run(conn, "run_t2", session_id="ses_triggered", run_type="scheduled",
                    definition_id="def_daily", created=NOW - timedelta(hours=2))
        # out-of-window run
        _insert_run(conn, "run_old", session_id="ses_old", created=NOW - timedelta(days=3))
    return engine


LIVE = [
    {"session_id": "ses_root", "state": "active", "elapsed_seconds": 1560.0, "backend": "claude"},
    {"session_id": "ses_child_a", "state": "idle", "elapsed_seconds": 12.0, "backend": "codex"},
]


def _nodes_by_id(payload):
    return {n["session_id"]: n for n in payload["nodes"]}


def _edge(payload, kind, src, dst):
    for e in payload["edges"]:
        if e["kind"] == kind and e["from"] == src and e["to"] == dst:
            return e
    return None


# ── happy-path assembly ──────────────────────────────────────────────────────


def test_history_payload_shape(seeded):
    payload = agent_graph.build_graph(live_agents=LIVE, window="24h", now=NOW, engine=seeded)
    assert payload["ok"] is True
    assert payload["window"] == "24h"
    assert payload["generated_at"].endswith("Z")
    assert payload["truncated"] is False

    nodes = _nodes_by_id(payload)
    # ses_old is outside the 24h window and not live → excluded.
    assert set(nodes) == {
        "ses_root", "ses_child_a", "ses_child_b", "ses_standalone", "ses_triggered", "ses_queued",
    }


def test_live_and_ended_status(seeded):
    nodes = _nodes_by_id(agent_graph.build_graph(live_agents=LIVE, now=NOW, engine=seeded))
    assert nodes["ses_root"]["live"] is True
    assert nodes["ses_root"]["status"] == "active"
    assert nodes["ses_root"]["elapsed_seconds"] == 1560.0
    assert nodes["ses_child_a"]["live"] is True
    assert nodes["ses_child_a"]["status"] == "idle"
    # ended nodes take the latest run outcome and are not live
    assert nodes["ses_child_b"]["live"] is False
    assert nodes["ses_child_b"]["status"] == "succeeded"
    assert nodes["ses_standalone"]["status"] == "failed"
    assert nodes["ses_child_b"]["elapsed_seconds"] is None


def test_scope_vs_standalone(seeded):
    nodes = _nodes_by_id(agent_graph.build_graph(live_agents=LIVE, now=NOW, engine=seeded))
    assert nodes["ses_triggered"]["project_id"] == PROJECT_ID
    assert nodes["ses_triggered"]["scope_label"] == "vibe-remote"
    assert nodes["ses_triggered"]["platform"] == "avibe"
    # standalone: NULL scope ⇒ every scope field null (独立 bucket)
    assert nodes["ses_standalone"]["scope_id"] is None
    assert nodes["ses_standalone"]["project_id"] is None
    assert nodes["ses_standalone"]["scope_label"] is None
    assert nodes["ses_standalone"]["platform"] is None


def test_every_node_openable_in_chat(seeded):
    nodes = _nodes_by_id(agent_graph.build_graph(live_agents=LIVE, now=NOW, engine=seeded))
    assert all(n["openable_in_chat"] for n in nodes.values())


def test_private_agent_run_scope_is_internal(isolated_state):
    # A private ``vibe agent run`` session on the legacy private_agent_run
    # pseudo-scope must render as an internal run: no platform/scope label/
    # project, and not openable in chat (mirrors running-agents enrichment).
    engine = create_sqlite_engine()
    try:
        with engine.begin() as conn:
            conn.execute(
                scopes.insert().values(
                    id="slack::private::pv1", platform="slack", scope_type="private",
                    native_id="pv1", parent_scope_id=None, display_name="internal-run",
                    native_type="private_agent_run", is_private=1, supports_threads=0,
                    metadata_json="{}", first_seen_at=_z(NOW), last_seen_at=_z(NOW), updated_at=_z(NOW),
                )
            )
            _insert_session(conn, "ses_priv", scope_id="slack::private::pv1", backend="codex",
                            title="Internal run")
            _insert_run(conn, "run_p1", session_id="ses_priv", status="succeeded",
                        created=NOW - timedelta(minutes=10))
        node = _nodes_by_id(agent_graph.build_graph(live_agents=[], now=NOW, engine=engine))["ses_priv"]
        assert node["platform"] is None
        assert node["scope_label"] is None
        assert node["project_id"] is None
        assert node["openable_in_chat"] is False
    finally:
        engine.dispose()


def test_window_includes_recently_completed_run(isolated_state):
    # A run created before the 24h cutoff but completed inside it must keep its
    # session in the window (recent activity, not just creation time).
    engine = create_sqlite_engine()
    try:
        with engine.begin() as conn:
            _insert_session(conn, "ses_lr", scope_id=None, backend="claude", title="Long run")
            _insert_run(conn, "run_lr", session_id="ses_lr", status="succeeded",
                        created=NOW - timedelta(days=3), completed=NOW - timedelta(minutes=10))
        nodes = _nodes_by_id(agent_graph.build_graph(live_agents=[], now=NOW, engine=engine, window="24h"))
        assert "ses_lr" in nodes
    finally:
        engine.dispose()


def test_callback_delivery_is_not_spawn_but_directed_child_is(isolated_state):
    # A callback delivery has its own source_kind, while an agent-authored child
    # aimed at the same target remains an independent delegation.
    engine = create_sqlite_engine()
    try:
        with engine.begin() as conn:
            _insert_session(conn, "ses_caller", scope_id=None, backend="claude", title="Caller")
            _insert_session(conn, "ses_callee", scope_id=None, backend="codex", title="Callee")
            _insert_run(conn, "run_deleg", session_id="ses_callee", source_kind="agent",
                        source_actor="ses_caller", callback_session_id="ses_caller",
                        callback_status="sent", callback_run_id="run_callback",
                        created=NOW - timedelta(minutes=30))
            _insert_run(conn, "run_callback", session_id="ses_caller", source_kind="callback",
                        source_actor="run_deleg", parent_run_id="run_deleg",
                        created=NOW - timedelta(minutes=20))
            _insert_run(conn, "run_directed", session_id="ses_caller", source_kind="agent",
                        source_actor="ses_callee", parent_run_id="run_deleg",
                        created=NOW - timedelta(minutes=10))
        payload = agent_graph.build_graph(live_agents=[], now=NOW, engine=engine)
        forward = _edge(payload, "spawn", "ses_caller", "ses_callee")
        directed = _edge(payload, "spawn", "ses_callee", "ses_caller")
        callback = _edge(payload, "callback", "ses_callee", "ses_caller")
        assert forward is not None
        assert directed is not None
        assert directed["run_count"] == 1
        assert directed["last_run_id"] == "run_directed"
        assert callback is not None
        assert callback["last_run_id"] == "run_callback"
    finally:
        engine.dispose()


@pytest.mark.parametrize(("callback_status", "edge"), [("skipped", False), ("pending", False), ("sent", True)])
def test_a_run_without_a_callback_draws_a_callback_edge_only_for_a_sent_failure_notice(
    isolated_state, callback_status, edge
):
    """bots.md D4 (2026-11-03): a run that asked for no callback only tells its sender that it did not complete."""
    engine = create_sqlite_engine()
    try:
        with engine.begin() as conn:
            _insert_session(conn, "ses_caller", scope_id=None, backend="claude", title="Caller")
            _insert_session(conn, "ses_callee", scope_id=None, backend="codex", title="Callee")
            _insert_run(conn, "run_msg", session_id="ses_callee", source_kind="agent", source_actor="ses_caller",
                        callback_session_id="ses_caller", callback_status=callback_status,
                        metadata={"callback_mode": "failure"}, created=NOW - timedelta(minutes=30))
        payload = agent_graph.build_graph(live_agents=[], now=NOW, engine=engine)
        assert (_edge(payload, "callback", "ses_callee", "ses_caller") is not None) is edge
        assert _edge(payload, "spawn", "ses_caller", "ses_callee") is not None
    finally:
        engine.dispose()


def test_live_node_lineage_survives_old_window(isolated_state):
    # A live session spawned by a run OLDER than the window: the caller has no
    # in-window run, but its lineage must still be loaded so the spawn edge and
    # the caller node survive (not a human-started root).
    engine = create_sqlite_engine()
    try:
        with engine.begin() as conn:
            _insert_session(conn, "ses_caller", scope_id=None, backend="claude", title="Caller")
            _insert_session(conn, "ses_livekid", scope_id=None, backend="codex", title="Live kid")
            _insert_run(conn, "run_oldspawn", session_id="ses_livekid", source_kind="agent",
                        source_actor="ses_caller", created=NOW - timedelta(days=3))
        live = [{"session_id": "ses_livekid", "state": "active", "elapsed_seconds": 5.0}]
        payload = agent_graph.build_graph(live_agents=live, now=NOW, engine=engine, window="24h")
        nodes = _nodes_by_id(payload)
        assert "ses_livekid" in nodes and nodes["ses_livekid"]["live"] is True
        assert "ses_caller" in nodes  # pulled in as lineage despite the old run
        assert _edge(payload, "spawn", "ses_caller", "ses_livekid") is not None
    finally:
        engine.dispose()


def test_lineage_expands_to_fixed_point(isolated_state):
    # A→B→C where A and B's spawn runs are older than the window and only C is
    # live: fixed-point expansion must pull in BOTH B (1 hop) and A (2 hops).
    engine = create_sqlite_engine()
    try:
        with engine.begin() as conn:
            for sid in ("ses_a", "ses_b", "ses_c"):
                _insert_session(conn, sid, scope_id=None, backend="claude", title=sid)
            _insert_run(conn, "run_b", session_id="ses_b", source_kind="agent",
                        source_actor="ses_a", created=NOW - timedelta(days=3))
            _insert_run(conn, "run_c", session_id="ses_c", source_kind="agent",
                        source_actor="ses_b", created=NOW - timedelta(days=3))
        live = [{"session_id": "ses_c", "state": "active", "elapsed_seconds": 5.0}]
        payload = agent_graph.build_graph(live_agents=live, now=NOW, engine=engine, window="24h")
        nodes = _nodes_by_id(payload)
        assert {"ses_a", "ses_b", "ses_c"} <= set(nodes)
        assert _edge(payload, "spawn", "ses_a", "ses_b") is not None
        assert _edge(payload, "spawn", "ses_b", "ses_c") is not None
    finally:
        engine.dispose()


def test_archived_project_sessions_hidden(isolated_state):
    # A session under an archived project (avibe project scope with
    # scope_settings.enabled=0) is hidden like an archived session.
    engine = create_sqlite_engine()
    try:
        with engine.begin() as conn:
            conn.execute(
                scopes.insert().values(
                    id="avibe::project::proj_arch", platform="avibe", scope_type="project",
                    native_id="proj_arch", parent_scope_id=None, display_name="Archived proj",
                    native_type="project", is_private=0, supports_threads=1, metadata_json="{}",
                    first_seen_at=_z(NOW), last_seen_at=_z(NOW), updated_at=_z(NOW),
                )
            )
            conn.execute(
                scope_settings.insert().values(
                    scope_id="avibe::project::proj_arch", enabled=0, role=None,
                    workdir="/tmp/arch", agent_name=None, agent_backend=None, agent_variant=None,
                    model=None, reasoning_effort=None, require_mention=None, settings_version=1,
                    settings_json="{}", created_at=_z(NOW), updated_at=_z(NOW),
                )
            )
            _insert_session(conn, "ses_ap", scope_id="avibe::project::proj_arch", backend="claude",
                            title="Under archived project")
            _insert_run(conn, "run_ap", session_id="ses_ap", status="succeeded",
                        created=NOW - timedelta(minutes=10))
        nodes = _nodes_by_id(agent_graph.build_graph(live_agents=[], now=NOW, engine=engine))
        assert "ses_ap" not in nodes
    finally:
        engine.dispose()


def test_archived_non_live_session_excluded(isolated_state):
    # An archived (user-deleted) chat with a recent run must not reappear as a
    # history node.
    engine = create_sqlite_engine()
    try:
        with engine.begin() as conn:
            _insert_session(conn, "ses_arch", scope_id=None, backend="claude", title="Archived",
                            status="archived")
            _insert_run(conn, "run_arch", session_id="ses_arch", status="canceled",
                        created=NOW - timedelta(minutes=10))
        nodes = _nodes_by_id(agent_graph.build_graph(live_agents=[], now=NOW, engine=engine))
        assert "ses_arch" not in nodes
    finally:
        engine.dispose()


def test_spawn_edges_aggregate(seeded):
    payload = agent_graph.build_graph(live_agents=LIVE, now=NOW, engine=seeded)
    spawn_a = _edge(payload, "spawn", "ses_root", "ses_child_a")
    assert spawn_a is not None and spawn_a["run_count"] == 2
    assert spawn_a["last_run_id"] == "run_a2"  # newest of the pair
    spawn_b = _edge(payload, "spawn", "ses_root", "ses_child_b")
    assert spawn_b is not None and spawn_b["run_count"] == 1


def test_callback_edge(seeded):
    payload = agent_graph.build_graph(live_agents=LIVE, now=NOW, engine=seeded)
    cb = _edge(payload, "callback", "ses_child_a", "ses_root")
    assert cb is not None
    assert cb["status"] == "pending"


def test_a4_no_callback_edge_without_status(seeded):
    # run_b1 routes a callback to ses_root but with NULL callback_status
    # (sync-delegated); A4 ⇒ no edge emitted.
    payload = agent_graph.build_graph(live_agents=LIVE, now=NOW, engine=seeded)
    assert _edge(payload, "callback", "ses_child_b", "ses_root") is None


def test_trigger_edge_and_node(seeded):
    payload = agent_graph.build_graph(live_agents=LIVE, now=NOW, engine=seeded)
    tr = _edge(payload, "trigger", "def:def_daily", "ses_triggered")
    assert tr is not None and tr["run_count"] == 2
    triggers = {t["definition_id"]: t for t in payload["trigger_nodes"]}
    assert "def_daily" in triggers
    assert triggers["def_daily"]["definition_type"] == "scheduled"
    assert triggers["def_daily"]["schedule_label"] == "cron 17 10 * * *"
    assert triggers["def_daily"]["enabled"] is True


def test_node_runs_timeline(seeded):
    nodes = _nodes_by_id(agent_graph.build_graph(live_agents=LIVE, now=NOW, engine=seeded))
    child_a = nodes["ses_child_a"]
    assert child_a["run_counts"]["total"] == 2
    # A1 run-row shape: newest first, id + status + run_type + created/started/
    # completed (Z-normalized), capped at 10.
    assert [r["id"] for r in child_a["runs"]] == ["run_a2", "run_a1"]
    assert len(child_a["runs"]) <= agent_graph.RUNS_PER_NODE == 10
    row = child_a["runs"][0]
    assert set(row) == {"id", "status", "run_type", "created_at", "started_at", "completed_at"}
    assert row["created_at"].endswith("Z") and row["started_at"].endswith("Z")


def test_live_unreachable_flag(seeded):
    # A2: always present, default False; the route flips it True when the
    # controller is down.
    default = agent_graph.build_graph(live_agents=LIVE, now=NOW, engine=seeded)
    assert default["live_unreachable"] is False
    degraded = agent_graph.build_graph(live_agents=[], now=NOW, engine=seeded, live_unreachable=True)
    assert degraded["live_unreachable"] is True


def test_counts(seeded):
    counts = agent_graph.build_graph(live_agents=LIVE, now=NOW, engine=seeded)["counts"]
    assert counts["live"] == 2
    assert counts["active"] == 1
    assert counts["idle"] == 1
    assert counts["queued"] == 1
    assert counts["ended"] == 4
    assert counts["total"] == 6
    # seeded sessions default to foreground (no explicit visibility set)
    assert counts["foreground"] == 6
    assert counts["background"] == 0


# ── filters ──────────────────────────────────────────────────────────────────


def test_active_mode_keeps_live_and_queued(seeded):
    # A5: Active view = non-terminal (live + queued). Live ses_root/ses_child_a
    # AND the queued ses_queued stay; terminal non-live nodes drop.
    payload = agent_graph.build_graph(live_agents=LIVE, now=NOW, engine=seeded, include_ended=False)
    nodes = _nodes_by_id(payload)
    assert set(nodes) == {"ses_root", "ses_child_a", "ses_queued"}
    assert nodes["ses_queued"]["status"] == "queued"
    # edges to dropped (terminal) nodes are gone; the live-pair callback stays
    assert _edge(payload, "callback", "ses_child_a", "ses_root") is not None
    assert _edge(payload, "spawn", "ses_root", "ses_child_b") is None
    assert _edge(payload, "trigger", "def:def_daily", "ses_triggered") is None
    assert payload["trigger_nodes"] == []


def test_project_filter_standalone(seeded):
    nodes = _nodes_by_id(
        agent_graph.build_graph(live_agents=LIVE, now=NOW, engine=seeded, project="standalone")
    )
    assert set(nodes) == {"ses_standalone"}


def test_project_filter_concrete(seeded):
    nodes = _nodes_by_id(
        agent_graph.build_graph(live_agents=LIVE, now=NOW, engine=seeded, project=PROJECT_ID)
    )
    assert "ses_standalone" not in nodes
    assert "ses_root" in nodes


def test_window_widening_includes_old(seeded):
    nodes24 = _nodes_by_id(agent_graph.build_graph(live_agents=LIVE, now=NOW, engine=seeded, window="24h"))
    assert "ses_old" not in nodes24
    nodes7d = _nodes_by_id(agent_graph.build_graph(live_agents=LIVE, now=NOW, engine=seeded, window="7d"))
    assert "ses_old" in nodes7d


def test_no_live_agents_degrades_to_db_only(seeded):
    # Controller unreachable ⇒ no liveness; every node is non-live/ended.
    payload = agent_graph.build_graph(live_agents=[], now=NOW, engine=seeded)
    assert all(n["live"] is False for n in payload["nodes"])
    assert payload["counts"]["live"] == 0


def test_node_cap_truncates(seeded):
    payload = agent_graph.build_graph(live_agents=LIVE, now=NOW, engine=seeded, node_cap=2)
    assert payload["truncated"] is True
    assert len(payload["nodes"]) == 2
    # live sessions are the most significant → survive the cap
    assert {n["session_id"] for n in payload["nodes"]} == {"ses_root", "ses_child_a"}


def test_cap_applies_project_filter_before_capping(isolated_state):
    # With more candidates than the cap, a project-filtered view must still
    # return that project's session even when it is older than sessions in other
    # scopes — the pre-run candidate cap applies the project/background filter
    # first, so a busy install can't crowd the selected project out of the cap
    # (and its runs are the only ones loaded).
    engine = create_sqlite_engine()
    with engine.begin() as conn:
        _insert_scope(conn)
        _insert_session(conn, "ses_proj", scope_id=PROJECT_SCOPE, title="Proj",
                        last_active=NOW - timedelta(hours=3))
        _insert_run(conn, "run_proj", session_id="ses_proj", created=NOW - timedelta(hours=3))
        # Two newer standalone sessions that would win a global recency cap.
        for idx in range(2):
            sid = f"ses_free{idx}"
            _insert_session(conn, sid, scope_id=None, title=f"Free{idx}",
                            last_active=NOW - timedelta(minutes=idx + 1))
            _insert_run(conn, f"run_free{idx}", session_id=sid,
                        created=NOW - timedelta(minutes=idx + 1))

    payload = agent_graph.build_graph(
        live_agents=[], now=NOW, engine=engine, node_cap=1, project=PROJECT_ID
    )
    assert [n["session_id"] for n in payload["nodes"]] == ["ses_proj"]


def test_active_view_keeps_queued_past_recency_cap(isolated_state):
    # A queued session with old last_active must still appear in the active view
    # even when newer *ended* sessions would fill a small cap — the active view
    # loads live/queued candidates directly, not a recency slice of raw sessions.
    engine = create_sqlite_engine()
    with engine.begin() as conn:
        _insert_session(conn, "ses_q", scope_id=None, title="Queued",
                        last_active=NOW - timedelta(hours=5))
        _insert_run(conn, "run_q", session_id="ses_q", status="queued",
                    created=NOW - timedelta(hours=5))
        for idx in range(2):
            sid = f"ses_done{idx}"
            _insert_session(conn, sid, scope_id=None, title=f"Done{idx}",
                            last_active=NOW - timedelta(minutes=idx + 1))
            _insert_run(conn, f"run_done{idx}", session_id=sid, status="succeeded",
                        created=NOW - timedelta(minutes=idx + 1))

    payload = agent_graph.build_graph(
        live_agents=[], now=NOW, engine=engine, node_cap=1, include_ended=False
    )
    assert [n["session_id"] for n in payload["nodes"]] == ["ses_q"]


def test_missing_lineage_reference_terminates(isolated_state):
    # A retained run pointing at a session id with no agent_sessions row (a stale
    # source_actor/callback from imported or repaired state) must not spin the
    # lineage fixed-point loop forever: it terminates and returns a graph without
    # a node for the missing session.
    engine = create_sqlite_engine()
    with engine.begin() as conn:
        _insert_session(conn, "ses_live", scope_id=None, title="Live")
        _insert_run(conn, "run_live", session_id="ses_live", source_kind="agent",
                    source_actor="ses_ghost")

    payload = agent_graph.build_graph(
        live_agents=[{"session_id": "ses_live", "state": "active"}], now=NOW, engine=engine
    )
    ids = {n["session_id"] for n in payload["nodes"]}
    assert "ses_live" in ids
    assert "ses_ghost" not in ids


def test_active_view_captures_nonterminal_past_window_and_aliases(isolated_state):
    # Active view (A5) surfaces any session with a non-terminal run regardless of
    # the history window or the raw status alias: a stuck queued job older than
    # the cutoff and a controller-down `running` row both count, with live_agents
    # empty (controller unreachable).
    engine = create_sqlite_engine()
    with engine.begin() as conn:
        _insert_session(conn, "ses_oldq", scope_id=None, title="Old queued",
                        last_active=NOW - timedelta(days=3))
        _insert_run(conn, "run_oldq", session_id="ses_oldq", status="queued",
                    created=NOW - timedelta(days=3))
        _insert_session(conn, "ses_run", scope_id=None, title="Running",
                        last_active=NOW - timedelta(minutes=5))
        _insert_run(conn, "run_run", session_id="ses_run", status="running",
                    created=NOW - timedelta(minutes=5))

    payload = agent_graph.build_graph(
        live_agents=[], now=NOW, engine=engine, include_ended=False, window="1h"
    )
    # running (no live process) normalizes to queued; the 3-day-old queued job is
    # kept even though it is far outside the 1h window.
    assert {n["session_id"]: n["status"] for n in payload["nodes"]} == {
        "ses_oldq": "queued",
        "ses_run": "queued",
    }


def test_active_graph_reads_metadata_only_for_a_callback_that_needs_it(isolated_state):
    # Ordinary old terminal runs still count, but reading their metadata can
    # traverse megabytes of result overflow pages. A sent callback needs no
    # mode check; only the unsent one needs SQLite's JSON extractor.
    engine = create_sqlite_engine()
    with engine.begin() as conn:
        for sid in ("a", "b"):
            _insert_session(conn, sid, scope_id=None)
        for j in range(15):
            _insert_run(conn, f"r{j:02}", session_id="a", created=NOW - timedelta(days=2, seconds=j),
                        status="processing" if j == 14 else "completed")
        _insert_run(conn, "sent", session_id="a", source_kind="agent", source_actor="b",
                    callback_session_id="b", callback_status="sent", callback_run_id="delivery")
        _insert_run(conn, "unsent", session_id="a", callback_session_id="b", callback_status="pending",
                    metadata={"callback_mode": "failure"}, created=NOW)
        calls = []

        def extract(raw, path):
            calls.append(path)
            return json.loads(raw).get("callback_mode")

        conn.connection.driver_connection.create_function("json_extract", 2, extract, deterministic=True)
    try:
        graph = agent_graph.build_graph(live_agents=[{"session_id": "b", "state": "idle"}],
                                        include_ended=False, engine=engine, now=NOW)
        assert calls == ["$.callback_mode"]
        a = _nodes_by_id(graph)["a"]
        assert (a["status"], a["run_counts"]) == ("queued", {"total": 17, "running": 1})
        assert [r["id"] for r in a["runs"]] == ["unsent", "sent", *(f"r{j:02}" for j in range(8))]
        assert _edge(graph, "callback", "a", "b")["last_run_id"] == "delivery"
        assert _edge(graph, "spawn", "b", "a")["last_run_id"] == "sent"
    finally:
        engine.dispose()


def test_history_proves_lineage_and_newest_callback_without_opening_older_modes(isolated_state):
    engine = create_sqlite_engine()
    with engine.begin() as conn:
        for sid in ("root", "known", "sent", "mode", "hidden"):
            _insert_session(conn, sid, scope_id=None)
        # All callback rows are older than the window. An independently
        # reached caller and a sent callback establish two endpoints without
        # consulting metadata. Two others need a mode check to decide closure.
        _insert_run(conn, "spawn", session_id="root", source_kind="agent", source_actor="known")
        for j in range(24):
            _insert_run(conn, f"old-{j}", session_id="root", created=NOW - timedelta(days=6, seconds=j),
                        callback_session_id="known", callback_status="skipped",
                        metadata={"callback_mode": "failure", "probe": "irrelevant"})
        for idx, (target, status, mode) in enumerate([
            ("known", "sent", "failure"), ("sent", "sent", "failure"),
            ("mode", "pending", "normal"), ("hidden", "skipped", "failure"),
        ]):
            _insert_run(conn, f"winner-{idx}", session_id="root", created=NOW - timedelta(days=4),
                        callback_session_id=target, callback_status=status, callback_run_id=f"delivery-{idx}",
                        metadata={"callback_mode": mode, "probe": target})
        opened = []

        def read_mode(raw, path):
            meta = json.loads(raw)
            opened.append(meta["probe"])
            assert path == "$.callback_mode"
            return meta["callback_mode"]

        conn.connection.driver_connection.create_function("json_extract", 2, read_mode, deterministic=True)
    try:
        graph = agent_graph.build_graph(now=NOW, engine=engine)
        assert set(_nodes_by_id(graph)) == {"root", "known", "sent", "mode"}
        for idx, target in enumerate(("known", "sent", "mode")):
            assert _edge(graph, "callback", "root", target)["last_run_id"] == f"delivery-{idx}"
        assert set(opened) == {"mode", "hidden"}
    finally:
        engine.dispose()


def test_active_graph_follows_noncanonical_pending_ancestor_through_missing_row(isolated_state):
    engine = create_sqlite_engine()
    with engine.begin() as conn:
        for sid in ("live", "old", "unrelated"):
            _insert_session(conn, sid, scope_id=None)
        mids = [f"missing-{i}" for i in range(16)]
        chain = ["live", *mids, "old", "live"]
        for sid, caller in zip(chain, chain[1:]):
            _insert_run(conn, f"run-{sid}", session_id=sid, source_kind="agent", source_actor=caller,
                        status=" pending " if sid == "old" else "completed", created=NOW - timedelta(days=3))
        _insert_run(conn, "other", session_id="unrelated", status=" pending ")
        raw = conn.connection.driver_connection
        if hasattr(raw, "setlimit"):
            raw.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, 12)
    try:
        graph = agent_graph.build_graph(live_agents=[{"session_id": "live", "state": "idle"}],
                                        include_ended=False, engine=engine, now=NOW)
        assert [n["session_id"] for n in graph["nodes"]] == ["live", "old"]
        assert graph["counts"]["queued"] == 1
        assert _edge(graph, "spawn", "live", "old")["last_run_id"] == "run-old"
    finally:
        engine.dispose()


@pytest.mark.parametrize("frontier,expected", [({"kid"}, {"parent"}), ({"absent", "missing"}, set())])
def test_graph_lineage_and_status_lookups_seek_the_matching_keys(isolated_state, frontier, expected):
    from sqlalchemy import event

    engine = create_sqlite_engine()
    with engine.begin() as conn:
        _insert_run(conn, "child", session_id="kid", source_kind="agent", source_actor="parent")
    plans = []

    @event.listens_for(engine, "before_cursor_execute")
    def record(_conn, cursor, statement, parameters, *_args):
        cursor.execute("EXPLAIN QUERY PLAN " + statement, parameters)
        plans.extend(str(row[-1]) for row in cursor.fetchall())

    try:
        with engine.connect() as conn:
            reader = agent_graph._GraphReader(conn, {"execute": 0., "fetch": 0.})
            assert agent_graph._lineage_refs(reader, frontier) == expected
            assert any("(source_kind=? AND session_id=?" in p and "COVERING INDEX" in p for p in plans), plans
            assert any("ix_agent_runs_pair_callback (session_id=?" in p for p in plans), plans
            assert not any("TEMP B-TREE" in p or "SCAN agent_runs" in p for p in plans), plans
            plans.clear()
            assert not agent_graph._has_noncanonical_pending_status(reader)
            probes = [p for p in plans if "agent_runs" in p]
            assert len(probes) == 2 and all("SEARCH" in p and "status>" in p for p in probes), probes
    finally:
        engine.dispose()


@pytest.mark.parametrize("recent_target", [None, "visible"])
def test_history_candidate_discovery_reads_only_recent_runs_of_filtered_source(isolated_state, recent_target):
    from sqlalchemy import event

    engine = create_sqlite_engine()
    try:
        with engine.begin() as conn:
            _insert_session(conn, "hidden", scope_id=None, status="archived")
            _insert_session(conn, "visible", scope_id=None)
            for i in range(19):
                _insert_run(conn, f"old-{i}", session_id="hidden", callback_session_id="visible",
                            callback_status="sent", created=NOW - timedelta(days=3))
            _insert_run(conn, "recent", session_id="hidden", callback_session_id=recent_target,
                        callback_status="sent" if recent_target else None)
        with engine.connect() as conn:
            plans, fetched = [], []

            @event.listens_for(conn, "before_cursor_execute")
            def plan(_conn, cursor, statement, parameters, *_args):
                cursor.execute("EXPLAIN QUERY PLAN " + statement, parameters)
                plans.extend(r[-1] for r in cursor.fetchall())

            class Reader(agent_graph._GraphReader):
                def _fetch(self, result, span=None):
                    rows = super()._fetch(result, span)
                    fetched.append(len(rows))
                    return rows

            reader = Reader(conn, {"execute": 0., "fetch": 0.})
            expected = {"visible"} if recent_target else set()
            assert agent_graph._resolve_candidates(reader, set(), _run_iso(NOW - timedelta(days=1))) == expected | {"hidden"}
            assert sum(fetched) == 1
            assert len(plans) == 1 and "ix_agent_runs_updated (updated_at>" in plans[0], plans
        graph = agent_graph.build_graph(now=NOW, engine=engine)
        assert {n["session_id"] for n in graph["nodes"]} == expected
    finally:
        engine.dispose()


def test_history_statement_counts_consumed_rows_and_excludes_consumer_time(monkeypatch):
    from itertools import count
    from sqlalchemy import create_engine, event, text

    # A real cursor with a partially consumed fetch batch, then another SQL
    # parameter batch under the same label. Advance the clock in the consumer:
    # its work must never be attributed to either execute or fetch.
    engine = create_engine("sqlite://")
    clock = count()
    monkeypatch.setattr(agent_graph, "perf_counter", lambda: next(clock))
    statements = []
    event.listen(engine, "before_cursor_execute", lambda _, __, sql, *args: statements.append(sql))
    try:
        with engine.connect() as conn:
            spans = agent_graph.HistoryStatementSpans()
            reader = agent_graph._GraphReader(conn, {"execute": 0., "fetch": 0.}, spans)
            stmt = text("select :value as sample union all select :value")
            rows = reader.rows(stmt.params(value="private"), name="callback_modes", mappings=True)
            assert next(rows) == {"sample": "private"}
            for _ in range(100):
                next(clock)
            rows.close()
            assert len(list(reader.rows(stmt.params(value="other"), name="callback_modes"))) == 2
            assert spans.log_fields() == {"callback_modes": {"statements": 2, "batches": 2, "rows": 3,
                                                            "execute_ms": 2000., "fetch_ms": 3000.}}
            assert len(statements) == 2 and all(sql.startswith("select ? as sample") for sql in statements)
    finally:
        engine.dispose()


def test_null_status_callback_target_not_promoted(isolated_state):
    # A run that records a callback route but no callback_status (A4: no edge)
    # must not promote the (otherwise inactive) target into an unconnected node.
    engine = create_sqlite_engine()
    with engine.begin() as conn:
        _insert_session(conn, "ses_caller", scope_id=None, title="Caller")
        _insert_session(conn, "ses_target", scope_id=None, title="Target")
        _insert_run(conn, "run_c", session_id="ses_caller",
                    callback_session_id="ses_target", callback_status=None)

    payload = agent_graph.build_graph(
        live_agents=[{"session_id": "ses_caller", "state": "active"}], now=NOW, engine=engine
    )
    assert {n["session_id"] for n in payload["nodes"]} == {"ses_caller"}
    assert not any(e["kind"] == "callback" for e in payload["edges"])


def test_archived_sessions_excluded_before_cap(isolated_state):
    # Archived sessions must be dropped before the node cap so a burst of recent
    # archived chats can't consume the cap and starve an older visible session.
    engine = create_sqlite_engine()
    with engine.begin() as conn:
        for idx in range(2):
            sid = f"ses_arch{idx}"
            _insert_session(conn, sid, scope_id=None, title=f"Arch{idx}",
                            status="archived", last_active=NOW - timedelta(minutes=idx + 1))
            _insert_run(conn, f"run_arch{idx}", session_id=sid,
                        created=NOW - timedelta(minutes=idx + 1))
        _insert_session(conn, "ses_vis", scope_id=None, title="Visible",
                        last_active=NOW - timedelta(hours=2))
        _insert_run(conn, "run_vis", session_id="ses_vis", created=NOW - timedelta(hours=2))

    payload = agent_graph.build_graph(live_agents=[], now=NOW, engine=engine, node_cap=1)
    assert [n["session_id"] for n in payload["nodes"]] == ["ses_vis"]


def test_visibility_emitted_and_filtered(isolated_state):
    # M1's ``agent_sessions.visibility`` is now a hard column: every node
    # carries it (legacy rows backfill to foreground), a background session is
    # reflected in the counts, and ``include_background=0`` drops it.
    engine = create_sqlite_engine()
    with engine.begin() as conn:
        _insert_session(conn, "ses_fg", scope_id=None, title="Foreground")
        _insert_session(conn, "ses_bg", scope_id=None, title="Background",
                        visibility="background")
        # A window run makes each session a graph candidate (bare sessions with
        # no run and no liveness are not surfaced).
        _insert_run(conn, "run_fg", session_id="ses_fg")
        _insert_run(conn, "run_bg", session_id="ses_bg")

    full = agent_graph.build_graph(live_agents=[], now=NOW, engine=engine)
    by_id = _nodes_by_id(full)
    assert by_id["ses_fg"]["visibility"] == "foreground"
    assert by_id["ses_bg"]["visibility"] == "background"
    assert full["counts"]["foreground"] == 1
    assert full["counts"]["background"] == 1

    hidden = agent_graph.build_graph(
        live_agents=[], now=NOW, engine=engine, include_background=False
    )
    assert set(_nodes_by_id(hidden)) == {"ses_fg"}


# ── pure helpers ─────────────────────────────────────────────────────────────


def test_iso_z_normalizes_both_formats():
    assert agent_graph._iso_z("2026-07-23T02:00:00Z") == "2026-07-23T02:00:00Z"
    assert agent_graph._iso_z("2026-07-23T02:00:00.500000+00:00") == "2026-07-23T02:00:00Z"
    assert agent_graph._iso_z(None) is None


def test_node_status_resolution():
    assert agent_graph._node_status("active", []) == ("active", True)
    assert agent_graph._node_status(None, [{"status": "completed"}]) == ("succeeded", False)
    # a stale running row with no live process is surfaced as queued
    assert agent_graph._node_status(None, [{"status": "running"}]) == ("queued", False)
    assert agent_graph._node_status(None, []) == ("idle", False)
    # any non-terminal run keeps the node active, even behind a newer finished
    # run on a reused/stuck session (runs are newest-first)
    assert agent_graph._node_status(
        None, [{"status": "succeeded"}, {"status": "queued"}]
    ) == ("queued", False)


def test_merge_live_state_prefers_active():
    assert agent_graph._merge_live_state(["idle", "active", "orphan"]) == "active"
    assert agent_graph._merge_live_state(["idle", "orphan"]) == "orphan"
    assert agent_graph._merge_live_state([]) == "idle"


def test_liveness_elapsed_from_winning_state_row():
    # Two backend rows for one session: the idle row has a larger elapsed, but
    # the node shows the ACTIVE state, so it must use the active row's elapsed.
    indexed = agent_graph._index_live_agents([
        {"session_id": "s", "state": "idle", "elapsed_seconds": 9999.0},
        {"session_id": "s", "state": "active", "elapsed_seconds": 42.0},
    ])
    assert indexed["s"]["state"] == "active"
    assert indexed["s"]["elapsed_seconds"] == 42.0


# ── A10: trigger chips are edge-derived (only definitions that fired in-window) ──


@pytest.fixture()
def a10_seeded(isolated_state):
    """Four definitions to probe A10: enabled-with-run, enabled-idle,
    disabled-no-run, disabled-with-in-window-run."""
    engine = create_sqlite_engine()
    with engine.begin() as conn:
        _insert_scope(conn)
        _insert_session(conn, "ses_run", scope_id=PROJECT_SCOPE, backend="claude", title="fired")
        _insert_session(conn, "ses_dr", scope_id=PROJECT_SCOPE, backend="claude", title="disabled-fired")
        _insert_definition(conn, "def_run", name="Enabled fired", cron="0 9 * * *", enabled=1)
        _insert_definition(conn, "def_idle", name="Enabled idle", cron="0 9 * * *", enabled=1)
        _insert_definition(conn, "def_dis_norun", name="Disabled idle", cron="0 9 * * *", enabled=0)
        _insert_definition(conn, "def_dis_run", name="Disabled fired", cron="0 9 * * *", enabled=0)
        _insert_run(conn, "run_dr_enabled", session_id="ses_run", run_type="scheduled",
                    definition_id="def_run", created=NOW - timedelta(hours=2))
        _insert_run(conn, "run_dr_disabled", session_id="ses_dr", run_type="scheduled",
                    definition_id="def_dis_run", created=NOW - timedelta(hours=2))
    return engine


def _triggers_by_id(payload):
    return {t["definition_id"]: t for t in payload["trigger_nodes"]}


def test_a10_enabled_but_idle_definition_has_no_chip(a10_seeded):
    triggers = _triggers_by_id(agent_graph.build_graph(live_agents=[], now=NOW, engine=a10_seeded, window="24h"))
    assert "def_idle" not in triggers  # enabled but never triggered a session in-window


def test_a10_disabled_definition_without_runs_has_no_chip(a10_seeded):
    triggers = _triggers_by_id(agent_graph.build_graph(live_agents=[], now=NOW, engine=a10_seeded, window="24h"))
    assert "def_dis_norun" not in triggers


def test_a10_disabled_definition_that_fired_in_window_keeps_a_dimmable_chip(a10_seeded):
    triggers = _triggers_by_id(agent_graph.build_graph(live_agents=[], now=NOW, engine=a10_seeded, window="24h"))
    # It explains lineage, so the chip stays — flagged disabled for the client to dim.
    assert "def_dis_run" in triggers
    assert triggers["def_dis_run"]["enabled"] is False
    # positive control: an enabled definition that fired is present and enabled.
    assert triggers["def_run"]["enabled"] is True


def test_a10_session_with_only_out_of_window_runs_has_no_chip(isolated_state):
    """A session whose only run is outside the window is not a candidate, so its
    (disabled) definition earns no chip — A10 ①."""
    engine = create_sqlite_engine()
    with engine.begin() as conn:
        _insert_scope(conn)
        # recent activity → session is an in-window candidate…
        _insert_session(conn, "ses_hist", scope_id=PROJECT_SCOPE, backend="claude", title="long-lived",
                        created=NOW - timedelta(days=3), last_active=NOW - timedelta(minutes=30))
        _insert_definition(conn, "def_hist", name="Historical watch", definition_type="watch", enabled=0)
        # …but its trigger run is 3 days old (out of the 24h window)
        _insert_run(conn, "run_hist", session_id="ses_hist", run_type="watch",
                    definition_id="def_hist", created=NOW - timedelta(days=3))
    triggers = _triggers_by_id(agent_graph.build_graph(live_agents=[], now=NOW, engine=engine, window="24h"))
    assert "def_hist" not in triggers, "out-of-window trigger run must NOT yield a chip (A10)"


def test_a10_in_window_session_with_old_trigger_run_has_no_chip(isolated_state):
    """The core A10 guard: a session stays in scope via an in-window agent run,
    but its only trigger run is out-of-window — the definition triggered nothing
    within the window, so no chip (this was the owner-reported explosion:
    disabled/historical watch+task chips lingering on still-active sessions)."""
    engine = create_sqlite_engine()
    with engine.begin() as conn:
        _insert_scope(conn)
        _insert_session(conn, "ses_mix", scope_id=PROJECT_SCOPE, backend="claude", title="mixed")
        _insert_definition(conn, "def_mix", name="Old watch", definition_type="watch", enabled=0)
        # in-window agent run → ses_mix is a candidate
        _insert_run(conn, "run_recent", session_id="ses_mix", status="succeeded",
                    created=NOW - timedelta(hours=1))
        # out-of-window trigger run from the disabled def
        _insert_run(conn, "run_oldtrig", session_id="ses_mix", run_type="watch",
                    definition_id="def_mix", created=NOW - timedelta(days=3))
    triggers = _triggers_by_id(agent_graph.build_graph(live_agents=[], now=NOW, engine=engine, window="24h"))
    assert "def_mix" not in triggers, "out-of-window trigger run on a candidate session must NOT chip (A10)"
