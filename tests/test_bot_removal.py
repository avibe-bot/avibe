"""Removal owns only the pauses it made, not the Bot's whole definition list."""
from datetime import datetime, timedelta, timezone
import json

import pytest
from sqlalchemy import event, select

from core.bots import BotService
from storage import background as bg, task_clock as clock
from storage.importer import ensure_sqlite_state
from storage.models import agent_runs, agent_sessions, agents, run_definitions as defs, task_clock
from storage.session_reclaim import RECLAIM_PAUSE, reclaim_bound_definitions


@pytest.fixture
def bots(monkeypatch, tmp_path):
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    ensure_sqlite_state()
    with BotService() as service:
        service.store.ensure_builtin_default_agents([])
        service.create_bot(display_name="A", handle="alpha")
        service.create_bot(display_name="B", handle="beta")
        yield service


def add(bots, key, *, target="ses_alpha", owner=None, watch=False, job=False, at=None, **fields):
    metadata = {"keep": "yes"}
    if owner:
        metadata["created_by"] = {"caller": {"session_id": owner}}
    if job:
        metadata["watch_target"] = {"kind": "job", "job_id": "fixture"}
    values = dict(id=key, definition_type="watch" if watch else "scheduled", session_id=target,
                  schedule_type=None if watch else ("at" if at else "cron"), run_at=at,
                  cron=None if watch or at else "0 12 * * *", timezone="Asia/Singapore", mode="forever" if watch else None,
                  created_at="2025-01-01", updated_at="2025-01-01", enabled=1, metadata_json=json.dumps(metadata))
    with bots.engine.begin() as conn:
        conn.execute(defs.insert().values({**values, **fields}))


def rows(bots):
    with bots.engine.connect() as conn:
        return {r.id: r for r in conn.execute(select(defs))}


def enabled(bots):
    return {key for key, row in rows(bots).items() if row.enabled}


def test_preview_counts_union_once_and_removal_only_resumes_live_pauses(bots):
    add(bots, "both", owner="ses_alpha")
    add(bots, "owned", target=None, owner="ses_alpha", watch=True, session_policy="create_per_run")
    add(bots, "bound", owner="ses_beta", watch=True)
    add(bots, "job", watch=True, job=True)
    add(bots, "previous", enabled=0)
    add(bots, "per-run", session_policy="create_per_run", owner="ses_beta")
    add(bots, "deleted", deleted_at="2025-01-02")
    add(bots, "old", retired_at="2025-01-02")
    before = rows(bots)
    assert bots.removal_preview("alpha") == dict(tasks=1, watches=3, stopped_commands=1, groups=0, direct=0, topics=0)
    assert rows(bots) == before
    add(bots, "late", target="ses_beta", owner="ses_alpha")
    assert bots.remove_bot("alpha").removal_counts["tasks"] == 2
    assert enabled(bots) == {"deleted", "old", "per-run"}
    with BotService() as reopened:
        reopened.set_bot("alpha", display_name="Again")
    assert enabled(bots) == {"deleted", "old", "per-run", "both", "owned", "bound", "late"}
    assert all(json.loads(r.metadata_json)["keep"] == "yes" for r in rows(bots).values())


def test_removal_counts_only_active_topics_of_this_agent_when_enabled(bots):
    from storage import topic_list_setting, workbench_sessions_service as sessions
    from vibe.authorization import instance_owner_context

    alpha, beta = bots.get_bot("alpha"), bots.get_bot("beta")
    with bots.engine.begin() as conn:
        topic_list_setting.update_settings(conn, {"enabled": True})
        ids = [sessions.create_partner_topic(conn, agent_id=bot.agent.id, title="Private", project_id=None,
                                             opened_from=None) for bot in (alpha, alpha, alpha, beta)]
        sessions.set_partner_topic_archived(conn, ids[2], True, authorization_context=instance_owner_context())
        topic_list_setting.update_settings(conn, {"enabled": False})
    assert bots.removal_preview("alpha")["topics"] == 0
    with bots.engine.begin() as conn:
        topic_list_setting.update_settings(conn, {"enabled": True})

    # Explain the actual preview statement against the full migrated Session table.
    queries = []

    def capture(conn, cursor, sql, params, *args):
        if "$.partner_agent_id" in params:
            queries.append((sql, params))

    event.listen(bots.engine, "before_cursor_execute", capture)
    try:
        preview = bots.removal_preview("alpha")
    finally:
        event.remove(bots.engine, "before_cursor_execute", capture)
    assert preview == dict(tasks=0, watches=0, stopped_commands=0, groups=0, direct=0, topics=2)
    assert bots.remove_bot("alpha").removal_counts == preview
    (sql, params), = queries
    with bots.engine.connect() as conn:
        plan = [row[-1] for row in conn.exec_driver_sql("EXPLAIN QUERY PLAN " + sql, params)]
    assert any("SEARCH agent_sessions USING INDEX ix_agent_sessions_status_visibility_activity" in line
               and "status=? AND visibility=?" in line for line in plan), plan

    bots.store.archive("alpha")
    bots.store.create(name="alpha", backend="vibey")
    replacement = bots.set_bot("alpha", display_name=alpha.display_name)
    assert bots.removal_preview(replacement.handle)["topics"] == 0


