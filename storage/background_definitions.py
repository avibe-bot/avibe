"""Scheduled-task and watch definition CRUD and job-watch lifecycle mixin.

Extracted from ``storage.background`` to keep the SQLite background store modular
while preserving exact SQL queries, transaction boundaries, and dynamic
monkeypatch seams on ``storage.background``.
"""

from __future__ import annotations

from bisect import insort
from pathlib import Path
import threading
from typing import TYPE_CHECKING, Any, Optional, Sequence
from urllib.parse import unquote
import weakref

from sqlalchemy import bindparam, case, func, insert, select, text, update
from sqlalchemy.engine import Connection, CursorResult, Engine
from sqlalchemy.exc import OperationalError

from core.read_attribution import count_logical, track_read_op
from core.watch_cursor_retention import watch_cursor_registration_lock
from storage.agent_session_rows import reserve_write_lock
from storage.db import try_read_index
from storage.definition_invalidation import DefinitionWriter
from storage.job_watch_index import UNRELEASED_JOB_WATCH_INDEX, UNRELEASED_JOB_WATCH_PREDICATE
from storage.models import agent_runs, agent_sessions, command_failure_incidents, run_definitions
from storage.pagination import PageRequest, PageResult
from storage.task_clock import remove_cron_clock, reset_cron_clock

if TYPE_CHECKING:
    from storage.background import DefinitionWriteExpectation


_EXPECTED_DEFINITION_REVISION_TRIGGERS = 5

_DEFINITION_REVISION_FULL_SQL = (
    "SELECT "
    "(SELECT schema_version FROM pragma_schema_version), "
    "(SELECT count(*) FROM main.sqlite_schema "
    "WHERE type = 'trigger' AND tbl_name = 'run_definitions' AND name GLOB 'definition_revisions_*'), "
    "coalesce((SELECT revision FROM main.definition_revisions WHERE definition_type = ?), 0)"
)
_DEFINITION_REVISION_FAST_SQL = (
    "SELECT "
    "(SELECT schema_version FROM pragma_schema_version), "
    "coalesce((SELECT revision FROM main.definition_revisions WHERE definition_type = ?), 0)"
)
_DEFINITION_TRIGGER_COUNT_SQL = (
    "SELECT count(*) FROM main.sqlite_schema "
    "WHERE type = 'trigger' AND tbl_name = 'run_definitions' AND name GLOB 'definition_revisions_*'"
)

_VERIFIED_TRIGGER_SCHEMA_LOCK = threading.Lock()
_VERIFIED_TRIGGER_SCHEMA: weakref.WeakKeyDictionary[Engine, int] = weakref.WeakKeyDictionary()


def _cached_verified_schema_version(engine: Engine | None) -> int | None:
    if engine is None:
        return None
    with _VERIFIED_TRIGGER_SCHEMA_LOCK:
        try:
            return _VERIFIED_TRIGGER_SCHEMA.get(engine)
        except TypeError:
            return None


def _store_verified_schema_version(engine: Engine | None, schema_version: int | None) -> None:
    if engine is None:
        return
    with _VERIFIED_TRIGGER_SCHEMA_LOCK:
        try:
            if schema_version is None:
                _VERIFIED_TRIGGER_SCHEMA.pop(engine, None)
            else:
                _VERIFIED_TRIGGER_SCHEMA[engine] = schema_version
        except TypeError:
            pass


def read_definition_revision(conn: Connection, kind: str, *, cache_schema: bool = True) -> int | None:
    """Read the trigger-maintained resident revision for ``kind``, or ``None`` if unavailable.

    Caches verified 5-trigger presence against ``PRAGMA main.schema_version`` per
    ``Engine`` so steady-state checks read only the DB header page plus the 2-row
    ``definition_revisions`` table instead of walking ``sqlite_schema`` on every poll.
    Any DDL (including ``DROP TRIGGER``) increments ``schema_version`` and forces
    re-verification in the same snapshot.
    """
    engine = getattr(conn, "engine", None)
    cached_sv = _cached_verified_schema_version(engine)
    try:
        if cached_sv is None:
            row = conn.exec_driver_sql(_DEFINITION_REVISION_FULL_SQL, (kind,)).first()
            if row is None or int(row[1] or 0) != _EXPECTED_DEFINITION_REVISION_TRIGGERS:
                return None
            sv = int(row[0] or 0)
            if cache_schema and sv > 0:
                _store_verified_schema_version(engine, sv)
            return int(row[2] or 0)

        row = conn.exec_driver_sql(_DEFINITION_REVISION_FAST_SQL, (kind,)).first()
        if row is None:
            return None
        sv = int(row[0] or 0)
        if sv == cached_sv and sv > 0:
            return int(row[1] or 0)

        # Schema changed since last verification: re-check all 5 triggers in this snapshot.
        trig_count = int(conn.exec_driver_sql(_DEFINITION_TRIGGER_COUNT_SQL).scalar() or 0)
        if trig_count != _EXPECTED_DEFINITION_REVISION_TRIGGERS:
            _store_verified_schema_version(engine, None)
            return None
        if cache_schema and sv > 0:
            _store_verified_schema_version(engine, sv)
        return int(row[1] or 0)
    except OperationalError:
        _store_verified_schema_version(engine, None)
        return None


