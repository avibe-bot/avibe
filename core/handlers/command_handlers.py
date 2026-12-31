"""Command handlers for bot commands like /start, /new, /cwd, etc."""

import asyncio
import logging
import os
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from typing import Any, Optional, TypeVar
from config.platform_registry import get_platform_descriptor
from core.bind_security import BindAttemptLimiter
from core.folder_health import FolderTimeout, folder_step, read_folder
from core.message_context import (
    build_thread_session_anchor,
    requires_typed_user_session_key,
    resolve_context_thread_id,
)
from core.processing_indicator import STOPPED_REACTION_EMOJI
from modules.agents.native_sessions.types import NativeResumeSession
from modules.agents.base import AgentRequest
from modules.im import MessageContext, InlineKeyboard, InlineButton

from .base import BaseHandler, _ROOM_STOP_STATE, agent_room_command

logger = logging.getLogger(__name__)
_STOP_REACTION_SECONDS = 5.0


def _prepare_cwd(path: str) -> bool:
    if not os.path.exists(path):
        # An abandoned probe cannot start a mkdir. An already-started mkdir
        # can finish late, but only the awaiting handler can switch the scope.
        folder_step(publish=True)
        os.makedirs(path, exist_ok=True)
        logger.info("Created directory: %s", path)
    return os.path.isdir(path)


_NewSessionResult = TypeVar("_NewSessionResult")


def _is_slack_slash_command(context: MessageContext) -> bool:
    payload = context.platform_specific or {}
    return bool(context.platform == "slack" and context.message_id and context.message_id == payload.get("trigger_id"))


@dataclass
class _PartnerStop:
    sid: str
    outcome: str = "not_confirmed"


