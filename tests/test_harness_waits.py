"""Separate Harness tabs cannot catch cross-kind ordering, owner or health drift.
Only the HTTP boundary exercises the new grouping, admission, and queue receipt.
"""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from urllib.parse import urlencode

import pytest
from sqlalchemy import select

from storage.background import SQLiteBackgroundTaskStore
from storage.models import agent_runs, agent_sessions, run_definitions
from tests.test_harness_single_definition_api import _seed_harness_definitions
from tests.ui_server_test_helpers import csrf_headers
from vibe import ui_server


@pytest.fixture
def waits(tmp_path, monkeypatch):
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    sid, _, _ = _seed_harness_definitions(tmp_path)
    from core.vibe_agents import VibeAgentStore

    agents = VibeAgentStore()
    try:
        agents.ensure_builtin_default_agents([])
    finally:
        agents.close()
    store = SQLiteBackgroundTaskStore()
    try:
        yield store, ui_server.app.test_client(), sid
    finally:
        store.close()


def definition(**fields):
    return dict(created_at="2025-01-01T00:00:00Z", updated_at="2025-01-01T00:00:00Z", **fields)


def page(client, **filters):
    response = client.get("/api/harness/waits?" + urlencode(filters))
    assert response.status_code == 200
    return response.get_json()


def ids(payload):
    return [row["id"] for row in payload["waits"]]


def test_problem_overlaps_only_failing_waiters_and_self_pauses(waits):
    store, client, sid = waits
    now = datetime.now(timezone.utc).isoformat()
    task = definition(session_id=sid, schedule_type="cron", cron="0 1 * * *", enabled=False)
    store.upsert_scheduled_task({**task, "id": "manual"})
    store.upsert_scheduled_task({**task, "id": "orphan", "session_id": None, "metadata": {
        "orphaned_task_owner": {"reason_code": "task_owner_session_unavailable", "owner_session_id": "gone"}}})
    # Legacy create-per-run rows can retain a binding which is no longer effective.
    with store.engine.begin() as conn:
        conn.execute(run_definitions.update().where(run_definitions.c.id == "orphan").values(
            session_id=sid, session_policy="create_per_run"))
    store.upsert_watch(definition(id="burst", mode="forever", enabled=False,
                            metadata={"watch_circuit_breaker": {"status": "tripped"}}))
    store.upsert_watch(definition(id="broken", mode="forever", enabled=True, last_exit_code=1))
    store.upsert_watch(definition(id="retry", mode="forever", enabled=True, last_exit_code=75, retry_exit_codes=[75]))
    store.upsert_scheduled_task({**task, "id": "spent", "schedule_type": "at", "retired_at": now})
    for key in ("watch-live", "task-live", "spent"):
        for i in range(2):
            store.enqueue_run(dict(id=f"bad-{key}-{i}", request_type="watch" if key == "watch-live" else "scheduled",
                                   definition_id=key, status="failed", error="boom", created_at=now, completed_at=now))
    result = page(client, group="problem")
    assert result["counts"] == dict(waiting=4, paused=3, finished=1, problem=4)
    assert set(ids(result)) == {"task-live", "broken", "burst", "orphan"}
    assert all(row["problem"] for row in result["waits"])
    assert next(r for r in result["waits"] if r["id"] == "task-live")["consecutive_failures"] == 2
    assert set(ids(page(client, group="paused"))) == {"manual", "burst", "orphan"}
    assert ids(page(client, group="finished")) == ["spent"]
    assert client.get("/api/harness/waits/counts").get_json() == {"ok": True, "counts": {"waiting": 4, "problem": 4}}
    done = datetime.now(timezone.utc).isoformat()
    store.enqueue_run(dict(id="recovered", request_type="scheduled", definition_id="task-live",
                           status="completed", created_at=done, completed_at=done))
    assert "task-live" not in ids(page(client, group="problem"))
    assert next(r for r in page(client)["waits"] if r["id"] == "task-live")["health"] == "degraded"