class ResidentRows(list):
    """Ordered resident ``run_definitions`` tuples with their snapshot revision token."""

    __slots__ = ("revision",)

    def __init__(self, items: Sequence[tuple] = (), *, revision: int | None = None) -> None:
        super().__init__(items)
        self.revision = revision


class DefinitionReceipt:
    """One call's post-image. Consume only after a committed True return."""

    def __init__(self, definition_id: str, kind: str):
        self.definition_id = definition_id
        self.kind = kind
        self.row = None
        self.revision: int | None = None
        self.captured = False

    def capture(self, conn: Connection, definition_id: str) -> None:
        if definition_id != self.definition_id:
            raise ValueError("unexpected definition receipt")
        d = run_definitions.c
        self.row = conn.execute(select(run_definitions).where(
            d.id == definition_id, d.definition_type == self.kind,
            d.retired_at.is_(None), d.deleted_at.is_(None),
        )).mappings().one_or_none()
        self.revision = read_definition_revision(conn, self.kind, cache_schema=False)
        self.captured = True

    def patch(self, baseline: list[tuple] | None) -> ResidentRows | None:
        if baseline is None or not self.captured:
            return None
        # Never refresh other IDs from a new snapshot: another writer may have
        # committed before or after this write, including an exact ABA restore.
        columns = run_definitions.c.keys()
        ident, created = columns.index("id"), columns.index("created_at")
        was_resident = any(row[ident] == self.definition_id for row in baseline)
        rows = [row for row in baseline if row[ident] != self.definition_id]
        if self.row is not None:
            insort(rows, tuple(self.row.values()), key=lambda row: (row[created], row[ident]))
        patched_rev: int | None = None
        baseline_rev = baseline.revision if isinstance(baseline, ResidentRows) else None
        if baseline_rev is not None and self.revision is not None:
            expected_delta = 1 if (was_resident or self.row is not None) else 0
            if self.revision == baseline_rev + expected_delta:
                patched_rev = self.revision
        count_logical("definition_compare", self_patched=1)
        return ResidentRows(rows, revision=patched_rev)


def _without_bot_pause(raw):
    path = f"$.{_background().BOT_PAUSE}"
    marked = case((func.json_valid(raw) == 1, func.json_type(raw, path))).is_not(None)
    return case((marked, func.json_remove(raw, path)), else_=raw)


def _reconcile_browser_successors(conn, definition_id):
    import time

    from storage.browser_handover_grants import reconcile_successors

    reconcile_successors(conn, int(time.time()), definition_id=definition_id)


def _background():
    from storage import background

    return background


def _unreleased_job_watch_rows(conn: Connection, job_ids: list[str] | None = None) -> CursorResult[Any]:
    # Even with identical WHERE terms, SQLite can prefer the broad type_enabled
    # index and a sort. Pin the small partial index, except on pre-0121 readers.
    def read(hint: str) -> CursorResult[Any]:
        source = f"FROM run_definitions {hint} WHERE {UNRELEASED_JOB_WATCH_PREDICATE}"
        if job_ids is None:
            return conn.execute(text(
                "SELECT id, enabled, deleted_at, metadata_json, "
                "(SELECT status FROM agent_sessions WHERE id = run_definitions.session_id LIMIT 1) AS session_status "
                f"{source} ORDER BY created_at, id"
            ))
        job_id = (
            "CASE WHEN json_valid(metadata_json) = 1 "
            "THEN json_extract(metadata_json, '$.watch_target.job_id') END"
        )
        return conn.execute(
            text(f"SELECT {job_id} {source} AND ({job_id}) IN :job_ids").bindparams(
                bindparam("job_ids", expanding=True)
            ),
            {"job_ids": job_ids},
        )

    with try_read_index(UNRELEASED_JOB_WATCH_INDEX):
        return read(f"INDEXED BY {UNRELEASED_JOB_WATCH_INDEX}")
    return read("")


def record_command_failure(conn: Connection, definition_id: str, run_id: str, fingerprint: str) -> bool | None:
    """Decide repeat escalation inside the result writer; None means already stamped."""
    incident = command_failure_incidents
    match_task = incident.c.definition_id == definition_id
    previous = conn.execute(select(incident).where(match_task)).first()
    if previous is not None and previous.fire_id == run_id:
        return None
    # Stop can retract a command after its stamp. Restore the incident it
    # replaced instead of counting a canceled failure, even a different one.
    prior_key, prior_reported = None, False
    if previous is not None:
        if _background().agent_run_cancellation_won_in_connection(conn, previous.fire_id):
            prior_key, prior_reported = previous.prior_fingerprint, previous.prior_reported
        else:
            prior_key, prior_reported = previous.fingerprint, previous.reported
    same = prior_key == fingerprint
    facts = dict(fingerprint=fingerprint, fire_id=run_id, reported=int(same), prior_fingerprint=prior_key,
                 prior_reported=int(prior_reported), recovery_fire_id=None)
    if previous is None:
        conn.execute(insert(incident).values(definition_id=definition_id, **facts))
    else:
        conn.execute(update(incident).where(match_task).values(**facts))
    return same and not prior_reported