class CommandHandlers(BaseHandler):
    """Handles all bot command operations"""

    def __init__(self, controller):
        """Initialize with reference to main controller"""
        super().__init__(controller)
        self.session_manager = controller.session_manager
        self._resume_snapshots: dict[str, dict[str, Any]] = {}
        self._resume_snapshot_ttl_seconds = 600.0
        self._wechat_resume_page_size = 5
        self._bind_attempt_limiter = BindAttemptLimiter()

    def _command_error_reason(self) -> str:
        """Keep unexpected exception details in the log, not the room."""
        return self._t("doctor.value.unknownError")

    def _get_channel_context(self, context: MessageContext) -> MessageContext:
        """Get context for channel messages (no thread)"""
        # Send command responses directly to channel, not in thread/topic
        platform = context.platform or (context.platform_specific or {}).get("platform") or self.config.platform
        if get_platform_descriptor(platform).capabilities.supports_threads:
            return MessageContext(
                user_id=context.user_id,
                channel_id=context.channel_id,
                platform=context.platform,
                thread_id=None,  # No thread for command responses
                platform_specific=context.platform_specific,
            )
        # For other platforms, keep original context
        return context

    def _build_non_interactive_start_message(
        self,
        *,
        platform_name: str,
        agent_display_name: str,
        user_name: str,
        show_channel: bool,
        channel_name: str,
        supports_threads: bool = False,
    ) -> str:
        lines = [
            f"{self._t('command.start.welcome')}",
            "",
            self._t("command.start.greeting", name=user_name),
            self._t("command.start.platform", platform=platform_name),
            self._t("command.start.agent", agent=agent_display_name),
        ]
        if show_channel:
            lines.append(self._t("command.start.channel", channel=channel_name))

        commands = [
            "",
            self._t("command.start.commandsTitle"),
            self._t("command.start.commandStart"),
            self._t("command.start.commandCwd"),
            self._t("command.start.commandSetCwd"),
            self._t("command.start.commandAgent"),
            self._t("command.start.commandResume"),
            self._t("command.start.commandSetup"),
            self._t("command.start.commandStop", agent=agent_display_name),
        ]
        if not supports_threads:
            commands.append(self._t("command.start.commandNew"))
        lines.extend(commands)
        return "\n".join(line for line in lines if line)

    def _build_bind_success_message(self, *, name: str, is_admin: bool, platform: str) -> str:
        key = "bind.successAdmin" if is_admin else "bind.success"
        message = self._t(key, name=name)
        try:
            supports_buttons = get_platform_descriptor(platform).capabilities.supports_buttons
        except ValueError:
            supports_buttons = False

        hint_key = "bind.menuHintButtons" if supports_buttons else "bind.menuHintStart"
        return f"{message}\n\n{self._t(hint_key)}"

    def _normalize_resume_agent(self, value: str) -> Optional[str]:
        normalized = (value or "").strip().lower()
        aliases = {
            "oc": "opencode",
            "opencode": "opencode",
            "open-code": "opencode",
            "cc": "claude",
            "claude": "claude",
            "claudecode": "claude",
            "claude-code": "claude",
            "cx": "codex",
            "codex": "codex",
            "ag": "antigravity",
            "agy": "antigravity",
            "antigravity": "antigravity",
        }
        return aliases.get(normalized)

    def _get_resume_snapshot_key(self, context: MessageContext) -> str:
        platform = context.platform or (context.platform_specific or {}).get("platform") or self.config.platform
        return f"{platform}::{self._get_settings_key(context)}"

    def _session_anchors_for_new(self, context: MessageContext) -> tuple[str, Optional[str]]:
        session_handler = getattr(self.controller, "session_handler", None)
        getter = getattr(session_handler, "get_base_session_id", None)
        if callable(getter):
            try:
                canonical_anchor = getter(context)
                if isinstance(canonical_anchor, str) and canonical_anchor:
                    return canonical_anchor, canonical_anchor
            except Exception:
                logger.debug("Failed to resolve session anchor for /new", exc_info=True)
        platform = context.platform or (context.platform_specific or {}).get("platform") or self.config.platform
        payload = context.platform_specific or {}
        thread_id = resolve_context_thread_id(context) or context.thread_id
        if payload.get("is_dm", False):
            base_id = context.thread_id or context.channel_id or context.user_id
        else:
            if thread_id:
                return build_thread_session_anchor(platform, context.channel_id, thread_id), None
            base_id = context.message_id or context.channel_id or context.user_id
        return f"{platform}_{base_id}", None

    async def _run_session_lifecycle_for_new(
        self,
        session_anchor: Optional[str],
        operation: Callable[[], Awaitable[_NewSessionResult]],
    ) -> _NewSessionResult:
        """Run `/new` in the core session generation boundary."""

        turn_manager = getattr(self.controller, "session_turns", None)
        turn_lifecycle = getattr(turn_manager, "run_session_lifecycle", None)
        if session_anchor and callable(turn_lifecycle):
            return await turn_lifecycle(
                session_anchor,
                operation,
                deadline_seconds=0.0,
            )
        return await operation()

    def _compat_session_keys_for_new(self, context: MessageContext, session_key: str) -> list[str]:
        keys = [session_key]
        platform = context.platform or (context.platform_specific or {}).get("platform") or self.config.platform
        payload = context.platform_specific or {}
        if payload.get("is_dm", False) and requires_typed_user_session_key(context) and context.channel_id:
            keys.append(f"{platform}::channel::{context.channel_id}")
            keys.append(f"{platform}::{context.channel_id}")
        return list(dict.fromkeys(keys))

    def _store_resume_snapshot(
        self,
        context: MessageContext,
        *,
        items: list[NativeResumeSession],
        page: int,
        total: int,
        working_path: str,
    ) -> None:
        self._resume_snapshots[self._get_resume_snapshot_key(context)] = {
            "stored_at": time.time(),
            "items": list(items),
            "page": page,
            "total": total,
            "working_path": working_path,
        }

    def _get_resume_snapshot(self, context: MessageContext) -> Optional[dict[str, Any]]:
        snapshot = self._resume_snapshots.get(self._get_resume_snapshot_key(context))
        if not snapshot:
            return None
        if time.time() - float(snapshot.get("stored_at", 0.0)) > self._resume_snapshot_ttl_seconds:
            self._resume_snapshots.pop(self._get_resume_snapshot_key(context), None)
            return None
        if snapshot.get("working_path") != self.controller.get_cwd(context):
            self._resume_snapshots.pop(self._get_resume_snapshot_key(context), None)
            return None
        return snapshot

    def _list_recent_native_sessions(
        self,
        context: MessageContext,
        *,
        limit: int = 100,
    ) -> tuple[str, list[NativeResumeSession]]:
        working_path = self.controller.get_cwd(context)
        service_getter = getattr(self.controller, "get_native_session_service", None)
        if callable(service_getter):
            native_session_service = service_getter()
        else:
            native_session_service = getattr(self.controller, "native_session_service", None)
        if native_session_service is None:
            return working_path, []
        agent_service = getattr(self.controller, "agent_service", None)
        registered_agents = getattr(agent_service, "agents", None)
        allowed_agents = set(registered_agents.keys()) if isinstance(registered_agents, dict) else None
        sessions = native_session_service.list_recent_sessions(
            working_path,
            limit=limit,
            allowed_agents=allowed_agents,
        )
        return working_path, sessions

    async def _list_recent_native_sessions_async(
        self,
        context: MessageContext,
        *,
        limit: int = 100,
    ) -> tuple[str, list[NativeResumeSession]]:
        return await asyncio.to_thread(self._list_recent_native_sessions, context, limit=limit)

    @staticmethod
    def _format_resume_time(item: NativeResumeSession) -> str:
        dt = item.updated_at or item.created_at
        if dt is None:
            return "--"
        return dt.strftime("%m-%d %H:%M")

    @staticmethod
    def _format_resume_tail(item: NativeResumeSession) -> str:
        preview = (item.last_agent_tail or item.last_agent_message or "").strip()
        if preview:
            return preview
        suffix = item.native_session_id[-15:] if len(item.native_session_id) > 15 else item.native_session_id
        return f"...{suffix}"

    async def _send_wechat_resume_usage(self, context: MessageContext, *, include_snapshot_expired: bool = False) -> None:
        channel_context = self._get_channel_context(context)
        lines = []
        if include_snapshot_expired:
            lines.append(f"⏮️ {self._t('command.resume.snapshotExpired')}")
            lines.append("")
        lines.extend(
            [
                self._t("command.resume.usageTitle"),
                self._t("command.resume.usageList"),
                self._t("command.resume.usagePick"),
                self._t("command.resume.usageMore"),
                self._t("command.resume.usageLatest"),
                self._t("command.resume.usageManual"),
            ]
        )
        await self._get_im_client(channel_context).send_message(channel_context, "\n".join(lines))

    async def _send_wechat_resume_page(self, context: MessageContext, *, page: int) -> None:
        page_size = self._wechat_resume_page_size
        working_path, sessions = await self._list_recent_native_sessions_async(context, limit=100)
        channel_context = self._get_channel_context(context)
        if not sessions:
            await self._get_im_client(channel_context).send_message(
                channel_context,
                "\n".join(
                    [
                        f"⏮️ {self._t('command.resume.noStoredSessions')}",
                        "",
                        self._t("command.resume.usageManual"),
                    ]
                ),
            )
            return

        total = len(sessions)
        page_count = max(1, (total + page_size - 1) // page_size)
        if page < 1:
            page = 1
        if page > page_count:
            await self._get_im_client(channel_context).send_message(
                channel_context,
                f"⏮️ {self._t('command.resume.noMorePages')}",
            )
            return

        start = (page - 1) * page_size
        page_items = sessions[start : start + page_size]
        self._store_resume_snapshot(context, items=page_items, page=page, total=total, working_path=working_path)

        lines = [
            f"⏮️ {self._t('command.resume.listTitle')}",
            self._t("command.resume.listPage", page=page, total=page_count),
            "",
        ]
        for idx, item in enumerate(page_items, start=1):
            lines.append(
                self._t(
                    "command.resume.listItemTitle",
                    index=idx,
                    prefix=item.agent_prefix,
                    preview=self._format_resume_tail(item),
                )
            )
            lines.append(self._t("command.resume.listItemTime", time=self._format_resume_time(item)))
            lines.append("")

        if lines and not lines[-1]:
            lines.pop()

        lines.extend(
            [
                "",
                self._t("command.resume.usagePick"),
                self._t("command.resume.usageMore"),
                self._t("command.resume.usageLatest"),
                self._t("command.resume.usageManual"),
            ]
        )

        await self._get_im_client(channel_context).send_message(channel_context, "\n".join(lines))

    async def _handle_wechat_resume_selection(self, context: MessageContext, *, selection: int) -> None:
        snapshot = self._get_resume_snapshot(context)
        if not snapshot:
            await self._send_wechat_resume_usage(context, include_snapshot_expired=True)
            return

        items = snapshot.get("items") or []
        if not isinstance(items, list) or selection < 1 or selection > len(items):
            channel_context = self._get_channel_context(context)
            await self._get_im_client(channel_context).send_message(
                channel_context,
                f"⏮️ {self._t('command.resume.invalidSelection')}",
            )
            return

        item = items[selection - 1]
        if not isinstance(item, NativeResumeSession):
            await self._send_wechat_resume_usage(context, include_snapshot_expired=True)
            return

        await self.controller.session_handler.handle_resume_session_submission(
            user_id=context.user_id,
            channel_id=context.channel_id,
            thread_id=context.thread_id,
            agent=item.agent,
            session_id=item.native_session_id,
            host_message_ts=context.message_id,
            is_dm=bool((context.platform_specific or {}).get("is_dm", False)),
            platform=context.platform or (context.platform_specific or {}).get("platform") or self.config.platform,
        )

    async def _handle_wechat_resume_latest(self, context: MessageContext, *, agent: Optional[str] = None) -> None:
        _, sessions = await self._list_recent_native_sessions_async(context, limit=100)
        if agent:
            sessions = [item for item in sessions if item.agent == agent]
        if not sessions:
            channel_context = self._get_channel_context(context)
            key = "command.resume.noStoredSessionsForBackend" if agent else "command.resume.noStoredSessions"
            kwargs = {"backend": agent} if agent else {}
            await self._get_im_client(channel_context).send_message(
                channel_context,
                f"⏮️ {self._t(key, **kwargs)}",
            )
            return

        item = sessions[0]
        await self.controller.session_handler.handle_resume_session_submission(
            user_id=context.user_id,
            channel_id=context.channel_id,
            thread_id=context.thread_id,
            agent=item.agent,
            session_id=item.native_session_id,
            host_message_ts=context.message_id,
            is_dm=bool((context.platform_specific or {}).get("is_dm", False)),
            platform=context.platform or (context.platform_specific or {}).get("platform") or self.config.platform,
        )

    async def _handle_wechat_resume(self, context: MessageContext, args: str) -> None:
        stripped_args = args.strip()
        if not stripped_args:
            await self._send_wechat_resume_page(context, page=1)
            return

        parts = stripped_args.split()
        head = parts[0].lower()

        if head.isdigit():
            await self._handle_wechat_resume_selection(context, selection=int(head))
            return

        if head == "more":
            snapshot = self._get_resume_snapshot(context)
            if not snapshot:
                await self._send_wechat_resume_usage(context, include_snapshot_expired=True)
                return
            page = int(snapshot.get("page", 1)) + 1
            await self._send_wechat_resume_page(context, page=page)
            return

        if head == "latest":
            agent = self._normalize_resume_agent(parts[1]) if len(parts) > 1 else None
            if len(parts) > 1 and not agent:
                channel_context = self._get_channel_context(context)
                await self._get_im_client(channel_context).send_message(
                    channel_context,
                    f"⏮️ {self._t('command.resume.unknownBackend')}",
                )
                return
            await self._handle_wechat_resume_latest(context, agent=agent)
            return

        agent = self._normalize_resume_agent(head)
        if agent:
            session_id = stripped_args[len(parts[0]) :].strip()
            if not session_id:
                await self._send_wechat_resume_usage(context)
                return
            await self.controller.session_handler.handle_resume_session_submission(
                user_id=context.user_id,
                channel_id=context.channel_id,
                thread_id=context.thread_id,
                agent=agent,
                session_id=session_id,
                host_message_ts=context.message_id,
                is_dm=bool((context.platform_specific or {}).get("is_dm", False)),
                platform=context.platform or (context.platform_specific or {}).get("platform") or self.config.platform,
            )
            return

        channel_context = self._get_channel_context(context)
        await self._get_im_client(channel_context).send_message(
            channel_context,
            f"⏮️ {self._t('command.resume.unknownCommand')}",
        )
        await self._send_wechat_resume_usage(context)

    async def _send_resume_menu_prompt(self, context: MessageContext) -> None:
        channel_context = self._get_channel_context(context)
        await self._get_im_client(channel_context).send_message(
            channel_context,
            f"⏮️ {self._t('command.resume.clickButton')}",
        )
        await self.handle_start(channel_context)

    @agent_room_command
    async def handle_start(self, context: MessageContext, args: str = ""):
        """Handle /start command with interactive buttons"""
        im_client = self._get_im_client(context)
        platform = context.platform or (context.platform_specific or {}).get("platform") or self.config.platform
        platform_capabilities = get_platform_descriptor(platform).capabilities
        platform_name = str(platform).capitalize()

        is_dm = bool((context.platform_specific or {}).get("is_dm", False))

        # Get user and channel info
        try:
            user_info = await im_client.get_user_info(context.user_id)
        except Exception as e:
            logger.warning(f"Failed to get user info: {e}")
            user_info = {"id": context.user_id}

        channel_info = None
        if platform == "slack" and is_dm:
            channel_info = {
                "id": context.channel_id,
                "name": self._t("command.start.directMessage"),
            }
        else:
            try:
                channel_info = await im_client.get_channel_info(context.channel_id)
            except Exception as e:
                logger.warning(f"Failed to get channel info: {e}")
                channel_info = {
                    "id": context.channel_id,
                    "name": (
                        self._t("command.start.directMessage")
                        if context.channel_id.startswith("D")
                        else context.channel_id
                    ),
                }

        agent_display_name = self._escape_im_text(
            context,
            await self._get_agent_display_name(context, fallback="Unknown"),
        )

        # Determine whether this conversation supports threads.
        # If it does, each new thread is already a fresh session, so the
        # "New Session" button/command is unnecessary.
        supports_threads = (
            getattr(im_client, "should_use_thread_for_dm_session", lambda: False)()
            if is_dm
            else (
                getattr(im_client, "should_use_thread_for_reply", lambda: False)()
                and getattr(im_client, "should_use_message_id_for_channel_session", lambda _context=None: True)(context)
            )
        )

        # For non-interactive platforms, use traditional text message
        if not platform_capabilities.supports_buttons:
            user_name = self._resolve_user_display_name(user_info, self._t("command.start.userFallback"))
            message_text = self._build_non_interactive_start_message(
                platform_name=platform_name,
                agent_display_name=agent_display_name,
                user_name=user_name,
                show_channel=platform_capabilities.supports_channels,
                channel_name=channel_info.get("name", "Unknown"),
                supports_threads=supports_threads,
            )
            channel_context = self._get_channel_context(context)
            await im_client.send_message(channel_context, message_text)
            return

        # For Slack/Discord/Telegram, create interactive buttons
        user_name = self._resolve_user_display_name(user_info, "User")

        # Create interactive buttons for commands
        session_row = []
        if not supports_threads:
            session_row.append(InlineButton(text=f"🆕 {self._t('button.newSession')}", callback_data="cmd_new"))
        session_row.append(InlineButton(text=f"⚙️ {self._t('button.settings')}", callback_data="cmd_settings"))

        buttons = [
            # Row 1: Directory management
            [
                InlineButton(text=f"📁 {self._t('button.currentDir')}", callback_data="cmd_cwd"),
                InlineButton(text=f"📂 {self._t('button.changeDir')}", callback_data="cmd_change_cwd"),
            ],
            # Row 2: Session and/or Settings
            session_row,
            # Row 3: Resume + Agent/Model switching
            [
                InlineButton(text=f"⏮️ {self._t('button.resumeSession')}", callback_data="cmd_resume"),
                InlineButton(text=f"🤖 {self._t('button.agentSettings')}", callback_data="cmd_routing"),
            ],
            # Row 4: Features
            [InlineButton(text=f"✨ {self._t('button.howItWorks')}", callback_data="info_how_it_works")],
        ]

        keyboard = InlineKeyboard(buttons=buttons)

        welcome_text = f"""🎉 **{self._t("command.start.welcome")}**

👋 {self._t("command.start.greeting", name=user_name)}
🔧 {self._t("command.start.platform", platform=platform_name)}
🤖 {self._t("command.start.agent", agent=agent_display_name)}
📍 {self._t("command.start.channel", channel=channel_info.get("name", "Unknown"))}

**{self._t("command.start.quickActions")}**
{self._t("command.start.quickActionsDesc", agent=agent_display_name)}"""

        # Send command response to channel (not in thread)
        channel_context = self._get_channel_context(context)
        await im_client.send_message_with_buttons(channel_context, welcome_text, keyboard)

    @agent_room_command
    async def handle_new(self, context: MessageContext, args: str = ""):
        """Handle /new command - reset active session state for a fresh start."""
        try:
            im_client = self._get_im_client(context)
            platform = context.platform or (context.platform_specific or {}).get("platform") or self.config.platform
            # Resolve the old session before Telegram can create a replacement
            # topic. The new topic context is not a valid identity for this flush.
            session_anchor, _ = self._session_anchors_for_new(context)
            # ``/new`` deletes the session rows that scheduled tasks and watches may
            # be pinned to. Wait briefly for in-flight capture, then always reset
            # (a stalled or failed session reset must not fail the command).
            async def _reset_session() -> tuple[bool, list[dict[str, Any]]]:
                if platform == "telegram" and hasattr(im_client, "start_new_topic_session"):
                    topic_context = await im_client.start_new_topic_session(context)
                    if topic_context is not None:
                        await im_client.send_message(topic_context, f"🆕 {self._t('command.new.started')}")
                        logger.info("Started new Telegram topic session for user %s", context.user_id)
                        return True, []

                session_key = self._get_session_key(context)
                sessions = getattr(self.controller, "sessions", None)
                clear_base = getattr(sessions, "clear_session_base", None)
                # Storage pauses bound definitions rather than orphaning them
                # (archive soft-deletes because it is terminal; ``/new`` is an
                # everyday command), and names ``/new`` as the cause. The ledger
                # carries those counts to the reply without widening four backend
                # adapter return values. Imported lazily to keep ``core.handlers``
                # importable without sqlite3.
                from storage.session_reclaim import session_teardown_context

                with session_teardown_context(reason=self._t("command.new.pausedReason")) as reclaimed:
                    for key in self._compat_session_keys_for_new(context, session_key):
                        await self.controller.agent_service.clear_sessions(key)
                        if callable(clear_base):
                            try:
                                clear_base(key, session_anchor)
                            except Exception:
                                logger.debug(
                                    "Failed to clear session base for %s:%s",
                                    key,
                                    session_anchor,
                                    exc_info=True,
                                )
                return False, reclaimed

            topic_started, reclaimed = await self._run_session_lifecycle_for_new(
                session_anchor,
                _reset_session,
            )
            if topic_started:
                return
            full_response = f"🆕 {self._t('command.new.started')}"
            # Split by definition type: tasks and watches are paused by the same
            # reclaim but are managed by two different command groups, and
            # ``vibe task resume <watch-id>`` fails with ``task_not_found``. One
            # combined notice therefore hands half the audience directions that
            # cannot work.
            paused_by_type: dict[str, int] = {}
            for entry in reclaimed:
                if entry.get("mode") != "pause":
                    continue
                kind = "watch" if str(entry.get("definition_type") or "") == "watch" else "task"
                paused_by_type[kind] = paused_by_type.get(kind, 0) + 1
            for kind, key in (("task", "command.new.pausedTasks"), ("watch", "command.new.pausedWatches")):
                count = paused_by_type.get(kind, 0)
                if count:
                    full_response += "\n" + self._t(key, count=count)

            channel_context = self._get_channel_context(context)
            await im_client.send_message(channel_context, full_response)
            logger.info("Started fresh session for user %s", context.user_id)

        except Exception as e:
            logger.error(f"Error starting new session: {e}", exc_info=True)
            try:
                channel_context = self._get_channel_context(context)
                error_message = self._t("error.clearSession", error=self._command_error_reason())
                await im_client.send_message(channel_context, f"❌ {error_message}")
            except Exception as send_error:
                logger.error(f"Failed to send error message: {send_error}", exc_info=True)

    async def handle_clear(self, context: MessageContext, args: str = ""):
        """Backward-compatible alias for older interactive callbacks."""

        await self.handle_new(context, args)

    @agent_room_command
    async def handle_cwd(self, context: MessageContext, args: str = ""):
        """Handle cwd command - show current working directory"""
        try:
            im_client = self._get_im_client(context)
            # Get CWD based on context (channel/chat)
            absolute_path = self.controller.get_cwd(context)

            # Build response using formatter to avoid escaping issues
            formatter = self._get_formatter(context)

            # Format path properly with code block
            path_line = f"📁 {self._t('command.cwd.current')}\n{formatter.format_code_inline(absolute_path)}"

            # Build status lines
            status_lines = []
            if await read_folder(absolute_path, lambda: os.path.exists(absolute_path)):
                status_lines.append(f"✅ {self._t('command.cwd.exists')}")
            else:
                status_lines.append(f"⚠️ {self._t('command.cwd.notExists')}")

            status_lines.append(f"💡 {self._t('command.cwd.hint')}")

            # Combine all parts
            response_text = path_line + "\n" + "\n".join(status_lines)

            channel_context = self._get_channel_context(context)
            await im_client.send_message(channel_context, response_text)
        except FolderTimeout as exc:
            await im_client.send_message(self._get_channel_context(context), exc.message(self.controller))
        except Exception as e:
            logger.error(f"Error getting cwd: {e}", exc_info=True)
            channel_context = self._get_channel_context(context)
            await im_client.send_message(channel_context, f"❌ {self._t('error.cwdGetFailed', error=self._command_error_reason())}")

    @agent_room_command
    async def handle_set_cwd(self, context: MessageContext, args: str):
        """Handle set_cwd command - change working directory"""
        try:
            im_client = self._get_im_client(context)
            settings_manager = self._get_settings_manager(context)
            if not args:
                channel_context = self._get_channel_context(context)
                await im_client.send_message(channel_context, self._t("command.cwd.usage"))
                return

            new_path = args.strip()

            # Expand user path and get absolute path
            expanded_path = os.path.expanduser(new_path)
            absolute_path = os.path.abspath(expanded_path)

            try:
                is_directory = await read_folder(absolute_path, lambda: _prepare_cwd(absolute_path))
            except FolderTimeout as exc:
                await im_client.send_message(self._get_channel_context(context), exc.message(self.controller))
                return
            except Exception:
                logger.error("Error creating working directory", exc_info=True)
                channel_context = self._get_channel_context(context)
                await im_client.send_message(
                    channel_context, f"❌ {self._t('error.cwdCreateFailed', error=self._command_error_reason())}"
                )
                return

            if not is_directory:
                formatter = self._get_formatter(context)
                error_text = f"❌ {self._t('error.cwdNotDirectory', path=formatter.format_code_inline(absolute_path))}"
                channel_context = self._get_channel_context(context)
                await im_client.send_message(channel_context, error_text)
                return

            # Save to user settings
            settings_key = self._get_settings_key(context)
            await asyncio.to_thread(settings_manager.set_custom_cwd, settings_key, absolute_path)

            logger.info(f"User {context.user_id} changed cwd to: {absolute_path}")

            formatter = self._get_formatter(context)
            response_text = f"✅ {self._t('success.cwdChanged', path=formatter.format_code_inline(absolute_path))}"
            if self._flat_scope_needs_new_session_hint(context, log_context="cwd update hint"):
                response_text = f"{response_text}\n\n{self._t('success.routingUpdateNeedsNewSession')}"
            channel_context = self._get_channel_context(context)
            await im_client.send_message(channel_context, response_text)

        except Exception as e:
            logger.error(f"Error setting cwd: {e}", exc_info=True)
            channel_context = self._get_channel_context(context)
            reason = self._settings_error_text(e, fallback=self._command_error_reason())
            await im_client.send_message(channel_context, f"❌ {self._t('error.cwdSetFailed', error=reason)}")

    async def handle_change_cwd_submission(
        self,
        user_id: str,
        new_cwd: str,
        channel_id: Optional[str] = None,
        is_dm: bool = False,
        platform: Optional[str] = None,
    ):
        """Handle working directory change submission from modal."""
        try:
            context = MessageContext(
                user_id=user_id,
                channel_id=channel_id if channel_id else user_id,
                platform=platform or self.config.platform,
                platform_specific={"is_dm": is_dm},
            )
            await self.handle_set_cwd(context, new_cwd.strip())
        except Exception as e:
            logger.error(f"Error changing working directory: {e}", exc_info=True)
            context = MessageContext(
                user_id=user_id,
                channel_id=channel_id if channel_id else user_id,
                platform=platform or self.config.platform,
                platform_specific={"is_dm": is_dm},
            )
            await self._get_im_client(context).send_message(
                context,
                f"❌ {self._t('error.cwdSetFailed', error=self._command_error_reason())}",
            )

    @agent_room_command
    async def handle_change_cwd_modal(self, context: MessageContext):
        """Handle Change Work Dir button - open modal for Slack"""
        platform = context.platform or (context.platform_specific or {}).get("platform") or self.config.platform
        im_client = self._get_im_client(context)
        if platform == "discord":
            interaction = context.platform_specific.get("interaction") if context.platform_specific else None
            if interaction and hasattr(im_client, "open_change_cwd_modal"):
                try:
                    current_cwd = self.controller.get_cwd(context)
                    await im_client.run_on_client_loop(
                        im_client.open_change_cwd_modal(interaction, current_cwd, context.channel_id)
                    )
                    return
                except Exception as e:
                    logger.error(f"Error opening change CWD modal: {e}")
            channel_context = self._get_channel_context(context)
            await im_client.send_message(
                channel_context,
                f"📂 {self._t('command.cwd.changeInstructions')}",
            )
            return
        if platform == "lark":
            if hasattr(im_client, "open_change_cwd_modal"):
                try:
                    current_cwd = self.controller.get_cwd(context)
                    await im_client.run_on_client_loop(
                        im_client.open_change_cwd_modal(
                            trigger_id=context,
                            current_cwd=current_cwd,
                            channel_id=context.channel_id,
                        )
                    )
                    return
                except Exception as e:
                    logger.error(f"Error opening change CWD card for Lark: {e}")
            channel_context = self._get_channel_context(context)
            await im_client.send_message(
                channel_context,
                f"📂 {self._t('command.cwd.changeInstructions')}",
            )
            return
        if platform == "telegram":
            if hasattr(im_client, "open_change_cwd_modal"):
                try:
                    current_cwd = self.controller.get_cwd(context)
                    await im_client.run_on_client_loop(
                        im_client.open_change_cwd_modal(context, current_cwd, context.channel_id)
                    )
                    return
                except Exception as e:
                    logger.error(f"Error opening Telegram change CWD flow: {e}")
            channel_context = self._get_channel_context(context)
            await im_client.send_message(
                channel_context,
                f"📂 {self._t('command.cwd.changeInstructions')}",
            )
            return

        if platform not in {"slack"}:
            channel_context = self._get_channel_context(context)
            await im_client.send_message(
                channel_context,
                f"📂 {self._t('command.cwd.changeInstructions')}",
            )
            return

        # For Slack, open a modal dialog
        trigger_id = context.platform_specific.get("trigger_id") if context.platform_specific else None

        if trigger_id and hasattr(im_client, "open_change_cwd_modal"):
            try:
                # Get current CWD based on context
                current_cwd = self.controller.get_cwd(context)

                await im_client.run_on_client_loop(
                    im_client.open_change_cwd_modal(trigger_id, current_cwd, context.channel_id)
                )
            except Exception as e:
                logger.error(f"Error opening change CWD modal: {e}")
                channel_context = self._get_channel_context(context)
                await im_client.send_message(
                    channel_context,
                    f"❌ {self._t('error.cwdChangeFailed')}",
                )
        else:
            # No trigger_id, show instructions
            channel_context = self._get_channel_context(context)
            await im_client.send_message(
                channel_context,
                f"📂 {self._t('command.cwd.clickButton')}",
            )

    @agent_room_command
    async def handle_resume(self, context: MessageContext, args: str = ""):
        """Open resume-session modal (Slack) or explain availability."""
        platform = context.platform or (context.platform_specific or {}).get("platform") or self.config.platform
        im_client = self._get_im_client(context)
        if platform == "wechat":
            await self._handle_wechat_resume(context, args)
            return

        # /resume is only allowed at the SCOPE level (channel/DM), never inside an
        # existing thread/topic: binding there would rebind that thread's session,
        # mutating an existing record. Reject in-thread invocations so resume always
        # opens a FRESH scope-level session (maintainer decision; preserves the
        # native_session_id write-once invariant). WeChat above has no threads.
        thread_id = resolve_context_thread_id(context) or context.thread_id
        if thread_id and thread_id != context.message_id:
            channel_context = self._get_channel_context(context)
            await im_client.send_message(channel_context, self._t("command.resume.scopeOnly"))
            return

        if platform == "discord":
            interaction = context.platform_specific.get("interaction") if context.platform_specific else None
            if interaction and hasattr(im_client, "open_resume_session_modal"):
                try:
                    _, sessions = await self._list_recent_native_sessions_async(context, limit=25)
                    await im_client.run_on_client_loop(
                        im_client.open_resume_session_modal(
                            trigger_id=interaction,
                            sessions=sessions,
                            channel_id=context.channel_id,
                            thread_id=context.thread_id or context.message_id or "",
                            host_message_ts=context.message_id,
                        )
                    )
                    return
                except Exception as e:
                    logger.error(f"Error opening resume modal: {e}")
            channel_context = self._get_channel_context(context)
            await self._send_resume_menu_prompt(context)
            return
        if platform == "telegram":
            if hasattr(im_client, "open_resume_session_modal"):
                try:
                    _, sessions = await self._list_recent_native_sessions_async(context, limit=25)
                    await im_client.run_on_client_loop(
                        im_client.open_resume_session_modal(
                            trigger_id=context,
                            sessions=sessions,
                            channel_id=context.channel_id,
                            thread_id=context.thread_id or context.message_id or "",
                            host_message_ts=context.message_id,
                        )
                    )
                    return
                except Exception as e:
                    logger.error(f"Error opening Telegram resume flow: {e}")
            channel_context = self._get_channel_context(context)
            await im_client.send_message(
                channel_context,
                f"⏮️ {self._t('command.resume.clickButton')}",
            )
            return
        if platform == "lark":
            if hasattr(im_client, "open_resume_session_modal"):
                try:
                    _, sessions = await self._list_recent_native_sessions_async(context, limit=100)
                    await im_client.run_on_client_loop(
                        im_client.open_resume_session_modal(
                            trigger_id=context,
                            sessions=sessions,
                            channel_id=context.channel_id,
                            thread_id=context.thread_id or context.message_id or "",
                            host_message_ts=context.message_id,
                        )
                    )
                    return
                except Exception as e:
                    logger.error(f"Error opening resume session card for Lark: {e}")
            channel_context = self._get_channel_context(context)
            await self._send_resume_menu_prompt(context)
            return

        if platform not in {"slack"}:
            channel_context = self._get_channel_context(context)
            await im_client.send_message(
                channel_context,
                f"⏮️ {self._t('command.resume.slackOnly')}",
            )
            return

        trigger_id = context.platform_specific.get("trigger_id") if context.platform_specific else None
        if not trigger_id:
            await self._send_resume_menu_prompt(context)
            return

        try:
            _, sessions = await self._list_recent_native_sessions_async(context, limit=100)
            await im_client.run_on_client_loop(
                im_client.open_resume_session_modal(
                    trigger_id=trigger_id,
                    sessions=sessions,
                    channel_id=context.channel_id,
                    thread_id=context.thread_id or context.message_id or "",
                    host_message_ts=context.message_id,
                )
            )
        except Exception as e:
            logger.error(f"Error opening resume modal: {e}")
            channel_context = self._get_channel_context(context)
            await im_client.send_message(channel_context, f"❌ {self._t('error.resumeFailed')}")

    @agent_room_command
    async def handle_setup(self, context: MessageContext, args: str = ""):
        """Start or continue backend OAuth setup via IM."""
        await self.controller.agent_auth_service.handle_setup_command(context, args)

    async def handle_bind(self, context: MessageContext, args: str = ""):
        """Handle bind command - bind a user to this avibe instance via bind code.

        Only allowed in DM context. In channels, instructs the user to DM the bot.
        """
        try:
            im_client = self._get_im_client(context)
            settings_manager = self._get_settings_manager(context)
            platform = context.platform or (context.platform_specific or {}).get("platform") or self.config.platform

            def _is_bound_user() -> bool:
                try:
                    return settings_manager.is_bound_user(context.user_id, platform=platform)
                except TypeError:
                    return settings_manager.is_bound_user(context.user_id)

            def _bind_user(display_name: str):
                try:
                    return settings_manager.bind_user_with_code(
                        context.user_id,
                        display_name,
                        code,
                        dm_chat_id=context.channel_id,
                        platform=platform,
                    )
                except TypeError:
                    return settings_manager.bind_user_with_code(
                        context.user_id,
                        display_name,
                        code,
                        dm_chat_id=context.channel_id,
                    )

            # Check if this is a DM context (settings_key == user_id means DM)
            settings_key = self._get_settings_key(context)
            if settings_key != context.user_id:
                # Not a DM — instruct user to use DM
                channel_context = self._get_channel_context(context)
                await im_client.send_message(channel_context, self._t("bind.dmOnly"))
                return

            code = args.strip()
            if not code:
                channel_context = self._get_channel_context(context)
                await im_client.send_message(channel_context, self._t("bind.usage"))
                return

            # Check if user is already bound
            if _is_bound_user():
                channel_context = self._get_channel_context(context)
                await im_client.send_message(channel_context, self._t("bind.alreadyBound"))
                return

            limit_decision = self._bind_attempt_limiter.check(
                platform=platform,
                user_id=context.user_id,
                channel_id=context.channel_id,
            )
            if not limit_decision.allowed:
                channel_context = self._get_channel_context(context)
                await im_client.send_message(
                    channel_context,
                    self._t("bind.rateLimited", seconds=limit_decision.retry_after_seconds),
                )
                return

            display_name = await self._dm_sender_name(context, platform)

            # Atomic bind: validate code + create user + consume code in one operation
            success, is_admin = await asyncio.to_thread(_bind_user, display_name)

            if not success:
                # Could be already bound (race) or invalid code
                if _is_bound_user():
                    self._bind_attempt_limiter.reset(
                        platform=platform,
                        user_id=context.user_id,
                        channel_id=context.channel_id,
                    )
                    channel_context = self._get_channel_context(context)
                    await im_client.send_message(channel_context, self._t("bind.alreadyBound"))
                else:
                    failure_decision = self._bind_attempt_limiter.record_failure(
                        platform=platform,
                        user_id=context.user_id,
                        channel_id=context.channel_id,
                    )
                    channel_context = self._get_channel_context(context)
                    if failure_decision.allowed:
                        await im_client.send_message(channel_context, self._t("bind.invalidCode"))
                    else:
                        await im_client.send_message(
                            channel_context,
                            self._t("bind.rateLimited", seconds=failure_decision.retry_after_seconds),
                        )
                return

            self._bind_attempt_limiter.reset(
                platform=platform,
                user_id=context.user_id,
                channel_id=context.channel_id,
            )
            msg = self._build_bind_success_message(
                name=self._escape_im_text(context, display_name or context.user_id),
                is_admin=is_admin,
                platform=platform,
            )

            channel_context = self._get_channel_context(context)
            await im_client.send_message(channel_context, msg)
            logger.info(f"User {context.user_id} ({display_name}) bound successfully (admin={is_admin})")

        except Exception as e:
            logger.error(f"Error handling bind command: {e}", exc_info=True)
            try:
                channel_context = self._get_channel_context(context)
                await im_client.send_message(channel_context, self._t("bind.error", error=self._command_error_reason()))
            except Exception as send_error:
                logger.error(f"Failed to send bind error message: {send_error}", exc_info=True)

    async def handle_im_stop(self, context: MessageContext, args: str = ""):
        """Only an incoming room command is subject to the current room route."""
        handle = await self._skip_bot_room(context)
        if handle:
            return await self.handle_partner_stop(context, handle)
        return await self._run_bounded_room_stop(context, self._handle_im_stop_inner(context, args))

    async def _deny_partner_stop(self, context: MessageContext) -> bool:
        from core.partner_stop import log_partner_stop

        log_partner_stop(context.platform, (context.platform_specific or {}).get("is_dm"), "denied")
        await self._get_im_client(context).send_message(context, self._t("command.stop.partnerAdminOnly"))
        return False

    def _partner_admin(self, context: MessageContext) -> bool:
        try:
            store = self._get_settings_manager(context).get_store()
            store.maybe_reload()
            return bool(
                context.platform and context.user_id and context.user_id.strip() not in {"", "None"}
                and context.is_original_human_text is True
                and (context.platform != "slack" or context.platform_specific.get("verified_sender_team") is True)
                and (context.platform != "telegram" or not context.platform_specific["raw_message"].get("sender_chat"))
                and (context.platform != "lark" or context.platform_specific["event"]["sender"]["sender_type"] == "user")
                and store.is_enabled_user(context.user_id, platform=context.platform) is True
                and store.is_admin(context.user_id, platform=context.platform) is True
            )
        except Exception:
            return False

    async def handle_partner_stop(self, context: MessageContext, handle: str) -> bool:
        from core.partner_stop import log_partner_stop
        from storage.agent_session_rows import bot_session_id_for_handle
        from storage.db import get_cached_sqlite_engine
        from .im_delivery import partner_stop_target, RemovedBotNotice

        if not context.message_id or context.message_id == "None":
            return await self._deny_partner_stop(context)
        messages = self.controller.message_handler
        if not await asyncio.to_thread(messages._claim_native_human_event, context):
            return False
        if not await asyncio.to_thread(self._partner_admin, context):
            return await self._deny_partner_stop(context)

        def _resolve_sid() -> str:
            with get_cached_sqlite_engine().connect() as conn:
                return bot_session_id_for_handle(conn, handle)

        press = _PartnerStop(await asyncio.to_thread(_resolve_sid))
        try:
            target = await asyncio.to_thread(partner_stop_target, context, handle)
            if isinstance(target, RemovedBotNotice):
                press.outcome = "removed"
                await messages._send_removed_bot_notice(context, target.name)
                return False
            if not target:
                await self._say_stop_failed(context)
                return False
            return await self._run_bounded_room_stop(context, self._handle_im_stop_inner(context, "", partner=press))
        finally:
            log_partner_stop(context.platform, (context.platform_specific or {}).get("is_dm"), press.outcome)

    async def _confirm_partner_stop(self, context: MessageContext) -> None:
        """Mark the command itself: the stopped work may have begun on the page or in another room."""
        state = _ROOM_STOP_STATE.get()
        if state is not None:
            state.closed = True  # It did stop, so a slow app must not make the timeout say "couldn't confirm".
        try:
            # Slack's native slash leaves no message to mark.
            if not _is_slack_slash_command(context) and await asyncio.wait_for(
                self._get_im_client(context).add_reaction(context, context.message_id, STOPPED_REACTION_EMOJI),
                _STOP_REACTION_SECONDS,
            ):
                return
        except Exception:
            logger.debug("Could not mark a partner Stop command", exc_info=True)
        if state is not None:
            state.closed = False
        try:
            await self._say_stop(context, self._t("command.stop.partnerStopped"))
        except Exception:
            logger.warning("Failed to confirm a partner Stop", exc_info=True)

    async def _handle_im_stop_inner(self, context: MessageContext, args: str, *, partner: _PartnerStop | None = None) -> bool:
        payload = context.platform_specific or {}
        sid = partner.sid if partner else payload.get("agent_session_id")
        gate = getattr(self.controller, "session_turns", None)
        owned = bool(partner)
        wait_may_exist = False
        lookup_failed = False
        if not sid and gate is not None:
            try:
                # A slash trigger is not a thread root. Look up only an existing
                # binding; resolving a new target could create or rebind a Session.
                room = replace(context, message_id=None) if _is_slack_slash_command(context) else context
                anchor = self.controller.session_handler.get_base_session_id(room)
                from core.services.agent_run_target import find_existing_session_for_context

                existing = await asyncio.to_thread(
                    find_existing_session_for_context,
                    room,
                    controller=self.controller,
                    base_session_id=anchor,
                    engine=gate._sqlite_engine(),
                )
                sid = existing and existing["id"]
                self._note_stop_backend(existing.get("agent_backend") if isinstance(existing, dict) else None)
            except Exception:
                logger.warning("Turn lookup failed during IM Stop")
                wait_may_exist = True
                lookup_failed = True
        if not partner and sid and gate is not None:
            try:
                has_wait = bool(await gate.has_quota_wait(sid))
            except Exception:
                logger.warning("Turn lookup failed during IM Stop")
                wait_may_exist = True
                owned = True
            else:
                if has_wait:
                    wait_may_exist = True
                    owned = True
                else:
                    try:
                        owned = bool(await gate._has_active_durable_turn_async(sid))
                    except Exception:
                        logger.warning("Turn lookup failed during IM Stop")
                        owned = True
        if self._room_stop_closed():
            return False
        if owned or lookup_failed:
            result = None
            cancel_error = lookup_failed
            if not lookup_failed:
                try:
                    result = await gate.cancel(sid, person_stop=True, wait_for_interrupt=True)
                except Exception:
                    logger.warning("Durable turn cancel failed during IM Stop", exc_info=True)
                    cancel_error = True
            # A partner has no channel-local Agent to fall back to, or /new.
            if partner and (not isinstance(result, dict) or not result.get("ok") or result.get("joined_existing_interrupt")):
                if isinstance(result, dict) and result.get("code") == "not_in_flight":
                    partner.outcome = "idle"
                    await self._say_stop(context, self._t("command.stop.partnerIdle"))
                else:
                    await self._say_stop_failed(context)
                return False
            if not cancel_error:
                if isinstance(result, dict) and result.get("ok"):
                    if partner:
                        partner.outcome = "stopped"
                    if result.get("joined_existing_interrupt") is True:
                        logger.warning("IM Stop joined an unconfirmed interrupt for session=%s", sid)
                        if not (context.platform_specific or {}).get("suppress_stop_no_active_notice"):
                            try:
                                await self._say_stop_failed(context, result.get("backend"))
                            except Exception:
                                logger.warning("Failed to send IM joined-interrupt stop notice", exc_info=True)
                    elif "successor_running" in result:
                        # Never the status alone: a Stop that worked can answer "stale_released" too.
                        if partner:
                            partner.outcome = "late"
                        await self._say_stop_came_late(
                            context, successor_running=result["successor_running"] is True,
                            idle_context=context if partner else self._get_channel_context(context),
                            idle_key=("command.stop.partnerIdle" if partner else
                                      "command.stop.noActiveSessionSlackSlash" if _is_slack_slash_command(context)
                                      else "command.stop.noActiveSession"),
                        )
                        return False
                    elif (
                        result.get("status") == "canceled"
                        and not result.get("interrupt_accepted")
                        and not (context.platform_specific or {}).get("suppress_stop_no_active_notice")
                    ):
                        try:
                            if partner:
                                partner.outcome = "wait_ended"
                            await self._say_stop(context if partner else self._get_channel_context(context), self._t("command.stop.waitCanceled"))
                        except Exception:
                            logger.warning("Failed to send IM wait-stop confirmation", exc_info=True)
                    if partner and partner.outcome == "stopped" and not self._room_stop_closed():
                        await self._confirm_partner_stop(context)
                    return True
                code = result.get("code") if isinstance(result, dict) else None
                reason = result.get("reason") if isinstance(result, dict) else None
                if code == "not_in_flight":
                    return False if self._room_stop_closed() else bool(await self.handle_stop(context, args))
                if (
                    reason == "quota_wait_not_canceled"
                    or (isinstance(result, dict) and result.get("interrupt_accepted"))
                    or code != "stop_failed"
                ):
                    backend = result.get("backend") if isinstance(result, dict) else None
                    logger.warning(
                        "IM Stop failed for session=%s (code=%s, reason=%s, backend=%s)",
                        sid,
                        code,
                        reason,
                        backend,
                    )
                    await self._say_stop_failed(context, backend)
                    return False
            # Fall back to the in-memory Stop path when room lookup failed, or
            # durable cancel raised or returned stop_failed without
            # an accepted interrupt or an unretired quota wait. Suppress
            # handle_stop's own notices so we never report noActiveSession or
            # send two answers.
            if self._room_stop_closed():
                return False
            had_payload = context.platform_specific is not None
            had_suppress = had_payload and "suppress_stop_no_active_notice" in context.platform_specific
            prev_suppress = context.platform_specific.get("suppress_stop_no_active_notice") if had_suppress else None
            if context.platform_specific is None:
                context.platform_specific = {}
            context.platform_specific["suppress_stop_no_active_notice"] = True
            try:
                stopped = bool(await self.handle_stop(context, args))
            except Exception:
                logger.warning("Fallback IM Stop failed", exc_info=True)
                stopped = False
            finally:
                if context.platform_specific is not None:
                    if had_suppress:
                        context.platform_specific["suppress_stop_no_active_notice"] = prev_suppress
                    else:
                        context.platform_specific.pop("suppress_stop_no_active_notice", None)
                        if not had_payload and not context.platform_specific:
                            context.platform_specific = None
            if stopped and not wait_may_exist:
                return True
            failure_reason = None if stopped else (context.platform_specific or {}).get("stop_failure_reason")
            backend = result.get("backend") if isinstance(result, dict) else None
            logger.warning(
                "IM Stop failed after fallback for session=%s (lookup_failed=%s, cancel_error=%s, "
                "failure_reason=%s, code=%s, reason=%s, backend=%s)",
                sid,
                lookup_failed,
                cancel_error,
                failure_reason,
                result.get("code") if isinstance(result, dict) else None,
                result.get("reason") if isinstance(result, dict) else None,
                backend,
            )
            await self._say_stop_failed(context, backend)
            return False
        return bool(await self.handle_stop(context, args))

    async def handle_stop(self, context: MessageContext, args: str = ""):
        """Interrupt the captured Agent turn, even if its room was rebound mid-turn."""
        session_agent_backend: str | None = None
        in_room_stop = _ROOM_STOP_STATE.get() is not None
        suppress_notice = bool((context.platform_specific or {}).get("suppress_stop_no_active_notice"))
        try:
            base_session_id = self.controller.session_handler.get_base_session_id(context)
            working_path = self.controller.resolve_agent_run_target(
                context,
                base_session_id=base_session_id,
                create_session=False,
            ).workdir
            composite_key = f"{base_session_id}:{working_path}"
            payload = context.platform_specific or {}
            backend_base_session_id = str(payload.get("backend_base_session_id") or "").strip()
            backend_composite_session_id = str(payload.get("backend_composite_session_id") or "").strip()
            if backend_base_session_id:
                base_session_id = backend_base_session_id
            if backend_composite_session_id:
                composite_key = backend_composite_session_id
            session_key = self._get_session_key(context)
            # Stop the backend the turn actually ran on. The web Chat cancel path
            # hands in the turn's captured context, which carries the session's
            # chosen agent in ``agent_session_target``; honor that backend before
            # the generic per-context resolution. Otherwise, if the Chat header
            # switched the session's agent mid-stream, Stop would resolve the new
            # (or default) backend and ``handle_stop`` returns False while the
            # real turn keeps running. IM ``/stop`` carries no
            # ``agent_session_target`` and falls back to the generic resolver, so
            # its behavior is unchanged.
            session_target = payload.get("agent_session_target")
            session_agent_backend = (
                str(session_target["agent_backend"])
                if isinstance(session_target, dict) and session_target.get("agent_backend")
                else None
            )
            agent_name = session_agent_backend or self.controller.resolve_agent_for_context(context)
            req_context = replace(context, platform_specific={**payload, "suppress_stop_no_active_notice": True}) if in_room_stop and not suppress_notice else context
            request = AgentRequest(
                context=req_context,
                message="stop",
                user_message="",
                working_path=working_path,
                base_session_id=base_session_id,
                composite_session_id=composite_key,
                session_key=session_key,
            )

            handled = await self.controller.agent_service.handle_stop(agent_name, request)
            if not handled and request.stop_failure_reason:
                if context.platform_specific is None:
                    context.platform_specific = {}
                context.platform_specific["stop_failure_reason"] = request.stop_failure_reason
            if not handled and not suppress_notice:
                from modules.agents.service import STALE_STOP_REASONS

                if in_room_stop and request.stop_failure_reason and request.stop_failure_reason not in STALE_STOP_REASONS:
                    await self._say_stop_failed(context, agent_name)
                else:
                    no_active_key = (
                        "command.stop.noActiveSessionSlackSlash"
                        if _is_slack_slash_command(context)
                        else "command.stop.noActiveSession"
                    )
                    await self._say_stop(self._get_channel_context(context), f"ℹ️ {self._t(no_active_key)}")
            # Return whether the backend actually interrupted a turn, so callers
            # like web ``send-now`` can confirm the stop before cutting in a queued
            # turn (a falsy result means nothing was interrupted).
            return bool(handled)

        except Exception as e:
            logger.error(f"Error sending stop command: {e}", exc_info=True)
            if not suppress_notice:
                await self._say_stop_failed(context, session_agent_backend)
            return False