def test_old_once_is_finished_only_in_waits_and_order_is_by_end_not_edit(waits):
    store, client, _ = waits
    store.upsert_watch(definition(id="once", enabled=False, mode="once", last_exit_code=1,
                            last_finished_at="2025-12-31T23:30:00-05:00"))
    store.upsert_watch(definition(id="never", enabled=False, mode="once"))
    store.upsert_scheduled_task(definition(id="past", enabled=False, schedule_type="at", retired_at="2026-01-01T00:00:00Z",
                                           retirement_reason="schedule_consumed", last_run_id="obsolete"))
    # A scheduler Run from an earlier generation is not the end of this schedule.
    store.enqueue_run(dict(id="obsolete", request_type="scheduled", source_kind="scheduler", definition_id="past",
                           status="failed", created_at="2026-02-01", completed_at="2026-02-02"))
    store.upsert_scheduled_task(definition(id="missed", enabled=False, schedule_type="at",
                                           retired_at="2025-12-30T00:00:00Z", retirement_reason="schedule_missed"))
    finished = page(client, group="finished")["waits"]
    assert [(r["id"], r["lifecycle_detail"]) for r in finished] == [
        ("once", "error"), ("past", None), ("missed", "missed"),
    ]
    assert finished[0]["lifecycle_state"] == "finished"
    paused, = page(client, group="paused")["waits"]
    assert paused["id"] == "never" and paused["lifecycle_detail"] is None
    assert ids(page(client, group="problem")) == []
    detail = client.get("/api/harness/watches/once").get_json()["watch"]
    assert (detail["lifecycle_state"], detail["wait_group"]) == ("paused", "finished")


def test_timed_before_untimed_and_stable_across_ties(waits):
    store, client, _ = waits
    store.remove_task("task-live")
    for key, at in (("b", "2098-01-03T00:00:00Z"), ("a", "2098-01-03T00:00:00Z"), ("c", "2098-01-02T00:00:00Z")):
        store.upsert_scheduled_task(definition(id=key, schedule_type="at", run_at=at, enabled=True, prompt="Start here. Then go."))
    for key, day in (("z", 1), ("y", 2)):
        store.upsert_watch(definition(id=key, enabled=True, last_started_at=f"2026-01-0{day}T00:00:00Z"))
    store.write_watch_runtime({"watches": {"z": {"running": True, "pid": 5}}}, updated_at="2026-01-01T00:00:00Z")
    rows = [r for n in range(1, 5) for r in page(client, limit=2, page=n)["waits"]]
    assert [r["id"] for r in rows] == ["c", "a", "b", "z", "y", "watch-live"]
    assert rows[0]["name"] == "Start here."
    assert rows[3]["runtime"]["running"] is True
    assert rows[-1]["lifecycle_state"] == "running"


def test_owner_is_creator_or_callback_and_search_cannot_name_a_removed_bot(waits):
    store, client, sid = waits
    headers = csrf_headers(client)
    response = client.post("/api/bots", json={"handle": "spar", "display_name": "Sparrow"}, headers=headers)
    assert response.status_code == 201, response.get_json()
    bot_id = response.get_json()["bot"]["session_id"]
    creator = {"created_by": {"caller": {"session_id": bot_id}}}
    store.upsert_scheduled_task(definition(id="by-bot", session_id=sid, enabled=False, metadata=creator))
    store.upsert_watch(definition(id="by-session", session_id=sid, enabled=False, metadata=creator, shell_command="echo 100%"))
    store.upsert_watch(definition(id="lost", session_id="gone", enabled=False))
    with store.engine.begin() as conn:
        conn.execute(agent_sessions.update().where(agent_sessions.c.id == bot_id).values(title="Alias"))
    result = page(client, q="sparrow", group="paused")
    assert ids(result) == ["by-bot"]
    assert result["counts"]["paused"] == 1
    assert ids(page(client, owner=bot_id, group="paused")) == ["by-bot"]
    assert ids(page(client, owner=sid, group="paused", q="Deploy")) == ["by-session"]
    for owner in (sid, bot_id):
        old = {r["id"] for kind in ("tasks", "watches") for r in
               client.get(f"/api/harness/{kind}?session_id={owner}&status=all").get_json()[kind]}
        combined = [r for group in ("waiting", "paused", "finished")
                    for r in page(client, owner=owner, group=group)["waits"]]
        assert {r["id"] for r in combined} == old
        assert all(r["owner"]["session_id"] == owner for r in combined)
    assert ids(page(client, q="%", group="paused")) == ["by-session"]
    task = client.get("/api/harness/tasks/by-bot").get_json()["task"]
    assert task["owner"] == result["waits"][0]["owner"] == dict(session_id=bot_id, handle="spar", title="Alias", deleted=False)
    assert client.get("/api/harness/watches/by-session").get_json()["watch"]["owner"]["session_id"] == sid
    assert client.get("/api/harness/watches/lost").get_json()["watch"]["owner"]["deleted"] is True
    assert client.delete("/api/bots/spar", headers=headers).status_code == 200
    for query in ("Sparrow", "Alias"):
        assert not ids(page(client, q=query, group="paused"))
    removed = client.get("/api/harness/tasks/by-bot").get_json()["task"]["owner"]
    assert removed["handle"] is None and removed["title"] is None