class _BackgroundDefinitionsMixin:
    def list_scheduled_tasks(
        self, *, include_retired: bool = True, enrich: bool = True, resident_rows: list[tuple] | None = None
    ) -> list[dict[str, Any]]:
        return self._list_definitions(
            "scheduled",
            resident_rows=resident_rows,
            converter=self._scheduled_task_from_row,
            include_retired=include_retired,
            enrich=enrich,
        )

    def list_scheduled_tasks_page(
        self,
        *,
        status: Optional[str] = None,
        query: Optional[str] = None,
        session_id: Optional[str] = None,
        page_request: PageRequest | None,
        newest_first: bool = True,
        include_successful_finished: bool = True,
        enabled_first: bool = False,
    ) -> PageResult[dict[str, Any]]:
        activity = func.coalesce(
            run_definitions.c.last_run_at,
            run_definitions.c.updated_at,
            run_definitions.c.created_at,
            "",
        )
        return self._list_definitions_page(
            "scheduled",
            activity=activity,
            converter=self._scheduled_task_from_row,
            status=status,
            query=query,
            session_id=session_id,
            page_request=page_request,
            newest_first=newest_first,
            include_successful_finished=include_successful_finished,
            enabled_first=enabled_first,
        )

    def count_scheduled_tasks(
        self, *, query: Optional[str] = None, session_id: Optional[str] = None
    ) -> dict[str, int]:
        return self._definition_counts("scheduled", query=query, session_id=session_id)

    def get_scheduled_task(
        self, definition_id: str, *, include_removed: bool = False
    ) -> Optional[dict[str, Any]]:
        """One live task, or with ``include_removed`` also a removed one.

        A removed row reads ``lifecycle_state: removed`` and carries ``removed_at``.
        """

        stmt = (
            self._definitions_query("scheduled", include_removed=include_removed)
            .where(run_definitions.c.id == definition_id)
            .limit(1)
        )
        with self.engine.connect() as conn:
            row = conn.execute(stmt).mappings().first()
            if row is None:
                return None
            return self._enrich_definitions(
                [self._scheduled_task_from_row(row)], conn, definition_type="scheduled"
            )[0]

    def upsert_scheduled_task(
        self,
        payload: dict[str, Any],
        *,
        expect: DefinitionWriteExpectation | None = None,
        expected_enabled_agent_id: Optional[str] = None,
        expected_reference_agent_id: Optional[str] = None,
        expected_schedule_generation: Optional[dict[str, str]] = None,
        expected_terminal_run_id: Optional[str] = None,
        retry_busy: bool = False,
        reset_clock: bool = True,
        receipt: DefinitionReceipt | None = None,
    ) -> bool:
        """Write a whole scheduled-task row. ``False`` means the write was REFUSED.

        ``expect`` is the state the payload was derived from (see
        ``DefinitionWriteExpectation``); pass it from every caller that read the
        definition before building the payload, so a teardown committed in between
        cannot be silently reverted.
        """
        bg = _background()

        def write():
            return self._upsert_definition(
                self._scheduled_task_values(payload),
                reset_clock=reset_clock,
                receipt=receipt,
                expect=expect,
                definition_type="scheduled task",
                expected_enabled_agent_id=expected_enabled_agent_id,
                expected_reference_agent_id=expected_reference_agent_id,
                extra_predicates=(
                    bg.task_schedule_owner_unchanged(
                        expected_schedule_generation, expected_terminal_run_id
                    )
                    if expected_schedule_generation is not None
                    and expected_terminal_run_id is not None
                    else ()
                ),
            )

        # Only worker-owned terminal projections opt in. Creation/edit and
        # synchronous lifecycle callers keep their existing single attempt.
        return bg.retry_sqlite_write(write) if retry_busy else write()

    def _watch_cursors_dir(self) -> Optional[Path]:
        db_name = getattr(getattr(self, "engine", None), "url", None)
        database = getattr(db_name, "database", None) if db_name is not None else None
        if not isinstance(database, str) or not database or database == ":memory:":
            return None
        if database.startswith("file:"):
            database = unquote(database[len("file:") :].split("?", 1)[0])
        if not database or database == ":memory:":
            return None
        return Path(database).expanduser().resolve().parent / "watch-cursors"

    def upsert_scheduled_task_with_binding_notice(
        self,
        payload: dict[str, Any],
        *,
        expect: DefinitionWriteExpectation,
        notice: dict[str, Any],
    ) -> bool:
        """Commit a recovery marker and its owed notice as one durable effect."""
        bg = _background()

        with watch_cursor_registration_lock(self._watch_cursors_dir()), self.engine.begin() as conn:
            self.stamp_binding_change_notice(_conn=conn, **notice)
            landed = bg.upsert_definition_in_connection(
                conn,
                self._scheduled_task_values(payload),
                expect=expect,
                definition_type="scheduled task",
            )
            if not landed:
                # A normal return from ``engine.begin()`` COMMITs. The notice was
                # written earlier in this transaction, so an explicit rollback is
                # what keeps a refused definition CAS from publishing stale news.
                conn.rollback()
                return False
        return True

    def remove_task(self, definition_id: str, *, deleted_at: Optional[str] = None) -> bool:
        bg = _background()
        with watch_cursor_registration_lock(self._watch_cursors_dir()), self.engine.begin() as conn:
            result = conn.execute(
                update(run_definitions)
                .where(run_definitions.c.id == definition_id)
                .where(run_definitions.c.deleted_at.is_(None))
                .values(deleted_at=deleted_at or bg._utc_now_iso(),
                        metadata_json=_without_bot_pause(run_definitions.c.metadata_json))
            )
            if result.rowcount:
                remove_cron_clock(conn, definition_id)
                conn.execute(command_failure_incidents.delete().where(command_failure_incidents.c.definition_id == definition_id))
                _reconcile_browser_successors(conn, definition_id)
            return bool(result.rowcount)

    def set_definition_enabled(
        self,
        definition_id: str,
        enabled: bool,
        *,
        definition_type: Optional[str] = None,
    ) -> bool:
        bg = _background()
        with watch_cursor_registration_lock(self._watch_cursors_dir()), self.engine.begin() as conn:
            if enabled:
                # The resumability decision and enabling UPDATE are one atomic
                # transition. Without the writer reservation, /new can stamp an
                # orphan-owner block after the SELECT and before this UPDATE.
                reserve_write_lock(conn)
            values: dict[str, Any] = {"enabled": 1 if enabled else 0, "updated_at": bg._utc_now_iso()}
            # Pausing an already consumed one-shot changes intent, not its run history.
            if not enabled:
                values["metadata_json"] = case(
                    (run_definitions.c.retirement_reason == bg.TASK_RETIREMENT_SCHEDULE_CONSUMED,
                     func.json_set(run_definitions.c.metadata_json, f"$.{bg.TASK_PAUSED_AFTER_CONSUMPTION}", "paused")),
                    else_=run_definitions.c.metadata_json,
                )
            if enabled:
                # Resuming may start a new lifecycle, and the old one must stop
                # deciding the row's state when it does. The rule needs to know
                # what the row *is*, so read before writing — and do it here, at
                # the single UPDATE every caller reaches, rather than asking each
                # caller to remember. The Harness UI toggle skipping this is what
                # made a resumed-then-paused watch vanish from its own list.
                current = (
                    conn.execute(
                        select(
                            run_definitions.c.definition_type,
                            run_definitions.c.mode,
                            run_definitions.c.schedule_type,
                            run_definitions.c.retired_at,
                            run_definitions.c.enabled,
                            bg.definition_binding_column(run_definitions.c.session_id).label("session_id"),
                            run_definitions.c.metadata_json,
                        )
                        .where(run_definitions.c.id == definition_id)
                        .where(run_definitions.c.deleted_at.is_(None))
                    )
                    .mappings()
                    .first()
                )
                if current is not None and not current["enabled"]:
                    if current["definition_type"] == "scheduled":
                        bg.require_task_resumable(
                            definition_id,
                            metadata=bg._json_loads(current["metadata_json"], {}),
                            session_id=current["session_id"],
                            schedule_type=current["schedule_type"],
                            retired_at=current["retired_at"],
                        )
                    clear_columns = bg.definition_resume_clear_columns(
                        current["definition_type"], current["mode"]
                    )
                    values.update(dict.fromkeys(clear_columns, None))
                    if current["definition_type"] == "watch":
                        metadata = bg._json_loads(current["metadata_json"], {})
                        values["metadata_json"] = bg._json_dumps(
                            bg.watch_metadata_after_resume(
                                metadata if isinstance(metadata, dict) else {},
                                resumed_at=values["updated_at"],
                            )
                        )
            raw = values.get("metadata_json", run_definitions.c.metadata_json)
            values["metadata_json"] = _without_bot_pause(raw)
            stmt = (
                update(run_definitions)
                .where(run_definitions.c.id == definition_id)
                .where(run_definitions.c.deleted_at.is_(None))
                .values(**values)
            )
            if definition_type is not None:
                stmt = stmt.where(run_definitions.c.definition_type == definition_type)
            result = conn.execute(stmt)
            if result.rowcount:
                if (enabled and current is not None and not current["enabled"]
                        and current["definition_type"] == "scheduled" and current["schedule_type"] == "cron"):
                    reset_cron_clock(conn, definition_id)
                elif not enabled and definition_type != "watch":
                    remove_cron_clock(conn, definition_id)
                _reconcile_browser_successors(conn, definition_id)
            return bool(result.rowcount)

    def retire_missed_one_shot(
        self,
        definition_id: str,
        *,
        expected_run_at: str,
        expected_timezone: str,
        expected_updated_at: str,
        retired_at: Optional[str] = None,
    ) -> bool:
        """Persist one APScheduler-owned missed ``at`` transition.

        The schedule identity is part of the compare-and-set. A stale misfire
        event from a job that was edited cannot retire the replacement schedule.
        """
        bg = _background()

        now = retired_at or bg._utc_now_iso()
        metadata_without_result = case(
            (
                func.json_valid(run_definitions.c.metadata_json) == 1,
                func.json_remove(
                    run_definitions.c.metadata_json,
                    f"$.{bg.COMMAND_TIMED_OUT_METADATA_KEY}",
                    f"$.{bg.TASK_LAST_RESULT_STATUS_METADATA_KEY}",
                ),
            ),
            else_=run_definitions.c.metadata_json,
        )
        with self.engine.begin() as conn:
            result = conn.execute(
                update(run_definitions)
                .where(run_definitions.c.id == definition_id)
                .where(run_definitions.c.definition_type == "scheduled")
                .where(run_definitions.c.schedule_type == "at")
                .where(run_definitions.c.enabled != 0)
                .where(run_definitions.c.deleted_at.is_(None))
                .where(run_definitions.c.retired_at.is_(None))
                .where(run_definitions.c.run_at == expected_run_at)
                .where(run_definitions.c.timezone == expected_timezone)
                .where(run_definitions.c.updated_at == expected_updated_at)
                .values(
                    enabled=0,
                    retired_at=now,
                    retirement_reason=bg.TASK_RETIREMENT_SCHEDULE_MISSED,
                    last_run_at=None,
                    last_run_id=None,
                    last_error=None,
                    last_exit_code=None,
                    metadata_json=metadata_without_result,
                    updated_at=now,
                )
            )
            if result.rowcount:
                _reconcile_browser_successors(conn, definition_id)
        return bool(result.rowcount)

    def list_watches(
        self, *, include_retired: bool = True, enrich: bool = True, resident_rows: list[tuple] | None = None
    ) -> list[dict[str, Any]]:
        return self._list_definitions(
            "watch",
            resident_rows=resident_rows,
            converter=self._watch_from_row,
            include_retired=include_retired,
            enrich=enrich,
        )

    def list_watches_page(
        self,
        *,
        status: Optional[str] = None,
        query: Optional[str] = None,
        session_id: Optional[str] = None,
        page_request: PageRequest | None,
        newest_first: bool = True,
        include_successful_finished: bool = True,
        enabled_first: bool = False,
    ) -> PageResult[dict[str, Any]]:
        activity = func.coalesce(
            run_definitions.c.last_event_at,
            run_definitions.c.last_started_at,
            run_definitions.c.updated_at,
            run_definitions.c.created_at,
            "",
        )
        return self._list_definitions_page(
            "watch",
            activity=activity,
            converter=self._watch_from_row,
            status=status,
            query=query,
            session_id=session_id,
            page_request=page_request,
            newest_first=newest_first,
            include_successful_finished=include_successful_finished,
            enabled_first=enabled_first,
        )

    def count_watches(
        self, *, query: Optional[str] = None, session_id: Optional[str] = None
    ) -> dict[str, int]:
        return self._definition_counts("watch", query=query, session_id=session_id)

    def get_watch(self, watch_id: str, *, include_removed: bool = False) -> Optional[dict[str, Any]]:
        """One live watch, or with ``include_removed`` also a removed one; see ``get_scheduled_task``."""

        stmt = (
            self._definitions_query("watch", include_removed=include_removed)
            .where(run_definitions.c.id == watch_id)
            .limit(1)
        )
        with self.engine.connect() as conn:
            row = conn.execute(stmt).mappings().first()
            if row is None:
                return None
            return self._enrich_definitions([self._watch_from_row(row)], conn, definition_type="watch")[0]

    def upsert_watch(
        self,
        payload: dict[str, Any],
        *,
        expect: DefinitionWriteExpectation | None = None,
        expected_enabled_agent_id: Optional[str] = None,
        expected_reference_agent_id: Optional[str] = None,
        extra_predicates: Sequence[Any] = (),
        receipt: DefinitionReceipt | None = None,
    ) -> bool:
        """Write a whole watch row. ``False`` means the write was REFUSED.

        The twin of ``upsert_scheduled_task``: same table, same full-row shape, same
        guard. Watches are reclaimed by the same ``reclaim_bound_definitions`` call,
        so guarding only the task side would leave the identical hole open.
        """

        return self._upsert_definition(
            self._watch_values(payload),
            receipt=receipt,
            expect=expect,
            definition_type="watch",
            expected_enabled_agent_id=expected_enabled_agent_id,
            expected_reference_agent_id=expected_reference_agent_id,
            extra_predicates=extra_predicates,
        )

    def adopt_or_create_job_watch(self, payload: dict[str, Any]) -> str:
        """The id of the Watch that owns ``payload``'s job, written from ``payload`` if none does.

        Recovery invariant J6: one job, at most one Watch, whatever crashed in between.
        Keyed by ``job_id`` across live AND removed rows -- a removed Watch still owned
        the job, and its removal is what stops it -- and decided under the write lock,
        so two hand-overs of one job converge on one row, and a Session teardown is
        either before it (seen here) or after it (its reclaim sees the row). Once this
        returns, the row is committed.
        """
        bg = _background()

        target = bg.watch_job_target(payload.get("metadata"))
        if target is None:
            raise ValueError("a job Watch needs a job target")
        values = self._watch_values(payload)
        with watch_cursor_registration_lock(self._watch_cursors_dir()), self.engine.begin() as conn:
            reserve_write_lock(conn)
            with track_read_op("job_watch_locked_check"):
                existing = bg._job_watch_id(conn, target["job_id"])
            if existing is not None:
                return existing
            session_status = conn.execute(
                select(agent_sessions.c.status)
                .where(agent_sessions.c.id == values["session_id"])
                .limit(1)
            ).scalar_one_or_none()
            if session_status is None or session_status == "archived":
                # The Session's teardown (archive, or the ``/new`` hard delete)
                # committed first, so its reclaim could not see this Watch. It is born
                # removed, and the ownership sweep stops the job, so the command never
                # runs unowned and no follow-up targets the dead Session.
                values["deleted_at"] = bg._utc_now_iso()
            if target.get("speaks_by_send") is True and target.get("partner_private") is not True:
                import json

                from storage.agent_session_rows import is_bot_session
                from storage.job_watch_privacy import origin_turn_is_partner_private

                sid = values.get("session_id")
                if sid and (is_bot_session(conn, sid) or origin_turn_is_partner_private(conn, sid, target)):
                    raw_meta = values.get("metadata_json")
                    parsed_meta = bg._json_loads(raw_meta, None) if isinstance(raw_meta, str) else None
                    if isinstance(parsed_meta, dict) and isinstance(parsed_meta.get(bg.WATCH_TARGET_METADATA_KEY), dict):
                        parsed_meta[bg.WATCH_TARGET_METADATA_KEY]["partner_private"] = True
                        values["metadata_json"] = json.dumps(parsed_meta, ensure_ascii=False, separators=(",", ":"))
            bg.upsert_definition_in_connection(conn, values, expect=None, definition_type="watch")
        return str(values["id"])

    def find_job_watch(self, job_id: str) -> Optional[str]:
        """The id of the Watch that owns or owned ``job_id``, removed rows included."""
        bg = _background()

        with self.engine.connect() as conn, track_read_op("job_watch_precheck"):
            return bg._job_watch_id(conn, job_id)

    def list_job_watch_targets(self) -> list[dict[str, Any]]:
        """Every job Watch whose job may still need its owner: live, paused, and removed rows not yet released.

        ``session_archived`` tells a Session archive (which soft-deletes the Watch) from
        a plain removal, so the job is stopped with the reason that ended it.
        """
        bg = _background()

        targets: list[dict[str, Any]] = []
        with self.engine.connect() as conn:
            for row in _unreleased_job_watch_rows(conn).mappings():
                target = bg.watch_job_target(bg._json_loads(row["metadata_json"], {}))
                if target is None:
                    continue
                targets.append(
                    {
                        "id": row["id"],
                        "enabled": bool(row["enabled"]),
                        "deleted": row["deleted_at"] is not None,
                        "session_archived": row["session_status"] == "archived",
                        "target": target,
                    }
                )
        return targets

    def job_watch_settled(self, job_id: str) -> bool:
        """Whether every Watch of ``job_id`` has settled it (J5): ``True`` when none ever owned it."""

        return job_id not in self.unsettled_job_watches([job_id])

    def unsettled_job_watches(self, job_ids: list[str]) -> set[str]:
        """Which candidate jobs have an unreleased Watch, including paused/deleted Watches."""
        with self.engine.connect() as conn:
            return set(_unreleased_job_watch_rows(conn, job_ids).scalars())

    def release_job_watch(self, watch_id: str, *, released_at: str) -> bool:
        """Record that ``watch_id`` no longer has a job to manage; one key, whatever else the row holds."""
        bg = _background()

        with self.engine.begin() as conn:
            result = conn.execute(
                update(run_definitions)
                .where(run_definitions.c.id == watch_id)
                .where(bg._watch_target_sql("kind") == bg.WATCH_TARGET_KIND_JOB)
                .values(
                    metadata_json=func.json_set(
                        run_definitions.c.metadata_json,
                        f"$.{bg.WATCH_TARGET_METADATA_KEY}.released_at",
                        released_at,
                    )
                )
            )
            return bool(result.rowcount)

    def _upsert_definition(
        self,
        values: dict[str, Any],
        *,
        expect: DefinitionWriteExpectation | None,
        definition_type: str,
        expected_enabled_agent_id: Optional[str] = None,
        expected_reference_agent_id: Optional[str] = None,
        extra_predicates: Sequence[Any] = (),
        reset_clock: bool = False,
        receipt: DefinitionReceipt | None = None,
    ) -> bool:
        """The one full-row ``run_definitions`` write, guarded once for both types."""
        bg = _background()

        with watch_cursor_registration_lock(self._watch_cursors_dir()), self.engine.begin() as conn:
            writer = conn.connection.driver_connection
            changes = writer.total_changes if isinstance(writer, DefinitionWriter) and not writer.in_transaction else None
            if expected_enabled_agent_id is not None or expected_reference_agent_id is not None:
                reserve_write_lock(conn)
            if expected_enabled_agent_id is not None:
                bg._require_enabled_agent_identity(
                    conn,
                    agent_name=values.get("agent_name"),
                    expected_agent_id=expected_enabled_agent_id,
                )
            elif expected_reference_agent_id is not None:
                identity = bg._require_agent_reference_identity(
                    conn,
                    expected_agent_id=expected_reference_agent_id,
                )
                values["agent_name"] = identity["name"]
            written = bg.upsert_definition_in_connection(
                conn,
                values,
                expect=expect,
                definition_type=definition_type,
                extra_predicates=extra_predicates,
            )
            if written:
                after_upsert = writer.total_changes if changes is not None else None
                if reset_clock:
                    if values["schedule_type"] == "cron" and values["enabled"]:
                        reset_cron_clock(conn, values["id"])
                    elif expect is not None:
                        remove_cron_clock(conn, values["id"])
                _reconcile_browser_successors(conn, values["id"])
                if receipt is not None:
                    receipt.capture(conn, values["id"])
                    if changes is not None and after_upsert is not None:
                        delta = after_upsert - changes
                        if delta == 1 or (delta == 2 and receipt.revision is not None):
                            writer.note_definition_write(values["id"], changes, expected_changes=after_upsert)
            return written

    def upsert_watch_with_queued_run(
        self,
        payload: dict[str, Any],
        *,
        expect: DefinitionWriteExpectation | None,
        run_payload: dict[str, Any],
        extra_predicates: Sequence[Any] = (),
        receipt: DefinitionReceipt | None = None,
    ) -> bool:
        """A guarded watch stamp and the outbox row it authorises, ONE transaction.

        HFR-269 -- the bug this method exists to remove. HFR-267 put the guarded stamp
        BEFORE the enqueue, which is necessary and was not sufficient, because two
        commits are not one decision:

            self.store.mark_cycle_result(...)           # transaction 1, COMMITS
            self.request_store.enqueue_hook_send(...)    # transaction 2, COMMITS

        A ``/new`` reclaim or an archive from another connection can commit in the gap
        between those two commits. The stamp is then accepted -- it won its
        compare-and-set fairly, before the teardown -- and the hook is queued
        afterwards anyway, against a definition the database has since paused or
        soft-deleted. The guard refuses nothing because there is nothing left to
        refuse: the ordering change moved the race window, it did not close it.

        The inverse was the other half: an exception between the two commits left a
        ``once``/terminal watch durably disabled with its completion hook LOST, so the
        user is never told the watch finished and the definition cannot say why.

        Both are the same defect -- the stamp and the effect it authorises were
        separate transactions. Here they are one: the outbox row is written on the same
        connection, after the guard, and a refusal or an exception rolls BOTH back.
        ``False`` means nothing was written; the watch is untouched and no hook exists.
        """
        bg = _background()

        values = self._watch_values(payload)
        run_values = self._run_values(run_payload)
        with watch_cursor_registration_lock(self._watch_cursors_dir()), bg.run_update_event_transaction(self.engine) as conn:
            reserve_write_lock(conn)
            unsettled = conn.execute(
                select(agent_runs.c.id)
                .where(agent_runs.c.definition_id == values["id"])
                .where(bg._UNSETTLED_TYPE == "watch")
                .where(bg._not_a_retrying_notice())
                .where(func.unlikely(agent_runs.c.status.in_(
                    bg._status_query_values("queued") + bg._status_query_values("running")
                )))
                .limit(1)
            ).first()
            if unsettled is not None:
                return False
            job_target = bg.watch_job_target(payload.get("metadata"))
            sid = values.get("session_id")
            if job_target is not None and job_target.get("speaks_by_send") is True and sid:
                import json

                from storage.agent_session_rows import is_bot_session
                from storage.job_watch_privacy import only_that_it_ended, origin_turn_is_partner_private

                stored_private = (
                    conn.exec_driver_sql(
                        """SELECT json_type(
                               CASE WHEN json_valid(metadata_json) THEN metadata_json END,
                               '$.watch_target.partner_private'
                           ) FROM run_definitions WHERE id = ? LIMIT 1""",
                        (values["id"],),
                    ).scalar()
                    == "true"
                )
                is_partner_private = (
                    job_target.get("partner_private") is True
                    or stored_private
                    or origin_turn_is_partner_private(conn, sid, job_target)
                )
                if is_partner_private:
                    raw_meta = values.get("metadata_json")
                    parsed_meta = bg._json_loads(raw_meta, None) if isinstance(raw_meta, str) else None
                    if isinstance(parsed_meta, dict) and isinstance(parsed_meta.get(bg.WATCH_TARGET_METADATA_KEY), dict):
                        parsed_meta[bg.WATCH_TARGET_METADATA_KEY]["partner_private"] = True
                        values["metadata_json"] = json.dumps(parsed_meta, ensure_ascii=False, separators=(",", ":"))
                    if not is_bot_session(conn, sid):
                        run_values = only_that_it_ended(run_values, values["id"])
            if not bg.upsert_definition_in_connection(
                conn, values, expect=expect, definition_type="watch", extra_predicates=extra_predicates,
            ):
                return False
            bg._pin_run_to_definition_agent(
                conn, run_values, agent_name=values.get("agent_name")
            )
            bg.enqueue_run_in_connection(conn, run_values)
            _reconcile_browser_successors(conn, values["id"])
            if receipt is not None:
                receipt.capture(conn, values["id"])
        return True

    def upsert_scheduled_task_with_queued_run(
        self,
        payload: dict[str, Any],
        *,
        expect: DefinitionWriteExpectation | None,
        run_payload: Optional[dict[str, Any]],
        repeat_failure_key: Optional[str] = None,
        expected_uncanceled_run_id: Optional[str] = None,
        expected_schedule_generation: Optional[dict[str, str]] = None,
        expected_terminal_run_id: Optional[str] = None,
        receipt: DefinitionReceipt | None = None,
    ) -> bool:
        """A guarded task stamp and the outbox row it authorises, ONE transaction.

        The twin of ``upsert_watch_with_queued_run``, and HFR-269 is the same bug on
        the scheduled side: two commits are not one decision.

            self.store.mark_task_result(...)                # transaction 1, COMMITS
            self.request_store.enqueue_hook_send(...)        # transaction 2, COMMITS

        A ``/new`` reclaim or an archive from another connection can commit in the gap.
        The stamp is accepted -- it won its compare-and-set fairly, before the teardown
        -- and the escalation turn is queued afterwards anyway, against a definition the
        database has since paused or soft-deleted. The inverse is the other half: an
        exception between the two commits leaves a failed one-shot ``at`` task durably
        DISABLED with the failure report that explains it LOST, so the user is never
        told why the task they scheduled never came back.

        Here they are one: the outbox row is written on the same connection, after the
        guard, and a refusal or an exception rolls BOTH back. ``False`` means nothing
        was written; the definition is untouched and no queued run exists.

        Deliberately NOT ``enqueue_definition_run``: that writer re-reads the
        definition server-side and RAISES on a disabled one, and the stamp in this very
        transaction is what disables a failed one-shot.

        ``expected_uncanceled_run_id`` is the PARENT fire, re-read here rather than in
        the caller for the same reason ``cancel_not_requested`` is a SQL predicate: a
        ``vibe runs cancel`` committed while the command was exiting sets the flag from
        another connection, and the caller's snapshot is older than this write. Without
        the re-read the flag could land after the command returned and before this
        stamp, and the run then settled as ``canceled`` while this transaction had
        already marked the definition failed and durably queued an Agent turn -- a
        stopped run that goes on to start follow-up work. Refusing leaves the outcome
        to the terminal projection lane, which is where a canceled fire belongs.
        """
        bg = _background()

        def write(conn: Any) -> bool:
            values = self._scheduled_task_values(payload)
            reserve_write_lock(conn)
            if expected_uncanceled_run_id and bg.agent_run_cancellation_won_in_connection(
                conn, expected_uncanceled_run_id
            ):
                return False
            report = run_payload is not None
            if not bg.upsert_definition_in_connection(
                # Only the refusal LOG's label; the row's ``definition_type`` column
                # comes from ``_scheduled_task_values``. Spelled the way the rest of
                # the scheduled family spells it.
                conn,
                values,
                expect=expect,
                definition_type="scheduled task",
                extra_predicates=(
                    bg.task_schedule_owner_unchanged(
                        expected_schedule_generation, expected_terminal_run_id
                    )
                    if expected_schedule_generation is not None
                    and expected_terminal_run_id is not None
                    else ()
                ),
            ):
                return False
            if repeat_failure_key is not None:
                # Serialized with this command stamp. An independent definition
                # rename or schedule edit cannot overwrite runtime incident state.
                incident = command_failure_incidents
                match_task = incident.c.definition_id == values["id"]
                if not repeat_failure_key:
                    # A zero exit is provisional: Stop can still win settlement.
                    # Keep the incident intact until this exact Run is succeeded.
                    assert expected_uncanceled_run_id
                    conn.execute(update(incident).where(match_task).values(recovery_fire_id=expected_uncanceled_run_id))
                else:
                    assert expected_uncanceled_run_id
                    report = record_command_failure(conn, values["id"], expected_uncanceled_run_id, repeat_failure_key)
                    if report is None:
                        return True
            if report and run_payload is not None:
                run_values = self._run_values(run_payload)
                bg._pin_run_to_definition_agent(conn, run_values, agent_name=values.get("agent_name"))
                bg.enqueue_run_in_connection(conn, run_values)
            if repeat_failure_key:
                # Bind the notice decision to the actual command Run, never to the
                # definition or a hypothetical escalation. A refused transaction
                # leaves the ordinary user notice intact.
                assert expected_uncanceled_run_id
                if report and run_payload is None:
                    # No maintenance Session: the normal terminal failure notice
                    # is the report. Do not suppress it or invent an Agent turn.
                    return True
                key, value = (("escalation_run_id", run_payload["id"]) if report else
                              ("quiet_command_run_id", expected_uncanceled_run_id))
                result = conn.execute(update(agent_runs).where(
                    agent_runs.c.id == expected_uncanceled_run_id,
                    agent_runs.c.definition_id == values["id"],
                    agent_runs.c.run_type == "scheduled",
                ).values(metadata_json=func.json_set(agent_runs.c.metadata_json, f"$.{key}", value)))
                if result.rowcount != 1:
                    raise ValueError("repeat failure decision requires its command run")
            return True

        def write_with_receipt(conn: Connection) -> bool:
            written = write(conn)
            if written and receipt is not None:
                receipt.capture(conn, payload["id"])
            return written

        with watch_cursor_registration_lock(self._watch_cursors_dir()):
            return bg._retry_run_update_write(self.engine, write_with_receipt)
