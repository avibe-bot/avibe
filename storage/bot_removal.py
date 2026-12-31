"""Definition transitions owned by Bot removal, under the Bot writer's reservation."""
from __future__ import annotations

import json
from datetime import datetime, timezone

from sqlalchemy import case, func, select, update

from storage import background as bg
from storage.agent_session_rows import hidden_bot_session_ids
from storage.background_definitions import _reconcile_browser_successors
from storage.models import agent_runs, run_definitions as definitions
from storage.session_reclaim import BOT_PAUSE
from storage.task_clock import remove_cron_clock, reset_cron_clock


def _live():
    d = definitions.c
    return (d.definition_type.in_(("scheduled", "watch")), d.deleted_at.is_(None), d.retired_at.is_(None))


def removal_counts(conn, bot, *, pause_id=None):
    """Preview and commit use exactly the same set. A job Watch releases its job permanently."""
    from core.im_reply import bound_room_counts
    from storage.models import agent_sessions

    counts = dict(tasks=0, watches=0, stopped_commands=0, topics=0, **bound_room_counts(conn, [bot.handle])[bot.handle])
    s = agent_sessions.c
    partner = case((func.json_valid(s.metadata_json) == 1, func.json_extract(s.metadata_json, "$.partner_agent_id")))
    counts["topics"] = conn.scalar(select(func.count()).select_from(agent_sessions).where(
        s.status == "active", s.visibility == "topic", partner == bot.agent.id,
    ))
    if getattr(bot, "from_chat", None) is not None:
        # A partner made from an ordinary chat goes back to being that chat with the same Session id:
        # its Tasks and Watches belong to that Session and keep running (Product 2026-12-30).
        return counts
    d = definitions.c
    rows = conn.execute(select(d.id, d.definition_type, d.schedule_type, d.metadata_json).where(
        *_live(), d.enabled == 1, bg.scheduled_definition_reclaimable_by_session_expression(bot.session_id),
    )).all()
    for row in rows:
        watch = row.definition_type == "watch"
        counts["watches" if watch else "tasks"] += 1
        metadata = bg._json_loads(row.metadata_json, None)
        job = watch and bg.watch_job_target(metadata) is not None
        if job:
            counts["stopped_commands"] += 1
        if pause_id:
            values = {"enabled": 0, "updated_at": bg._utc_now_iso()}
            # Never overwrite a damaged legacy payload to manufacture a resume right.
            if isinstance(metadata, dict) and not job:
                metadata[BOT_PAUSE] = pause_id
                values["metadata_json"] = json.dumps(metadata)
            conn.execute(update(definitions).where(d.id == row.id).values(**values))
            if row.schedule_type == "cron":
                remove_cron_clock(conn, row.id)
            # A claim without a PID is still revocable. A Delivery has its own owner.
            r = agent_runs.c
            now = values["updated_at"]
            stopped = conn.execute(update(agent_runs).where(
                r.definition_id == row.id, r.run_type.in_(bg.EXECUTION_RUN_TYPES),
                r.status.in_(bg._status_query_values("queued") + bg._status_query_values("running")),
                r.pid.is_(None), r.delivery_id.is_(None),
            ).values(status="canceled", cancel_requested=1, cancel_requested_at=now, completed_at=now,
                     updated_at=now).returning(agent_runs)).mappings().all()
            bg._defer_run_rows_updated_from_connection(conn, stopped)
            _reconcile_browser_successors(conn, row.id)
    return counts


def _resume_task(row, metadata, target, values, now):
    if row["schedule_type"] == "at":
        try:
            due = bg.resolve_run_at(row["run_at"], row["timezone"])
        except (ValueError, TypeError, KeyError, OverflowError):
            return  # Leave an invalid legacy schedule paused for repair.
        if due <= now:
            metadata.pop(bg.COMMAND_TIMED_OUT_METADATA_KEY, None)
            metadata.pop(bg.TASK_LAST_RESULT_STATUS_METADATA_KEY, None)
            values.update(retired_at=values["updated_at"], retirement_reason=bg.TASK_RETIREMENT_SCHEDULE_MISSED,
                          last_run_at=None, last_run_id=None, last_error=None, last_exit_code=None)
            return
    if not bg.task_resume_block(metadata, target):
        values["enabled"] = 1
        if row["schedule_type"] == "cron":
            metadata[bg.BOT_CRON_RESUMED] = values["updated_at"]


def resume_removed_work(conn, agent_id, previous):
    """Consume each mark once, even if a second removed Bot still blocks this row."""
    pause_id = previous.get("pause_id")
    if not previous.get("removed_at") or not isinstance(pause_id, str) or not pause_id.startswith(f"{agent_id}:"):
        return set()
    d = definitions.c
    mark = case((func.json_valid(d.metadata_json) == 1, func.json_extract(d.metadata_json, f"$.{BOT_PAUSE}")))
    rows = conn.execute(select(definitions).where(*_live(), d.enabled == 0, mark == pause_id)).mappings().all()
    hidden = hidden_bot_session_ids(conn, can_read=True) if rows else set()
    changed = set()
    now = datetime.now(timezone.utc)
    for row in rows:
        metadata = json.loads(row["metadata_json"])
        metadata.pop(BOT_PAUSE)
        target = bg._definition_binding_value(row["session_policy"], row["session_id"])
        values = {"updated_at": now.isoformat()}
        if target in hidden or bg.definition_owner_session_id(metadata) in hidden:
            pass  # Manual resume only; there is no second removal mark.
        elif row["definition_type"] == "watch":
            metadata = bg.watch_metadata_after_resume(metadata, resumed_at=values["updated_at"])
            values.update(dict.fromkeys(bg.definition_resume_clear_columns("watch", row["mode"])))
            values["enabled"] = 1
        else:
            _resume_task(row, metadata, target, values, now)
        conn.execute(update(definitions).where(d.id == row["id"]).values(**values, metadata_json=json.dumps(metadata)))
        if values.get("enabled") and row["schedule_type"] == "cron":
            reset_cron_clock(conn, row["id"])
        _reconcile_browser_successors(conn, row["id"])
        changed.add(row["definition_type"])
    return changed