def test_each_run_press_enqueues_without_rearming_or_consuming_the_schedule(waits):
    store, client, sid = waits
    headers = csrf_headers(client)
    at = "2099-01-01T01:00:00Z"
    store.upsert_scheduled_task(definition(id="paused", enabled=False, session_id=sid, schedule_type="at", run_at=at))
    store.upsert_scheduled_task(definition(id="command", enabled=True, shell_command="true", schedule_type="at", run_at=at))
    store.upsert_scheduled_task(definition(id="separate", enabled=True, schedule_type="at", run_at=at))
    with store.engine.begin() as conn:
        conn.execute(run_definitions.update().where(run_definitions.c.id == "separate").values(
            session_id=sid, session_policy="create_per_run"))
        conn.execute(agent_sessions.update().where(agent_sessions.c.id == sid).values(agent_status="running"))

    def run(key):
        return client.post(f"/api/harness/tasks/{key}/run", headers=headers).get_json()

    assert run("watch-live")["code"] == "not_a_task"
    assert run("absent")["code"] == "task_not_found"
    assert run("command")["queued"] is False
    assert run("separate")["queued"] is False
    # Pin the enqueue guard through its API translation: a wording change
    # must not silently turn this into the generic task_run_refused code.
    assert run("paused")["code"] == "task_paused"
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(run, ["task-live", "task-live"]))
    assert all(r["queued"] is True and r["run"]["status"] == "queued" for r in results)
    with store.engine.connect() as conn:
        persisted = conn.execute(select(agent_runs.c.id).where(agent_runs.c.definition_id == "task-live")).scalars().all()
        assert not conn.scalar(select(agent_runs.c.id).where(agent_runs.c.definition_id == "paused"))
    assert len(persisted) == 2 and set(persisted) == {r["run"]["id"] for r in results}
    assert not store.get_scheduled_task("paused")["enabled"]
    assert store.get_scheduled_task("command")["next_run_at"] == "2099-01-01T01:00:00+00:00"


def test_is_command_flag_without_exposing_command_text(waits):
    store, client, sid = waits
    at = "2099-01-01T01:00:00Z"
    secret_cmd = "python3 /private/secret_probe.py --token-hint"
    store.upsert_scheduled_task(definition(
        id="msg-task", name="Named message", session_id=sid, schedule_type="at", run_at=at,
        enabled=True, message="Hello partner",
    ))
    store.upsert_scheduled_task(definition(
        id="cmd-task", name="Named command", session_id=sid, schedule_type="at", run_at=at,
        enabled=True, shell_command=secret_cmd,
    ))
    rows = {row["id"]: row for row in page(client, group="waiting")["waits"]}
    assert rows["msg-task"]["is_command"] is False
    assert rows["cmd-task"]["is_command"] is True
    assert "shell_command" not in rows["cmd-task"]
    assert "command" not in rows["cmd-task"]
    assert secret_cmd not in str(rows["cmd-task"])


