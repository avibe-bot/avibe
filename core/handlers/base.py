"""Shared handler foundation for controller-owned handlers."""

import asyncio
import contextvars
import json
import logging
from dataclasses import dataclass
from functools import wraps

from core.message_context import bound_bot_handle

from modules.im import MessageContext
from vibe.i18n import t as i18n_t

logger = logging.getLogger(__name__)
_DETACHED_STOP_TASKS: set[asyncio.Task] = set()
_ROOM_STOP_STATE: contextvars.ContextVar["_RoomStopState | None"] = contextvars.ContextVar("room_stop_state", default=None)


@dataclass
class _RoomStopState:
    backend: str | None = None
    closed: bool = False


def _finish_detached_stop_task(task: asyncio.Task) -> None:
    _DETACHED_STOP_TASKS.discard(task)
    try:
        task.result()
    except asyncio.CancelledError:
        return
    except Exception:
        logger.warning("Detached room Stop finished with error", exc_info=True)


def agent_room_command(handler):
    """Stop Agent commands before any room Session or directory side effect."""
    @wraps(handler)
    async def guarded(self, context, *args, **kwargs):
        if await self._skip_bot_room(context):
            return None
        return await handler(self, context, *args, **kwargs)

    return guarded


def stop_failed_suggests_new(backend: object) -> bool:
    """Return True only when the stopped work's backend is known and /new can clear it."""
    name = backend.strip().lower() if isinstance(backend, str) else ""
    return bool(name) and name != "codex"