def test_return_skips_elapsed_one_shot_and_old_cron_callback(bots):
    add(bots, "past", at="2020-01-01T10:00:00")
    add(bots, "later", at="2099-01-01T10:00:00")
    add(bots, "cron")
    with bots.engine.begin() as conn:
        clock.reset_cron_clock(conn, "cron")
        previous = conn.execute(select(task_clock)).one()
    bots.remove_bot("alpha")
    with bots.engine.connect() as conn:
        assert not conn.execute(select(task_clock)).first()
    before = clock.utc_now_iso()
    bots.set_bot("alpha", display_name="Again")
    with bots.engine.connect() as conn:
        current = conn.execute(select(task_clock)).one()
        assert current.definition_id == "cron" and current.generation != previous.generation
        assert current.through_utc >= before
    assert enabled(bots) == {"cron", "later"}
    assert rows(bots)["past"].retirement_reason == "schedule_missed"
    store = bg.SQLiteBackgroundTaskStore()
    try:
        assert store.enqueue_definition_run(dict(id="skipped", task_id="cron", source_kind="scheduler",
                                                 run_type="scheduled", status="queued", created_at=before),
                                            suppress_scheduler_successor=True, cron_due_at=before) is None
        fresh = "2099-01-01T04:00:00+00:00"
        assert store.enqueue_definition_run(dict(id="next", task_id="cron", source_kind="scheduler",
                                                 run_type="scheduled", status="queued", created_at=fresh),
                                            suppress_scheduler_successor=True, cron_due_at=fresh)
    finally:
        store.close()
    with bots.engine.connect() as conn:
        assert conn.scalars(select(agent_runs.c.id)).all() == ["next"]


def test_future_return_cutoff_does_not_silence_cron_after_clock_correction(bots):
    now = datetime.now(timezone.utc)
    ahead = (now + timedelta(days=365)).isoformat()
    add(bots, "cron", metadata_json=json.dumps({bg.BOT_CRON_RESUMED: ahead}))
    store = bg.SQLiteBackgroundTaskStore()
    try:
        store.enqueue_definition_run(dict(id="due-now", task_id="cron", source_kind="scheduler",
                                          run_type="scheduled", status="queued", created_at=now.isoformat()),
                                     suppress_scheduler_successor=True, cron_due_at=now.isoformat())
    finally:
        store.close()
    with bots.engine.connect() as conn:
        assert conn.scalars(select(agent_runs.c.id)).all() == ["due-now"]


def test_manual_pause_defeats_stale_full_row_and_reclaim_defeats_return(bots):
    from storage.background_turn_runs import upsert_definition_in_connection

    for key in ("manual", "changed", "gone", "deleted"):
        add(bots, key, target="ses_beta" if key == "gone" else "ses_alpha", owner="ses_alpha")
    bots.remove_bot("alpha")
    stale = dict(rows(bots)["manual"]._mapping)
    expected = bg.DefinitionWriteExpectation.from_read(session_id="ses_alpha", enabled=False,
                                                       metadata=json.loads(stale["metadata_json"]))
    store = bg.SQLiteBackgroundTaskStore()
    try:
        assert store.set_definition_enabled("manual", False)
        assert store.remove_task("deleted")
    finally:
        store.close()
    with bots.engine.begin() as conn:
        assert not upsert_definition_in_connection(conn, {**stale, "name": "raced"}, expect=expected,
                                                   definition_type="scheduled task")
        conn.execute(defs.update().where(defs.c.id == "changed").values(name="kept"))
        reclaim_bound_definitions(conn, "ses_beta", mode=RECLAIM_PAUSE)
    bots.set_bot("alpha", display_name="Again")
    assert enabled(bots) == {"changed"}
    assert rows(bots)["changed"].name == "kept"


def test_other_removed_endpoint_and_legacy_reconnect_require_manual_resume(bots):
    add(bots, "cross", owner="ses_alpha", target="ses_beta")
    bots.remove_bot("alpha")
    assert bots.remove_bot("beta").removal_counts["tasks"] == 0
    bots.set_bot("alpha", display_name="Again")
    bots.set_bot("beta", display_name="Again")
    assert not enabled(bots)
    add(bots, "legacy")
    removed = bots.remove_bot("alpha")
    with bots.engine.begin() as conn:
        conn.execute(agents.update().where(agents.c.id == removed.agent.id).values(
            metadata_json=json.dumps(removed.agent.metadata)))  # older set rebuilt the role without a pause ID
    bots.remove_bot("alpha")
    bots.set_bot("alpha", display_name="Again")
    assert not enabled(bots)


