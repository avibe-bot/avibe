"""Core controller that coordinates between modules and handlers"""

from __future__ import annotations

import asyncio
import concurrent.futures
from contextlib import contextmanager
import itertools
import json
import logging
import sys
import threading
import time
import uuid
import weakref
from collections.abc import Mapping, Set as AbstractSet
from typing import TYPE_CHECKING, Any, Callable, Dict, Iterator, Optional
from config import paths
from config.atomic_io import read_snapshot
from config.platform_registry import get_platform_descriptor
from config.v2_config import (
    DEFAULT_AGENT_BACKEND,
    DEFAULT_AGENT_IDLE_TIMEOUT_SECONDS,
    DEFAULT_AGENT_PROGRESS_STYLE,
    MODEL_HUB_NATIVE_BACKENDS,
    enabled_agent_backends,
)
from modules.im import BaseIMClient, MessageContext, IMFactory
from modules.im.base import INBOUND_ROOM
from modules.im.multi import MultiIMClient
from modules.agent_router import AgentRouter
from modules.agents.service import AgentService
from modules.agents.catalog import AGENT_BACKENDS, default_cli_for_backend
from modules.claude_client import ClaudeClient
from modules.session_manager import SessionManager
from modules.settings_manager import SettingsManager, MultiSettingsManager
from core.handlers import (
    CommandHandlers,
    SessionHandler,
    SettingsHandler,
    MessageHandler,
)
from core.agent_auth_service import AgentAuthService
from core.agent_core.ai.image_limits import prune_expired_downscales
from core.audio_asr import AudioAsrService
from core.citations import CitationBundle
from core.message_context import build_context_session_key
from core.message_dispatcher import ConsolidatedMessageDispatcher
from core.message_output import MessageOutput
from core.processing_indicator import ProcessingIndicatorService
from core.read_attribution import track_read_op
from core.run_settlement import SETTLED_BY_NO_TERMINAL_RESULT
from core.runtime_commands import RuntimeCommandWatcher
from core.runtime_activation import RuntimeActivationRegistry
from core.runtime_ownership import RuntimeOwnershipProvider
from core.runtime_recovery import SessionDeliveryRecoveryHandler
from core.runtime_work import RuntimeWorkLane, RuntimeWorkSupervisor
from core.scheduled_tasks import ScheduledTaskService
from core import seen
from core.show_git import ShowGitCheckpointService
from core.update_checker import UpdateChecker
from core.watches import ManagedWatchService
from core.macos_desktop_wake import watch_macos_desktop_wake
from core.web_ui_watchdog import watch_web_ui
from core.vibe_agents import VibeAgent, VibeAgentStore
from core.blocking import run_blocking
from vibe.i18n import get_supported_languages, t as i18n_t
from core.loop_watchdog import EventLoopWatchdog
from storage.configured_assistants import configured_id
from storage import db as sqlite_db, loop_writers
from vibe.runtime import check_service_lease, current_process_owns_service_instance, mark_service_instance_started

if TYPE_CHECKING:
    pass

logger = logging.getLogger(__name__)

from storage.maintenance_power import is_on_battery

_RUNTIME_WORK_SHUTDOWN_GRACE_SECONDS = 10.0
_MODEL_HUB_SNAPSHOT_RECONCILE_INTERVAL_SECONDS = 5 * 60


class RemovedPlatformIMClient(BaseIMClient):
    """No-op sink for stale replies after an IM platform is hot-disabled."""

    def __init__(self, platform: str):
        from config.v2_config import AvibeConfig
        from modules.im.formatters.avibe_formatter import AvibeFormatter

        super().__init__(AvibeConfig())
        self.platform = platform
        self.formatter = AvibeFormatter()

    def get_default_parse_mode(self) -> Optional[str]:
        return None

    def should_use_thread_for_reply(self) -> bool:
        return False

    def supports_message_editing(self, context: Optional[MessageContext] = None) -> bool:
        return False

    async def send_message(
        self,
        context: MessageContext,
        text: str,
        parse_mode: Optional[str] = None,
        reply_to: Optional[str] = None,
    ) -> Optional[str]:
        logger.info("Dropping stale outbound message for removed IM platform %s", self.platform)
        return None

    async def send_message_with_buttons(
        self,
        context: MessageContext,
        text: str,
        keyboard,
        parse_mode: Optional[str] = None,
    ) -> Optional[str]:
        logger.info("Dropping stale outbound button message for removed IM platform %s", self.platform)
        return None

    async def edit_message(
        self,
        context: MessageContext,
        message_id: str,
        text: Optional[str] = None,
        keyboard: Optional[Any] = None,
        parse_mode: Optional[str] = None,
    ) -> bool:
        return False

    async def remove_inline_keyboard(
        self,
        context: MessageContext,
        message_id: str,
        text: Optional[str] = None,
        parse_mode: Optional[str] = None,
    ) -> bool:
        return False

    async def answer_callback(self, callback_id: str, text: Optional[str] = None, show_alert: bool = False) -> bool:
        return False

    def register_handlers(self):
        return None

    def run(self):
        return None

    def stop(self):
        return None

    async def get_user_info(self, user_id: str) -> Dict[str, Any]:
        return {"id": user_id, "platform": self.platform, "removed": True}

    async def get_channel_info(self, channel_id: str) -> Dict[str, Any]:
        return {"id": channel_id, "platform": self.platform, "removed": True}

    async def add_reaction(self, context: MessageContext, message_id: str, emoji: str) -> bool:
        return False

    async def remove_reaction(self, context: MessageContext, message_id: str, emoji: str) -> bool:
        return False

    async def send_typing_indicator(self, context: MessageContext) -> bool:
        return False

    async def clear_typing_indicator(self, context: MessageContext) -> bool:
        return False

    async def delete_message(self, context: MessageContext, message_id: str) -> bool:
        return False

    async def send_dm(self, user_id: str, text: str, **kwargs):
        return None

    def format_markdown(self, text: str) -> str:
        return text


def _optional_target_str(value: Any) -> Optional[str]:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _target_agent_variant(value: Any, backend: Any = None, agent_name: Any = None) -> Optional[str]:
    variant = _optional_target_str(value)
    if variant is None:
        return None
    sentinel_values = {"default", *AGENT_BACKENDS}
    backend_text = _optional_target_str(backend)
    if backend_text:
        sentinel_values.add(backend_text)
    agent_name_text = _optional_target_str(agent_name)
    if agent_name_text:
        sentinel_values.add(agent_name_text)
    return None if variant in sentinel_values else variant


def _refresh_status_bubble_config(controller: Any) -> None:
    """Best-effort, mtime-guarded reload so Web UI changes to the status-bubble
    settings (progress style + heartbeat/no-output thresholds) take effect for
    turns that never pass through an IM inbound handler first (e.g. scheduled /
    background agent runs), where nothing else calls ``_refresh_config_from_disk``
    before the getters read ``controller.config``.

    Implemented as a module-level helper taking the controller explicitly and
    resolving the reload via ``getattr`` so lightweight test stubs that invoke the
    getters unbound (a bare ``SimpleNamespace`` self) simply skip the refresh
    instead of raising ``AttributeError``.
    """
    refresh = getattr(controller, "_refresh_config_from_disk", None)
    if callable(refresh):
        refresh()


# Idle eviction and the runtime generation sweep run on this cadence.
_IDLE_SWEEP_INTERVAL_SECONDS = 60
_INSTALL_GENERATION_SWEEP_SECONDS = 6 * 60 * 60
# Periodic off-loop SQLite WAL truncation runs at most once per 5 minutes.
_SQLITE_WAL_CHECKPOINT_INTERVAL_SECONDS = 5 * 60
# Bounded off-loop disk retention for agent_core/jobs and agent_core/prompts.
_AGENT_CORE_DISK_RETENTION_INTERVAL_SECONDS = 30 * 60
_AGENT_CORE_DISK_RETENTION_BACKLOG_INTERVAL_SECONDS = 5 * 60


def _remove_retired_memory_runtime(cancel: threading.Event) -> None:
    """Only the old macOS/Linux program tree, never the home's memory data."""
    import errno
    import os
    import stat

    if os.name != "posix" or os.environ.get("AVIBE_RC_PERF_PROBE") == "1":
        return
    if cancel.is_set() or not current_process_owns_service_instance():
        return

    # Pin every directory, including runtime itself. Never resolve a pointer
    # from current.json or follow a link even if it replaces a checked name.
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW

    def remove_directory(parent: int, name: str) -> int:
        directory = os.open(name, flags, dir_fd=parent)
        freed = 0
        try:
            if os.fstat(directory).st_dev != os.fstat(parent).st_dev:
                raise OSError(errno.EXDEV, "Unexpected mount in retired runtime")
            for entry in os.listdir(directory):
                if cancel.is_set():
                    raise InterruptedError
                info = os.stat(entry, dir_fd=directory, follow_symlinks=False)
                if stat.S_ISDIR(info.st_mode):
                    freed += remove_directory(directory, entry)
                else:
                    os.unlink(entry, dir_fd=directory)
                    if stat.S_ISREG(info.st_mode) and info.st_nlink == 1:
                        freed += info.st_size
        finally:
            os.close(directory)
        os.rmdir(name, dir_fd=parent)
        return freed

    try:
        runtime = os.open(paths.get_runtime_dir(), flags)
    except OSError as exc:
        if exc.errno in (errno.ENOENT, errno.ENOTDIR, errno.ELOOP):
            return
        raise
    try:
        try:
            target = os.stat("memory", dir_fd=runtime, follow_symlinks=False)
        except FileNotFoundError:
            return
        if stat.S_ISDIR(target.st_mode):
            freed = remove_directory(runtime, "memory")
            logger.info("Removed retired Memory runtime: freed_bytes=%d", freed)
    finally:
        os.close(runtime)


def _run_agent_core_disk_retention_pass(*, in_flight_sessions: AbstractSet[str] = frozenset()) -> bool:
    """Run one bounded off-loop retention pass for ``agent_core/jobs``, ``agent_core/prompts``, and ``watch-cursors``.

    Returns ``True`` when any store reports remaining backlog so the caller can
    drain smoothly on the shorter backlog cadence without spiking disk I/O.
    """
    from sqlalchemy import select

    from core.agent_core.tools.jobs import call_instance, prune_finished_jobs
    from core.watch_cursor_retention import (
        collect_live_watch_cursor_delta,
        collect_watch_cursor_retention_plan,
        prune_watch_cursors,
    )
    from modules.agents.vibey.prompt_snapshot import prune_prompt_snapshots
    from storage.agent_transcript import has_call_instance_result
    from storage.background import SQLiteBackgroundTaskStore
    from storage.models import agent_sessions

    state_dir = paths.get_state_dir()
    jobs_dir = state_dir / "agent_core" / "jobs"
    prompts_dir = state_dir / "agent_core" / "prompts"
    cursors_dir = state_dir / "watch-cursors"
    has_jobs = jobs_dir.is_dir() and not jobs_dir.is_symlink()
    has_prompts = prompts_dir.is_dir() and not prompts_dir.is_symlink()
    has_cursors = cursors_dir.is_dir() and not cursors_dir.is_symlink()
    if not has_jobs and not has_prompts and not has_cursors:
        return False

    db_path = paths.get_sqlite_state_path()
    try:
        resolved_db = sqlite_db.resolve_sqlite_path(db_path)
        db_present = resolved_db.is_file()
    except Exception:
        logger.warning("Agent-core disk retention deferred: could not resolve SQLite state path", exc_info=True)
        return False

    if not db_present:
        return False

    try:
        engine = sqlite_db.get_cached_sqlite_engine(db_path, read_only=True)
    except Exception:
        logger.warning("Agent-core disk retention deferred: could not open read-only SQLite engine", exc_info=True)
        return False

    has_more = False

    if has_jobs:
        try:
            watches = SQLiteBackgroundTaskStore(db_path=db_path, read_only=True, track_changes=False)

            # Pruning calls the predicate synchronously. Reuse the connection,
            # not a read snapshot, across filesystem work.
            with track_read_op("controller_job_pruning"), engine.connect() as conn:
                def _settled(meta: Any) -> bool:
                    call = call_instance(meta)
                    if call is None:
                        return False
                    return has_call_instance_result(conn, call.session_id, call.response_seq, call.tool_call_id)

                job_stats = prune_finished_jobs(
                    jobs_dir,
                    settled=_settled,
                    unsettled_watches=watches.unsettled_job_watches,
                )
            has_more = has_more or job_stats.has_more
            if job_stats.deleted or job_stats.has_more:
                logger.info(
                    "Agent-core job retention pass scanned=%d deleted=%d bytes_reclaimed=%d "
                    "skipped_live=%d skipped_recent=%d skipped_unsettled=%d skipped_watch_owned=%d "
                    "skipped_invalid=%d has_more=%s",
                    job_stats.scanned,
                    job_stats.deleted,
                    job_stats.bytes_reclaimed,
                    job_stats.skipped_live,
                    job_stats.skipped_recent,
                    job_stats.skipped_unsettled,
                    job_stats.skipped_watch_owned,
                    job_stats.skipped_invalid,
                    job_stats.has_more,
                )
        except Exception:
            logger.warning("Agent-core job retention pass failed; preserving jobs", exc_info=True)

    if has_prompts:
        protected_sessions = set(in_flight_sessions)
        prompts_safe = True
        try:
            with engine.connect() as conn:
                protected_sessions.update(
                    conn.execute(
                        select(agent_sessions.c.id).where(agent_sessions.c.agent_status == "running")
                    ).scalars()
                )
                protected_sessions.update(
                    conn.execute(
                        select(agent_sessions.c.id).where(agent_sessions.c.pinned == 1)
                    ).scalars()
                )
        except Exception:
            logger.warning("Agent-core prompt retention skipped: could not query active sessions", exc_info=True)
            prompts_safe = False
        if prompts_safe:
            try:
                prompt_stats = prune_prompt_snapshots(
                    prompts_dir,
                    active_session_ids=protected_sessions,
                )
                has_more = has_more or prompt_stats.has_more
                if prompt_stats.deleted or prompt_stats.has_more:
                    logger.info(
                        "Agent-core prompt retention pass scanned=%d deleted=%d bytes_reclaimed=%d "
                        "skipped_active=%d skipped_recent=%d skipped_kept=%d skipped_invalid=%d has_more=%s",
                        prompt_stats.scanned,
                        prompt_stats.deleted,
                        prompt_stats.bytes_reclaimed,
                        prompt_stats.skipped_active,
                        prompt_stats.skipped_recent,
                        prompt_stats.skipped_kept,
                        prompt_stats.skipped_invalid,
                        prompt_stats.has_more,
                    )
            except Exception:
                logger.warning("Agent-core prompt retention pass failed; preserving snapshots", exc_info=True)

    if has_cursors:
        try:
            with track_read_op("controller_watch_cursor_pruning"), engine.connect() as conn:
                initial_version = conn.exec_driver_sql("PRAGMA data_version").scalar()
                plan = collect_watch_cursor_retention_plan(conn)
                # Release the read snapshot so subsequent PRAGMA data_version checks
                # observe concurrent Watch/Task registrations from other connections.
                conn.rollback()
                if not plan.unresolved_live and plan.deleted_candidates:
                    live_refs = set(plan.referenced_folded)
                    state: dict[str, Any] = {
                        "version": initial_version,
                        "max_updated_at": plan.snapshot_max_updated_at,
                        "max_rowid": plan.snapshot_max_rowid,
                        "unresolved": False,
                    }

                    def _recheck_unreferenced(cursor_name: str) -> bool:
                        try:
                            current_version = conn.exec_driver_sql("PRAGMA data_version").scalar()
                            if current_version != state["version"]:
                                delta_refs, delta_unres, new_u, new_r = collect_live_watch_cursor_delta(
                                    conn,
                                    since_updated_at=state["max_updated_at"],
                                    since_rowid=state["max_rowid"],
                                )
                                live_refs.update(delta_refs)
                                state["unresolved"] = state["unresolved"] or delta_unres
                                state["max_updated_at"] = new_u
                                state["max_rowid"] = new_r
                                state["version"] = current_version
                        finally:
                            conn.rollback()
                        if state["unresolved"]:
                            return False
                        return cursor_name.casefold() not in live_refs

                    cursor_stats = prune_watch_cursors(
                        cursors_dir,
                        plan=plan,
                        recheck_unreferenced=_recheck_unreferenced,
                    )
                    has_more = has_more or cursor_stats.has_more
                    if cursor_stats.deleted or cursor_stats.has_more:
                        logger.info(
                            "Watch-cursor retention pass scanned=%d deleted=%d bytes_reclaimed=%d "
                            "skipped_referenced=%d skipped_recent=%d skipped_locked=%d skipped_invalid=%d has_more=%s",
                            cursor_stats.scanned,
                            cursor_stats.deleted,
                            cursor_stats.bytes_reclaimed,
                            cursor_stats.skipped_referenced,
                            cursor_stats.skipped_recent,
                            cursor_stats.skipped_locked,
                            cursor_stats.skipped_invalid,
                            cursor_stats.has_more,
                        )
        except Exception:
            logger.warning("Watch-cursor retention pass failed; preserving cursors", exc_info=True)

    return has_more


@contextmanager
def _sqlite_engine_scope() -> Iterator[Any]:
    """Reuse the process-local pooled SQLite engine outside migration locks."""
    from storage.db import (
        create_sqlite_engine,
        get_cached_sqlite_engine,
        is_migration_lock_held_by_current_thread,
    )

    owns_engine = is_migration_lock_held_by_current_thread()
    engine = create_sqlite_engine(synchronous_full=True) if owns_engine else get_cached_sqlite_engine()
    try:
        yield engine
    finally:
        if owns_engine:
            engine.dispose()