class BaseHandler:
    """Provide shared controller references and common helper methods."""

    def __init__(self, controller):
        self.controller = controller
        self.config = controller.config
        self.im_client = controller.im_client
        self.settings_manager = controller.settings_manager
        self.sessions = (
            getattr(controller, "sessions", None)
            or getattr(controller.settings_manager, "sessions", None)
            or controller.settings_manager
        )
        self.formatter = getattr(controller.im_client, "formatter", None)

    async def _skip_bot_room(self, context: MessageContext) -> str | None:
        """Return the captured partner for commands that replace the Agent action."""
        handle = await asyncio.to_thread(bound_bot_handle, context, self._get_settings_manager(context))
        if handle:
            logger.info("Skipping Agent command for Bot-bound IM scope on %s", context.platform)
        return handle

    def _room_stop_timeout(self) -> float:
        limit = getattr(getattr(self.controller, "session_turns", None), "END_ANSWER_SECONDS", None)
        if isinstance(limit, (int, float)):
            return float(limit)
        from core.session_turns import SessionTurnManager

        return float(SessionTurnManager.END_ANSWER_SECONDS)

    def _note_stop_backend(self, backend: object) -> None:
        if (state := _ROOM_STOP_STATE.get()) is not None and not state.backend and isinstance(backend, str) and backend.strip():
            state.backend = backend

    async def _say_stop(self, context: MessageContext, text: str) -> None:
        state = _ROOM_STOP_STATE.get()
        if state is not None:
            if state.closed:
                return
            state.closed = True
        try:
            await self._get_im_client(context).send_message(context, text)
        except Exception:
            if state is not None:
                state.closed = False
            raise

    async def _say_stop_failed(self, context: MessageContext, backend: object = None) -> None:
        await self._say_stop(context, self._t("error.stopFailed" if stop_failed_suggests_new(backend) else "error.stopFailedShort"))

    async def _say_stop_came_late(
        self, context: MessageContext, *, successor_running: bool, idle_context: MessageContext | None = None,
        idle_key: str = "command.stop.noActiveSession",
    ) -> None:
        """The pressed Turn had ended by itself before the Stop's signal, so this Stop stopped nothing."""
        if (context.platform_specific or {}).get("suppress_stop_no_active_notice"):
            return
        try:
            if successor_running:
                # The next Turn works and is unbroken: no advice to start a new conversation, on any backend.
                await self._say_stop(context, self._t("error.stopFailedShort"))
            else:
                await self._say_stop(idle_context or context, f"ℹ️ {self._t(idle_key)}")
        except Exception:
            logger.warning("Failed to send room notice for a Stop after its Turn ended", exc_info=True)

    def _room_stop_closed(self) -> bool:
        state = _ROOM_STOP_STATE.get()
        return bool(state and state.closed)

    async def _run_bounded_room_stop(self, context: MessageContext, coro, *, timeout_result: bool = False) -> bool:
        target = (context.platform_specific or {}).get("agent_session_target")
        state = _RoomStopState(backend=str(target["agent_backend"]) if isinstance(target, dict) and target.get("agent_backend") else None)
        ctx = contextvars.copy_context()
        ctx.run(_ROOM_STOP_STATE.set, state)
        task = ctx.run(asyncio.create_task, coro)
        _DETACHED_STOP_TASKS.add(task)
        task.add_done_callback(_finish_detached_stop_task)
        try:
            done, _ = await asyncio.wait({task}, timeout=self._room_stop_timeout())
        except asyncio.CancelledError:
            state.closed = True
            raise
        if done:
            return bool(task.result())
        logger.warning("Room Stop answer timed out (backend=%s)", state.backend)
        if not state.closed:
            state.closed = True
            try:
                await self._get_im_client(context).send_message(
                    context, self._t("error.stopFailed" if stop_failed_suggests_new(state.backend) else "error.stopFailedShort")
                )
            except Exception:
                logger.warning("Failed to send room Stop timeout notice", exc_info=True)
        return timeout_result

    def _get_settings_key(self, context: MessageContext) -> str:
        return self.controller._get_settings_key(context)

    def _get_session_key(self, context: MessageContext) -> str:
        return self.controller._get_session_key(context)

    def _get_im_client(self, context: MessageContext):
        getter = getattr(self.controller, "get_im_client_for_context", None)
        if callable(getter):
            try:
                return getter(context)
            except AttributeError:
                pass
        return self.im_client

    def _get_settings_manager(self, context: MessageContext):
        getter = getattr(self.controller, "get_settings_manager_for_context", None)
        if callable(getter):
            try:
                return getter(context)
            except AttributeError:
                pass
        return self.settings_manager

    def _get_formatter(self, context: MessageContext):
        return getattr(self._get_im_client(context), "formatter", self.formatter)

    def _escape_im_text(self, context: MessageContext, text: str) -> str:
        formatter = self._get_formatter(context)
        escape = getattr(formatter, "escape_special_chars", None)
        return escape(text) if callable(escape) else text

    def _get_lang(self) -> str:
        if hasattr(self.controller, "_get_lang"):
            return self.controller._get_lang()
        return getattr(self.config, "language", "en")

    def _t(self, key: str, **kwargs) -> str:
        return i18n_t(key, self._get_lang(), **kwargs)

    async def _get_agent_display_name(self, context: MessageContext, *, fallback=None) -> str:
        # Both route resolution and the name lookup may read SQLite.
        return await asyncio.to_thread(self._im_agent_label, context, fallback)

    def _im_agent_label(self, context, fallback):
        from core.vibe_agents import AgentUnavailableError
        from modules.agents import get_agent_display_name
        from storage import assistant_history, configured_assistants
        from storage.db import get_cached_sqlite_engine

        spec = context.platform_specific or {}
        target = spec.get("agent_run_target") or spec.get("agent_session_target") or {}
        selector = spec.get("vibe_agent_id") or target.get("agent_id")
        resolver = getattr(self.controller, "resolve_vibe_agent_for_context", None)
        candidate = None
        try:
            # A backend-only target takes precedence over the default Agent. Do not
            # mislabel it with a different Agent just because both share a backend.
            if callable(resolver) and (selector or target.get("agent_name") or not target.get("agent_backend")):
                overrides = {"override_agent_id": selector} if selector else {}
                candidate = resolver(context, required=False, **overrides)
            backend = candidate.backend if candidate and isinstance(candidate.backend, str) else (
                self.controller.resolve_agent_for_context(context)
            )
        except AgentUnavailableError as exc:
            if not configured_assistants.configured_id(exc.agent_name):
                raise
            backend = exc.agent_name
        backend = backend or getattr(self.controller.agent_service, "default_agent", None) or fallback
        if not configured_assistants.configured_id(backend):
            return get_agent_display_name(backend)
        if candidate and candidate.backend == backend and isinstance(candidate.name, str) and candidate.name != backend:
            return candidate.name
        with get_cached_sqlite_engine(read_only=True).connect() as conn:
            label = configured_assistants.display_names(conn, {backend}).get(backend)
        if label:
            return label
        # Only the actual binding at this IM scope and thread can supply history.
        finder = getattr(self.sessions, "find_session_for_anchor", None)
        if callable(finder):
            binding = finder(self._get_session_key(context), self._session_anchor_for_context(context))
            if binding and assistant_history.assistant_route(binding) == backend:
                try:
                    metadata = json.loads(binding.get("metadata_json") or "{}")
                except (ValueError, TypeError):
                    metadata = {}
                label = assistant_history.saved_label(metadata, binding["id"], backend)
        return label or self._t("common.removedAssistant")

    def _settings_error_text(self, error: Exception, *, fallback: str | None = None) -> str:
        """Describe a refused settings save the way the Web settings pages do."""
        code = getattr(error, "code", None)
        if code == "settings_conflict":
            return f"{self._t('error.settingsConflict.message')} {self._t('error.settingsConflict.hint')}"
        if code in {"agent_unavailable", "agent_is_bot"}:
            agent = getattr(error, "agent_name", "")
            key = "error.agentIsBot" if code == "agent_is_bot" else "error.scopeAgentUnavailable"
            return f"{self._t(f'{key}.message', agent=agent)} {self._t(f'{key}.hint')}"
        return fallback if fallback is not None else str(error)

    def _context_can_start_fresh_session_without_reset(self, context: MessageContext) -> bool:
        im_client = self._get_im_client(context)
        is_dm = bool((context.platform_specific or {}).get("is_dm", False))
        if is_dm:
            return bool(getattr(im_client, "should_use_thread_for_dm_session", lambda: False)())
        uses_threads = bool(getattr(im_client, "should_use_thread_for_reply", lambda: False)())
        uses_message_sessions = bool(
            getattr(im_client, "should_use_message_id_for_channel_session", lambda _context=None: True)(context)
        )
        return uses_threads and uses_message_sessions

    def _session_anchor_for_context(self, context: MessageContext, *, log_context: str = "session hint") -> str:
        session_handler = getattr(self.controller, "session_handler", None)
        getter = getattr(session_handler, "get_base_session_id", None)
        if callable(getter):
            try:
                return getter(context)
            except Exception:
                logger.debug("Failed to resolve session anchor for %s", log_context, exc_info=True)
        platform = context.platform or (context.platform_specific or {}).get("platform") or self.config.platform
        payload = context.platform_specific or {}
        base_id = (context.channel_id or context.user_id) if payload.get("is_dm", False) else context.channel_id
        return f"{platform}_{base_id or context.user_id}"

    def _current_flat_scope_session_row_for_hint(self, context: MessageContext, *, log_context: str = "session hint"):
        if self._context_can_start_fresh_session_without_reset(context):
            return None
        finder = getattr(self.sessions, "find_session_for_anchor", None)
        if not callable(finder):
            return None
        session_key = self._get_session_key(context)
        session_anchor = self._session_anchor_for_context(context, log_context=log_context)
        try:
            return finder(session_key, session_anchor)
        except Exception:
            logger.debug("Failed to inspect current session for %s", log_context, exc_info=True)
            return None

    def _flat_scope_needs_new_session_hint(self, context: MessageContext, *, log_context: str = "session hint") -> bool:
        return bool(self._current_flat_scope_session_row_for_hint(context, log_context=log_context))

    async def _dm_sender_name(self, context: MessageContext, platform: str) -> str:
        from core.dm_names import DMNames

        names = getattr(self.controller, "dm_names", None) or DMNames()
        return await names.lookup(self._get_im_client(context), platform, context.user_id, context.platform_specific)

    @staticmethod
    def _resolve_user_display_name(user_info: dict, fallback: str) -> str:
        return (
            user_info.get("display_name")
            or user_info.get("display_name_normalized")
            or user_info.get("real_name")
            or user_info.get("real_name_normalized")
            or user_info.get("name")
            or fallback
        )