def test_store_pause_wins_and_return_resets_only_the_automatic_watch_cycle(bots):
    from core.scheduled_tasks_store import ScheduledTaskStore
    from core.watches import ManagedWatchStore

    add(bots, "task")
    add(bots, "watch", watch=True)
    add(bots, "edited")
    add(bots, "bad", at="invalid")
    add(bots, "automatic", watch=True, mode="once", last_started_at="2025-01-02", last_error="old",
        metadata_json=json.dumps({"delivered_reports": 3, "watch_lifetime_started_at": "2025-01-01"}))
    bots.remove_bot("alpha")
    tasks, watches = ScheduledTaskStore(), ManagedWatchStore()
    try:
        tasks.set_enabled("task", False)
        tasks.update_task("edited", name="new", session_key="", session_id="ses_alpha", prompt="edited",
                          schedule_type="at", post_to=None, deliver_key=None, cron=None,
                          run_at="2099-01-01T00:00:00", timezone_name="UTC", metadata={"other": True})
        watches.set_enabled("watch", False)
    finally:
        tasks._sqlite.close()
        watches._sqlite.close()
    bots.set_bot("alpha", display_name="Again")
    assert enabled(bots) == {"edited", "automatic"}
    assert rows(bots)["edited"].name == "new"
    auto = rows(bots)["automatic"]
    assert auto.last_started_at is auto.last_error is None
    metadata = json.loads(auto.metadata_json)
    assert metadata["watch_lifetime_started_at"] == auto.updated_at
    assert metadata["delivered_reports"] == 3


def test_deleted_agent_cannot_pass_its_pauses_to_a_replacement(bots):
    add(bots, "old")
    bots.remove_bot("alpha")
    bots.store.archive("alpha")
    bots.store.create(name="alpha", backend="vibey")
    bots.set_bot("alpha", display_name="Replacement")
    assert not enabled(bots)


@pytest.mark.parametrize("missing", [False, True])
def test_return_repairs_permanent_session_before_consuming_mark(bots, monkeypatch, missing):
    from core import bots as bot_module

    add(bots, "recover")
    bots.remove_bot("alpha")
    with bots.engine.begin() as conn:
        if missing:
            conn.execute(agent_sessions.delete().where(agent_sessions.c.id == "ses_alpha"))
        else:
            conn.execute(agent_sessions.update().where(agent_sessions.c.id == "ses_alpha").values(
                status="archived", visibility="background", metadata_json='{"keep":1}'))
    order = []
    ensure = bots.ensure_home

    def prepare(*args, **kwargs):
        result = ensure(*args, **kwargs)
        order.append("home")
        return result

    monkeypatch.setattr(bots, "ensure_home", prepare)
    monkeypatch.setattr(bot_module, "publish_definitions_updated", lambda definition_type: order.append(definition_type))
    bots.set_bot("alpha", display_name="Again")
    assert order == ["home", "scheduled"]
    assert enabled(bots) == {"recover"}
    with bots.engine.connect() as conn:
        session = conn.execute(select(agent_sessions).where(agent_sessions.c.id == "ses_alpha")).one()
        assert (session.status, session.visibility) == ("active", "foreground")
        if not missing:
            assert json.loads(session.metadata_json)["keep"] == 1


def test_removal_cancels_only_unstarted_runs_of_just_paused_definitions(bots):
    add(bots, "owned", target=None, owner="ses_alpha", session_policy="create_per_run")
    add(bots, "other", target="ses_beta")
    store = bg.SQLiteBackgroundTaskStore()
    now = clock.utc_now_iso()
    try:
        for key in ("queued", "claimed", "started", "handed", "other"):
            assert store.enqueue_definition_run(dict(id=key, task_id="other" if key == "other" else "owned",
                                                     source_kind="scheduler", run_type="scheduled", status="queued",
                                                     created_at=now))
        for key in ("claimed", "started"):
            assert store.claim_pending_run(key, started_at=now)
        assert store.mark_run_execution_started("started", pid=123)
        from storage import message_deliveries as deliveries
        with bots.engine.begin() as conn:
            snapshot = deliveries.message_snapshot(scope_id=None, session_id="ses_alpha", platform="avibe",
                                                   author="user", source="harness", text="already delivered")
            deliveries.insert_delivery(conn, delivery_id="delivery", session_id="ses_alpha", priority="p3",
                                       state="queued", snapshot=snapshot, dispatch_text="already delivered", now=now)
            conn.execute(agent_runs.update().where(agent_runs.c.id == "handed").values(delivery_id="delivery"))
        assert bots.remove_bot("alpha").removal_counts["tasks"] == 1
        bots.set_bot("alpha", display_name="Again")
        with bots.engine.connect() as conn:
            assert dict(conn.execute(select(agent_runs.c.id, agent_runs.c.status)).all()) == {
                "queued": "canceled", "claimed": "canceled", "started": "running", "handed": "queued", "other": "queued"}
        assert not store.mark_run_execution_started("claimed", pid=124)
        assert store.claim_pending_run("queued", started_at=now) is None
    finally:
        store.close()


def test_failure_on_role_write_rolls_back_pauses(bots, monkeypatch):
    add(bots, "one")

    def fail(conn, *args):
        assert conn.scalar(select(defs.c.enabled).where(defs.c.id == "one")) == 0
        raise RuntimeError("rollback")

    monkeypatch.setattr(bots, "_write_record", fail)
    with pytest.raises(RuntimeError, match="rollback"):
        bots.remove_bot("alpha")
    assert enabled(bots) == {"one"}
    assert bots.get_bot("alpha").handle == "alpha"
