"""Definition transitions owned by Bot removal, under the Bot writer's reservation."""
from __future__ import annotations

import json
from datetime import datetime, timezone

from sqlalchemy import case, func, select, update

from storage import background as bg
from storage.agent_session_rows import hidden_bot_session_ids
from storage.background_definitions import _reconcile_browser_successors
from storage.models import run_definitions as definitions
from storage.session_reclaim import BOT_PAUSE


def _live():
    d = definitions.c
    return (d.definition_type.in_(("scheduled", "watch")), d.deleted_at.is_(None), d.retired_at.is_(None))


def removal_counts(conn, bot, *, pause_id=None):
    """Preview and commit use exactly the same set. A job Watch releases its job permanently."""
    from core.im_reply import bound_room_counts

    counts = dict(tasks=0, watches=0, stopped_commands=0, **bound_room_counts(conn, [bot.handle])[bot.handle])
    d = definitions.c
    rows = conn.execute(select(d.id, d.definition_type, d.metadata_json).where(
        *_live(), d.enabled == 1, bg.scheduled_definition_reclaimable_by_session_expression(bot.session_id),
    )).all()
    for row in rows:
        watch = row.definition_type == "watch"
        counts["watches" if watch else "tasks"] += 1
        metadata = json.loads(row.metadata_json)
        job = watch and bg.watch_job_target(metadata) is not None
        if job:
            counts["stopped_commands"] += 1
        if pause_id:
            if not job:
                metadata[BOT_PAUSE] = pause_id
            conn.execute(update(definitions).where(d.id == row.id).values(
                enabled=0, updated_at=bg._utc_now_iso(), metadata_json=json.dumps(metadata),
            ))
            _reconcile_browser_successors(conn, row.id)
    return counts


def resume_removed_work(conn, pause_id):
    """Consume each mark once, even if a second removed Bot still blocks this row."""
    if not pause_id:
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
        elif row["schedule_type"] == "at" and bg.resolve_run_at(row["run_at"], row["timezone"]) <= now:
            metadata.pop(bg.COMMAND_TIMED_OUT_METADATA_KEY, None)
            metadata.pop(bg.TASK_LAST_RESULT_STATUS_METADATA_KEY, None)
            values.update(retired_at=values["updated_at"], retirement_reason=bg.TASK_RETIREMENT_SCHEDULE_MISSED,
                          last_run_at=None, last_run_id=None, last_error=None, last_exit_code=None)
        elif not bg.task_resume_block(metadata, target):
            values["enabled"] = 1
            if row["schedule_type"] == "cron":
                metadata[bg.BOT_CRON_RESUMED] = values["updated_at"]
        conn.execute(update(definitions).where(d.id == row["id"]).values(**values, metadata_json=json.dumps(metadata)))
        _reconcile_browser_successors(conn, row["id"])
        changed.add(row["definition_type"])
    return changed