class Controller:
    """Main controller that coordinates all bot operations"""

    def __init__(self, config):
        """Initialize controller with configuration"""
        self.config = config
        self._startup_started_at = time.monotonic()
        self._config_mtime: Optional[float] = None
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._im_thread: Optional[threading.Thread] = None
        self._im_run_exception: Optional[BaseException] = None
        self._shutdown_requested = False
        self._bot_session_cancel = threading.Event()
        self._bot_session_maintenance: threading.Thread | None = None
        self._shutdown_task: asyncio.Task[None] | None = None
        self._runtime_work_shutdown_task: asyncio.Task[None] | None = None
        self._shutdown_tainted = False
        self._service_lock_safe_to_release = False
        self.controller_id = uuid.uuid4().hex
        self._runtime_work_shutdown_grace_seconds = (
            _RUNTIME_WORK_SHUTDOWN_GRACE_SECONDS
        )
        self.enabled_platforms = list(getattr(config, "enabled_platforms", lambda: [config.platform])())
        self.primary_platform = getattr(getattr(config, "platforms", None), "primary", config.platform)
        self._reconcile_lock: Optional[asyncio.Lock] = None
        self._removed_im_clients: Dict[str, BaseIMClient] = {}
        self._agent_status_seq_lock = threading.Lock()
        self._agent_status_seq_counter = itertools.count(1)
        self._agent_status_seq: Dict[str, int] = {}
        self._agent_status_inflight: Dict[str, int] = {}
        self._agent_status_locks: weakref.WeakValueDictionary[str, asyncio.Lock] = (
            weakref.WeakValueDictionary()
        )
        self._pending_session_binds: Dict[str, asyncio.Task[None]] = {}

        # Session tracking (must be initialized before handlers)
        self.claude_sessions: Dict[str, Any] = {}
        self.receiver_tasks: Dict[str, asyncio.Task] = {}
        self.stored_session_mappings: Dict[str, str] = {}
        self.session_last_activity: Dict[str, float] = {}
        # Monotonic baseline of when each session's CURRENT turn went active
        # (idle→active transition). Unlike ``session_last_activity`` — which is
        # bumped on every streamed event — this is NOT touched mid-turn, so the
        # Running tab can report an accurate "busy for" duration instead of
        # seconds-since-last-chunk.
        self.session_turn_started: Dict[str, float] = {}
        self.claude_active_sessions: set[str] = set()

        # The live streaming turn-sink registry now lives on the turn owner
        # (``self.session_turns.active_turn_sinks``); the register/pop/get methods +
        # the ``active_turn_sinks`` property below delegate to it.

        # Per-session turn gate, published by ``core.internal_server.create_app``
        # once the internal server is built on the loop. Persisted Session inputs
        # route through it so their source policy can queue, steer, or replace via
        # the same durable lifecycle (in_flight + turn.start / turn.end + Stop).
        # ``None`` until the server is up; callers then fall back to the direct path.
        self.session_turn_gate: Optional[Any] = None

        # Per-session turn owner (FSM). Created here so the controller owns it from
        # birth — boot stale-reset (below) and the OpenCode poll restore both run
        # before the internal server binds. ``core.internal_server.create_app`` later
        # binds the routing-context builder + exposes the gate endpoints; the gate,
        # dispatcher, and scheduler all share this one owner's in_flight + flush state.
        turn_started = time.monotonic()
        from core.mail_comes_down import FromAvibes
        from core.mail_exchange_work import ExchangeWork
        from core.mail_fetch import LargeFiles
        from core.mail_goes_up_lane import GoesUp
        from core.mail_junk import JunkJudge
        from core.mail_notice import MailNoticeHandler
        from core.mail_sending_lane import OutgoingMail
        from core.session_turns import SessionTurnManager

        self.runtime_activation = RuntimeActivationRegistry()
        self.session_turns = SessionTurnManager(self)
        # The CLI reaches Computer Use through the controller's internal IPC.
        # Keep the driver proxy lazy so an enabled desktop toggle does not
        # create a driver process until an active Turn requests it.
        self.computer_use_server = None
        self.computer_script_sessions = None
        self.computer_script_interactions = None
        self.computer_js_kernels = None
        self.runtime_ownership = RuntimeOwnershipProvider(
            self.session_turns._sqlite_engine()
        )
        self.runtime_work_supervisor = RuntimeWorkSupervisor(
            on_lease_lost=lambda: self.request_shutdown("service lease lost")
        )
        self.mail_exchange = ExchangeWork(self.session_turns._sqlite_engine(), self.runtime_work_supervisor, self._t)
        self._runtime_work_tokens = [
            self.runtime_work_supervisor.register(
                RuntimeWorkLane.SESSION_DELIVERIES,
                SessionDeliveryRecoveryHandler(self.session_turns),
            ),
            self.runtime_work_supervisor.register(RuntimeWorkLane.MAIL_NOTICES, MailNoticeHandler(self.session_turns)),
            self.runtime_work_supervisor.register(RuntimeWorkLane.MAIL_EXCHANGE, self.mail_exchange),
            self.runtime_work_supervisor.register(RuntimeWorkLane.MAIL_JUNK, JunkJudge(self)),
            self.runtime_work_supervisor.register(RuntimeWorkLane.MAIL_FILES, LargeFiles(self.mail_exchange)),
            self.runtime_work_supervisor.register(RuntimeWorkLane.MAIL_FILES_UP, GoesUp(self.mail_exchange)),
            self.runtime_work_supervisor.register(RuntimeWorkLane.MAIL_FILES_DOWN, FromAvibes(self.mail_exchange)),
            self.runtime_work_supervisor.register(RuntimeWorkLane.MAIL_SENDING, OutgoingMail(self.mail_exchange)),
        ]
        # The internal server publishes the Session gate before waiting on this
        # event. Controller startup owns backend restoration, durable owner
        # recovery, and supervisor activation, then releases HTTP serving and
        # the scheduler/watch services together.
        self._delivery_recovery_complete = asyncio.Event()
        self._internal_server_listening = asyncio.Event()

        self._log_init_phase("turn_manager", turn_started)
        hub_started = time.monotonic()
        self._init_model_hub()
        self._log_init_phase("hub_init", hub_started)
        from core.mcp_hub.runtime import McpRuntime

        # Started lazily on the first MCP request; owns its own thread and loop.
        self.mcp_runtime = McpRuntime()

        # Initialize core modules
        self._init_modules()

        # Initialize handlers
        self._init_handlers()

        # Initialize agents (depends on handlers/session handler)
        agents_started = time.monotonic()
        self._init_agents()
        self._log_init_phase("backend_registration", agents_started)
        stores_started = time.monotonic()
        self.agent_auth_service = AgentAuthService(self)
        from core.backend_restart import BackendRestartCoordinator
        from core.model_hub_progress import only_waits_for_the_engine, waits_for_the_engine

        self.backend_restart_coordinator = BackendRestartCoordinator(
            self,
            self.agent_auth_service._apply_backend_runtime_refresh,
            renew=self.agent_auth_service.renew_backend_runtime,
        )
        if self.model_hub_service is not None:
            self.model_hub_service.migration_guard = self.backend_restart_coordinator.migration_guard
            self.model_hub_service.migration_reconcile_auth = self.backend_restart_coordinator.reconcile_migration_auth
            self.model_hub_service.on_verified_route_inference = self.session_turns.record_verified_outage_recovery
            self.model_hub_service.only_waits_for_the_engine = lambda: only_waits_for_the_engine(self)
        self.backend_restart_coordinator.restore_migration_blocks()

        self.vibe_agent_store = VibeAgentStore()
        self.vibe_agent_store.ensure_builtin_default_agents(
            self._enabled_agent_backends(),
        )

        # Setup callbacks
        self._setup_callbacks()

        # Consolidated message dispatcher
        self.message_dispatcher = ConsolidatedMessageDispatcher(self)
        self._log_init_phase("controller_stores", stores_started)
        scheduler_started = time.monotonic()
        self.scheduled_task_service = ScheduledTaskService(self)
        self.scheduled_task_service.request_store.resting_sessions = lambda: [
            session_id for session_id, waits in waits_for_the_engine(self).items() if waits
        ]
        self._runtime_work_tokens.extend(
            self.scheduled_task_service.register_controller_runtime_work_lanes()
        )
        self._log_init_phase("scheduler_init", scheduler_started)
        watches_started = time.monotonic()
        self.watch_service = ManagedWatchService(self)
        self._log_init_phase("watches_init", watches_started)
        self.runtime_command_watcher = RuntimeCommandWatcher(self)
        self.show_git_checkpoint_service = ShowGitCheckpointService()

        # Background task for cleanup
        self.cleanup_task: Optional[asyncio.Task] = None
        self._last_sqlite_wal_checkpoint_at: Optional[float] = None
        self._last_agent_core_disk_retention_at: Optional[float] = None
        self._agent_core_disk_retention_has_more: bool = False
        self.vibey_model_supply_task: Optional[asyncio.Task] = None
        from modules.agents.vibey.recovery import VibeyRecovery

        # The single owner of Vibey's settlement outside a Turn.
        self.vibey_recovery = VibeyRecovery(self)
        self.trace_retention_task: Optional[asyncio.Task] = None
        self.web_ui_watchdog_task: Optional[asyncio.Task] = None
        self.macos_desktop_wake_task: Optional[asyncio.Task] = None
        self.mcp_discovery_task: Optional[asyncio.Task] = None
        self._trace_retention_executor: Optional[Any] = None
        self._trace_retention_cancel_event: Optional[threading.Event] = None
        self._trace_retention_future: Optional[Any] = None

        # Initialize update checker (use default config if not present)
        from config.v2_config import UpdateConfig

        update_config = getattr(config, "update", None) or UpdateConfig()
        self.update_checker = UpdateChecker(self, update_config)

        # Restore session mappings on startup (after handlers are initialized)
        self.session_handler.restore_session_mappings()

        # Clean only pre-durable status projections. Durable Turn owners remain
        # running until backend restoration and exact reconciliation complete.
        self.session_turns.reset_legacy_ownerless_status()


    @staticmethod
    def _derive_primary_platform(config) -> str:
        enabled = list(getattr(config, "enabled_platforms", lambda: [getattr(config, "platform", "slack")])())
        configured_primary = getattr(getattr(config, "platforms", None), "primary", getattr(config, "platform", "slack"))
        if enabled:
            return configured_primary if configured_primary in enabled else enabled[0]
        return "avibe"

    @staticmethod
    def _settings_platforms_for(enabled_platforms: list[str], primary_platform: str) -> list[str]:
        platforms = list(enabled_platforms)
        if primary_platform not in platforms:
            platforms.append(primary_platform)
        if "avibe" not in platforms:
            platforms.append("avibe")
        return platforms

    def _enabled_agent_backends(self) -> list[str]:
        # Claude stays registered even when its saved switch is off.
        return enabled_agent_backends(self.config)

    def _builtin_agent_models(self) -> list[tuple[str, str]]:
        """The models the built-in native Agents run, by backend name: claude, codex, opencode."""

        store = self.vibe_agent_store
        selections = []
        for backend in sorted(MODEL_HUB_NATIVE_BACKENDS):
            agent = store.get_builtin_default_agent_for_backend(backend)
            model = str(getattr(agent, "model", None) or "").strip()
            if model:
                selections.append((backend, model))
        return selections

    def _reconcile_vibey_agent_model(self) -> None:
        """Give the built-in Vibey Agent its catalog's first model while it has none.

        A Vibey Agent without a model cannot run a turn, so this only makes an
        unrunnable Agent runnable. Decided under the store's write lock, it never
        replaces a model the user chose. It runs whenever the Vibey catalog
        changes (``backend_catalog_changed``) and at every start, so a hand-off a
        failed write or an exit lost heals on the next one. No built-in exists
        when a user Agent already holds the name.
        """

        from vibe.authorization import instance_owner_context

        models = self.model_hub_service.store.load().agents["vibey"].models
        if not models:
            return
        store = self.vibe_agent_store
        vibey = store.get_builtin_default_agent_for_backend("vibey", enabled_only=False)
        if vibey is not None and not str(vibey.model or "").strip():
            vibey = store.update(
                vibey.name,
                model=models[0].id,
                only_if_model_unset=True,
                user_context=instance_owner_context(),
            )
        # The main Bot's Agent follows Vibey's model (docs/plans/bots.md D9). On a new install it is created
        # before any model exists, so it takes Vibey's here, under the same never-replace-a-choice rule.
        main = store.get_main_bot_agent()
        if main is None or str(main.model or "").strip():
            return
        follows = vibey is not None and str(vibey.model or "").strip()
        store.update(
            main.name,
            model=vibey.model if follows else models[0].id,
            reasoning_effort=vibey.reasoning_effort if follows else None,
            only_if_model_unset=True,
            user_context=instance_owner_context(),
        )

    async def _start_vibey_without_a_model(self) -> None:
        """Start a Vibey with nothing to run on, once a models.dev copy can describe a starting model.

        Only while the built-in Agent has no model: a person who emptied Vibey's list keeps
        the Agent's model, so this never replaces a choice; it only makes an unrunnable
        Agent runnable, as ``_reconcile_vibey_agent_model`` does.
        """

        vibey = self.vibe_agent_store.get_builtin_default_agent_for_backend("vibey", enabled_only=False)
        if vibey is None or str(vibey.model or "").strip():
            return
        await self.model_hub_service.start_vibey_without_models()

    async def _model_hub_catalog_changed(self, backend: str) -> None:
        """Follow a committed Model Hub catalog change for one backend.

        Model Hub's current config is read through ``model_hub_runtime``; the app
        config (``self.config``) carries none of it, so nothing here copies it there.
        """

        if backend == "vibey":
            try:
                self._reconcile_vibey_agent_model()
            except Exception:
                # The catalog change stands; the next start reconciles again.
                logger.warning("Vibey Agent model reconciliation failed", exc_info=True)
        # Each runtime moves to the committed catalog at its next turn;
        # nothing restarts or drains. A disabled backend has nothing to adopt.
        agent = getattr(getattr(self, "agent_service", None), "agents", {}).get(backend)
        adopt_catalog = getattr(agent, "adopt_model_hub_catalog", None)
        if callable(adopt_catalog):
            await adopt_catalog()

    async def _seed_vibey_model_supply(self) -> None:
        """Seed Vibey's Model Hub entry from existing Sources, then reconcile its built-in Agent's model.

        A Vibey an earlier seed left with nothing to run on (an earlier build's empty seed,
        or one that ran without a models.dev copy) starts here too, not only on the next
        snapshot reconcile.
        """

        model_hub_service = getattr(self, "model_hub_service", None)
        if model_hub_service is None:
            return
        try:
            await model_hub_service.seed_vibey_supply()
        except Exception:
            logger.warning("Vibey starting model supply failed", exc_info=True)
        try:
            await self._start_vibey_without_a_model()
        except Exception:
            logger.warning("Vibey's starting model failed at startup", exc_info=True)
        try:
            self._reconcile_vibey_agent_model()
        except Exception:
            logger.warning("Vibey Agent model reconciliation failed", exc_info=True)

    def get_native_session_service(self):
        if self.native_session_service is None:
            from modules.agents.native_sessions.service import AgentNativeSessionService

            self.native_session_service = AgentNativeSessionService()
        return self.native_session_service

    def _create_formatter(self, platform: str):
        return get_platform_descriptor(platform).create_formatter()

    @staticmethod
    def _runtime_reconcile_signature(config, platform: str) -> tuple[Any, ...]:
        descriptor = get_platform_descriptor(platform)
        platform_config = descriptor.get_config(config)
        if platform_config is None:
            return ()
        return tuple(getattr(platform_config, field, None) for field in descriptor.runtime_reconcile_field_names())

    def _ensure_agent_route_for_platform(self, platform: str) -> None:
        if platform in self.agent_router.platform_routes:
            return
        fallback = self.agent_router.platform_routes.get(self.primary_platform)
        if fallback is None:
            from modules.agent_router import PlatformRoute

            fallback = PlatformRoute(default=self.agent_router.global_default)
        self.agent_router.platform_routes[platform] = fallback

    def _register_client_runtime(self, platform: str, client: BaseIMClient) -> None:
        client.formatter = self._create_formatter(platform)
        if platform not in self.platform_settings_managers:
            self.settings_manager.add_platform(platform)
            self.platform_settings_managers = self.settings_manager.managers
        self._ensure_agent_route_for_platform(platform)
        self._inject_runtime_dependencies(platform, client)

    def _build_platform_client(self, platform: str, config) -> BaseIMClient:
        descriptor = get_platform_descriptor(platform)
        client = descriptor.create_client(config)
        self._register_client_runtime(platform, client)
        return client

    def _sync_config_references(self, new_config) -> None:
        self.config = new_config
        governor = getattr(self, "_agent_resource_governor", None)
        if governor is not None:
            governor.update_config(getattr(new_config, "resource_governance", {"mode": "auto"}))
        self.processing_indicator.config = new_config
        self.audio_asr_service.config = new_config
        for handler_name in ("command_handler", "settings_handler", "message_handler", "session_handler"):
            handler = getattr(self, handler_name, None)
            if handler is not None:
                handler.config = new_config
                handler.im_client = self.im_client
                handler.settings_manager = self.settings_manager
                handler.sessions = self.sessions
        for agent in getattr(getattr(self, "agent_service", None), "agents", {}).values():
            agent.config = new_config
            agent.im_client = self.im_client
            agent.settings_manager = self.settings_manager
            agent.sessions = self.sessions
        self.claude_client.config = new_config.claude
        primary_formatter = self.im_clients.get(self.primary_platform, self.im_clients["avibe"]).formatter
        if primary_formatter is not None:
            self.claude_client.formatter = primary_formatter

    async def reconcile_platforms(self, new_config=None) -> dict[str, Any]:
        """Hot-apply IM platform enablement and runtime credential changes."""
        if self._reconcile_lock is None:
            self._reconcile_lock = asyncio.Lock()

        async with self._reconcile_lock:
            if new_config is None:
                from config.v2_config import V2Config
                from vibe.system_secrets import controller_config

                # Load inside the reconcile lock: a delayed authorization retry
                # must not install an older snapshot over a concurrent live edit.
                new_config = await asyncio.to_thread(lambda: controller_config(V2Config.load()))
            current_enabled = list(self.enabled_platforms)
            next_enabled = list(getattr(new_config, "enabled_platforms", lambda: [])())
            current_set = set(current_enabled)
            next_set = set(next_enabled)
            removed = [platform for platform in current_enabled if platform not in next_set]
            added = [platform for platform in next_enabled if platform not in current_set]
            rebuilt = [
                platform
                for platform in next_enabled
                if platform in current_set
                and self._runtime_reconcile_signature(self.config, platform)
                != self._runtime_reconcile_signature(new_config, platform)
            ]
            next_primary = self._derive_primary_platform(new_config)

            for platform in removed + rebuilt:
                if names := getattr(self, "dm_names", None):
                    await names.stop(platform)
                self.im_clients.pop(platform, None)
                self._removed_im_clients[platform] = RemovedPlatformIMClient(platform)
                await asyncio.to_thread(self.im_client.remove_client, platform)

            self.enabled_platforms = next_enabled
            self.primary_platform = next_primary
            self.settings_manager.set_primary_platform(next_primary)
            self.platform_settings_managers = self.settings_manager.managers
            for platform in removed:
                self.settings_manager.remove_platform(platform)
                self.agent_router.platform_routes.pop(platform, None)

            for platform in next_enabled:
                self._ensure_agent_route_for_platform(platform)
            self._ensure_agent_route_for_platform("avibe")

            for platform in rebuilt + added:
                client = self._build_platform_client(platform, new_config)
                self.im_clients[platform] = client
                self.im_client.add_client(platform, client)
                self._removed_im_clients.pop(platform, None)

            self.im_client.set_primary_platform(next_primary)
            self._sync_config_references(new_config)

            logger.info(
                "Hot-reconciled IM platforms: added=%s removed=%s rebuilt=%s primary=%s",
                added,
                removed,
                rebuilt,
                next_primary,
            )
            return {
                "ok": True,
                "added": added,
                "removed": removed,
                "rebuilt": rebuilt,
                "enabled": next_enabled,
                "primary": next_primary,
            }

    async def reconcile_agent_backends(self, backends: list[str]) -> dict[str, Any]:
        """Hot-apply persisted config for the requested Agent backends."""
        from modules.agents.catalog import AGENT_BACKENDS

        requested: list[str] = []
        for backend in backends:
            if backend not in AGENT_BACKENDS and not configured_id(backend):
                raise ValueError(f"Unsupported agent backend: {backend}")
            if backend not in requested:
                requested.append(backend)

        states: dict[str, str] = {}
        for backend in requested:
            states[backend] = await self.backend_restart_coordinator.request_restart(backend, config_save=True)

        logger.info("Hot-reconciled Agent backends: %s", states)
        return {
            "ok": True,
            "backends": requested,
            "states": states,
        }


    def _init_modules(self):
        """Initialize core modules"""
        im_started = time.monotonic()
        runtime_clients: Dict[str, BaseIMClient] = IMFactory.create_clients(self.config)
        for platform, client in runtime_clients.items():
            client.formatter = self._create_formatter(platform)
        self.primary_platform = self._derive_primary_platform(self.config)
        from core.dm_names import DMNames

        self.dm_names = DMNames()
        self.im_clients = dict(runtime_clients)

        from modules.im.avibe import AvibeBot, AvibeConfig

        self.im_clients["avibe"] = AvibeBot(AvibeConfig())
        self.im_client = MultiIMClient(
            dict(runtime_clients),
            primary_platform=self.primary_platform,
            auxiliary_clients={"avibe": self.im_clients["avibe"]},
        )
        self._removed_im_clients = {}
        formatter = self.im_clients.get(self.primary_platform, self.im_clients["avibe"]).formatter
        self.claude_client = ClaudeClient(self.config.claude, formatter)

        # Initialize managers
        self._log_init_phase("im_clients", im_started)
        settings_started = time.monotonic()
        self.session_manager = SessionManager()
        self.settings_manager = MultiSettingsManager(
            self._settings_platforms_for(self.enabled_platforms, self.primary_platform),
            primary_platform=self.primary_platform,
        )
        self.platform_settings_managers = self.settings_manager.managers
        self.sessions = self.settings_manager.sessions
        self._log_init_phase("settings_sessions", settings_started)
        self.native_session_service = None
        self.processing_indicator = ProcessingIndicatorService(self)
        self.audio_asr_service = AudioAsrService(self.config)
        self._migrate_discord_guild_scope_from_config()

        # Migrate legacy per-channel language into global config
        self._migrate_language_from_settings()

        # Legacy backend router. It is kept for platform runtime compatibility;
        # product routing is resolved through VibeAgentStore.
        self.agent_router = AgentRouter.from_file(None, platform=self.primary_platform)
        for platform in self.enabled_platforms:
            if platform not in self.agent_router.platform_routes:
                self.agent_router.platform_routes[platform] = self.agent_router.platform_routes[self.primary_platform]
        if "avibe" not in self.agent_router.platform_routes:
            self.agent_router.platform_routes["avibe"] = self.agent_router.platform_routes[self.primary_platform]

        for platform, client in runtime_clients.items():
            self._inject_runtime_dependencies(platform, client)

    def _migrate_discord_guild_scope_from_config(self) -> None:
        if "discord" not in self.platform_settings_managers:
            return
        discord_config = getattr(self.config, "discord", None)
        if not discord_config:
            return
        allowlist = getattr(discord_config, "guild_allowlist", None) or []
        denylist = getattr(discord_config, "guild_denylist", None) or []
        if not allowlist and not denylist:
            return
        manager = self.platform_settings_managers["discord"]
        if manager.has_guild_scope():
            return
        from config.v2_settings import GuildSettings

        store = manager.get_store()
        default_enabled = not bool(allowlist)
        guilds = {str(guild_id): GuildSettings(enabled=True) for guild_id in allowlist if str(guild_id)}
        for guild_id in denylist:
            guilds[str(guild_id)] = GuildSettings(enabled=False)
        store.set_guilds_for_platform("discord", guilds, default_enabled=default_enabled)
        store.save()
        logger.info("Migrated Discord guild access from config to settings")

    def _inject_runtime_dependencies(self, platform: str, client: BaseIMClient) -> None:
        settings_manager = self.platform_settings_managers[platform]
        settings_manager.require_mention_default = lambda: bool(
            getattr(getattr(client, "config", None), "require_mention", False)
        )
        setter = getattr(client, "set_settings_manager", None)
        if callable(setter):
            setter(settings_manager)
        controller_setter = getattr(client, "set_controller", None)
        if callable(controller_setter):
            controller_setter(self)
        logger.info("Injected settings_manager and controller into %s client", platform)

    def _get_lang(self) -> str:
        self._refresh_config_from_disk()
        return getattr(self.config, "language", "en")

    def _t(self, key: str, **kwargs) -> str:
        return i18n_t(key, self._get_lang(), **kwargs)

    def _refresh_config_from_disk(self) -> None:
        """Hot-reload mutable message-processing settings from config.json.

        Called on every ``_t()`` invocation (guarded by mtime check).
        Refreshes: language, show_duration, ack_mode, include_time_info, include_user_info,
        reply_enhancements, agent_progress_style, agent_status_heartbeat_ms,
        agent_status_no_output_ms, and mutable platform message filters.
        """
        try:
            config_path = paths.get_config_path()
            if not config_path.exists():
                return
            mtime = config_path.stat().st_mtime
            if self._config_mtime != mtime:
                from config.v2_config import V2Config

                v2_config = V2Config.load()
                self.config.language = v2_config.language
                self.config.show_duration = v2_config.show_duration
                self.config.ack_mode = v2_config.ack_mode
                self.config.include_time_info = v2_config.include_time_info
                self.config.include_user_info = v2_config.include_user_info
                self.config.reply_enhancements = v2_config.reply_enhancements
                self.config.agent_progress_style = v2_config.agent_progress_style
                self.config.agent_status_heartbeat_ms = v2_config.agent_status_heartbeat_ms
                self.config.agent_status_no_output_ms = v2_config.agent_status_no_output_ms
                self.config.resource_governance = v2_config.runtime.resource_governance
                self.config.harness_prompt_echo = v2_config.runtime.harness_prompt_echo
                governor = getattr(self, "_agent_resource_governor", None)
                if governor is not None:
                    governor.update_config(self.config.resource_governance)
                self.config.audio_asr = v2_config.audio_asr
                self.config.remote_access = v2_config.remote_access
                audio_asr_service = getattr(self, "audio_asr_service", None)
                if audio_asr_service is not None:
                    audio_asr_service.config = self.config

                mutable_platform_attrs = (
                    "require_mention",
                    "guild_allowlist",
                    "guild_denylist",
                    "thread_auto_archive_minutes",
                    "allowed_chat_ids",
                    "allowed_user_ids",
                    "disable_link_unfurl",
                    "forum_auto_topic",
                )
                for platform, client in self.im_clients.items():
                    im_cfg = getattr(client, "config", None)
                    if im_cfg is None:
                        continue
                    latest_platform_config = get_platform_descriptor(platform).get_config(v2_config)
                    if latest_platform_config is None:
                        continue
                    for attr in mutable_platform_attrs:
                        if hasattr(im_cfg, attr) and hasattr(latest_platform_config, attr):
                            setattr(im_cfg, attr, getattr(latest_platform_config, attr))

                self._config_mtime = mtime
        except Exception as err:
            logger.debug("Failed to reload config from disk: %s", err)

    def _migrate_language_from_settings(self) -> None:
        """Persist legacy per-channel language into global config if missing."""
        try:
            config_path = paths.get_config_path()
            if not config_path.exists():
                return
            config_payload = json.loads(read_snapshot(config_path, encoding="utf-8"))
            if isinstance(config_payload, dict) and "language" in config_payload:
                return

            settings_path = paths.get_settings_path()
            if not settings_path.exists():
                return
            settings_payload = json.loads(settings_path.read_text(encoding="utf-8"))
            channels = settings_payload.get("channels") if isinstance(settings_payload, dict) else None
            if not isinstance(channels, dict):
                return

            counts: dict[str, int] = {}
            supported_languages = set(get_supported_languages())
            for payload in channels.values():
                if not isinstance(payload, dict):
                    continue
                value = payload.get("language")
                if value in supported_languages:
                    counts[value] = counts.get(value, 0) + 1

            if not counts:
                return

            chosen = sorted(counts.items(), key=lambda item: (-item[1], item[0]))[0][0]
            if len(counts) > 1:
                logger.warning(
                    "Multiple per-channel languages found; using '%s' for global config (%s)",
                    chosen,
                    counts,
                )

            from config.v2_config import update_config_fields

            update_config_fields(lambda cfg: setattr(cfg, "language", chosen))
            self.config.language = chosen
            logger.info("Migrated legacy per-channel language to global config: %s", chosen)
        except Exception as err:
            logger.warning("Failed to migrate legacy language setting: %s", err)

    def _init_handlers(self):
        """Initialize all handlers with controller reference"""
        # Initialize session_handler first as other handlers depend on it
        self.session_handler = SessionHandler(self)
        self.command_handler = CommandHandlers(self)
        self.settings_handler = SettingsHandler(self)
        self.message_handler = MessageHandler(self)

        # Set cross-references between handlers
        self.message_handler.set_session_handler(self.session_handler)

    def _init_agents(self):
        from core.session_activities import SessionActivityRegistry
        from modules.agents.vibey import VibeyAgent
        from storage.db import get_cached_sqlite_engine
        from storage.session_activities import SQLiteSessionActivityStore

        activity_store = SQLiteSessionActivityStore(get_cached_sqlite_engine())
        self.agent_service = AgentService(
            self,
            activities=SessionActivityRegistry(
                activity_store,
                activation_registry=self.runtime_activation,
            ),
            activation_registry=self.runtime_activation,
        )
        # Claude is registered unconditionally, even in workbench-only mode.
        from modules.agents.claude_agent import ClaudeAgent

        self.agent_service.register(ClaudeAgent(self))
        if self.config.codex:
            from modules.agents.codex import CodexAgent

            try:
                self.agent_service.register(CodexAgent(self, self.config.codex))
            except Exception as e:
                logger.error(f"Failed to initialize Codex agent: {e}")
        if self.config.opencode:
            from modules.agents.opencode import OpenCodeAgent

            try:
                self.agent_service.register(OpenCodeAgent(self, self.config.opencode))
            except Exception as e:
                logger.error(f"Failed to initialize OpenCode agent: {e}")
        antigravity_config = getattr(self.config, "antigravity", None)
        if antigravity_config and getattr(antigravity_config, "enabled", True):
            try:
                from modules.agents.antigravity import AntigravityAgent

                self.agent_service.register(AntigravityAgent(self, antigravity_config))
            except Exception as e:
                logger.error(f"Failed to initialize Antigravity agent: {e}")
        # Built in: always registered, never unregistered.
        self.agent_service.register(VibeyAgent(self))

        from core import configured_backend_runtime as configured

        configured.register_enabled(self)

    def _setup_callbacks(self):
        """Setup callback connections between modules"""

        def inbound(callback):
            return self._dispatch_to_controller_loop(
                callback,
                wait_for_owner_recovery=True,
            )

        in_order = self._behind_stops()  # One for the word and the command: the next message waits for either.

        # Command handlers dict
        # Admin protection for "set_cwd" and "settings" is now handled by
        # the centralized auth pipeline (core.auth.check_auth) in IM entry points.
        command_handlers = {
            "start": inbound(self.command_handler.handle_start),
            "new": inbound(self.command_handler.handle_new),
            "cwd": inbound(self.command_handler.handle_cwd),
            "set_cwd": inbound(self.command_handler.handle_set_cwd),
            "resume": inbound(self.command_handler.handle_resume),
            "setup": inbound(self.command_handler.handle_setup),
            "settings": inbound(self.settings_handler.handle_settings),
            "agent": inbound(self.settings_handler.handle_routing),
            "stop": self._dispatch_im_message_to_controller_loop(
                self._stop_by_command, wait_for_owner_recovery=True, in_order=in_order, is_stop=lambda *_: True
            ),
            "bind": inbound(self.command_handler.handle_bind),
        }

        # IM inbound messages funnel through ``core.services.dispatch``
        # alongside the CLI and the upcoming Web UI / N3 socket path so all
        # three callers exercise the same business API. The lambda preserves
        # the existing ``(context, text)`` callback shape that the IM clients
        # know how to invoke.
        from core.services.dispatch import dispatch_turn

        async def _on_im_message(context, text):
            await dispatch_turn(self, context, text)

        # Register callbacks with the IM client
        self.im_client.register_callbacks(
            on_message=self._dispatch_im_message_to_controller_loop(
                _on_im_message,
                wait_for_owner_recovery=True,
                in_order=in_order,
            ),
            on_command=command_handlers,
            on_callback_query=inbound(self.message_handler.handle_callback_query),
            on_settings_update=inbound(self.settings_handler.handle_settings_update),
            on_change_cwd=inbound(self.command_handler.handle_change_cwd_submission),
            on_routing_update=inbound(self.settings_handler.handle_routing_update),
            on_routing_modal_update=inbound(
                self.settings_handler.handle_routing_modal_update
            ),
            on_resume_session=inbound(
                self.session_handler.handle_resume_session_submission
            ),
            on_ready=self._dispatch_to_controller_loop(self._on_runtime_ready),
            on_transport_ready=self._dispatch_to_controller_loop(self._on_im_ready),
        )

    async def _await_runtime_owner_recovery(self) -> None:
        recovery_complete = getattr(self, "_delivery_recovery_complete", None)
        if recovery_complete is not None:
            await recovery_complete.wait()

    async def _invoke_inbound(self, callback, *args, **kwargs):
        # IM messages and commands (notably Stop) can precede Turn admission.
        # Both dispatch wrappers invoke this on the controller loop.
        self._inbound_in_flight = getattr(self, "_inbound_in_flight", 0) + 1
        try:
            await self._await_runtime_owner_recovery()
            return await callback(*args, **kwargs)
        finally:
            self._inbound_in_flight -= 1

    def _dispatch_to_controller_loop(
        self,
        callback,
        *,
        wait_for_owner_recovery: bool = False,
    ):
        async def _wrapped(*args, **kwargs):
            async def _invoke():
                if wait_for_owner_recovery:
                    return await self._invoke_inbound(callback, *args, **kwargs)
                return await callback(*args, **kwargs)

            loop = self._loop
            if loop is None:
                return await _invoke()

            try:
                current_loop = asyncio.get_running_loop()
            except RuntimeError:
                current_loop = None

            if current_loop is loop:
                return await _invoke()

            future = asyncio.run_coroutine_threadsafe(_invoke(), loop)
            return await asyncio.wrap_future(future)

        return _wrapped

    def _behind_stops(self):
        """Keep a message behind a Stop said just before it in the same room by the same person: taken into the Turn that is
        being stopped, it could be lost. The adapter hands both over in their order and returns, so the order is kept here,
        where neither hangs on the app's connection."""
        stopping: dict[tuple[str, str], set[asyncio.Future]] = {}

        async def _in_order(room, is_stop, work):
            from core.session_turns import SessionTurnManager

            if not is_stop:
                ahead = tuple(stopping.get(room, ()))  # Those that came before it: a later Stop is meant for this one too.
                await self._await_runtime_owner_recovery()  # A Stop may be waiting for it as well: its time counts from there.
                if ahead:
                    await asyncio.wait(ahead, timeout=SessionTurnManager.END_ANSWER_SECONDS)
                return await work()
            stopped = asyncio.get_running_loop().create_future()
            stopping.setdefault(room, set()).add(stopped)
            try:
                return await work()
            finally:
                stopped.set_result(None)
                stopping[room].discard(stopped)
                if not stopping[room]:
                    del stopping[room]

        return _in_order

    async def _stop_by_command(self, context, args=""):
        """The adapter may be gone from it by the time it fails, so a failure is told him from here, and on every platform by
        nobody else: a notice that raises may have arrived all the same, and an adapter that still waits would send another."""
        try:
            await self.command_handler.handle_im_stop(context, args)
        except Exception:
            logger.exception("The stop command failed")
            try:
                await self.command_handler._say_stop_failed(context)
            except Exception:
                logger.warning("Failed to send stop error notice", exc_info=True)

    def _dispatch_im_message_to_controller_loop(
        self,
        callback,
        *,
        wait_for_owner_recovery: bool = False,
        in_order=None,
        is_stop=BaseIMClient.is_stop_word,
    ):
        tracked_platforms = {"telegram", "wechat"}  # Their adapters wait for each message, and so keep the order themselves.
        in_order = in_order or self._behind_stops()

        async def _wrapped(context, text="", *args, **kwargs):
            async def _invoke():
                if wait_for_owner_recovery:
                    return await self._invoke_inbound(callback, context, text, *args, **kwargs)
                return await callback(context, text, *args, **kwargs)

            platform = self._platform_for_im_callback_context(context)
            if platform in tracked_platforms:
                return await self._run_on_controller_loop(_invoke)
            room = INBOUND_ROOM.get() or f"{context.channel_id}:{context.thread_id or ''}:{context.user_id}"
            # The Stop is noted at its first step, before it waits for a recovery that the next message may find done.
            self._schedule_controller_callback(in_order, (platform, room), is_stop(context, text), _invoke)
            return None

        return _wrapped

    def _platform_for_im_callback_context(self, context) -> str:
        platform = str(
            getattr(context, "platform", None)
            or (getattr(context, "platform_specific", None) or {}).get("platform")
            or ""
        ).strip()
        if platform:
            return platform
        im_client = getattr(self, "im_client", None)
        primary_platform = str(getattr(im_client, "primary_platform", "") or "").strip()
        if primary_platform:
            return primary_platform
        module = str(getattr(type(im_client), "__module__", "") or "")
        if module.startswith("modules.im.wechat"):
            return "wechat"
        if module.startswith("modules.im.telegram"):
            return "telegram"
        return ""

    def _dispatch_to_controller_loop_background(self, callback):
        async def _wrapped(*args, **kwargs):
            self._schedule_controller_callback(callback, *args, **kwargs)

        return _wrapped

    async def _run_on_controller_loop(self, callback, *args, **kwargs):
        loop = self._loop
        if loop is None:
            return await callback(*args, **kwargs)

        try:
            current_loop = asyncio.get_running_loop()
        except RuntimeError:
            current_loop = None

        if current_loop is loop:
            return await callback(*args, **kwargs)

        future = asyncio.run_coroutine_threadsafe(callback(*args, **kwargs), loop)
        return await asyncio.wrap_future(future)

    def _schedule_controller_callback(self, callback, *args, **kwargs) -> None:
        async def _runner():
            await callback(*args, **kwargs)

        loop = self._loop
        if loop is None:
            task = asyncio.create_task(_runner())
            task.add_done_callback(self._log_background_callback_result)
            return

        try:
            current_loop = asyncio.get_running_loop()
        except RuntimeError:
            current_loop = None

        if current_loop is loop:
            task = loop.create_task(_runner())
            task.add_done_callback(self._log_background_callback_result)
            return

        future = asyncio.run_coroutine_threadsafe(_runner(), loop)
        future.add_done_callback(self._log_background_callback_result)

    @staticmethod
    def _log_background_callback_result(future) -> None:
        try:
            future.result()
        except (asyncio.CancelledError, concurrent.futures.CancelledError):
            return
        except Exception:
            logger.error("Background IM message callback failed", exc_info=True)

    def _publish_readiness_unless_im_runtime_failed(self) -> None:
        """Announce a started service instance, unless the IM runtime already died.

        Readiness is what the upgrade supervisor waits for before it decides an
        upgrade worked, so publishing it is the one irreversible statement this
        startup makes: after it, nothing rolls back. The IM runtime is the piece
        most likely to fail on a bad release and the only piece that fails on
        another thread, which is why this asks it rather than assuming.

        It asks for the recorded exception and not `Thread.is_alive()`. A Web-only
        install with no IM platform configured has `im_client.run()` return
        immediately and legitimately, so a liveness check would refuse readiness
        forever on a service that is working perfectly.

        Reaching this at all is now most of the answer. `MultiIMClient.run()`
        emits the ready callback unconditionally once the platform threads are
        started -- with zero platforms configured too, which is why a Web-only
        install still gets here -- so an aggregate runtime that dies before that
        point never calls this at all. Readiness is withheld by absence, rather
        than by winning a race with the event loop's first pass the way it had
        to when `run()` announced.

        Which leaves the recorded exception as the weaker of the two checks
        rather than the load-bearing one: the emitting thread blocks on this
        callback, so it cannot record a failure while the callback runs. It is
        kept because it belongs to the primitive and not to one caller -- move
        the emission point and it is the check that survives the move.
        """

        if self._im_run_exception is not None:
            logger.error("Not publishing service readiness: the IM runtime failed during startup")
            return
        mark_service_instance_started()

    def _run_im_runtime(self) -> None:
        try:
            self.im_client.run()
        except BaseException as exc:  # noqa: BLE001
            self._im_run_exception = exc
            logger.error("IM runtime thread exited with error: %s", exc, exc_info=True)
        finally:
            loop = self._loop
            if loop is not None:
                def _stop_loop_if_unowned() -> None:
                    # Once cleanup_sync owns the loop to run shutdown phases via
                    # run_until_complete(), an exiting IM thread must not call
                    # loop.stop() and abort in-flight cleanup tasks.
                    if not getattr(self, "_cleanup_owns_loop", False):
                        loop.stop()

                try:
                    # Scheduled whether or not the loop has started yet. The
                    # `is_running()` guard that used to stand here dropped the
                    # stop in exactly the case that matters: this thread is
                    # started just before `run_forever()`, so an adapter that
                    # fails immediately -- the shape a bad release takes -- lands
                    # here while the loop is merely created, and the stop was
                    # discarded. `run_forever()` then ran forever with no IM
                    # runtime and nothing left to ask it to stop. A callback
                    # queued before the loop starts runs as soon as it does.
                    loop.call_soon_threadsafe(_stop_loop_if_unowned)
                except RuntimeError:
                    # A closed loop has already stopped; nothing left to ask.
                    logger.debug("IM runtime could not signal the event loop to stop", exc_info=True)

    async def _restore_active_polls(self, platforms: set[str]) -> None:
        try:
            await self._restore_active_polls_or_raise(platforms)
        except Exception as e:
            logger.error(f"Failed to restore active polls: {e}", exc_info=True)

    async def _restore_active_polls_or_raise(self, platforms: set[str]) -> None:
        coordinator = getattr(self, "backend_restart_coordinator", None)
        if coordinator is not None and "opencode" in coordinator._blocked_backends():
            coordinator.restore_migration_blocks()
            return
        opencode_agent = self.agent_service.agents.get("opencode")
        if opencode_agent and hasattr(opencode_agent, "restore_active_polls"):
            restored = await opencode_agent.restore_active_polls(platforms)  # type: ignore[attr-defined]
            if restored > 0:
                logger.info(f"Restored {restored} active OpenCode poll(s)")

    async def restore_polls_on_ready_transports(self) -> None:
        """Restore durable OpenCode polls on every transport that can deliver now.

        IM-ready events restore polls at startup. OpenCode enabled in a running
        controller missed them, so this runs once it registers. Raises when the
        restore fails, so its caller can retry it; a restore skips every poll
        already running, so a retry is safe.
        """
        platforms = {"avibe"}
        for platform in list(getattr(self, "im_clients", {}) or {}):
            if self.is_im_transport_ready(platform):
                platforms.add(platform)
        if self.primary_platform in platforms:
            platforms.add("")
        await self._restore_active_polls_or_raise(platforms)

    async def _recover_vibey_agent_runtime_state(self) -> None:
        """Settle what the previous process left of Vibey's work (T2, T3 admission, J5).

        ``vibey_recovery`` is the single owner, retrying until every Session has settled.
        """
        await self.vibey_recovery.start()

    @staticmethod
    def _log_init_phase(phase: str, started_at: float) -> None:
        # main supplies the process-wide elapsed time origin after construction.
        logger.info("Startup phase=%s duration_ms=%d", phase, round((time.monotonic() - started_at) * 1000))

    def _log_startup_phase(self, phase: str, started_at: float) -> None:
        startup_started_at = getattr(self, "_startup_started_at", started_at)
        logger.info(
            "Startup phase=%s duration_ms=%d elapsed_ms=%d",
            phase,
            round((time.monotonic() - started_at) * 1000),
            round((time.monotonic() - startup_started_at) * 1000),
        )

    async def _on_im_ready(self, *, platform: str) -> None:
        """Restore transport-owned state only after that transport can deliver."""
        logger.info("IM transport ready, restoring state for %s", platform)
        platforms = {platform}
        if platform == self.primary_platform:
            platforms.add("")
        await self._restore_active_polls(platforms)
        # Poll registration is durable-owner evidence needed by startup recovery.
        # All work admission and user-visible delivery remain behind the barrier.
        await self._await_runtime_owner_recovery()
        # Interruption reports for turns on this platform were held back during
        # recovery precisely because it could not deliver them yet.
        notify_turns = getattr(self.session_turns, "notify_transport_ready", None)
        if callable(notify_turns):
            try:
                reported = await notify_turns(platform)
                if reported:
                    logger.info(
                        "Reported %d interrupted turn(s) on %s", reported, platform
                    )
            except Exception:
                logger.exception("Failed to report interrupted turns for %s", platform)
        self.scheduled_task_service.notify_transport_ready(platform)
        if names := getattr(self, "dm_names", None):
            names.start(platform, self.im_clients.get(platform))
        notify_update_checker = getattr(self.update_checker, "notify_transport_ready", None)
        if callable(notify_update_checker):
            notify_update_checker(platform)
        try:
            await self.update_checker.check_and_send_post_update_notification(ready_platform=platform)
        except Exception as e:
            logger.error(f"Failed to send post-update notification: {e}", exc_info=True)

    def is_im_transport_ready(self, platform: str) -> bool:
        return self.im_client.is_transport_ready(platform)

    @staticmethod
    def _repair_existing_bot_sessions(cancel: threading.Event) -> None:
        # Import and run off-loop: an optional storage pass is never a readiness dependency.
        try:
            if cancel.is_set() or not current_process_owns_service_instance():
                return
            from storage.bot_session_maintenance import repair_existing_bot_sessions

            repair_existing_bot_sessions(cancel)
        except Exception as exc:
            logger.warning("Bot Session maintenance unavailable (%s)", type(exc).__name__)

    def _schedule_bot_session_maintenance(self) -> None:
        try:
            from vibe.runtime import service_instance_lock_attached_to_process

            if (service_instance_lock_attached_to_process() and self._bot_session_maintenance is None
                    and not self._bot_session_cancel.is_set()):
                self._bot_session_maintenance = threading.Thread(
                    target=self._repair_existing_bot_sessions, args=(self._bot_session_cancel,),
                    name="bot-session-maintenance", daemon=True,
                )
                self._bot_session_maintenance.start()
        except Exception as exc:
            logger.warning("Bot Session maintenance not scheduled (%s)", type(exc).__name__)

    async def _startup_owner(self) -> bool:
        return await check_service_lease(lambda: not self.shutdown_requested and not getattr(self, '_cleanup_owns_loop', False))

    async def _on_runtime_ready(self) -> None:
        """Start aggregate services, and announce readiness once they are started.

        The steps below the readiness line are best-effort by construction: each
        catches its own failure and continues, so none of them can mean the
        service is not up. The steps above it are the opposite -- a failure
        there aborts this function, so the steps below never run, and a service
        with no durable delivery owners, no scheduled tasks and no watch service
        is not a started service however alive its process looks.

        Readiness is what the upgrade supervisor waits for before it decides an
        upgrade worked, so which side of that line a step falls on decides
        whether a release dying in its own startup gets rolled back or gets
        recorded as a success. It used to be announced from `run()`, before this
        callback had run at all: recovery could fail, request shutdown, and
        re-raise, and the supervisor had already been told the service was up.
        Put the line here and a startup step added later is inside the claim or
        outside it because someone chose, not because of where it was written.
        """
        logger.info("IM runtime ready, starting core services")
        workbench_platforms = {"avibe"}
        if self.primary_platform == "avibe":
            workbench_platforms.add("")
        restore_started_at = time.monotonic()
        owner = await self._startup_owner()
        if self.shutdown_requested or getattr(self, '_cleanup_owns_loop', False):
            return
        if owner:
            from storage import topic_list_setting
            from storage.db import get_cached_sqlite_engine

            try:
                await asyncio.to_thread(topic_list_setting.ensure_migrated, get_cached_sqlite_engine())
            except Exception:
                logger.warning("Topic list startup migration deferred; will retry on next start", exc_info=True)
        if owner and not getattr(self, 'folder_monitor', None):
            from core.folder_monitor import FolderMonitor

            self.folder_monitor = FolderMonitor(self)
        await self._restore_active_polls(workbench_platforms)
        self._log_startup_phase("restore_active_polls", restore_started_at)
        session_turns = getattr(self, "session_turns", None)
        hold_startup_dispatches = getattr(session_turns, "hold_startup_dispatches", None)
        release_startup_dispatches = getattr(session_turns, "release_startup_dispatches", None)
        if callable(hold_startup_dispatches):
            hold_startup_dispatches()
        try:
            recovery_started_at = time.monotonic()
            try:
                await self._recover_runtime_owners()
            except Exception:
                self.request_shutdown("runtime owner recovery failed")
                raise
            self._log_startup_phase("runtime_owner_recovery", recovery_started_at)

            agent_service = getattr(self, "agent_service", None)
            codex_agent = getattr(agent_service, "agents", {}).get("codex")
            prepare_codex_hub = getattr(codex_agent, "prepare_model_hub_runtime", None)
            if callable(prepare_codex_hub):
                try:
                    await prepare_codex_hub()
                except Exception as exc:  # noqa: BLE001 - direct Codex remains usable
                    logger.warning("Codex Hub model catalog preparation failed: %s", exc)

            # --- everything above must have succeeded for the service to be up ---
            # A no-op in any process that does not hold the service lock, so the
            # embedded and test paths that run a controller are unaffected.
            # Recovery releases serve() to bind. Publishing immediately can beat
            # uvicorn's registration of that socket on this very loop. IPC remains
            # best effort: failure (or no listener at all) must not veto startup.
            listener = getattr(self, "_internal_server_task", None)
            if listener is not None and not listener.done():
                try:
                    await asyncio.wait_for(self._internal_server_listening.wait(), timeout=2.0)
                except Exception as exc:
                    logger.warning("Internal listener startup wait failed (%s)", type(exc).__name__)
            if self.shutdown_requested or getattr(self, "_cleanup_owns_loop", False):
                if callable(release_startup_dispatches):
                    release_startup_dispatches()
                return
        except BaseException:
            if callable(release_startup_dispatches):
                release_startup_dispatches()
            raise

        readiness_started_at = time.monotonic()
        self._publish_readiness_unless_im_runtime_failed()
        try:
            self._log_startup_phase("ready", readiness_started_at)
        except Exception:
            logger.exception("Failed to log startup readiness phase")
        try:
            if callable(release_startup_dispatches):
                release_startup_dispatches()
        except Exception:
            logger.exception("Failed to release startup recovery dispatches")
        try:
            # Accept, read and reply span multiple loop turns. Leave a probe
            # interval free of optional imports and first-tick work, without
            # detaching those starts from the IM ready callback's lifetime.
            if listener is not None and not listener.done():
                await asyncio.sleep(0.1)
            if self.shutdown_requested or getattr(self, "_cleanup_owns_loop", False):
                return
        except Exception:
            logger.exception("Failed to yield to internal health probes")
        try:
            self._schedule_bot_session_maintenance()
        except Exception as exc:
            logger.warning("Bot Session maintenance not scheduled (%s)", type(exc).__name__)
        try:
            vibey_agent = getattr(agent_service, "agents", {}).get("vibey")
            schedule_maintenance = getattr(vibey_agent, "schedule_post_readiness_maintenance", None)
            if callable(schedule_maintenance):
                schedule_maintenance()
        except Exception:
            logger.exception("Failed to schedule Vibey post-readiness maintenance")
        try:
            await self.update_checker.check_and_send_post_update_notification(ready_platform="avibe")
        except Exception as e:
            logger.error(f"Failed to send post-update notification: {e}", exc_info=True)
        try:
            from core.native_inventory_refresh import NativeInventoryRefresh

            self.native_inventory_refresh = NativeInventoryRefresh(self)
            self.native_inventory_refresh.start()
        except Exception:
            logger.exception("Failed to start native inventory refresh")

        try:
            self.update_checker.start()
        except Exception as e:
            logger.error(f"Failed to start update checker: {e}", exc_info=True)
        try:
            from core.program_layer_service import ProgramLayerService

            self.program_layers = ProgramLayerService()
            self.program_layers.start()
        except Exception:
            logger.exception("Failed to start program layers")

        try:
            await self.scheduled_task_service.prepare_cron_clocks()
        except Exception:
            # Coverage is not a prerequisite for an ordinary scheduler firing.
            logger.exception("Failed to prepare cron clocks")
        try:
            if self.shutdown_requested or getattr(self, "_cleanup_owns_loop", False):
                return
            self.scheduled_task_service.start()
        except Exception as e:
            logger.error("Failed to start scheduled task service: %s", e, exc_info=True)
        try:
            self.watch_service.start()
        except Exception as e:
            logger.error("Failed to start watch service: %s", e, exc_info=True)
        try:
            await self.runtime_command_watcher.start()
        except Exception as e:
            logger.error("Failed to start runtime command watcher: %s", e, exc_info=True)
        try:
            if "opencode" not in getattr(agent_service, "agents", {}):
                # OpenCode is disabled, so no agent will adopt the servers a
                # crashed controller recorded; disabling stops its work. The
                # idle sweep retries a server that survived its stop.
                from modules.agents.opencode.server import StopOutcome, stop_recorded_servers_sync
                from vibe.desktop_runtime import desktop_caller_provenance

                async def stop_leftover_servers() -> None:
                    outcomes = await asyncio.to_thread(stop_recorded_servers_sync, desktop_caller_provenance())
                    if any(outcome is StopOutcome.FAILED for outcome in outcomes):
                        raise RuntimeError("an OpenCode server a previous controller left did not stop")

                await agent_service.run_until_done("disabled-startup:opencode", stop_leftover_servers)
        except Exception as e:
            logger.error("Failed to stop OpenCode servers a previous controller left: %s", e, exc_info=True)

        try:
            self._start_model_hub_snapshot_reconcile_loop()
        except Exception as e:
            logger.error(
                "Failed to start Model Hub snapshot reconciliation: %s",
                e,
                exc_info=True,
            )
        try:
            # The service's own `stop()` retires the schedule at shutdown.
            start_discovery = getattr(
                getattr(self, "model_hub_service", None),
                "start_background_discovery",
                None,
            )
            if callable(start_discovery):
                start_discovery()
        except Exception as e:
            logger.error(
                "Failed to start Model Hub background discovery: %s",
                e,
                exc_info=True,
            )
        try:
            start_balances = getattr(getattr(self, "model_hub_service", None), "start_balance_readings", None)
            if callable(start_balances):
                start_balances()
        except Exception as e:
            logger.error("Failed to start Model Hub balance readings: %s", e, exc_info=True)

        try:
            # Off the readiness path: on a first start the seed may wait for a
            # models.dev copy, and nothing below needs it.
            if getattr(self, "vibey_model_supply_task", None) is None:
                self.vibey_model_supply_task = asyncio.create_task(self._seed_vibey_model_supply())
        except Exception as e:
            logger.error("Failed to start Vibey's model supply seed: %s", e, exc_info=True)

        try:
            # A notice the database update left (no backup kept on a nearly full
            # disk). Only the service delivers it, and only once.
            if await self._startup_owner() and getattr(self, "storage_notice_task", None) is None:
                from core.storage_notices import deliver_storage_notices

                self.storage_notice_task = asyncio.create_task(deliver_storage_notices(self._t))
        except Exception as e:
            logger.error("Failed to start the storage notice delivery: %s", e, exc_info=True)

        try:
            # Said once after an Agent outside Avibe had this computer bound, if it could not be said then.
            if await self._startup_owner() and getattr(self, "binding_notice_task", None) is None:
                from core import binding_notice

                self.binding_notice_task = asyncio.create_task(binding_notice.deliver(self._t))
        except Exception as e:
            logger.error("Failed to start the binding notice delivery: %s", e, exc_info=True)

        try:
            if await self._startup_owner():
                from core.live_activities import controller_service

                controller_service(self).start()
        except Exception as e:
            logger.error("Failed to start Live Activity publishing: %s", e, exc_info=True)

        try:
            if self.cleanup_task is None or self.cleanup_task.done():
                self.cleanup_task = asyncio.create_task(self.periodic_cleanup())
        except Exception as e:
            logger.error("Failed to start idle session cleanup: %s", e, exc_info=True)
        try:
            if self.trace_retention_task is None or self.trace_retention_task.done():
                self.trace_retention_task = asyncio.create_task(self._agent_events_retention_loop())
        except Exception as e:
            logger.error("Failed to start agent trace-event retention: %s", e, exc_info=True)
        try:
            # Only the service process owns the runtime's Web UI; a controller
            # embedded in a test or tool must never start one.
            if await self._startup_owner() and (
                self.web_ui_watchdog_task is None or self.web_ui_watchdog_task.done()
            ):
                self.web_ui_watchdog_task = asyncio.create_task(watch_web_ui(lambda: self.shutdown_requested))
        except Exception as e:
            logger.error("Failed to start the Web UI watchdog: %s", e, exc_info=True)
        try:
            if (
                sys.platform == "darwin"
                and await self._startup_owner()
                and (self.macos_desktop_wake_task is None or self.macos_desktop_wake_task.done())
            ):
                self.macos_desktop_wake_task = asyncio.create_task(
                    watch_macos_desktop_wake(lambda: self.shutdown_requested)
                )
        except Exception as e:
            logger.error("Failed to start the macOS desktop wake watchdog: %s", e, exc_info=True)
        try:
            # Off the readiness path: native MCP handshake must not delay startup.
            task = asyncio.create_task(self.mcp_runtime.submit("discover", {}))

            def _log_mcp_discovery(done: asyncio.Task) -> None:
                if done.cancelled():
                    return
                exc = done.exception()
                if exc is not None:
                    logger.error("MCP Hub discovery failed", exc_info=exc)

            task.add_done_callback(_log_mcp_discovery)
            self.mcp_discovery_task = task
        except Exception as e:
            logger.error("Failed to start MCP Hub discovery: %s", e, exc_info=True)

    async def _settle_archived_orphans(self) -> None:
        """Before admission, settle only archived Turns left without an owner.

        Run after normal recovery. A persisted poll (written before the
        OpenCode prompt) or a live adapter still owns its own settlement.
        """
        from sqlalchemy import or_, select
        from core.session_turns import _NON_RESTORABLE_RUNTIME_BACKENDS
        from storage import message_deliveries, project_access_service
        from storage.models import agent_sessions, runtime_records, session_turns

        manager = self.session_turns
        settle = getattr(manager, "fail_restored_backend_turn_async", None)
        if not callable(settle):
            return

        def orphans():
            with manager._sqlite_engine().connect() as conn:
                return conn.execute(
                    select(session_turns.c.id, session_turns.c.session_id, session_turns.c.backend)
                    .join(agent_sessions, agent_sessions.c.id == session_turns.c.session_id)
                    .where(
                        message_deliveries.live_turn_predicate(),
                        # Durable recovery may deliberately keep a Turn open for a running command.
                        session_turns.c.backend.not_in(_NON_RESTORABLE_RUNTIME_BACKENDS),
                        agent_sessions.c.status == "archived", agent_sessions.c.visibility == "foreground",
                        or_(agent_sessions.c.scope_id.is_(None),
                            agent_sessions.c.scope_id.startswith(project_access_service.PROJECT_SCOPE_PREFIX)),
                        ~select(runtime_records.c.id).where(
                            runtime_records.c.record_type == "active_poll",
                            runtime_records.c.record_key == agent_sessions.c.native_session_id,
                        ).exists(),
                    )
                ).all()

        for turn_id, sid, backend in await asyncio.to_thread(orphans):
            try:
                if sid not in manager.in_flight and manager._active_identity(backend, sid, turn_id) is None:
                    await settle(turn_id, backend=backend, reason="archive_without_owner", resume_successors=False)
            except Exception:
                logger.exception("Could not settle archived Turn %s; retry on next startup", turn_id)

        def retire_leftovers():
            # A Turn settled during recovery can return a joined report to the
            # queue. Only active Sessions will drain their queues on startup.
            from storage.agent_session_rows import reserve_write_lock
            from storage.models import message_deliveries as queue
            from storage.session_reclaim import retire_session_delivery_owners

            engine = manager._sqlite_engine()
            archived = select(agent_sessions.c.id).where(
                agent_sessions.c.status == "archived",
                select(queue.c.id).where(queue.c.session_id == agent_sessions.c.id, queue.c.state == "queued").exists(),
            )
            with engine.connect() as conn:
                candidates = list(conn.scalars(archived))
            for sid in candidates:
                try:
                    with engine.begin() as conn:
                        reserve_write_lock(conn)
                        # A restore or drain can invalidate the scan. Never retire new input.
                        if conn.scalar(archived.where(agent_sessions.c.id == sid)) is not None:
                            retire_session_delivery_owners(conn, sid)
                except Exception:
                    logger.exception("Could not retire archived queue for %s; retry on next startup", sid)

        await asyncio.to_thread(retire_leftovers)

    async def _recover_runtime_owners(self) -> None:
        """Restore durable execution owners before any producer can admit work."""

        adapter = getattr(self, "model_hub_engine_adapter", None)
        recover_engine = getattr(adapter, "recover_lifecycle", None)
        if callable(recover_engine):
            try:
                await recover_engine()
            except Exception:
                logger.exception("Model Hub engine journal recovery failed; starts stay fenced")
            finally:
                schedule_engine = getattr(adapter, "start_lifecycle_scheduler", None)
                if callable(schedule_engine):
                    schedule_engine()

        model_hub_service = getattr(self, "model_hub_service", None)
        recover_model_hub = getattr(
            model_hub_service,
            "recover_runtime_intent",
            None,
        )
        if callable(recover_model_hub):
            model_hub_started_at = time.monotonic()
            try:
                await recover_model_hub()
            except Exception:
                logger.exception(
                    "Model Hub runtime recovery failed; retaining blocked backend admission"
                )
            finally:
                coordinator = getattr(self, "backend_restart_coordinator", None)
                if coordinator is not None:
                    coordinator.restore_migration_blocks()
                self._log_startup_phase("recover_model_hub", model_hub_started_at)

        # recovery.md: T2 before T4. Vibey settles what a restart left open first; a
        # command still running for a Turn not yet settled is left to the Turn owner
        # below, which continues the Turn (its own T2 waits for the command) or has the
        # command handed to a Watch before its notice names it. Best effort: its single
        # owner retries what it could not settle.
        try:
            vibey_started_at = time.monotonic()
            await self._recover_vibey_agent_runtime_state()
        except Exception:
            logger.exception("Failed to recover Vibey's runtime state")
        finally:
            self._log_startup_phase("recover_vibey_runtime", vibey_started_at)

        recover_deliveries = getattr(
            self.session_turns,
            "recover_durable_delivery_state",
            None,
        )
        if callable(recover_deliveries):
            deliveries_started_at = time.monotonic()
            try:
                recovered = await recover_deliveries(service_restart=True)
                if recovered:
                    logger.info(
                        "Recovered durable Session delivery owners for %s",
                        ",".join(recovered),
                    )
            except Exception:
                logger.exception("Failed to recover durable Session delivery owners")
                raise
            finally:
                self._log_startup_phase("recover_durable_delivery", deliveries_started_at)

        try:
            await self._settle_archived_orphans()
        except Exception:
            logger.exception("Could not inspect archived Turns; retry on next startup")

        recover_queue = getattr(
            self.session_turns,
            "recover_persisted_agent_run_queue",
            None,
        )
        if callable(recover_queue):
            queue_started_at = time.monotonic()
            try:
                recovered = await recover_queue()
                if recovered:
                    logger.info(
                        "Recovered persisted Workbench Agent Run queues for %s",
                        ",".join(recovered),
                    )
            except Exception:
                logger.exception("Failed to recover persisted Workbench Agent Run queues")
                raise
            finally:
                self._log_startup_phase("recover_agent_run_queue", queue_started_at)

        fallback_started_at = time.monotonic()
        try:
            # Recovery may wait for fresh worker proof or for a verified tree to exit.
            await asyncio.to_thread(self.scheduled_task_service.recover_processing_requests)
        except Exception:
            logger.exception("Failed to recover fallback request owners")
            raise
        finally:
            self._log_startup_phase("recover_fallback_requests", fallback_started_at)

        supervisor_started_at = time.monotonic()
        await self.runtime_work_supervisor.activate()
        self._delivery_recovery_complete.set()
        self._log_startup_phase("activate_runtime_work", supervisor_started_at)

    # Utility methods used by handlers

    def get_cwd(self, context: MessageContext) -> str:
        """Get the current cwd without creating an Agent Session row."""
        payload = context.platform_specific or {}
        source = str(payload.get("turn_source") or "human")
        return self.resolve_agent_run_target(context, source=source, create_session=False).workdir

    def resolve_agent_run_target(
        self,
        context: MessageContext,
        *,
        base_session_id: Optional[str] = None,
        source: str = "human",
        create_session: bool = True,
    ):
        """Resolve the shared execution target for one agent turn."""
        from core.services.agent_run_target import resolve_agent_run_target

        return resolve_agent_run_target(
            context,
            controller=self,
            base_session_id=base_session_id,
            source=source,
            create_session=create_session,
            defer_workdir=True,
        )

    def _get_settings_key(self, context: MessageContext) -> str:
        """Get settings key based on context.

        For DM contexts, returns user_id so per-user settings apply.
        For channel contexts, returns channel_id for per-channel settings. A
        Telegram forum topic returns a runtime thread key so its explicit
        override can win before the parent channel fallback.

        Relies on the ``is_dm`` flag set by the IM layer in
        ``context.platform_specific`` (see Phase 2 of the refactoring).
        """
        from core.message_context import resolve_context_scope_settings_key

        return resolve_context_scope_settings_key(context)

    def _get_session_key(self, context: MessageContext) -> str:
        """Get a globally unique session-scope key.

        Unlike ``_get_settings_key`` (which returns a raw ID for settings
        lookup routed by platform), this key must be unique across all
        platforms so that sessions, polls, and message-consolidation
        tracking never collide.
        """
        platform = context.platform or (context.platform_specific or {}).get("platform") or self.primary_platform
        from core.message_context import resolve_context_settings_key

        settings_key = resolve_context_settings_key(context)
        return build_context_session_key(context, platform=platform, settings_key=settings_key)

    def _get_turn_sink_key(self, context: MessageContext) -> str:
        """Get the live turn sink's key for ``context``.

        Thread-scoped, unlike ``_get_session_key``: the sink is one agent
        session's turn-concurrency slot, so sharing it across a channel's
        threads made ``dispatch_turn`` refuse unrelated sessions' turns. See
        ``core.message_context.build_context_turn_sink_key``.
        """
        from core.message_context import build_context_turn_sink_key

        return build_context_turn_sink_key(context, session_key=self._get_session_key(context))

    def backend_alive(self, context: MessageContext) -> Optional[bool]:
        """Best-effort backend liveness for the concise status bubble's footer.

        Delegates to ``AgentService.backend_alive`` (which dispatches to the
        per-backend probe). Returns ``None`` when unknown — the dispatcher
        treats ``None``/missing as alive so it never false-alarms ⚠️.
        """
        service = getattr(self, "agent_service", None)
        probe = getattr(service, "backend_alive", None)
        if not callable(probe):
            return None
        try:
            return probe(context)
        except Exception:
            logger.debug("backend_alive delegation failed", exc_info=True)
            return None

    # ---- concise status-bubble settings (read by the message dispatcher) ----

    def get_progress_style_for_context(self, context: MessageContext) -> str:
        """Resolve the process-message UX style for this context: concise|verbose|off.

        Currently a global config setting; per-channel overrides can layer on top
        here later without touching the dispatcher.
        """
        _refresh_status_bubble_config(self)
        value = getattr(self.config, "agent_progress_style", DEFAULT_AGENT_PROGRESS_STYLE)
        return value if value in ("concise", "verbose", "off") else DEFAULT_AGENT_PROGRESS_STYLE

    def uses_concise_status_bubble(self, context: MessageContext) -> bool:
        """True when this turn renders a concise status bubble (Slack/Discord +
        progress_style=concise). The single source of truth shared by the message
        dispatcher (which creates the bubble) and the processing indicator (which
        suppresses its ack-message/reaction so there is no duplicate signal)."""
        # Resolve platform with the SAME fallback the dispatcher's _get_platform
        # uses (config.platform) so the bubble-creation gate and this suppression
        # gate never disagree on an edge config; both then read the SAME
        # ``supports_status_bubble`` capability rather than a hardcoded platform set.
        platform = (
            context.platform
            or (context.platform_specific or {}).get("platform")
            or getattr(self.config, "platform", None)
            or self.primary_platform
        )
        if not get_platform_descriptor(platform).capabilities.supports_status_bubble:
            return False
        return self.get_progress_style_for_context(context) == "concise"

    def get_heartbeat_interval_ms_for_context(self, context: MessageContext) -> int:
        _refresh_status_bubble_config(self)
        value = getattr(self.config, "agent_status_heartbeat_ms", 8000)
        return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else 8000

    def get_no_output_hint_after_ms_for_context(self, context: MessageContext) -> int:
        _refresh_status_bubble_config(self)
        value = getattr(self.config, "agent_status_no_output_ms", 180000)
        return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else 180000

    def get_im_client_for_context(self, context: Optional[MessageContext] = None) -> BaseIMClient:
        if context is None:
            return self.im_clients[self.primary_platform]
        platform = context.platform or (context.platform_specific or {}).get("platform") or self.primary_platform
        client = self.im_clients.get(platform)
        if client is not None:
            return client
        removed_client = self._removed_im_clients.get(platform)
        if removed_client is not None:
            return removed_client
        return self.im_clients[self.primary_platform]

    def _get_im_client_for_platform(self, platform: str) -> BaseIMClient:
        client = self.im_clients.get(platform)
        if client is not None:
            return client
        removed_client = self._removed_im_clients.get(platform)
        if removed_client is not None:
            return removed_client
        return self.im_clients[self.primary_platform]

    # --- Streaming turn sinks -------------------------------------------
    # A live SSE caller registers a sink before dispatching a turn so the
    # async agent receiver can forward chunks to the open stream and mark the
    # turn complete. See ``core/services/dispatch.py`` and the
    # ``ConsolidatedMessageDispatcher._stream_chunk`` consumer.

    @property
    def active_turn_sinks(self) -> Dict[str, Dict[str, Any]]:
        # Owned by the turn owner (FSM); exposed here for back-compat readers.
        return self.session_turns.active_turn_sinks

    def register_turn_sink(self, session_key: str, *, on_chunk, done_event, turn_token=None, context=None) -> None:
        self.session_turns.register_turn_sink(
            session_key,
            on_chunk=on_chunk,
            done_event=done_event,
            turn_token=turn_token,
            context=context,
        )

    def pop_turn_sink(self, session_key: str, done_event=None) -> None:
        self.session_turns.pop_turn_sink(session_key, done_event)

    def get_turn_sink(self, session_key: str) -> Optional[Dict[str, Any]]:
        return self.session_turns.get_turn_sink(session_key)

    def bind_context_to_turn_sink(
        self,
        context: MessageContext,
        *,
        agent_session_id: Optional[str] = None,
        backend_base_session_id: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        return self.session_turns.bind_context_to_turn_sink(
            context,
            agent_session_id=agent_session_id,
            backend_base_session_id=backend_base_session_id,
        )

    def settle_bound_turn_sink(self, binding: Optional[Dict[str, Any]]) -> bool:
        return self.session_turns.settle_bound_turn_sink(binding)

    def mark_turn_complete(
        self,
        context: Optional[MessageContext] = None,
        *,
        settled_by: str = SETTLED_BY_NO_TERMINAL_RESULT,
    ) -> None:
        """Release a streaming turn sink whose turn finished WITHOUT emitting a
        result (missing/disabled backend, dedup, inline-stop, error, or any
        synchronous no-agent path) so the SSE dispatch closes promptly instead
        of waiting out the safety timeout. No-op for non-streaming turns or
        when an agent turn is genuinely in flight (the result emit releases it)."""
        if context is None:
            return
        from core.message_context import resolve_turn_sink_key

        sink = self.get_turn_sink(resolve_turn_sink_key(self, context))
        if sink is None:
            return
        # Turn-token guard (mirrors ``_stream_chunk`` / ``_is_active_turn``): a
        # SUPERSEDED or OLDER turn ending (a stopped turn whose backend later fires
        # turn/completed, or a scheduled/watch run that carries no token) must not
        # close the CURRENT turn's stream — the ONE active-turn token rule (shared
        # with _stream_chunk + _is_active_turn) decides if this emit is the live
        # turn's; a different OR absent token is stale, fail-open when tokenless.
        from core.session_turns import emit_matches_active_turn

        if not emit_matches_active_turn(sink, context):
            return
        # Record WHY the waiter is being released, so ``dispatch_turn`` can tell its
        # caller. An ``agent_run`` released with a no-result settlement must be
        # terminalized by that caller: nothing else will ever do it (see
        # docs/plans/agent-run-zombie-settlement.md). ``setdefault`` keeps a real
        # terminal result — which always runs before this ``finally`` — as the
        # winning settlement.
        #
        # The default is the no-dispatch case this method was written for (blank
        # prompt, dedup, inline stop). A caller that IS a terminal output overrides
        # it: the dispatcher passes ``SETTLED_BY_TURN_ONLY_RESULT`` when the output
        # completes the turn but deliberately leaves the run to another owner (a
        # requeued Claude Activity), which must NOT be settled here (Codex P1).
        sink.setdefault("settled_by", settled_by or SETTLED_BY_NO_TERMINAL_RESULT)
        done = sink.get("done_event")
        if done is not None:
            done.set()

    # ----- Live agent-runtime status (workbench sidebar dot) -------------
    #
    # ``agent_sessions.agent_status`` is a projection of durable Turn ownership.
    # Admission projects running; the terminal transaction projects the exact
    # successor state. Legacy non-durable paths use this writer directly.

    @staticmethod
    def _session_id_from_context(context: Optional[MessageContext]) -> Optional[str]:
        spec = getattr(context, "platform_specific", None) or {}
        sid = spec.get("agent_session_id")
        return sid if isinstance(sid, str) and sid else None

    def _run_off_loop(self, operation: Callable[[], Any]):
        supervisor = getattr(self, "runtime_work_supervisor", None)
        if isinstance(supervisor, RuntimeWorkSupervisor):
            return supervisor.run_sync(operation)
        return asyncio.to_thread(operation)

    def _agent_status_state(
        self,
    ) -> tuple[
        threading.Lock,
        itertools.count,
        Dict[str, int],
        Dict[str, int],
        weakref.WeakValueDictionary[str, asyncio.Lock],
    ]:
        seq_lock = getattr(self, "_agent_status_seq_lock", None)
        if seq_lock is None:
            seq_lock = threading.Lock()
            self._agent_status_seq_lock = seq_lock
        counter = getattr(self, "_agent_status_seq_counter", None)
        if counter is None:
            counter = itertools.count(1)
            self._agent_status_seq_counter = counter
        seq_map = getattr(self, "_agent_status_seq", None)
        if seq_map is None:
            seq_map = {}
            self._agent_status_seq = seq_map
        inflight = getattr(self, "_agent_status_inflight", None)
        if inflight is None:
            inflight = {}
            self._agent_status_inflight = inflight
        locks = getattr(self, "_agent_status_locks", None)
        if locks is None:
            locks = weakref.WeakValueDictionary()
            self._agent_status_locks = locks
        return seq_lock, counter, seq_map, inflight, locks

    def _begin_agent_status_write(self, session_id: str) -> int:
        seq_lock, counter, seq_map, inflight, _locks = self._agent_status_state()
        with seq_lock:
            seq = next(counter)
            seq_map[session_id] = seq
            inflight[session_id] = inflight.get(session_id, 0) + 1
            return seq

    def _finish_agent_status_write(self, session_id: str, seq: int) -> None:
        seq_lock, _counter, seq_map, inflight, _locks = self._agent_status_state()
        with seq_lock:
            remaining = inflight.get(session_id, 0) - 1
            if remaining <= 0:
                inflight.pop(session_id, None)
                seq_map.pop(session_id, None)
            else:
                inflight[session_id] = remaining

    def _current_agent_status_seq(self, session_id: str) -> int:
        seq_lock, _counter, seq_map, _inflight, _locks = self._agent_status_state()
        with seq_lock:
            return seq_map.get(session_id, 0)

    def _write_agent_status(
        self,
        session_id: str,
        status: str,
        *,
        expected_seq: int | None = None,
    ) -> None:
        if expected_seq is not None and self._current_agent_status_seq(session_id) != expected_seq:
            return
        from core.services import sessions as workbench_sessions_service
        from storage.agent_session_rows import reserve_write_lock

        changed = False
        with _sqlite_engine_scope() as engine:
            with engine.begin() as conn:
                reserve_write_lock(conn)
                if expected_seq is not None and self._current_agent_status_seq(session_id) != expected_seq:
                    return
                changed = workbench_sessions_service.set_agent_status(conn, session_id, status)
        if changed and (
            expected_seq is None or self._current_agent_status_seq(session_id) == expected_seq
        ):
            from core.inbox_events import bus

            bus.publish("session.status", {"session_id": session_id, "agent_status": status})

    def set_agent_status(self, session_id: Optional[str], status: str) -> None:
        """Persist a session's agent_status and broadcast ``session.status``.

        Best-effort + idempotent: a no-op when the value is unchanged (the
        service reports it), when ``session_id`` is empty, or when the DB write
        fails. The realtime event rides the same controller→browser bus as
        ``turn.start`` / ``turn.end`` so the sidebar dot updates without a refetch.
        """

        if not session_id:
            return
        seq = self._begin_agent_status_write(session_id)
        try:
            self._write_agent_status(session_id, status, expected_seq=seq)
        except Exception:
            logger.debug("set_agent_status failed for session=%s", session_id, exc_info=True)
        finally:
            self._finish_agent_status_write(session_id, seq)

    async def set_agent_status_async(self, session_id: Optional[str], status: str) -> None:
        """Persist a session's agent_status off the controller event loop.

        Serialized per ``session_id`` with a monotonic sequence guard verified
        inside SQLite's write lock so an older ``running`` write can never
        overtake or overwrite a newer ``idle`` or ``failed`` write across sync
        and async callers.
        """

        if not session_id:
            return
        seq = self._begin_agent_status_write(session_id)
        _seq_lock, _counter, _seq_map, _inflight, locks = self._agent_status_state()
        lock = locks.get(session_id)
        if lock is None:
            lock = asyncio.Lock()
            locks[session_id] = lock
        try:
            async with lock:
                if self._current_agent_status_seq(session_id) != seq:
                    return
                try:
                    await self._run_off_loop(
                        lambda: self._write_agent_status(session_id, status, expected_seq=seq)
                    )
                except Exception:
                    logger.debug("set_agent_status_async failed for session=%s", session_id, exc_info=True)
        finally:
            self._finish_agent_status_write(session_id, seq)

    def schedule_session_bind(
        self,
        session_id: Optional[str],
        operation: Callable[[], Any],
    ) -> asyncio.Task[None] | None:
        """Run a reserved-session native bind off-loop in strict per-session FIFO order.

        Returns the scheduled task when an event loop is running, or ``None``
        when no loop is active so synchronous callers fall back inline.
        """

        if not session_id:
            return None
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return None
        pending = getattr(self, "_pending_session_binds", None)
        if pending is None:
            pending = {}
            self._pending_session_binds = pending
        previous = pending.get(session_id)

        async def _run_bind() -> None:
            if previous is not None and not previous.done():
                # Wait for completion, not the result: a cancelled predecessor
                # releases this bind, but cancelling this bind still propagates.
                await asyncio.wait((previous,))
            try:
                await self._run_off_loop(operation)
            except Exception:
                logger.debug("bind_agent_session_by_id failed; keeping reserved id", exc_info=True)

        task = loop.create_task(_run_bind(), name=f"session-bind:{session_id}")
        pending[session_id] = task

        def _cleanup(finished: asyncio.Task[None]) -> None:
            if pending.get(session_id) is finished:
                pending.pop(session_id, None)

        task.add_done_callback(_cleanup)
        return task

    async def flush_session_bind(self, session_id: Optional[str]) -> None:
        """Wait for any scheduled off-loop bind for ``session_id`` to finish."""

        if not session_id:
            return
        pending = getattr(self, "_pending_session_binds", None)
        if not pending:
            return
        while True:
            task = pending.get(session_id)
            if task is None or task.done():
                return
            try:
                await asyncio.shield(task)
            except Exception:
                return

    async def drain_pending_session_binds(self) -> None:
        """Wait for all scheduled off-loop reserved-session binds before shutdown."""

        pending = getattr(self, "_pending_session_binds", None)
        if not pending:
            return
        while True:
            tasks = [task for task in pending.values() if not task.done()]
            if not tasks:
                return
            await asyncio.gather(*(asyncio.shield(task) for task in tasks), return_exceptions=True)

    def get_settings_manager_for_context(self, context: Optional[MessageContext] = None) -> SettingsManager:
        if context is None:
            return self.platform_settings_managers[self.primary_platform]
        platform = context.platform or (context.platform_specific or {}).get("platform") or self.primary_platform
        return self.platform_settings_managers.get(platform, self.platform_settings_managers[self.primary_platform])

    async def archive_session(
        self,
        raw_session_id: str,
        *,
        authorization_context: Any = None,
        deadline_seconds: float = 5.0,
    ) -> dict[str, Any]:
        """Archive one Workbench session through its serialized lifecycle."""

        from core.services import sessions as workbench_sessions_service
        from storage.agent_session_rows import WORKSPACE_NOTICE_SESSION_ID, is_reserved_bot_session

        if (
            not isinstance(raw_session_id, str)
            or not raw_session_id
            or raw_session_id != raw_session_id.strip()
        ):
            raise ValueError("invalid Workbench session ID")
        if raw_session_id == WORKSPACE_NOTICE_SESSION_ID:
            raise workbench_sessions_service.ReservedSessionError(raw_session_id)

        def owned_by_bot() -> bool:
            with _sqlite_engine_scope() as engine:
                with engine.connect() as conn:
                    return is_reserved_bot_session(conn, raw_session_id)

        if await asyncio.to_thread(owned_by_bot):
            raise workbench_sessions_service.ReservedSessionError(raw_session_id)

        async def retire_session_resources() -> None:
            js_kernels = getattr(self, "computer_js_kernels", None)
            if js_kernels is not None:
                js_kernels.discard_session(raw_session_id)
            computer_server = getattr(self, "computer_use_server", None)
            retire_session = getattr(computer_server, "retire_session", None)
            if not callable(retire_session):
                return
            try:
                cleanup = await retire_session(raw_session_id)
                if isinstance(cleanup, dict) and cleanup.get("isError") is True:
                    logger.warning(
                        "Computer Use session retirement returned an error for %s: %s",
                        raw_session_id,
                        cleanup,
                    )
            except Exception:
                logger.warning(
                    "Computer Use session retirement failed for %s",
                    raw_session_id,
                    exc_info=True,
                )

        def read_session() -> dict[str, Any]:
            with _sqlite_engine_scope() as engine:
                with engine.connect() as conn:
                    return workbench_sessions_service.get_session(
                        conn,
                        raw_session_id,
                        authorization_context=authorization_context,
                    )

        existing = await asyncio.to_thread(read_session)
        if existing.get("status") == "archived":
            turn_manager = getattr(self, "session_turns", None)
            mark_non_admitting = getattr(
                turn_manager,
                "mark_session_non_admitting",
                None,
            )
            if callable(mark_non_admitting):
                mark_non_admitting(raw_session_id)
            await retire_session_resources()
            # Only the winning archive owns a Stop; an absent key means legacy.
            return dict(existing, archive_turn_id=None)

        def archive_session() -> dict[str, Any]:
            with _sqlite_engine_scope() as engine:
                with engine.begin() as conn:
                    return workbench_sessions_service.archive_session(
                        conn,
                        raw_session_id,
                        authorization_context=authorization_context,
                    )

        async def archive_operation() -> dict[str, Any]:
            return await run_blocking(archive_session)

        turn_manager = getattr(self, "session_turns", None)
        turn_lifecycle = getattr(turn_manager, "run_session_lifecycle", None)
        if callable(turn_lifecycle):
            result = await turn_lifecycle(
                raw_session_id,
                archive_operation,
                deadline_seconds=deadline_seconds,
            )
        else:
            result = await archive_operation()

        await retire_session_resources()
        return result


    def update_thread_message_id(self, context: MessageContext) -> None:
        """Run real-turn-start hooks after the runtime gate is acquired."""
        self.message_dispatcher.update_thread_message_id(context)

    async def clear_consolidated_message_id(
        self, context: MessageContext, trigger_message_id: Optional[str] = None
    ) -> None:
        """Clear consolidated message anchor so next log chunk starts fresh."""
        await self.message_dispatcher.clear_consolidated_message_id(context, trigger_message_id)

    def resolve_agent_for_context(self, context: MessageContext) -> str:
        """Unified agent resolution with dynamic override support.

        Priority:
        1. explicit/session Vibe Agent target
        2. existing session backend snapshot
        3. default Vibe Agent route
        4. AgentService.default_agent / first registered backend compatibility fallback
        """
        target = self._agent_run_target_payload(context)
        payload = context.platform_specific or {}
        target_agent_id = payload.get("vibe_agent_id") or (target.get("agent_id") if target else None)
        target_agent_name = target.get("agent_name") if target else None
        target_backend = target.get("agent_backend") if target else None
        if target_agent_id or target_agent_name:
            vibe_agent = self.resolve_vibe_agent_for_context(
                context,
                override_agent_id=str(target_agent_id) if target_agent_id else None,
                override_agent_name=str(target_agent_name) if target_agent_name else None,
                required=False,
            )
            if vibe_agent:
                return vibe_agent.backend
        if target_backend and (str(target_backend) in AGENT_BACKENDS or configured_id(target_backend)):
            return str(target_backend)

        vibe_agent = self.resolve_vibe_agent_for_context(context, required=False)
        if vibe_agent:
            return vibe_agent.backend

        return self._fallback_registered_agent_backend()

    def _fallback_registered_agent_backend(self) -> str:
        default_agent = getattr(self.agent_service, "default_agent", None)
        registered = getattr(self.agent_service, "agents", {})
        if default_agent in registered:
            return str(default_agent)
        if registered:
            return next(iter(registered))
        return DEFAULT_AGENT_BACKEND

    def resolve_vibe_agent_for_context(
        self,
        context: MessageContext,
        *,
        override_agent_id: Optional[str] = None,
        override_agent_name: Optional[str] = None,
        required: bool = True,
    ) -> Optional[VibeAgent]:
        target = self._agent_run_target_payload(context)
        platform = context.platform or (context.platform_specific or {}).get("platform") or self.primary_platform
        if platform == "avibe" and target:
            routing = None
        else:
            settings_key = self._get_settings_key(context)
            settings_manager = self.get_settings_manager_for_context(context)
            routing = settings_manager.get_channel_routing(settings_key)
            if getattr(routing, "bot_handle", None) and not target and not override_agent_id and not override_agent_name:
                from config.v2_settings import BotRoute
                from core.message_context import implicit_scheduled_agent

                if (context.platform_specific or {}).get("turn_source") != "scheduled" or implicit_scheduled_agent(context):
                    raise BotRoute(BotRoute.agent_required)
        agent_name = override_agent_name or (target.get("agent_name") if target else None) or (
            routing.agent_name if routing else None
        )
        agent_id = override_agent_id or (target.get("agent_id") if target else None)
        try:
            if agent_id:
                return self.vibe_agent_store.require_reference_by_id(str(agent_id))
            if agent_name:
                return self.vibe_agent_store.require_reference(agent_name)
            default_agent = self.vibe_agent_store.get_default_agent()
            if default_agent is not None:
                return default_agent
            if required:
                return self.vibe_agent_store.require("default")
            return None
        except Exception as exc:
            if required or configured_id(agent_id) or configured_id(agent_name) or configured_id(getattr(exc, "agent_name", None)):
                raise
            logger.warning(
                "Scope references Vibe Agent '%s' but it cannot be resolved: %s",
                agent_id or agent_name or "default",
                exc,
            )
            return None

    @staticmethod
    def _agent_run_target_payload(context: MessageContext) -> dict[str, Any]:
        payload = context.platform_specific or {}
        target = payload.get("agent_run_target")
        if isinstance(target, dict):
            return target
        session_target = payload.get("agent_session_target")
        return session_target if isinstance(session_target, dict) else {}

    def get_opencode_overrides(self, context: MessageContext) -> tuple[Optional[str], Optional[str], Optional[str]]:
        """Get OpenCode agent, model, and reasoning effort overrides for this channel.

        Returns:
            Tuple of (opencode_agent, opencode_model, opencode_reasoning_effort)
            or (None, None, None) if no overrides.
        """
        target = self._agent_run_target_payload(context)
        platform = context.platform or (context.platform_specific or {}).get("platform") or self.primary_platform
        if platform == "avibe" and target:
            return (
                _target_agent_variant(
                    target.get("agent_variant"),
                    target.get("agent_backend"),
                    target.get("agent_name"),
                ),
                _optional_target_str(target.get("model")),
                _optional_target_str(target.get("reasoning_effort")),
            )
        settings_key = self._get_settings_key(context)
        settings_manager = self.get_settings_manager_for_context(context)
        routing = settings_manager.get_channel_routing(settings_key)
        if routing:
            from config.v2_settings import routing_model_for_backend, routing_reasoning_effort_for_backend

            return (
                routing.opencode_agent,
                routing_model_for_backend(routing, "opencode"),
                routing_reasoning_effort_for_backend(routing, "opencode"),
            )
        return None, None, None

    def get_codex_overrides(self, context: MessageContext) -> tuple[Optional[str], Optional[str], Optional[str]]:
        """Get Codex agent, model, and reasoning effort overrides for this channel."""
        target = self._agent_run_target_payload(context)
        platform = context.platform or (context.platform_specific or {}).get("platform") or self.primary_platform
        if platform == "avibe" and target:
            return (
                _target_agent_variant(
                    target.get("agent_variant"),
                    target.get("agent_backend"),
                    target.get("agent_name"),
                ),
                _optional_target_str(target.get("model")),
                _optional_target_str(target.get("reasoning_effort")),
            )
        settings_key = self._get_settings_key(context)
        settings_manager = self.get_settings_manager_for_context(context)
        routing = settings_manager.get_channel_routing(settings_key)
        if routing:
            from config.v2_settings import routing_model_for_backend, routing_reasoning_effort_for_backend

            return (
                routing.codex_agent,
                routing_model_for_backend(routing, "codex"),
                routing_reasoning_effort_for_backend(routing, "codex"),
            )
        return None, None, None

    async def emit_agent_message(
        self,
        context: MessageContext,
        message_type: str,
        text: str,
        parse_mode: Optional[str] = "markdown",
        *,
        is_error: bool = False,
        level: str = "normal",
        status_label: Optional[str] = None,
        result_footer: Optional[str] = None,
        output: MessageOutput | None = None,
        terminal_error: Optional[str] = None,
        delivery: Any = None,
        citations: Optional[CitationBundle] = None,
        hosted: Optional[dict] = None,
    ):
        """Backward-compatible entrypoint; delegated to message dispatcher."""
        result = await self.message_dispatcher.emit_agent_message(
            context=context,
            message_type=message_type,
            text=text,
            parse_mode=parse_mode,
            is_error=is_error,
            level=level,
            status_label=status_label,
            result_footer=result_footer,
            output=output,
            terminal_error=terminal_error,
            # Forwarded ONLY when a caller asked for it, for the same reason
            # ``emit_backend_failure`` does: ``message_dispatcher`` is a
            # substitutable collaborator (six test suites replace it), so passing
            # an optional diagnostic unconditionally would change the required
            # signature of every stand-in. The citation sidecar rides the same way.
            **({"delivery": delivery} if delivery is not None else {}),
            **({"citations": citations} if citations else {}),
            **({"hosted": hosted} if hosted else {}),
        )
        # The dispatcher's terminal commit already handed off this write beside
        # the Turn's signal (#2714 / #2706), which makes this call a no-op even if
        # its completion is pending. Still cover a dispatcher that skipped it.
        manager = getattr(self, "session_turns", None)
        complete = getattr(manager, "on_terminal_delivery_complete", None)
        if callable(complete):
            complete(context)
        return result

    def note_session_tokens(self, context: MessageContext, *, total: int) -> None:
        """Report the session's current context-window occupancy for the status
        footer (backend-agnostic). SETs an absolute snapshot; the next footer render
        shows it. No-op if the dispatcher is unavailable (partially-wired test
        controllers)."""
        dispatcher = getattr(self, "message_dispatcher", None)
        if dispatcher is None:
            return
        dispatcher.note_session_tokens(context, total=total)

    def session_token_field(self, context: MessageContext) -> str:
        """The compact ``{n} tok`` footer field for the session's current
        context-window occupancy, or "" when unknown/zero or the dispatcher is
        unavailable (partially-wired test controllers)."""
        dispatcher = getattr(self, "message_dispatcher", None)
        if dispatcher is None:
            return ""
        return dispatcher.session_token_field(context)

    # Main run method
    @property
    def service_lock_safe_to_release(self) -> bool:
        return bool(getattr(self, "_service_lock_safe_to_release", False))

    @property
    def shutdown_requested(self) -> bool:
        return bool(getattr(self, "_shutdown_requested", False))

    def request_shutdown(self, reason: str = "requested") -> None:
        """Schedule shutdown on the controller loop without blocking its owner."""

        if (cancel := getattr(self, "_bot_session_cancel", None)) is not None:
            cancel.set()
        if getattr(self, "_shutdown_requested", False):
            return
        self._shutdown_requested = True
        if (stop := getattr(self, "stop_browser_listener", None)) is not None:
            stop()
        if (cancel := getattr(self, "_install_sweep_cancel", None)) is not None:
            cancel.set()
        self._service_lock_safe_to_release = False
        loop = getattr(self, "_loop", None)
        if loop is None or loop.is_closed() or not loop.is_running():
            return
        try:
            loop.call_soon_threadsafe(self._ensure_shutdown_task, reason)
        except RuntimeError:
            logger.exception("Failed to schedule controller shutdown")
            self._shutdown_tainted = True

    def _ensure_shutdown_task(self, reason: str = "requested") -> None:
        task = getattr(self, "_shutdown_task", None)
        if task is not None and not task.done():
            return
        self._shutdown_task = asyncio.create_task(
            self._shutdown_on_loop(reason),
            name="controller-shutdown",
        )

    async def _shutdown_on_loop(self, reason: str) -> None:
        """Join passive recovery owners before allowing the loop to stop."""

        logger.info("Controller shutdown started: %s", reason)
        if (stop := getattr(self, "stop_browser_listener", None)) is not None:
            stop()
        if (browser_controller := getattr(self, "browser_controller", None)) is not None:
            from core import device_channel_release

            try:
                await asyncio.wait_for(
                    asyncio.to_thread(device_channel_release.stop_browser_controller, browser_controller), timeout=2,
                )
            except Exception:
                logger.warning("Browser Controller stop deferred; successor must replace the lifetime", exc_info=True)
        try:
            stop_task = self._begin_runtime_work_stack_shutdown()
            grace = max(
                0.0,
                float(
                    getattr(
                        self,
                        "_runtime_work_shutdown_grace_seconds",
                        _RUNTIME_WORK_SHUTDOWN_GRACE_SECONDS,
                    )
                ),
            )
            done, _ = await asyncio.wait({stop_task}, timeout=grace)
            if not done:
                self._shutdown_tainted = True
                logger.critical(
                    "Runtime work shutdown exceeded %.1fs; retaining the "
                    "service lease until exact workers join",
                    grace,
                )
            await asyncio.shield(stop_task)
        except Exception:
            self._shutdown_tainted = True
            logger.exception("Controller shutdown could not join runtime work")
        finally:
            loop = self._loop
            if loop is not None and loop.is_running():
                loop.call_soon(loop.stop)

    def _begin_runtime_work_stack_shutdown(self) -> asyncio.Task[None]:
        task = getattr(self, "_runtime_work_shutdown_task", None)
        if task is None:
            task = asyncio.create_task(
                self._stop_runtime_work_stack(),
                name="controller-runtime-work-stack-stop",
            )
            self._runtime_work_shutdown_task = task
        return task

    async def _join_runtime_work_stack_shutdown(self) -> None:
        await asyncio.shield(self._begin_runtime_work_stack_shutdown())

    async def _stop_runtime_work_stack(self) -> None:
        """Stop lane consumers before disposing their shared executor."""

        exchange = getattr(self, "mail_exchange", None)
        if exchange is not None:
            exchange.stop()
        supervisor = getattr(self, "runtime_work_supervisor", None)
        quiesce = getattr(supervisor, "quiesce", None)
        if callable(quiesce):
            quiesce()

        # Controller-generation lanes can still be finishing work after
        # quiesce. Join them before ScheduledTaskService releases durable Turn
        # owners; otherwise a delivery-recovery worker can admit a new Turn
        # immediately after the final owner snapshot.
        controller_tokens = tuple(getattr(self, "_runtime_work_tokens", ()))
        if controller_tokens:
            begin_unregister = getattr(supervisor, "begin_unregister", None)
            if not callable(begin_unregister):
                self._shutdown_tainted = True
                raise RuntimeError(
                    "runtime work supervisor cannot join controller lanes"
                )
            controller_lane_joins = [
                begin_unregister(token) for token in controller_tokens
            ]
            self._runtime_work_tokens = []
            controller_results = await asyncio.gather(
                *controller_lane_joins,
                return_exceptions=True,
            )
            controller_errors = [
                result
                for result in controller_results
                if isinstance(result, BaseException)
            ]
            if controller_errors:
                self._shutdown_tainted = True
                raise RuntimeError(
                    "controller runtime work lane shutdown failed"
                ) from controller_errors[0]

        dispatcher = getattr(self, "message_dispatcher", None)
        drain_activity = getattr(dispatcher, "drain_agent_run_activity", None)
        if callable(drain_activity):
            await drain_activity()

        pre_stops = []
        if names := getattr(self, "dm_names", None):
            pre_stops.append(names.stop())
        if refresh := getattr(self, "native_inventory_refresh", None):
            pre_stops.append(refresh.stop())
        if program_layers := getattr(self, "program_layers", None):
            pre_stops.append(program_layers.stop())
        pre_stops.append(self._stop_model_hub_snapshot_reconciliation())
        if len(pre_stops) == 1:
            await pre_stops[0]
        else:
            await asyncio.gather(*pre_stops)

        async def timed_stop(name: str, stop: Callable[[], Any]) -> None:
            started = time.monotonic()
            try:
                await stop()
            finally:
                logger.info("Shutdown phase=%s_stop duration_ms=%d", name, round((time.monotonic() - started) * 1000))

        service_stops: list[tuple[str, asyncio.Task[None]]] = []
        for service_name in (
            "model_hub_service",
            *(("model_hub_engine_adapter",) if getattr(self, "model_hub_service", None) is None else ()),
            "scheduled_task_service",
            "watch_service",
        ):
            service = getattr(self, service_name, None)
            stop = getattr(service, "stop", None)
            if callable(stop):
                service_stops.append(
                    (
                        service_name,
                        asyncio.create_task(
                            timed_stop(service_name, stop),
                            name=f"controller-{service_name}-stop",
                        ),
                    )
                )
        results = await asyncio.gather(
            *(task for _, task in service_stops), return_exceptions=True
        )
        errors = [result for result in results if isinstance(result, BaseException)]
        # Stopping the task service settles its in-flight Runs. Disposable
        # runtimes waiting on those rows must then finish before the loop exits,
        # especially adopted OpenCode servers that survive normal shutdown. If
        # that settlement owner failed, the waiting tasks cannot safely finish.
        task_service_failed = any(
            service_name == "scheduled_task_service"
            and isinstance(result, BaseException)
            for (service_name, _), result in zip(service_stops, results)
        )
        drain_close_after = getattr(dispatcher, "drain_close_after_runtime", None)
        if callable(drain_close_after) and not task_service_failed:
            try:
                await drain_close_after()
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)
        try:
            await self.drain_pending_session_binds()
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)
        stop_supervisor = getattr(supervisor, "stop", None)
        if callable(stop_supervisor):
            try:
                await stop_supervisor()
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)
        cli_stores = getattr(self, "cli_control_stores", None)
        if cli_stores is not None:
            try:
                await asyncio.to_thread(cli_stores.close)
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)
        if errors:
            self._shutdown_tainted = True
            raise RuntimeError("runtime work stack shutdown failed") from errors[0]

    def run(self):
        """Run the controller"""
        logger.info("Starting Claude Proxy Controller with platforms: %s", ", ".join(self.enabled_platforms))

        try:
            self._loop = asyncio.new_event_loop()
            asyncio.set_event_loop(self._loop)
            # This thread runs the loop: the one thread an activation commit may hold
            # the runtime boundary across its I/O on.
            self.runtime_activation.bind_loop_thread()
            # The thread whose SQLite write transactions are counted (#2710).
            loop_writers.bind_loop_thread()
            # Names whatever blocks this loop while it blocks; see core/loop_watchdog.py.
            self._loop_watchdog = EventLoopWatchdog(self._loop)
            self._loop_watchdog.start()
            self._schedule_model_hub_snapshot_reconcile()
            self.show_git_checkpoint_service.start()
            seen.listen()
            # Internal control-IPC ASGI server for the Web UI and the CLI. Lives on
            # the same loop as the IM dispatch path so they share one
            # asyncio scheduler. See core/internal_server.py.
            try:
                from core import internal_server as _internal_server

                self._internal_server_task = _internal_server.start(self)
            except Exception:
                logger.exception("internal dispatch server failed to schedule; UI fallback will use the queue path")
                self._internal_server_task = None
            self._im_thread = threading.Thread(target=self._run_im_runtime, name="im-runtime", daemon=True)
            self._im_thread.start()
            if self._shutdown_requested:
                self._ensure_shutdown_task("pre-loop request")
            # Readiness is NOT published here, and where it is published is the
            # whole point rather than a placement detail. This function starts
            # startup; it does not finish it. Announcing from a line in the
            # middle means every step written after that line is outside the
            # claim by accident, which is the mistake this loop has now made
            # four times at four different steps -- the caller, the IM thread,
            # the UI probe, and the durable-owner recovery. The announcement
            # belongs at a stated boundary inside the function that runs the
            # startup steps, so a step added later is inside or outside it by
            # decision. See `_on_runtime_ready`.
            self._loop.run_forever()
            if self._im_run_exception and not isinstance(self._im_run_exception, (KeyboardInterrupt, SystemExit)):
                raise self._im_run_exception
        except KeyboardInterrupt:
            logger.info("Received keyboard interrupt, shutting down...")
        except Exception as e:
            logger.error(f"Error in main run loop: {e}", exc_info=True)
        finally:
            # The loop no longer serves Sessions; cleanup that reuses its thread is
            # not a loop writer (#2710).
            loop_writers.unbind_loop_thread()
            self.cleanup_sync()
            if not getattr(self, "_shutdown_tainted", False):
                self._service_lock_safe_to_release = True
            # Let the transport owner close its listener and remove only the
            # endpoint it published. This is required for the Windows descriptor:
            # a stale Controller must not unlink a successor's endpoint.
            try:
                internal_task = getattr(self, "_internal_server_task", None)
                if internal_task is not None and not internal_task.done():
                    internal_task.cancel()
                    self._loop.run_until_complete(internal_task)
            except asyncio.CancelledError:
                pass
            except Exception as exc:
                logger.debug("Internal control IPC cleanup skipped: %s", exc)
            self._internal_server_task = None
            loop_watchdog = getattr(self, "_loop_watchdog", None)
            if loop_watchdog is not None:
                loop_watchdog.stop()
                self._loop_watchdog = None
            if self._loop is not None:
                try:
                    self._loop.stop()
                except Exception:
                    pass
                self._loop.close()
                self._loop = None

    def release_shutdown_references(self) -> None:
        """Drop the stopped service's side of ownership cycles, never shared internals.

        Called by main only after logging and safe instance-lock release. Handlers,
        IM callbacks and runtime closures point back here. Removing our edges also
        lets refcounting reclaim their otherwise acyclic payloads before atexit.
        """
        if not self.service_lock_safe_to_release or getattr(self, "_loop", None) is not None:
            return
        for name in (
            "session_turns", "session_turn_gate", "message_handler", "session_handler",
            "command_handler", "settings_handler", "message_dispatcher", "processing_indicator",
            "runtime_work_supervisor", "runtime_ownership", "runtime_activation", "_runtime_work_tokens", "mail_exchange",
            "cli_control_stores",
            "im_client", "im_clients", "_removed_im_clients", "_im_run_exception",
            "agent_service", "agent_auth_service", "backend_restart_coordinator", "vibey_recovery",
            "scheduled_task_service", "watch_service", "runtime_command_watcher", "native_inventory_refresh", "program_layers",
            "model_hub_service", "model_hub_engine_adapter", "update_checker", "_loop_watchdog",
            "mcp_runtime", "live_activity_service", "show_git_checkpoint_service", "skill_observability",
            "_shutdown_task", "_runtime_work_shutdown_task", "_pending_session_binds",
            "claude_sessions", "receiver_tasks", "stored_session_mappings", "session_last_activity",
            "session_turn_started", "claude_active_sessions", "_agent_status_seq", "_agent_status_inflight",
            "sessions", "session_manager", "settings_manager", "platform_settings_managers",
        ):
            self.__dict__.pop(name, None)

    def _get_idle_cleanup_timeouts(self) -> tuple[int, int]:
        """Return normalized idle cleanup timeouts for Claude and Codex."""
        claude_config = getattr(self.config, "claude", None)
        codex_config = getattr(self.config, "codex", None)
        claude_timeout = int(
            max(0, getattr(claude_config, "idle_timeout_seconds", DEFAULT_AGENT_IDLE_TIMEOUT_SECONDS) or 0)
        )
        codex_timeout = (
            int(max(0, getattr(codex_config, "idle_timeout_seconds", DEFAULT_AGENT_IDLE_TIMEOUT_SECONDS) or 0))
            if codex_config is not None
            else 0
        )
        return claude_timeout, codex_timeout

    _AGENT_EVENTS_RETENTION_CHECK_INTERVAL_SECONDS = 3600

    def _agent_events_retention_config(self) -> dict[str, Any] | None:
        """Read the retention window from the persisted V2 config, failing closed.

        The controller's ``self.config`` is an ``AppCompatConfig`` shim without
        the runtime section, so this reloads ``V2Config`` directly. Deletion is
        irreversible, so every ambiguous state disables the automatic pass:
        config recovery defaults (``load_warnings`` set — the persisted policy
        is unknown), a malformed opt-out, or a malformed window (a shorter
        default must never silently override a longer persisted policy).
        """
        from storage import agent_events_retention

        try:
            from config.v2_config import V2Config

            config = V2Config.load()
        except Exception:
            logger.warning("Agent trace-event retention: config unreadable; disabling automatic pass", exc_info=True)
            return None

        policy = agent_events_retention.resolve_policy(config)
        if policy.recovered:
            logger.warning(
                "Agent trace-event retention: persisted policy is malformed or recovered; "
                "disabling automatic pass until the config is fixed"
            )
            return None
        if not policy.enabled:
            return None
        return {"days": policy.days}

    @track_read_op("agent_events_retention")
    def _run_agent_events_retention_pass(
        self, cancel_event: Optional[threading.Event] = None
    ) -> dict[str, Any]:
        """One maintenance pass on the worker thread (no VACUUM: manual-only).

        Full ``VACUUM`` holds SQLite's sole write lock for the entire rewrite;
        on a large live database that can exceed every writer's busy timeout.
        The automatic path therefore deletes rows only and reports compaction
        as not attempted — offline ``vibe data retention --compact`` owns compaction.
        """
        from storage import agent_events_retention
        from storage.db import get_cached_sqlite_engine

        # Skill privacy retention remains active when collection/tool retention
        # is disabled; both policies share this bounded maintenance worker.
        engine = get_cached_sqlite_engine()
        from storage import device_activity, device_health_registry, session_digest, source_filter_log
        if cancel_event is None or not cancel_event.is_set():
            try:
                session_digest.maintain_runs(engine)
            except Exception:
                logger.warning("Session digest measurement maintenance deferred", exc_info=True)
            source_filter_log.maintain()
            try:
                from storage import restore_points
                restore_points.maintain(engine)
            except Exception:
                logger.warning("Restore point maintenance deferred")
            try:
                from storage import revision_replies
                self._revision_cursor = revision_replies.maintain(engine, getattr(self, '_revision_cursor', ''))
            except Exception as exc:
                logger.warning('Reply maintenance deferred: %s', type(exc).__name__)
            try:
                from storage import browser_handover

                self._browser_request_cursor = browser_handover.prune_expired(
                    engine, int(time.time()), cursor=getattr(self, "_browser_request_cursor", ""),
                )
            except Exception:
                logger.warning("Expired browser request cleanup deferred", exc_info=True)
        for cleanup in (device_activity.prune, device_health_registry.maintain):
            try:
                cleanup(engine, int(time.time()), cancel_event)
            except Exception:
                # Independent maintenance: do not suppress skill or agent event retention.
                logger.warning("Device maintenance deferred")
        agent_events_retention.run_skill_retention(engine, cancel_event=cancel_event)
        config = self._agent_events_retention_config()
        if config is None:
            return {"status": "disabled"}
        return agent_events_retention.run_once(
            engine,
            retention_days=int(config["days"]),
            compact=False,
            cancel_event=cancel_event,
        )

    _SLIM_IDLE_SECONDS = 30

    def _sqlite_slim_stop(self) -> bool:
        return self.shutdown_requested or bool(getattr(self, "_inbound_in_flight", 0))

    def _sqlite_slim_active_sessions(self) -> set[str]:
        """Snapshot loop-owned maps, without waiting on the loop or a runtime lock.

        Dispatch is keyed by attempt, terminals/native starts by Turn, and a
        sink key can be channel-scoped. Restore/rewrite capture and conversation
        reset fence the Session even before any durable context row exists.
        """
        turns = self.session_turns
        active = turns.snapshot_active_session_ids()
        active.update(turns._resetting_conversations.copy())
        active.update(turns._point_writers.copy())
        active.update(turns._conversation_reset_receipts.copy())
        for key, sink in turns.active_turn_sinks.copy().items():
            active.add(sink.get("agent_session_id") or key)
        return active

    def _sqlite_slim_idle(self) -> bool:
        """Cheap pacing signal; a hard requirement only on battery."""
        turns = self.session_turns
        return not (
            self._sqlite_slim_stop()
            or turns._resetting_conversations or turns._point_writers or turns._conversation_reset_receipts
            or turns.in_flight or turns.active_turn_sinks or turns._inflight_admissions
            or turns._dispatching_starts or turns._dispatching_steers or turns._pending_native_starts
            or turns._inflight_terminals or turns._pending_terminals
            or time.monotonic() - self.update_checker._desktop_activity._last_activity < self._SLIM_IDLE_SECONDS
        )

    def _run_idle_sqlite_slim(self, cancel_event: threading.Event, *, desktop_idle: bool = True) -> int:
        """Run one slice off-loop and return the delay before the next probe."""
        from storage import sqlite_slimming
        from storage.agent_events_retention import RetentionPolicy
        from storage.db import get_cached_sqlite_engine

        retry = sqlite_slimming.SCHEDULED_RETRY_SECONDS
        if cancel_event.is_set() or self._sqlite_slim_stop():
            return retry
        try:
            config = self._agent_events_retention_config()
            if config is None:
                return self._AGENT_EVENTS_RETENTION_CHECK_INTERVAL_SECONDS
            battery = is_on_battery()
            if battery and (not desktop_idle or not self._sqlite_slim_idle()):
                return retry
            result = sqlite_slimming.run_scheduled_online_slim(
                get_cached_sqlite_engine(),
                policy=RetentionPolicy(enabled=True, days=config["days"], recovered=False),
                cancel_event=cancel_event,
                should_stop=self._sqlite_slim_stop,
                is_idle=lambda: desktop_idle and self._sqlite_slim_idle(),
                active_session_ids=self._sqlite_slim_active_sessions,
                on_battery=battery,
            )
            if result["status"] == "ok":
                if result["modified_rows"]:
                    logger.info(
                        "SQLite online slimming ok: modified=%s saved_bytes=%s truncated=%s",
                        result["modified_rows"], result["saved_bytes"], result["truncated"],
                    )
                if not result["truncated"] or result.get("daily_budget_exhausted"):
                    # The persisted UTC marker owns the daily interval. The
                    # controller's monotonic clock may pause during sleep.
                    return self._AGENT_EVENTS_RETENTION_CHECK_INTERVAL_SECONDS
            elif result["status"] == "throttled" and not (result.get("last_run") or {}).get("truncated"):
                return self._AGENT_EVENTS_RETENTION_CHECK_INTERVAL_SECONDS
            return retry
        except Exception as exc:
            original = getattr(exc, "orig", exc)
            code = getattr(original, "sqlite_errorcode", None)
            logger.warning(
                "SQLite online slimming maintenance deferred (%s, sqlite_code=%s)",
                type(original).__name__, code if type(code) is int else None,
            )
            return self._AGENT_EVENTS_RETENTION_CHECK_INTERVAL_SECONDS

    def _run_sqlite_backup_expiry_pass(self, cancel_event=None, *, at_start: bool = False) -> dict:
        import os

        from config import paths
        from storage.backups import expire_sqlite_migration_backups, prune_sqlite_startup_backups
        from storage.lock import MigrationLockTimeout
        from vibe.runtime import (
            confirm_pending_sqlite_backup_readiness,
            current_process_owns_service_instance,
            service_instance_started,
        )

        if cancel_event is not None and cancel_event.is_set():
            return {"status": "cancelled", "removed": []}
        if not current_process_owns_service_instance():
            return {"status": "not_owner", "removed": []}
        if not service_instance_started(os.getpid()):
            return {"status": "not_ready", "removed": []}
        try:
            target = paths.get_sqlite_state_path()
            startup_status = prune_sqlite_startup_backups(target, cancel_event=cancel_event) if at_start else "ok"
            if startup_status in {"busy", "cancelled"}:
                return {"status": startup_status, "removed": []}
            confirm_pending_sqlite_backup_readiness()
            result = expire_sqlite_migration_backups(target, cancel_event=cancel_event)
            if result["status"] == "unconfirmed":
                logger.info("SQLite backup expiry deferred: no verified ready migration lifecycle")
            if startup_status == "more" and result["status"] != "cancelled":
                result["status"] = "more"
            return result
        except MigrationLockTimeout:
            return {"status": "busy", "removed": []}
        except Exception:
            logger.warning("SQLite backup maintenance deferred; retaining rollback files", exc_info=True)
            return {"status": "deferred", "removed": []}

    async def _join_trace_retention_future(self) -> None:
        """Wait for the worker's current batch to observe cooperative stop."""

        future = getattr(self, "_trace_retention_future", None)
        if future is None:
            return
        # The worker checks the event between transactions.  Keep waiting even
        # if the outer task receives another cancellation so shutdown never
        # disposes the executor while SQLite work is still executing.
        while not future.done():
            try:
                await asyncio.shield(future)
            except asyncio.CancelledError:
                continue
            except Exception:
                break

    def _run_background_storage_pass(self, cancel_event=None) -> dict:
        """Share the joined maintenance worker without sharing job cadences."""
        import time

        from storage.db import get_cached_sqlite_engine
        from storage.message_search_index import run_pass

        # Recovery uses the existing joined maintenance executor, never the
        # readiness callback or the settings registry (the row may be gone).
        child_owner = getattr(self, "_configured_child_owner", None)
        if child_owner is not None and not (cancel_event and cancel_event.is_set()):
            try:
                child_owner.sweep()
            except Exception:
                logger.warning("Configured ACP recovery deferred", exc_info=False)
        if not getattr(self, "_avault_orphans_reaped", False) and not (cancel_event and cancel_event.is_set()):
            from vibe import api

            try:
                reaped = api.reap_superseded_avault_agents(reason="service_startup")
                if reaped:
                    logger.info("Reaped %d superseded resident avault agent(s) at startup", reaped)
            except Exception:
                logger.warning("Superseded avault agent startup reap deferred", exc_info=False)
            self._avault_orphans_reaped = True
        now = time.monotonic()
        if now >= getattr(self, "_next_credential_check", 0):
            from vibe.system_secrets import maintain_config_credentials

            try:
                completed = maintain_config_credentials(cancel_event)
            except Exception:
                logger.info("System credential maintenance deferred")
                completed = False
            self._next_credential_check = now + (600 if completed else 5)
        if now >= getattr(self, "_next_sqlite_backup_check", 0):
            at_start = not getattr(self, "_sqlite_backup_start_checked", False)
            result = self._run_sqlite_backup_expiry_pass(cancel_event, at_start=at_start)
            status = result["status"]
            self._sqlite_backup_retry_delay = {"not_ready": 1, "busy": 5, "more": 5}.get(status, 60)
            if status in {"busy", "more", "not_ready"}:
                self._next_sqlite_backup_check = now
            else:
                self._sqlite_backup_start_checked = True
                self._next_sqlite_backup_check = now + self._AGENT_EVENTS_RETENTION_CHECK_INTERVAL_SECONDS

        if not (cancel_event and cancel_event.is_set()) and now >= getattr(self, '_next_mailbox_expiry', 0):
            from config.json_time import utc_now
            from storage.agent_mailbox import expire_messages

            self._next_mailbox_expiry = now + 60
            try:
                with get_cached_sqlite_engine().begin() as conn:
                    if expire_messages(conn, utc_now()) == 100:
                        self._next_mailbox_expiry = now
            except Exception:
                logger.warning('Mailbox expiry deferred')
        self._message_search_pending = False
        try:
            search_status = run_pass(get_cached_sqlite_engine(), cancel_event=cancel_event)
            self._message_search_pending = search_status == "pending"
            if search_status == "unsupported" and getattr(self, "_message_search_last_status", None) != search_status:
                logger.warning("Message search acceleration unavailable; using LIKE without accumulating an index journal")
            self._message_search_last_status = search_status
        except Exception as exc:
            # Neither Message text nor SQL parameters belong in maintenance logs.
            original = getattr(exc, "orig", exc)
            code = getattr(original, "sqlite_errorcode", None)
            logger.warning(
                "Message search index maintenance failed (%s, sqlite_code=%s)",
                type(original).__name__, code if type(code) is int else None,
            )
        if not self._message_search_pending and not (cancel_event and cancel_event.is_set()):
            # The search index first: people wait for it. Then the copy of the words, at the same unhurried pace.
            from storage import message_search_words

            try:
                self._message_search_pending = message_search_words.run_pass(get_cached_sqlite_engine(), cancel_event=cancel_event) == "pending"
            except Exception as exc:
                original = getattr(exc, "orig", exc)
                code = getattr(original, "sqlite_errorcode", None)
                logger.warning("Filling the copy of the words failed (%s, sqlite_code=%s)",
                               type(original).__name__, code if type(code) is int else None)
        now = time.monotonic()
        # No import, scan or extra checkout on the first (startup) pass.
        if not hasattr(self, "_next_tool_result_check"):
            self._next_tool_result_check = now + 60
        elif now >= self._next_tool_result_check and cancel_event is not None and not cancel_event.is_set():
            delay = 6 * 3600
            try:
                from storage import tool_result_compaction

                def active_session_ids() -> set[str]:
                    sessions = self.session_turns.snapshot_active_session_ids()
                    sessions.update(self._collect_in_flight_vibey_sessions())
                    return sessions

                delay = tool_result_compaction.run_pass(
                    get_cached_sqlite_engine(), cancel_event=cancel_event,
                    active_session_ids=active_session_ids, shutdown_requested=lambda: self.shutdown_requested,
                )
            except Exception as exc:
                original = getattr(exc, "orig", exc)
                code = getattr(original, "sqlite_errorcode", None)
                logger.warning(
                    "Tool result compaction deferred (%s, sqlite_code=%s)",
                    type(original).__name__, code if type(code) is int else None,
                )
            self._tool_result_retry_delay = delay
            self._next_tool_result_check = time.monotonic() + delay
        if now < getattr(self, "_next_trace_retention_check", 0):
            return {"status": "not_due"}
        self._next_trace_retention_check = now + self._AGENT_EVENTS_RETENTION_CHECK_INTERVAL_SECONDS
        return self._run_agent_events_retention_pass(cancel_event)

    async def _agent_events_retention_loop(self) -> None:
        """Bounded retention for internal agent trace events (avibe#1506).

        Retention checks immediately and then hourly. Search indexing gets short
        resumable passes (one-second pauses while pending, otherwise one minute).
        ``agent_events_retention.run_once`` owns the once-per-day cadence, so
        short-lived sessions still get their first pass on startup. Work runs
        on a single-worker executor so shutdown can join it.
        """
        from core.device_channel_release import SHIPS_V1
        from modules.agents.acp.child_owner import for_controller

        for_controller(self)  # In-memory owner only; the worker discovers receipts.
        if not SHIPS_V1:
            await self._storage_maintenance_worker(None)
            return
        from storage.backup_maintenance import listen_for_backup_pass

        wake = asyncio.Event()
        with listen_for_backup_pass(asyncio.get_running_loop(), wake):
            await self._storage_maintenance_worker(wake)

    async def _storage_maintenance_worker(self, wake) -> None:
        import concurrent.futures

        executor = concurrent.futures.ThreadPoolExecutor(
            max_workers=1, thread_name_prefix="trace-retention"
        )
        cancel_event = threading.Event()
        self._trace_retention_executor = executor
        self._trace_retention_cancel_event = cancel_event
        logger.info(
            "Agent trace-event retention loop started (check interval=%ss)",
            self._AGENT_EVENTS_RETENTION_CHECK_INTERVAL_SECONDS,
        )
        loop = asyncio.get_running_loop()

        async def on_worker(job):
            # Both jobs use the same shielded, joined future. Cancellation of
            # either wakes its worker before we wait for shutdown.
            future = loop.run_in_executor(executor, job, cancel_event)
            self._trace_retention_future = future
            try:
                return await asyncio.shield(future)
            finally:
                if self._trace_retention_future is future and future.done():
                    self._trace_retention_future = None

        # No startup probe, import, or SQLite work for slimming. Index and
        # backup wakeups cannot accelerate its cadence.
        next_slim = None
        try:
            while True:
                if wake is not None and wake.is_set():
                    wake.clear()
                    self._sqlite_backup_start_checked = False
                    self._next_sqlite_backup_check = 0
                try:
                    summary = await on_worker(self._run_background_storage_pass)
                    status = str((summary or {}).get("status") or "unknown")
                    if status not in {"not_due", "disabled"}:
                        logger.info(
                            "Agent trace-event retention %s: deleted=%s compaction=%s",
                            status,
                            (summary or {}).get("deleted_rows"),
                            ((summary or {}).get("compaction") or {}).get("status"),
                        )
                    if next_slim is None or time.monotonic() >= next_slim:
                        first_pass = next_slim is None
                        next_slim = time.monotonic() + 60
                        if not first_pass and not cancel_event.is_set() and not self._sqlite_slim_stop():
                            desktop_idle = (
                                self._sqlite_slim_idle()
                                and await self.update_checker.desktop_idle_seconds() >= self._SLIM_IDLE_SECONDS
                            )
                            delay = await on_worker(
                                lambda cancel: self._run_idle_sqlite_slim(cancel, desktop_idle=desktop_idle)
                            )
                            next_slim = time.monotonic() + delay
                except asyncio.CancelledError:
                    cancel_event.set()
                    await self._join_trace_retention_future()
                    raise
                except Exception:
                    logger.error("Agent trace-event retention failed", exc_info=True)
                search_delay = 1 if getattr(self, "_message_search_pending", False) else 60
                delay = min(search_delay, getattr(self, "_sqlite_backup_retry_delay", 60),
                            getattr(self, "_tool_result_retry_delay", 60))
                if wake is None:
                    await asyncio.sleep(delay)
                    continue
                try:
                    await asyncio.wait_for(wake.wait(), timeout=delay)
                except asyncio.TimeoutError:
                    pass
        finally:
            cancel_event.set()
            await self._join_trace_retention_future()
            try:
                executor.shutdown(wait=True)
            finally:
                if self._trace_retention_executor is executor:
                    self._trace_retention_executor = None
                if self._trace_retention_cancel_event is cancel_event:
                    self._trace_retention_cancel_event = None
                if self._trace_retention_future is not None and self._trace_retention_future.done():
                    self._trace_retention_future = None

    async def _recover_platform_credentials(self) -> None:
        health = getattr(self.config, "system_credentials", None)
        if health and (health.approval or getattr(health, 'remote_access', 'ok') == 'needs_mac_approval'):
            from vibe.avault_authorization import authorization_required
            from vibe.system_secrets import invalidate_remote_access_cache

            # The authorization action may run in the CLI or Web process. The
            # shared record is only a wake signal, not proof that a token opened.
            if not await asyncio.to_thread(authorization_required):
                invalidate_remote_access_cache()
                await self.reconcile_platforms()

    async def _maybe_cleanup_vault_wal(self) -> None:
        if getattr(self, "_shutdown_requested", False):
            return
        try:
            # Import on the loop thread before entering to_thread so startup
            # never imports vibe.api concurrently inside a worker thread.
            from vibe import api

            await asyncio.to_thread(api.run_pending_vault_wal_cleanup)
        except Exception:
            # A missing/uninitialized database must not stop the idle sweep.
            logger.debug("Vault WAL cleanup sweep deferred")

    async def _maybe_checkpoint_sqlite_wal(self) -> None:
        if getattr(self, "_shutdown_requested", False):
            return
        now = time.monotonic()
        last_run = getattr(self, "_last_sqlite_wal_checkpoint_at", None)
        if last_run is not None and (now - last_run) < _SQLITE_WAL_CHECKPOINT_INTERVAL_SECONDS:
            return
        self._last_sqlite_wal_checkpoint_at = now
        await asyncio.to_thread(sqlite_db.checkpoint_sqlite_wal)

    def _collect_in_flight_vibey_sessions(self) -> frozenset[str]:
        agent_service = getattr(self, "agent_service", None)
        agents = getattr(agent_service, "agents", None)
        if not isinstance(agents, Mapping):
            return frozenset()
        vibey = agents.get("vibey")
        runtimes = getattr(vibey, "_runtimes", None)
        if not isinstance(runtimes, Mapping):
            return frozenset()
        # The maintenance worker also snapshots this loop-owned registry.
        return frozenset(str(session_id) for session_id in list(runtimes))

    async def _maybe_prune_agent_core_disk(self) -> None:
        if getattr(self, "_shutdown_requested", False):
            return
        now = time.monotonic()
        last_run = getattr(self, "_last_agent_core_disk_retention_at", None)
        interval = (
            _AGENT_CORE_DISK_RETENTION_BACKLOG_INTERVAL_SECONDS
            if getattr(self, "_agent_core_disk_retention_has_more", False)
            else _AGENT_CORE_DISK_RETENTION_INTERVAL_SECONDS
        )
        if last_run is not None and (now - last_run) < interval:
            return
        self._last_agent_core_disk_retention_at = now
        in_flight_sessions = self._collect_in_flight_vibey_sessions()
        has_more = await asyncio.to_thread(
            _run_agent_core_disk_retention_pass,
            in_flight_sessions=in_flight_sessions,
        )
        self._agent_core_disk_retention_has_more = bool(has_more)

    async def periodic_cleanup(self):
        """Sweep idle backend runtime state without interrupting active work.

        Timeouts are read on every sweep, and the sweep interval does not depend
        on them, so a saved change applies within one interval without a
        backend restart.
        """
        self._install_sweep_cancel = cancel = threading.Event()
        try:
            # Recover committed conversions before the first idle interval.
            await self._maybe_cleanup_vault_wal()
            # Retry startup collection after one idle interval, then slowly.
            # A handoff or an unreadable process can defer any individual pass.
            next_install_sweep = 0.0
            while True:
                await asyncio.sleep(_IDLE_SWEEP_INTERVAL_SECONDS)
                try:
                    await self._recover_platform_credentials()
                except Exception:
                    logger.warning("Platform credential recovery deferred")
                claude_timeout, codex_timeout = self._get_idle_cleanup_timeouts()

                try:
                    # A disabled backend's processes whose stop failed.
                    await self.agent_service.retry_pending()
                except Exception as e:
                    logger.error("Teardown retry sweep failed: %s", e, exc_info=True)

                # Process-wide, even if Vibey was disabled after the last image.
                # A large expired batch can hold the cache lock while it drains.
                try:
                    await asyncio.to_thread(prune_expired_downscales)
                except Exception:
                    logger.exception("Image cache sweep failed")

                # Retiring runtime generations stop once drained, whatever the
                # idle timeouts say.
                for backend, agent in list(getattr(self.agent_service, "agents", {}).items()):
                    if configured_id(backend):
                        # A single ownership scan handles both idle and superseded transports.
                        try:
                            await agent.evict_idle_transports(DEFAULT_AGENT_IDLE_TIMEOUT_SECONDS)
                        except Exception:
                            logger.exception("Configured runtime sweep failed for %s", backend)
                        continue
                    reap = getattr(agent, "reap_runtime_generations", None)
                    if callable(reap):
                        try:
                            await reap()
                        except Exception as e:
                            logger.error("Runtime generation sweep failed for %s: %s", agent.name, e, exc_info=True)

                try:
                    # A client from before the latest renewal is reclaimed once
                    # idle, even with idle eviction off.
                    await self.session_handler.evict_idle_sessions(claude_timeout)
                except Exception as e:
                    logger.error("Claude idle cleanup failed: %s", e, exc_info=True)
                if claude_timeout > 0:
                    try:
                        # Defense-in-depth: reconcile live claude subprocesses
                        # against tracked sessions and reap orphans (no-owner /
                        # cross-restart) the idle-eviction path cannot see.
                        await self.session_handler.reap_orphaned_claude_sessions()
                    except Exception as e:
                        logger.error("Claude orphan reaper failed: %s", e, exc_info=True)

                if codex_timeout > 0:
                    codex_agent = self.agent_service.agents.get("codex")
                    if codex_agent and hasattr(codex_agent, "evict_idle_transports"):
                        try:
                            await codex_agent.evict_idle_transports(codex_timeout)
                        except Exception as e:
                            logger.error("Codex idle cleanup failed: %s", e, exc_info=True)

                antigravity_agent = self.agent_service.agents.get("antigravity")
                if antigravity_agent and hasattr(antigravity_agent, "evict_idle_transports"):
                    antigravity_config = getattr(self.config, "antigravity", None)
                    antigravity_timeout = (
                        int(
                            max(
                                0,
                                getattr(
                                    antigravity_config,
                                    "idle_timeout_seconds",
                                    DEFAULT_AGENT_IDLE_TIMEOUT_SECONDS,
                                )
                                or 0,
                            )
                        )
                        if antigravity_config is not None
                        else 0
                    )
                    try:
                        await antigravity_agent.evict_idle_transports(antigravity_timeout)
                    except Exception as e:
                        logger.error("Antigravity idle cleanup failed: %s", e, exc_info=True)

                await self._maybe_cleanup_vault_wal()
                try:
                    await self._maybe_checkpoint_sqlite_wal()
                except Exception as e:
                    logger.error("SQLite WAL checkpoint sweep failed: %s", e, exc_info=True)

                try:
                    await self._maybe_prune_agent_core_disk()
                except asyncio.CancelledError:
                    raise
                except Exception as e:
                    logger.error("Agent-core disk retention sweep failed: %s", e, exc_info=True)

                now = time.monotonic()
                if now >= next_install_sweep and not getattr(self, "_shutdown_requested", False):
                    if next_install_sweep == 0.0:  # First idle pass only; retry failures on the next start.
                        try:
                            await asyncio.to_thread(_remove_retired_memory_runtime, cancel)
                        except Exception as exc:
                            logger.warning("Deferred retired Memory runtime cleanup (%s)", type(exc).__name__)
                    next_install_sweep = now + _INSTALL_GENERATION_SWEEP_SECONDS
                    try:
                        from vibe.install_generations import collect_install_generations

                        await asyncio.to_thread(collect_install_generations, cancel_event=cancel)
                    except Exception:
                        logger.warning("Install generation sweep deferred", exc_info=True)
        except asyncio.CancelledError:
            logger.info("Idle cleanup loop stopped.")
            raise
        finally:
            # Cancelling the asyncio task alone doesn't stop a running thread.
            cancel.set()

    def cleanup_sync(self):
        """Best-effort synchronous cleanup without cross-loop awaits"""
        if (cancel := getattr(self, "_install_sweep_cancel", None)) is not None:
            cancel.set()
        if (cancel := getattr(self, "_bot_session_cancel", None)) is not None:
            cancel.set()  # Never join optional Bot maintenance, even when its reader is stalled.
        self._cleanup_owns_loop = True
        # Snapshot whether the loop was already running externally before any
        # run_until_complete() call transiently sets loop.is_running() to True.
        initial_loop = getattr(self, "_loop", None)
        loop_was_running = bool(initial_loop and not initial_loop.is_closed() and initial_loop.is_running())
        cleanup_started_at = time.monotonic()
        logger.info("Shutdown phase=controller_cleanup_sync start")

        def _run_loop_coroutines(
            factories: list[tuple[str, Callable[[], Any], float | None]],
        ) -> dict[str, bool]:
            results: dict[str, bool] = {}
            if not factories:
                return results
            loop = getattr(self, "_loop", None)
            if not loop or loop.is_closed():
                for label, _factory, _timeout in factories:
                    results[label] = False
                return results
            running = loop.is_running()

            async def _guarded(label: str, factory: Callable[[], Any], timeout: float | None) -> tuple[str, bool]:
                try:
                    coro = factory()
                    if running and timeout is not None:
                        await asyncio.wait_for(coro, timeout=timeout)
                    else:
                        await coro
                    return label, True
                except (Exception, asyncio.CancelledError) as e:
                    logger.debug(f"{label} cleanup skipped: {e}")
                    return label, False

            async def _gather_all() -> list[tuple[str, bool]]:
                return list(
                    await asyncio.gather(
                        *(_guarded(label, factory, timeout) for label, factory, timeout in factories)
                    )
                )

            try:
                if running:
                    timeouts = [timeout for _label, _factory, timeout in factories]
                    outer_timeout = (
                        max(timeouts) + 1.0 if all(timeout is not None for timeout in timeouts) else None
                    )
                    future = asyncio.run_coroutine_threadsafe(_gather_all(), loop)
                    try:
                        pairs = future.result(timeout=outer_timeout)
                    except Exception:
                        future.cancel()
                        raise
                else:
                    pairs = loop.run_until_complete(_gather_all())
                for label, ok in pairs:
                    results[label] = ok
            except (Exception, asyncio.CancelledError) as e:
                for label, _factory, _timeout in factories:
                    if label not in results:
                        logger.debug(f"{label} cleanup skipped: {e}")
                        results[label] = False
            return results

        bg_threads: list[threading.Thread] = []

        def _start_bg(name: str, target: Callable[[], None]) -> None:
            def timed_teardown() -> None:
                started = time.monotonic()
                try:
                    target()
                finally:
                    logger.info("Shutdown phase=%s duration_ms=%d", name, round((time.monotonic() - started) * 1000))

            thread = threading.Thread(target=timed_teardown, name=name, daemon=True)
            thread.start()
            bg_threads.append(thread)

        mcp_runtime = getattr(self, "mcp_runtime", None)
        if mcp_runtime is not None:
            mcp_runtime.stop()

        def _stop_im_client_and_thread() -> None:
            # Attempt to call stop if it's a plain function; skip if coroutine to avoid cross-loop awaits
            try:
                stop_attr = getattr(self.im_client, "stop", None)
                if callable(stop_attr):
                    import inspect

                    if not inspect.iscoroutinefunction(stop_attr):
                        stop_attr()
            except Exception as e:
                logger.warning("Failed to stop IM client: %s", e)

            # Best-effort async shutdown for IM clients
            try:
                shutdown_attr = getattr(self.im_client, "shutdown", None)
                if callable(shutdown_attr):
                    import inspect

                    if inspect.iscoroutinefunction(shutdown_attr):
                        loop = getattr(self, "_loop", None)
                        if loop_was_running and loop and not loop.is_closed() and loop.is_running():
                            try:
                                future = asyncio.run_coroutine_threadsafe(shutdown_attr(), loop)
                                future.result(timeout=5)
                            except Exception:
                                pass
                    else:
                        shutdown_attr()
            except Exception as e:
                logger.warning("Failed to shutdown IM client: %s", e)

            im_thread = getattr(self, "_im_thread", None)
            if im_thread and im_thread.is_alive():
                im_thread.join(timeout=5)
            self._im_thread = None

        post_drain_started = False

        def _start_post_drain_sync_teardowns() -> None:
            nonlocal post_drain_started
            if post_drain_started:
                return
            post_drain_started = True
            show_git_checkpoint_service = getattr(self, "show_git_checkpoint_service", None)
            if show_git_checkpoint_service is not None:
                def _stop_show_git() -> None:
                    try:
                        show_git_checkpoint_service.stop()
                    except Exception as e:
                        logger.debug(f"Show Git checkpoint cleanup skipped: {e}")

                _start_bg("cleanup-show-git", _stop_show_git)
            if getattr(self, "im_client", None) is not None or getattr(self, "_im_thread", None) is not None:
                _start_bg("cleanup-im-client", _stop_im_client_and_thread)

        # When _shutdown_on_loop already drained runtime work (the normal
        # controller.run() shutdown path), IM disconnect and Show Git drain can
        # overlap immediately with the remaining loop cleanups.
        runtime_work_task = getattr(self, "_runtime_work_shutdown_task", None)
        if runtime_work_task is not None and runtime_work_task.done():
            _start_post_drain_sync_teardowns()

        # Stop update checker (sync signal; wait_stopped runs concurrently in phase 1)
        update_task = None
        try:
            update_task = self.update_checker.stop()
        except Exception as e:
            logger.debug(f"Update checker cleanup skipped: {e}")

        async def _cancel_cleanup_task() -> None:
            if self.cleanup_task and not self.cleanup_task.done():
                self.cleanup_task.cancel()
                try:
                    await self.cleanup_task
                except asyncio.CancelledError:
                    pass
            self.cleanup_task = None

        async def _cancel_vibey_model_supply_task() -> None:
            task = getattr(self, "vibey_model_supply_task", None)
            if task is not None and not task.done():
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass
            self.vibey_model_supply_task = None

        async def _cancel_mcp_discovery_task() -> None:
            task = getattr(self, "mcp_discovery_task", None)
            if task is not None and not task.done():
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass
            self.mcp_discovery_task = None

        if monitor := getattr(self, 'folder_monitor', None):
            monitor.task.cancel()

        async def _cancel_web_ui_watchdog_task() -> None:
            task = self.web_ui_watchdog_task
            if task and not task.done():
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass
            self.web_ui_watchdog_task = None

        async def _cancel_macos_desktop_wake_task() -> None:
            task = self.macos_desktop_wake_task
            if task and not task.done():
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass
            self.macos_desktop_wake_task = None

        async def _cancel_trace_retention_task() -> None:
            cancel_event = getattr(self, "_trace_retention_cancel_event", None)
            if cancel_event is not None:
                cancel_event.set()
            if self.trace_retention_task and not self.trace_retention_task.done():
                self.trace_retention_task.cancel()
                try:
                    await self.trace_retention_task
                except asyncio.CancelledError:
                    pass
            self.trace_retention_task = None
            # The loop normally joins this future in its finally block.  Keep
            # the fallback here for partial startup/shutdown states where the
            # task was never fully scheduled.
            await self._join_trace_retention_future()
            executor = getattr(self, "_trace_retention_executor", None)
            if executor is not None:
                executor.shutdown(wait=True)
                self._trace_retention_executor = None
            self._trace_retention_cancel_event = None
            self._trace_retention_future = None

        async def _cancel_internal_server_task() -> None:
            task = getattr(self, "_internal_server_task", None)
            if task is not None and not task.done():
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass
            self._internal_server_task = None

        async def _close_computer_use_server() -> None:
            js_kernels = getattr(self, "computer_js_kernels", None)
            self.computer_js_kernels = None
            if js_kernels is not None:
                js_kernels.close_all()
            self.computer_script_interactions = None
            script_sessions = getattr(self, "computer_script_sessions", None)
            self.computer_script_sessions = None
            if script_sessions is not None:
                script_sessions.close_all()
            server = getattr(self, "computer_use_server", None)
            self.computer_use_server = None
            if server is not None:
                await server.close()

        # Phase 1: independent background tasks, internal server, computer use,
        # runtime work stack drain, and watchers run concurrently on the loop.
        phase1_coroutines: list[tuple[str, Callable[[], Any], float | None]] = [
            # Without this the task is never settled, so the done callback that
            # records "stopped" never runs and internal-server.json keeps saying
            # "ready" after the service exits.
            ("Internal dispatch server", _cancel_internal_server_task, 5),
            ("Computer Use server", _close_computer_use_server, 5),
            ("Idle cleanup task", _cancel_cleanup_task, 5),
            ("Vibey model supply seed", _cancel_vibey_model_supply_task, 5),
            ("MCP Hub discovery", _cancel_mcp_discovery_task, 5),
            ("Web UI watchdog task", _cancel_web_ui_watchdog_task, 5),
            ("macOS desktop wake watchdog task", _cancel_macos_desktop_wake_task, 5),
            # Retention cancellation is cooperative at a delete-batch boundary;
            # wait for that bounded join instead of abandoning the worker after
            # the generic five-second cleanup timeout.
            ("Agent trace retention task", _cancel_trace_retention_task, None),
            ("Runtime work stack", self._join_runtime_work_stack_shutdown, 5),
        ]
        if update_task and not update_task.done() and self._loop and not self._loop.is_running():
            phase1_coroutines.append(
                ("Update checker", lambda: self.update_checker.wait_stopped(update_task), 5)
            )
        live_activity_service = getattr(self, "live_activity_service", None)
        if live_activity_service is not None:
            phase1_coroutines.append(("Live Activity publisher", live_activity_service.close, None))
        # Vibey's recovery retries end with the service; the next start recovers again.
        vibey_recovery = getattr(self, "vibey_recovery", None)
        if vibey_recovery is not None:
            phase1_coroutines.append(("Vibey recovery", vibey_recovery.stop, 5))

        _run_loop_coroutines(phase1_coroutines)

        cli_stores = getattr(self, "cli_control_stores", None)
        if cli_stores is not None:
            try:
                cli_stores.close()
            except Exception as e:
                logger.debug(f"CLI control stores cleanup skipped: {e}")

        try:
            from core import internal_server as _internal_server

            _internal_server.note_stopped()
        except Exception as e:
            logger.debug(f"Internal dispatch server status write skipped: {e}")

        # Now that runtime work has definitely joined, start IM / Show Git
        # teardown if they were not already started above.
        _start_post_drain_sync_teardowns()

        # Phase 2: stop runtime command watcher and close Model Hub turn gateway
        # once runtime work has settled.
        # Reconciliation, capture cancellation, accepted destructive work, and
        # runtime close share one deadline so no stage can block service exit or
        # starve the stages behind it.
        phase2_coroutines: list[tuple[str, Callable[[], Any], float | None]] = [
            ("Runtime command watcher", self.runtime_command_watcher.stop, 5),
        ]
        model_hub_turn_gateway = getattr(self, "model_hub_turn_gateway", None)
        if model_hub_turn_gateway is not None:
            phase2_coroutines.append(("Model Hub turn gateway", model_hub_turn_gateway.close, 5))
        _run_loop_coroutines(phase2_coroutines)

        # Turns settled up to here queued their mode stamps on the stamp writer.
        # Wait at most 2 s, then abandon what is left; the writer is a daemon
        # thread, so even a stamp blocked on a locked database cannot hold exit.
        def _drain_mode_stamps() -> None:
            try:
                from modules.agents.model_hub import drain_turn_mode_stamps

                drain_turn_mode_stamps(timeout=2.0)
            except Exception as e:
                logger.debug(f"Turn mode stamp drain skipped: {e}")

        _start_bg("cleanup-turn-mode-stamps", _drain_mode_stamps)

        # Phase 3: shut down backend runtimes concurrently.
        from core import configured_backend_runtime as configured

        phase3_coroutines: list[tuple[str, Callable[[], Any], float | None]] = []
        try:
            codex_agent = self.agent_service.agents.get("codex")
            if codex_agent and hasattr(codex_agent, "shutdown_runtime"):
                phase3_coroutines.append(("Codex runtime", codex_agent.shutdown_runtime, 5))
        except Exception as e:
            logger.debug(f"Codex runtime cleanup skipped: {e}")
        try:
            antigravity_agent = self.agent_service.agents.get("antigravity")
            if antigravity_agent and hasattr(antigravity_agent, "shutdown_runtime"):
                phase3_coroutines.append(("Antigravity runtime", antigravity_agent.shutdown_runtime, 5))
        except Exception as e:
            logger.debug(f"Antigravity runtime cleanup skipped: {e}")
        phase3_coroutines.append(
            (
                "Configured ACP runtimes",
                lambda: configured.shutdown_all(self),
                configured.CONTROLLER_SHUTDOWN_SECONDS,
            )
        )
        phase3_results = _run_loop_coroutines(phase3_coroutines)
        if not phase3_results.get("Configured ACP runtimes", False):
            logger.error("Configured ACP shutdown unconfirmed; service lock is not safe to release")
            self._shutdown_tainted = True

        # Phase 4: retry any pending disabled-backend teardowns.
        try:
            # A disabled backend whose stop failed has no other owner: its
            # agent is out of routing and the idle sweep that retries it is
            # already cancelled, so shutdown makes the last attempt.
            _run_loop_coroutines([("Pending backend teardowns", self.agent_service.retry_pending, 5)])
        except Exception as e:
            logger.debug(f"Pending backend teardowns skipped: {e}")

        # Cancel receiver tasks without awaiting (they may belong to other loops)
        try:
            for session_id, task in list(self.receiver_tasks.items()):
                if not task.done():
                    task.cancel()
                # Remove from registry regardless
                del self.receiver_tasks[session_id]
        except Exception as e:
            logger.debug(f"Receiver tasks cleanup skipped due to: {e}")

        # Do not attempt to await SessionHandler cleanup here to avoid cross-loop issues.
        # Active connections will be closed by process exit; mappings are persisted separately.

        # An explicit Avibe stop/restart must not leave any OpenCode generation
        # of this controller behind; another desktop Runtime's are not ours.
        # Active turns have already reached shutdown cleanup.
        try:
            from modules.agents.opencode.server import stop_owned_generations_sync

            stop_owned_generations_sync()
        except Exception as e:
            logger.warning("OpenCode server cleanup failed: %s", e)

        # Wait for all concurrent background teardowns (IM disconnect, MCP,
        # Show Git drain, mode stamp drain) before reporting cleanup complete
        # and allowing the caller to mark the service lock safe to release.
        for thread in bg_threads:
            thread.join()

        loop_writers.log_summary(final=True)
        logger.info(
            "Shutdown phase=controller_cleanup_sync duration_ms=%d",
            round((time.monotonic() - cleanup_started_at) * 1000),
        )
        logger.info("Controller cleanup (sync) complete")

    def _model_hub_snapshot_refresh_completed(self) -> None:
        """Move a worker completion onto the controller's event loop."""

        if getattr(self, "_shutdown_requested", False) or getattr(
            self,
            "_model_hub_snapshot_reconcile_stopping",
            False,
        ):
            return
        pending = getattr(self, "_model_hub_snapshot_refresh_pending", None)
        if pending is None:
            return
        pending.set()
        loop = getattr(self, "_loop", None)
        if loop is None or loop.is_closed() or not loop.is_running():
            return
        loop.call_soon_threadsafe(self._schedule_model_hub_snapshot_reconcile)

    def _schedule_model_hub_snapshot_reconcile(self) -> None:
        if getattr(self, "_shutdown_requested", False) or getattr(
            self,
            "_model_hub_snapshot_reconcile_stopping",
            False,
        ):
            return
        pending = getattr(self, "_model_hub_snapshot_refresh_pending", None)
        service = getattr(self, "model_hub_service", None)
        if pending is None or not pending.is_set() or service is None:
            return
        task = getattr(self, "_model_hub_snapshot_reconcile_task", None)
        if task is not None and not task.done():
            return
        pending.clear()

        async def reconcile() -> None:
            try:
                try:
                    await service.reconcile_builtin_models()
                except Exception:
                    logger.warning(
                        "Model Hub built-in reconciliation failed after snapshot refresh",
                        exc_info=True,
                    )
                try:
                    await service.backfill_models_dev_limits()
                except Exception:
                    logger.warning(
                        "Model Hub models.dev limit backfill failed after snapshot refresh",
                        exc_info=True,
                    )
                try:
                    await service.backfill_subscription_models()
                except Exception:
                    logger.warning(
                        "Model Hub subscription model backfill failed after snapshot refresh",
                        exc_info=True,
                    )
                try:
                    await self._start_vibey_without_a_model()
                except Exception:
                    logger.warning(
                        "Vibey's starting model failed after snapshot refresh",
                        exc_info=True,
                    )
            finally:
                self._model_hub_snapshot_reconcile_task = None
                if (
                    pending.is_set()
                    and not getattr(self, "_shutdown_requested", False)
                    and not getattr(
                        self,
                        "_model_hub_snapshot_reconcile_stopping",
                        False,
                    )
                ):
                    self._schedule_model_hub_snapshot_reconcile()

        loop = getattr(self, "_loop", None)
        if loop is None:
            loop = asyncio.get_running_loop()
        self._model_hub_snapshot_reconcile_task = loop.create_task(
            reconcile(),
            name="model-hub-snapshot-refresh-reconcile",
        )

    async def _model_hub_snapshot_reconcile_loop(self) -> None:
        """Re-read cross-process snapshot inputs on the controller cadence."""

        try:
            while True:
                interval = max(
                    0.01,
                    float(
                        getattr(
                            self,
                            "_model_hub_snapshot_reconcile_interval_seconds",
                            _MODEL_HUB_SNAPSHOT_RECONCILE_INTERVAL_SECONDS,
                        )
                    ),
                )
                await asyncio.sleep(interval)
                if getattr(self, "_shutdown_requested", False) or getattr(
                    self,
                    "_model_hub_snapshot_reconcile_stopping",
                    False,
                ):
                    return
                pending = getattr(
                    self,
                    "_model_hub_snapshot_refresh_pending",
                    None,
                )
                if pending is None:
                    return
                pending.set()
                self._schedule_model_hub_snapshot_reconcile()
        finally:
            if getattr(
                self,
                "_model_hub_snapshot_reconcile_loop_task",
                None,
            ) is asyncio.current_task():
                self._model_hub_snapshot_reconcile_loop_task = None

    def _start_model_hub_snapshot_reconcile_loop(self) -> None:
        if (
            getattr(self, "model_hub_service", None) is None
            or getattr(self, "_shutdown_requested", False)
            or getattr(self, "_model_hub_snapshot_reconcile_stopping", False)
        ):
            return
        task = getattr(self, "_model_hub_snapshot_reconcile_loop_task", None)
        if task is not None and not task.done():
            return
        self._model_hub_snapshot_reconcile_loop_task = asyncio.create_task(
            self._model_hub_snapshot_reconcile_loop(),
            name="model-hub-snapshot-reconcile-loop",
        )

    async def _stop_model_hub_snapshot_reconciliation(self) -> None:
        """Quiesce snapshot tasks before the Model Hub service is stopped."""

        self._model_hub_snapshot_reconcile_stopping = True
        pending = getattr(self, "_model_hub_snapshot_refresh_pending", None)
        if pending is not None:
            pending.clear()

        loop_task = getattr(
            self,
            "_model_hub_snapshot_reconcile_loop_task",
            None,
        )
        if loop_task is not None and not loop_task.done():
            loop_task.cancel()
            await asyncio.gather(loop_task, return_exceptions=True)
        self._model_hub_snapshot_reconcile_loop_task = None

        reconcile_task = getattr(
            self,
            "_model_hub_snapshot_reconcile_task",
            None,
        )
        if reconcile_task is not None and not reconcile_task.done():
            await asyncio.gather(reconcile_task, return_exceptions=True)
        self._model_hub_snapshot_reconcile_task = None
        if pending is not None:
            pending.clear()

    def _init_model_hub(self) -> None:
        """Own the CPA dependency and the default-on Model Hub aggregate."""

        from config.v2_config import V2Config, is_model_hub_enabled
        from core import restart_resume
        from vibe.model_hub_runtime import get_model_hub_engine_adapter

        self.model_hub_service = None
        self.model_hub_turn_gateway = None
        self.model_hub_runtime = None
        self.model_hub_engine_adapter = get_model_hub_engine_adapter()
        cut_off = getattr(self.model_hub_engine_adapter, "engine_start_was_cut_off", None)
        restart_resume.engine_took_avibe_down = callable(cut_off) and cut_off() is True
        self._model_hub_snapshot_refresh_pending = threading.Event()
        self._model_hub_snapshot_reconcile_task = None
        self._model_hub_snapshot_reconcile_loop_task = None
        self._model_hub_snapshot_reconcile_stopping = False
        if not is_model_hub_enabled():
            return

        # The controller is the single Model Hub aggregate and engine owner.
        # The UI process reaches this instance through the internal Unix socket.
        from core.handlers.model_hub import create_default_service
        from core.handlers.model_hub.turn_gateway import ModelHubTurnGateway
        from modules.agents.model_hub import ModelHubRuntimeRouter
        from vibe.api import resolve_cli_paths
        from vibe.backend_model_catalog import set_remote_catalog_refresh_completed
        from vibe.models_dev_catalog import set_models_dev_copy_arrived

        def default_vibe_agent_model(backend: str) -> Optional[str]:
            agent = self.vibe_agent_store.get_default_agent(for_projection=True)
            if agent is None or agent.backend != backend:
                return None
            return agent.model

        def default_vibe_agent_name(backend: str) -> Optional[str]:
            agent = self.vibe_agent_store.get_default_agent(for_projection=True)
            if agent is None or agent.backend != backend or not str(agent.model or "").strip():
                return None
            return agent.name

        def named_vibe_agents(backend: str) -> list[tuple[str, Optional[str]]]:
            return [
                (agent.name, agent.model)
                for agent in self.vibe_agent_store.list_agents(include_disabled=False)
                if agent.backend == backend
            ]

        cli_presence: dict[str, bool] = {}
        cli_presence_lock = threading.Lock()
        cli_presence_generation: dict[str, int] = {}
        next_cli_presence_generation = 0

        def cli_present(backend: str) -> bool:
            # Payload assembly runs on the controller loop. Read only the last
            # complete worker-produced snapshot here.
            return cli_presence.get(backend, False)

        def backend_enabled(backend: str) -> bool:
            # The applied runtime config: Claude keeps a config with its
            # enabled flag, Codex and OpenCode have none while switched off.
            # In memory, so payload assembly on the loop reads no file.
            runtime_config = getattr(self.config, backend, None)
            return runtime_config is not None and getattr(runtime_config, "enabled", True) is not False

        def refresh_cli_presence(
            include_npm_global: bool,
            backends: tuple[str, ...] | None = None,
        ) -> None:
            nonlocal cli_presence, next_cli_presence_generation
            selected_backends = backends or tuple(sorted(MODEL_HUB_NATIVE_BACKENDS))
            with cli_presence_lock:
                next_cli_presence_generation += 1
                generation = next_cli_presence_generation
                for backend in selected_backends:
                    cli_presence_generation[backend] = generation
            try:
                v2_config = V2Config.load()
            except FileNotFoundError:
                v2_config = None
            except Exception:
                logger.warning("Model Hub CLI config probe failed", exc_info=True)
                v2_config = None
            configured_paths: dict[str, str] = {}
            for backend in selected_backends:
                backend_config = getattr(getattr(v2_config, "agents", None), backend, None)
                configured_paths[backend] = str(
                    getattr(backend_config, "cli_path", None)
                    or default_cli_for_backend(backend)
                    or backend
                )
            try:
                resolved_paths = resolve_cli_paths(
                    list(configured_paths.values()),
                    include_npm_global=include_npm_global,
                )
            except Exception:
                logger.warning("Model Hub CLI presence probe failed", exc_info=True)
                return
            refreshed = {
                backend: resolved_paths.get(configured_path) is not None
                for backend, configured_path in configured_paths.items()
            }
            with cli_presence_lock:
                cli_presence = {
                    **cli_presence,
                    **{
                        backend: present
                        for backend, present in refreshed.items()
                        if cli_presence_generation.get(backend) == generation
                    },
                }

        # Seed only filesystem and PATH facts before the internal RPC surface
        # exists. The page publishes npm-only installs through an explicit
        # post-paint refresh, so controller readiness never waits on npm.
        refresh_cli_presence(False, None)

        async def repair_model_selections(addresses: frozenset[str]) -> int:
            # A Vibe Agent's model, a channel's routing override, and a
            # session's pin are each a copy of an id the Model Hub menu once
            # offered. The hub proves which addresses are addresses; this
            # process owns the rows that copied them.
            from storage.model_selection_addresses import (
                remove_credential_addresses_from_selections,
            )

            return await asyncio.to_thread(
                remove_credential_addresses_from_selections, addresses
            )

        async def rename_selections(renames: Mapping[str, str]) -> int:
            from storage.model_selection_addresses import rename_model_selections

            return await asyncio.to_thread(rename_model_selections, renames)

        self.model_hub_service = create_default_service(
            adapter=self.model_hub_engine_adapter,
            requested_model_override=default_vibe_agent_model,
            selected_agent_override=default_vibe_agent_name,
            named_agents_override=named_vibe_agents,
            builtin_agent_models_override=self._builtin_agent_models,
            cli_present_override=cli_present,
            backend_enabled_override=backend_enabled,
            cli_presence_refresh=refresh_cli_presence,
            backend_catalog_changed=self._model_hub_catalog_changed,
            repair_model_selections=repair_model_selections,
            rename_model_selections=rename_selections,
        )

        async def ask_source_cli(backend: str, source_id: str) -> dict[str, tuple[str, ...] | None]:
            from core.native_inventory_refresh import ask_source_cli as ask

            return await ask(self, backend, source_id)

        self.model_hub_service.ask_source_cli = ask_source_cli
        set_remote_catalog_refresh_completed(
            self._model_hub_snapshot_refresh_completed
        )
        # A models.dev copy is another snapshot input: rows written before one
        # was cached take their limits from it (backfill_models_dev_limits).
        set_models_dev_copy_arrived(self._model_hub_snapshot_refresh_completed)

        async def reconcile_startup() -> None:
            # One temporary loop, still three ordered, independently fallible
            # operations. Each reads the state left by the preceding repair.
            try:
                await self.model_hub_service.repair_google_model_prefixes()
            except Exception:
                logger.warning("Model Hub could not repair Google model ids during startup", exc_info=True)
            try:
                await self.model_hub_service.reconcile_builtin_models(notify=False)
            except Exception:
                logger.warning("Model Hub built-in reconciliation failed during startup", exc_info=True)
            try:
                await self.model_hub_service.reconcile_source_reasoning_tiers()
            except Exception:
                logger.warning("Model Hub could not derive saved Source tiers again during startup", exc_info=True)

        try:
            asyncio.run(reconcile_startup())
        except Exception:
            # As with the individual repairs, failure to start or close the
            # temporary loop must not prevent backend registration.
            logger.warning("Model Hub startup reconciliation loop failed", exc_info=True)
        self.model_hub_turn_gateway = ModelHubTurnGateway(
            self.model_hub_service,
            language_provider=lambda: self.config.language,
        )
        from core.model_hub_progress import publish_recovery_changed

        self.model_hub_turn_gateway.person_began_turn = lambda turn_id: self.session_turns.person_began_turn(turn_id)
        self.model_hub_turn_gateway.correlation.on_recovery_changed = (
            lambda turn_id: publish_recovery_changed(self, turn_id)
        )
        self.model_hub_runtime = ModelHubRuntimeRouter(
            service=self.model_hub_service,
            turn_gateway=self.model_hub_turn_gateway,
        )