def test_retired_history_uses_indexed_waits_queries_and_preserves_counts_and_order(waits):
    import json
    from sqlalchemy import func
    from storage import background as bg, waits as waits_mod

    store, client, sid = waits
    now = datetime.now(timezone.utc).isoformat()
    base = dict(
        id=None, definition_type=None, name=None, session_id=sid, mode=None,
        schedule_type=None, cron=None, run_at=None, timezone=None,
        shell_command=None, message=None, enabled=0, deleted_at=None,
        retired_at=None, retirement_reason=None, last_started_at=None,
        last_finished_at=None, created_at="2026-01-01T00:00:00Z",
        updated_at="2026-01-01T00:00:00Z", metadata_json="{}",
    )
    bulk = []
    # Seed 400 retired watches + 300 retired one-shot tasks + 10 soft-deleted definitions.
    for i in range(400):
        bulk.append({
            **base,
            "id": f"retired-watch-{i:04d}",
            "definition_type": "watch",
            "name": f"Retired watch {i}",
            "mode": "once",
            "enabled": 0,
            "retired_at": f"2026-01-02T00:{i // 60:02d}:{i % 60:02d}Z",
            "last_finished_at": f"2026-01-02T00:{i // 60:02d}:{i % 60:02d}Z",
        })
    for i in range(300):
        bulk.append({
            **base,
            "id": f"retired-task-{i:04d}",
            "definition_type": "scheduled",
            "name": f"Retired task {i}",
            "schedule_type": "at",
            "run_at": "2026-01-01T12:00:00Z",
            "timezone": "UTC",
            "enabled": 0,
            "retired_at": f"2026-01-01T12:{i // 60:02d}:{i % 60:02d}Z",
            "retirement_reason": "schedule_consumed",
        })
    for i in range(10):
        bulk.append({
            **base,
            "id": f"deleted-def-{i:02d}",
            "definition_type": "watch" if i % 2 == 0 else "scheduled",
            "name": f"Deleted {i}",
            "enabled": 1,
            "deleted_at": "2026-01-03T00:00:00Z",
        })
    # Edge cases across all four buckets:
    # 1. Re-enabled retired one-shot task (enabled=1, retired_at!=None -> still finished).
    bulk.append({
        **base,
        "id": "reenabled-retired-at",
        "definition_type": "scheduled",
        "name": "Reenabled retired one-shot",
        "schedule_type": "at",
        "run_at": "2026-01-01T10:00:00Z",
        "timezone": "UTC",
        "enabled": 1,
        "retired_at": "2026-01-04T00:00:00Z",
        "retirement_reason": "schedule_consumed",
    })
    # 2. Legacy completed once watch (enabled=0, retired_at=None, last_finished_at!=None -> finished).
    bulk.append({
        **base,
        "id": "legacy-once-watch",
        "definition_type": "watch",
        "name": "Legacy once watch",
        "mode": "once",
        "enabled": 0,
        "retired_at": None,
        "last_finished_at": "2026-01-05T00:00:00Z",
    })
    # 3. Paused manual cron + self-paused tripped watch + disabled task with an in-flight run.
    bulk.extend([
        {
            **base,
            "id": "paused-manual",
            "definition_type": "scheduled",
            "name": "Manual paused cron",
            "schedule_type": "cron",
            "cron": "0 8 * * *",
            "timezone": "UTC",
            "enabled": 0,
            "updated_at": "2026-01-06T00:00:00Z",
        },
        {
            **base,
            "id": "paused-tripped",
            "definition_type": "watch",
            "name": "Tripped watch",
            "mode": "forever",
            "enabled": 0,
            "updated_at": "2026-01-07T00:00:00Z",
            "metadata_json": json.dumps({"watch_circuit_breaker": {"status": "tripped"}}),
        },
        {
            **base,
            "id": "disabled-but-flying",
            "definition_type": "scheduled",
            "name": "Disabled in-flight task",
            "schedule_type": "cron",
            "cron": "0 9 * * *",
            "timezone": "UTC",
            "enabled": 0,
            "updated_at": "2026-01-08T00:00:00Z",
        },
        # 4. Active waiting definitions with explicit tie-break order.
        {
            **base,
            "id": "at-earlier",
            "definition_type": "scheduled",
            "name": "Earlier at",
            "schedule_type": "at",
            "run_at": "2098-05-01T00:00:00Z",
            "timezone": "UTC",
            "enabled": 1,
        },
        {
            **base,
            "id": "at-later-a",
            "definition_type": "scheduled",
            "name": "Later at A",
            "schedule_type": "at",
            "run_at": "2098-05-02T00:00:00Z",
            "timezone": "UTC",
            "enabled": 1,
        },
        {
            **base,
            "id": "at-later-b",
            "definition_type": "scheduled",
            "name": "Later at B",
            "schedule_type": "at",
            "run_at": "2098-05-02T00:00:00Z",
            "timezone": "UTC",
            "enabled": 1,
        },
    ])
    with store.engine.begin() as conn:
        conn.execute(run_definitions.insert(), bulk)
        # In-flight runs on a disabled paused task AND on a retired watch (must both appear in waiting/running).
        conn.execute(agent_runs.insert(), [
            dict(id="fly-disabled", run_type="scheduled", definition_id="disabled-but-flying",
                 session_id=sid, status="queued", created_at=now, updated_at=now, metadata_json="{}"),
            dict(id="fly-retired", run_type="watch", definition_id="retired-watch-0000",
                 session_id=sid, status="running", created_at=now, updated_at=now, metadata_json="{}"),
            dict(id="fail-active", run_type="scheduled", definition_id="at-earlier",
                 session_id=sid, status="failed", error="boom", created_at=now, completed_at=now,
                 updated_at=now, metadata_json="{}"),
        ])

    # Fixture seeds task-live + watch-live (2), plus 3 new enabled at tasks + 2 disabled/retired flying = 7 waiting.
    # Paused: paused-manual, paused-tripped = 2.
    # Finished: 400 retired watches - 1 flying + 300 retired tasks + reenabled-retired-at + legacy-once-watch = 701.
    # Problem: paused-tripped (self-paused) + at-earlier (failing active) = 2.
    expected_counts = dict(waiting=7, paused=2, finished=701, problem=2)
    assert client.get("/api/harness/waits/counts").get_json() == {
        "ok": True,
        "counts": {"waiting": 7, "problem": 2},
    }

    waiting_p1 = page(client, group="waiting", page=1, limit=30)
    assert waiting_p1["counts"] == expected_counts
    assert waiting_p1["total"] == 7
    assert waiting_p1["has_more"] is False
    waiting_ids = ids(waiting_p1)
    assert len(waiting_ids) == 7 and len(set(waiting_ids)) == 7
    # Timed tasks appear before untimed watches/disabled-flying, in deterministic tie order.
    assert waiting_ids.index("at-earlier") < waiting_ids.index("at-later-a") < waiting_ids.index("at-later-b")
    assert set(waiting_ids) == {
        "task-live", "watch-live", "at-earlier", "at-later-a", "at-later-b",
        "disabled-but-flying", "retired-watch-0000",
    }
    by_id = {r["id"]: r for r in waiting_p1["waits"]}
    assert by_id["disabled-but-flying"]["lifecycle_state"] == "running"
    assert by_id["retired-watch-0000"]["lifecycle_state"] == "running"

    paused_p1 = page(client, group="paused", page=1, limit=30)
    assert paused_p1["counts"] == expected_counts
    assert ids(paused_p1) == ["paused-tripped", "paused-manual"]

    problem_p1 = page(client, group="problem", page=1, limit=30)
    assert problem_p1["counts"] == expected_counts
    assert ids(problem_p1) == ["paused-tripped", "at-earlier"]

    finished_p1 = page(client, group="finished", page=1, limit=5)
    assert finished_p1["counts"] == expected_counts
    assert finished_p1["total"] == 701
    assert finished_p1["has_more"] is True
    assert ids(finished_p1)[:2] == ["legacy-once-watch", "reenabled-retired-at"]

    # Filtered owner path stays consistent with unfiltered counts for this session (all except none).
    owner_waiting = page(client, group="waiting", owner=sid, page=1, limit=30)
    assert owner_waiting["counts"] == expected_counts
    assert ids(owner_waiting) == waiting_ids

    # Verify SQLite uses the narrow indexes for unfiltered live, in-flight PK, paused, and problem paths.
    d = run_definitions.c
    with store.engine.connect() as conn:
        flying = bg._in_flight_definition_ids(conn)
        state = waits_mod._lifecycle(flying)
        filters = [d.deleted_at.is_(None), d.definition_type.in_(("scheduled", "watch"))]
        dialect = store.engine.dialect

        def plan_text(stmt) -> str:
            sql = str(stmt.compile(dialect=dialect, compile_kwargs={"literal_binds": True}))
            return "\n".join(str(r[3]) for r in conn.exec_driver_sql("EXPLAIN QUERY PLAN " + sql).fetchall())

        live_enabled_plan = plan_text(
            select(run_definitions, state.label("lifecycle_state")).where(
                d.deleted_at.is_(None), d.definition_type.in_(("scheduled", "watch")),
                d.enabled > 0, state.in_(("waiting", "running")),
            )
        )
        assert "ix_run_definitions_live" in live_enabled_plan and "enabled>?" in live_enabled_plan

        flying_pk_plan = plan_text(
            select(run_definitions, state.label("lifecycle_state")).where(d.id.in_(flying))
        )
        assert "sqlite_autoindex_run_definitions_1" in flying_pk_plan

        paused_plan = plan_text(
            select(func.count()).where(*filters, d.enabled == 0, d.retired_at.is_(None), state == "paused")
        )
        assert "ix_definitions_armed_kind" in paused_plan

        prob_ids = func.json_each(json.dumps(["paused-tripped", "at-earlier"])).table_valued("value").alias("prob_ids")
        problem_plan = plan_text(
            select(d.id).select_from(prob_ids.join(run_definitions, d.id == prob_ids.c.value))
            .order_by(func.julianday(d.updated_at).desc(), d.id)
        )
        assert "sqlite_autoindex_run_definitions_1" in problem_plan


