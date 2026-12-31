"""Base classes and data structures for IM platform abstraction"""

import asyncio
import logging
from abc import ABC, abstractmethod
from contextvars import ContextVar
from typing import Optional, Callable, Dict, Any, List, Tuple, Literal, cast
from dataclasses import dataclass, field

from core.delivery_target import MessageKind

from .connected_account import AccountStatus
from .download_target import open_download_target

logger = logging.getLogger(__name__)

#: Where a message came in, as its adapter orders it: the channel, the thread the app itself names or none, and the person.
#: ``MessageContext.thread_id`` is no such name: it is the message's own id where the answer is to open a thread.
INBOUND_ROOM: ContextVar[Optional[str]] = ContextVar("inbound_room", default=None)


class SendRejected(RuntimeError):
    """Definitive refusal, distinct from an ambiguous transport failure."""


class RoomNotBound(SendRejected):
    """Native destination does not match the enabled route."""


# Data structures for platform-agnostic messaging
@dataclass
class FileAttachment:
    """Platform-agnostic file attachment"""

    name: str  # File name
    mimetype: str  # MIME type (e.g., "image/png", "application/pdf")
    url: Optional[str] = None  # URL to download the file (platform-specific)
    content: Optional[bytes] = None  # Downloaded file content
    local_path: Optional[str] = None  # Local path after download
    size: Optional[int] = None  # File size in bytes
    media_token: Optional[str] = None  # Session-scoped upload identity, before model snapshotting
    media_topic_id: Optional[str] = None  # A private upload keeps its owner through model snapshotting


@dataclass
class FileDownloadResult:
    """Result for downloading a remote attachment to a local path."""

    success: bool
    error: Optional[str] = None
    failure_reason: Optional[Literal["file_too_large"]] = None


@dataclass
class MessageContext:
    """Platform-agnostic message context"""

    user_id: str
    channel_id: str
    platform: Optional[str] = None
    thread_id: Optional[str] = None
    message_id: Optional[str] = None
    platform_specific: Optional[Dict[str, Any]] = None
    files: Optional[List[FileAttachment]] = None  # List of file attachments
    # Inbound adapters set this only after classifying their native event.
    # None is intentionally fail-closed for capture and commands.
    is_original_human_text: Optional[bool] = None
    # Attachment turns use a separate native-event classification so adding
    # files never widens the existing ordinary-text contract.
    is_original_human_attachment: Optional[bool] = None
    message_kind: MessageKind = "unknown"
    # One-shot, process-local receipt for transports that checkpoint input.
    # Never put it in platform_specific (which can be persisted or replayed).
    on_inbound_result: Optional[Callable[[bool], None]] = field(default=None, repr=False, compare=False)
    inbound_retry_available: bool = field(default=False, repr=False, compare=False)

    def resolve_inbound(self, *, received: bool) -> None:
        callback, self.on_inbound_result = self.on_inbound_result, None
        if callback is not None:
            callback(received)


@dataclass
class InlineButton:
    """Platform-agnostic inline button"""

    text: str
    callback_data: str


@dataclass
class InlineKeyboard:
    """Platform-agnostic inline keyboard"""

    buttons: list[list[InlineButton]]  # 2D array for row/column layout


# Configuration base class
@dataclass
class BaseIMConfig(ABC):
    """Abstract base class for IM platform configurations"""

    # Optional outbound proxy used by the platform's HTTP transport.
    # Schemes: socks5://, socks4://, http://, https://. When unset, the
    # adapter may fall back to a system SOCKS proxy via vibe.proxy.
    # Lark/Feishu's message calls and long connection connect directly and
    # ignore this field with a logged warning.
    proxy_url: Optional[str] = None

    @abstractmethod
    def validate(self) -> None:
        """Validate the configuration

        Raises:
            ValueError: If configuration is invalid
        """
        pass

    def validate_required_string(self, value: Optional[str], field_name: str) -> None:
        """Helper method to validate required string fields

        Args:
            value: The value to validate
            field_name: Name of the field for error messages

        Raises:
            ValueError: If value is None or empty
        """
        if not value or not value.strip():
            raise ValueError(f"{field_name} is required and cannot be empty")

    def validate_optional_int(self, value: Optional[str], field_name: str) -> Optional[int]:
        """Helper method to validate and convert optional integer fields

        Args:
            value: String value to convert
            field_name: Name of the field for error messages

        Returns:
            Converted integer or None

        Raises:
            ValueError: If value is not a valid integer
        """
        if value is None or value == "":
            return None

        try:
            return int(value)
        except ValueError:
            raise ValueError(f"{field_name} must be a valid integer, got: {value}")


# IM Client base class
class BaseIMClient(ABC):
    """Abstract base class for IM platform clients"""

    def __init__(self, config: BaseIMConfig):
        self.config = config
        self._account = AccountStatus()
        # Initialize callback storage
        self.on_message_callback: Optional[Callable] = None
        self.on_command_callbacks: Dict[str, Callable] = {}
        self.on_callback_query_callback: Optional[Callable] = None
        # Platform-specific formatter will be set by subclasses
        self.formatter: Optional[Any] = None
        self._stop_tasks: set[Any] = set()
        self._scoped_stop_tasks: Dict[str, set[Any]] = {}

    @property
    def connected_account(self) -> dict[str, str] | None:
        return self._account.value

    def get_default_parse_mode(self) -> Optional[str]:
        """Get the default parse mode for this platform

        Returns:
            Default parse mode string for the platform
        """
        # Default implementation - subclasses should override
        return None

    def should_use_thread_for_reply(self) -> bool:
        """Check if this platform uses threads for replies

        Returns:
            True if platform uses threads (like Slack), False otherwise
        """
        # Default implementation - subclasses should override
        return False

    def supports_message_editing(self, context: Optional[MessageContext] = None) -> bool:
        """Whether sent messages can be edited after delivery."""
        return True

    def verify_stopped(self) -> bool:
        """Return whether adapter-owned runtime resources have stopped.

        ``MultiIMClient.remove_client`` joins the adapter's top-level runtime
        thread. Adapters that start nested SDK/runtime threads should override
        this so hot-remove can fail instead of silently leaking callbacks.
        """
        return True

    def should_use_thread_for_dm_session(self) -> bool:
        """Check if DM conversations should use thread-based session IDs.

        Platforms differ here: some DMs support thread/topic replies, while
        others only have a flat DM timeline.
        """
        return False

    def should_use_message_id_for_channel_session(self, context: Optional[MessageContext] = None) -> bool:
        """Whether non-thread channel messages should default to per-message sessions."""
        return True

    def is_scheduled_thread_active(self, channel_id: Optional[str], thread_id: Optional[str]) -> bool:
        """Return whether a thread is active for the synthetic scheduled owner."""
        sessions = getattr(self, "sessions", None)
        if not sessions or not channel_id or not thread_id:
            return False
        exact_checker = getattr(sessions, "is_thread_active_for_user", None)
        if not callable(exact_checker) or not exact_checker("scheduled", channel_id, thread_id):
            return False
        # A scheduled Agent can keep its own thread open, never address a Bot
        # on behalf of an unmentioned sender in Slack, Lark or Discord.
        from core.message_context import bound_bot_handle

        manager = getattr(self, "settings_manager", None)
        room = MessageContext("", channel_id, getattr(manager, "platform", None), thread_id)
        return not bound_bot_handle(room, manager)

    async def prepare_turn_context(self, context: MessageContext, source: str) -> MessageContext:
        """Allow IM adapters to adjust reply topology for a turn source.

        `source` is one of the higher-level inbound turn types such as
        ``human`` or ``scheduled``.
        """
        return context

    @staticmethod
    def extract_command_action(text: str, allow_plain_bind: bool = False) -> str:
        """Extract command action name from slash command text.

        Examples:
            "/settings" -> "settings"
            "/setcwd /tmp" -> "set_cwd"
            "bind abc123" -> "bind" (when ``allow_plain_bind`` is True)
            "hello" -> ""
        """
        parsed = BaseIMClient.parse_text_command(text, allow_plain_bind=allow_plain_bind)
        return parsed[0] if parsed else ""

    @staticmethod
    def parse_text_command(text: str, allow_plain_bind: bool = False) -> Optional[Tuple[str, str]]:
        """Parse slash-style command text.

        Returns:
            (command, args) when ``text`` starts with ``/`` and contains a
            non-empty command; otherwise ``None``.
        """
        if not text:
            return None
        stripped = text.strip()
        if not stripped:
            return None

        parts = stripped.split(maxsplit=1)
        head = parts[0]
        args = parts[1] if len(parts) > 1 else ""

        if head.startswith("/"):
            command = head[1:]
            if not command:
                return None
            if command == "setcwd":
                command = "set_cwd"
            return command, args

        if allow_plain_bind and head == "bind":
            return "bind", args

        return None

    def should_allow_plain_bind(self, *, user_id: str, is_dm: bool, settings_manager: Any = None) -> bool:
        """Allow bare ``bind <code>`` only for unbound DM users.

        This keeps normal conversations unchanged for already-bound users while
        working around platforms like Slack that reserve leading ``/`` in DMs.
        """
        if not is_dm:
            return False

        manager = settings_manager or getattr(self, "settings_manager", None)
        if manager is None:
            return True

        try:
            return not manager.is_bound_user(user_id)
        except Exception:
            logger.debug("Falling back to disabled plain bind alias", exc_info=True)
            return False

    async def _run_stop(self, context: MessageContext, handler: Callable[..., Any], args: str) -> None:
        """Only an authorized Stop callback may send the fallback notice."""
        try:
            await handler(context, args)
        except Exception:
            logger.exception("%s stop command failed", type(self).__name__)
            try:
                await self.send_message(context, self._t("error.stopFailedShort", channel_id=context.channel_id))
            except Exception:
                logger.warning("Failed to send stop error notice", exc_info=True)

    def _spawn_scoped_stop(self, scope_key: str, coro) -> asyncio.Task:
        if not hasattr(self, "_stop_tasks"):
            self._stop_tasks = set()
        if not hasattr(self, "_scoped_stop_tasks"):
            self._scoped_stop_tasks = {}
        task = asyncio.create_task(coro)
        self._stop_tasks.add(task)
        scoped = self._scoped_stop_tasks.setdefault(scope_key, set())
        scoped.add(task)

        def finished(done: asyncio.Task) -> None:
            self._stop_tasks.discard(done)
            scoped.discard(done)
            if not scoped:
                self._scoped_stop_tasks.pop(scope_key, None)

        task.add_done_callback(finished)
        return task

    async def _wait_scoped_stops(self, scope_key: str) -> None:
        if pending := tuple(getattr(self, "_scoped_stop_tasks", {}).get(scope_key, ())):
            from core.session_turns import SessionTurnManager

            await asyncio.wait(pending, timeout=SessionTurnManager.END_ANSWER_SECONDS)

    @staticmethod
    def _is_inline_stop(text: str, thread: bool) -> bool:
        return thread and text.strip().lower() in {"stop", "/stop"}

    @classmethod
    def is_stop_word(cls, context: MessageContext, text: str) -> bool:
        """A message that is a Stop, on the text without the mention. The controller asks the same, to keep the next one behind it."""
        return cls._is_inline_stop((context.platform_specific or {}).get("control_text", text), bool(context.thread_id))

    async def _order_inbound(self, scope_key: str, text: str, dispatch: Callable, *args, threaded: bool = True) -> None:
        """Register before identity/room lookups, without changing auth or callback selection.

        Each event already has its own task. Keep it responsible for handing its Stop
        over; only ordinary messages wait here for earlier Stops in the same scope.
        From then on the controller keeps the order (``Controller._behind_stops``).
        """
        INBOUND_ROOM.set(scope_key)
        command = self.extract_command_action(text)
        if command == "stop" or self._is_inline_stop(text, threaded):
            await self._spawn_scoped_stop(scope_key, dispatch(*args))
            return
        if command not in getattr(self, "on_command_callbacks", ()):
            await self._wait_scoped_stops(scope_key)
        await dispatch(*args)

    async def _dispatch_message(self, context: MessageContext, text: str) -> None:
        callback = getattr(self, "on_message_callback", None)
        if not callback:
            return
        if self.is_stop_word(context, text):
            await self._run_stop(context, callback, text)
        else:
            await callback(context, text)

    async def dispatch_text_command(self, context: MessageContext, text: str, allow_plain_bind: bool = False) -> bool:
        """Dispatch slash-style text command if registered.

        Returns ``True`` if a matching command handler ran.
        """
        parsed = self.parse_text_command(text, allow_plain_bind=allow_plain_bind)
        if not parsed:
            return False
        command, args = parsed
        handler = getattr(self, "on_command_callbacks", {}).get(command)
        if not handler:
            return False
        if command == "stop":
            await self._run_stop(context, handler, args)
        else:
            await handler(context, args)
        return True

    async def authorize_message(self, *, message_id, reply_thread=None, stop_text=None, **kwargs):
        """Bind denials stay final. Answer just the one control in a partner room."""
        from core.auth import AuthResult
        from core.partner_stop import log_partner_stop

        text = kwargs.get("text", "") if stop_text is None else stop_text
        thread = kwargs.get("thread_id") or reply_thread
        stop = (kwargs.get("action") == "stop" or self.extract_command_action(text) == "stop"
                or self._is_inline_stop(text, bool(thread)))
        error = None
        try:
            result = self.check_authorization(**kwargs)
        except Exception as exc:
            if not stop:
                raise
            error, result = exc, AuthResult(False, "lookup_failed")
        if not stop or result.allowed or result.denial not in {"not_bound_channel", "unbound_dm", "lookup_failed"}:
            return result

        # Read the same snapshot, even when refresh failed. Never authorize from it.
        manager = kwargs["settings_manager"]
        platform, store = manager.platform, manager.store
        dm, user, channel = kwargs["is_dm"], kwargs["user_id"], kwargs["channel_id"]
        row = (store.get_user(user, platform=platform) if dm else
               store.find_effective_channel(channel, thread_id=kwargs.get("thread_id"), platform=platform))
        if not row or not row.routing.bot_handle or not (dm or row.enabled):
            if error:
                raise error
            return result
        from core.handlers.message_handler import MessageHandler

        ctx = MessageContext(user, channel, platform, reply_thread, message_id, platform_specific={"is_dm": dm})
        if not message_id or manager.sessions.try_record_processed_message(
            *MessageHandler._processed_message_dedup_keys(ctx, str(reply_thread or message_id), str(message_id))
        ):
            log_partner_stop(platform, dm, "denied")
            await self.send_message(ctx, self.build_auth_denial_text("partner_stop", channel))
        return AuthResult(False, "answered")

    def check_authorization(
        self,
        *,
        user_id: str,
        channel_id: str,
        thread_id: Optional[str] = None,
        is_dm: bool,
        text: str = "",
        action: str = "",
        settings_manager: Any = None,
    ):
        """Run centralized auth with shared action extraction logic."""
        from core.auth import check_auth

        allow_plain_bind = self.should_allow_plain_bind(
            user_id=user_id,
            is_dm=is_dm,
            settings_manager=settings_manager,
        )
        resolved_action = action or self.extract_command_action(text, allow_plain_bind=allow_plain_bind)
        return check_auth(
            user_id=user_id,
            channel_id=channel_id,
            thread_id=thread_id,
            is_dm=is_dm,
            platform=getattr(settings_manager, "platform", None),
            action=resolved_action,
            settings_manager=settings_manager,
        )

    def build_auth_denial_text(self, denial: str, channel_id: Optional[str] = None) -> Optional[str]:
        """Build a localized denial message from centralized auth result.

        Keeps denial copy in one place so IM implementations only handle
        delivery mechanics (how to send), not message wording/branching.
        """

        def _translate(key: str, **kwargs) -> str:
            translator = getattr(self, "_t", None)
            if callable(translator):
                typed_translator = cast(Callable[..., str], translator)
                try:
                    return typed_translator(key, channel_id, **kwargs)
                except TypeError:
                    return typed_translator(key, **kwargs)
            from vibe.i18n import t as i18n_t

            return i18n_t(key, "en", **kwargs)

        if denial == "partner_stop":
            return _translate("command.stop.partnerAdminOnly")
        if denial == "unbound_dm":
            return _translate("bind.dmNotBound")
        if denial == "unauthorized_channel":
            return f"❌ {_translate('error.channelNotEnabled')}"
        if denial == "not_admin":
            return _translate("permission.adminOnly")
        return None

    @abstractmethod
    async def send_message(
        self,
        context: MessageContext,
        text: str,
        parse_mode: Optional[str] = None,
        reply_to: Optional[str] = None,
        subtext: Optional[str] = None,
    ) -> Optional[str]:
        """Send a text message

        ``subtext`` is an optional de-emphasized footer (concise status bubble):
        platforms that support it (Slack context block, Discord ``-#``) render it
        as small secondary text; others may ignore it. Only ever passed on the
        Slack/Discord concise status path.

        Args:
            context: Message context (channel, thread, etc)
            text: Message text
            parse_mode: Optional formatting mode (markdown, html, etc)
            reply_to: Optional message ID to reply to

        Returns:
            Message ID of sent message, or None when not delivered
        """
        pass

    @abstractmethod
    async def send_message_with_buttons(
        self,
        context: MessageContext,
        text: str,
        keyboard: InlineKeyboard,
        parse_mode: Optional[str] = None,
        subtext: Optional[str] = None,
    ) -> Optional[str]:
        """Send a message with inline buttons

        Args:
            context: Message context
            text: Message text
            keyboard: Inline keyboard configuration
            parse_mode: Optional formatting mode
            subtext: Optional de-emphasized footer (see send_message); only passed
                by status-bubble platforms, so non-bubble adapters need not accept it.

        Returns:
            Message ID of sent message, or None when not delivered
        """
        pass

    async def upload_markdown(
        self,
        context: MessageContext,
        title: str,
        content: str,
        filetype: str = "markdown",
    ) -> str:
        """Upload markdown content as a file (optional per platform)."""
        raise NotImplementedError

    async def upload_file_from_path(
        self,
        context: MessageContext,
        file_path: str,
        title: Optional[str] = None,
    ) -> str:
        """Upload a local file to the conversation (optional per platform).

        Args:
            context: Message context (channel, thread, etc)
            file_path: Absolute path to the local file
            title: Display title (defaults to the file basename)

        Returns:
            File ID or empty string on failure
        """
        raise NotImplementedError

    async def upload_image_from_path(
        self,
        context: MessageContext,
        file_path: str,
        title: Optional[str] = None,
    ) -> str:
        """Upload a local image to the conversation (optional per platform).

        Default behavior falls back to ``upload_file_from_path`` so platforms
        without native image upload support still deliver the attachment.
        """
        return await self.upload_file_from_path(context, file_path, title=title)

    def shows_title(self, title: str, file_path: str, *, is_image: bool) -> bool:
        """Whether whoever gets the file reads its title there. Only then can the words go without it (``without_file_lines``)."""
        return False

    async def upload_video_from_path(
        self,
        context: MessageContext,
        file_path: str,
        title: Optional[str] = None,
    ) -> str:
        """Upload a local video to the conversation.

        Default behavior falls back to ``upload_file_from_path`` so platforms
        without native video support still deliver the attachment.
        """

        return await self.upload_file_from_path(context, file_path, title=title)

    async def download_file(
        self,
        file_info: Dict[str, Any],
        max_bytes: Optional[int] = None,
        timeout_seconds: int = 30,
    ) -> Optional[bytes]:
        """Download a remote file into memory (optional per platform)."""
        raise NotImplementedError

    async def download_file_to_path(
        self,
        file_info: Dict[str, Any],
        target_path: str,
        max_bytes: Optional[int] = None,
        timeout_seconds: int = 30,
        target_fd: Optional[int] = None,
    ) -> FileDownloadResult:
        """Download a remote file directly to a local path.

        Platforms can override this to stream large files directly to disk.
        The default implementation falls back to ``download_file`` and writes
        the bytes afterward, which is less memory-efficient but preserves
        compatibility.
        """
        content = await self.download_file(file_info, max_bytes=max_bytes, timeout_seconds=timeout_seconds)
        if content is None:
            return FileDownloadResult(False, "Download returned no content")

        try:
            with open_download_target(target_path, target_fd=target_fd) as file_obj:
                file_obj.write(content)
        except Exception as err:
            return FileDownloadResult(False, f"Failed to write downloaded file: {err}")
        return FileDownloadResult(True)

    @abstractmethod
    async def edit_message(
        self,
        context: MessageContext,
        message_id: str,
        text: Optional[str] = None,
        keyboard: Optional[InlineKeyboard] = None,
        parse_mode: Optional[str] = None,
        subtext: Optional[str] = None,
    ) -> bool:
        """Edit an existing message

        Args:
            context: Message context
            message_id: ID of message to edit
            text: New text (if provided)
            keyboard: New keyboard (if provided)
            parse_mode: Optional formatting mode (markdown, html, etc)
            subtext: Optional de-emphasized footer (see send_message); platforms
                that don't support it may ignore it.

        Returns:
            Success status
        """
        pass

    async def delete_message(self, context: MessageContext, message_id: str) -> bool:
        """Delete a previously-sent message.

        Default is a no-op returning ``False`` for platforms that cannot delete
        (callers must treat ``False`` as "not deleted" and fall back). Platforms
        that support deletion override this; ``PlatformCapabilities.
        supports_message_deletion`` advertises support without a probe call.
        """
        return False

    async def remove_inline_keyboard(
        self,
        context: MessageContext,
        message_id: str,
        text: Optional[str] = None,
        parse_mode: Optional[str] = None,
    ) -> bool:
        """Remove inline keyboard / actions from a message."""
        if text is None:
            return await self.edit_message(context, message_id, keyboard=None)
        return await self.edit_message(
            context,
            message_id,
            text=text,
            keyboard=None,
            parse_mode=parse_mode,
        )

    async def dismiss_form_message(self, context: MessageContext) -> None:
        """Dismiss a form card message after successful submission.

        Platforms that render forms as persistent chat messages (Feishu,
        Discord) should override this to delete or replace the card so
        it doesn't remain interactive.  Platforms whose forms are
        ephemeral modals (Slack) can keep the default no-op.
        """
        pass

    @abstractmethod
    async def answer_callback(self, callback_id: str, text: Optional[str] = None, show_alert: bool = False) -> bool:
        """Answer a callback query from inline button

        Args:
            callback_id: Callback query ID
            text: Optional notification text
            show_alert: Show as alert popup

        Returns:
            Success status
        """
        pass

    @abstractmethod
    def register_handlers(self):
        """Register platform-specific message and command handlers"""
        pass

    @abstractmethod
    def run(self):
        """Start the bot/client"""
        pass

    async def shutdown(self) -> None:
        """Best-effort async shutdown for platform resources."""
        return None

    @abstractmethod
    async def get_user_info(self, user_id: str) -> Dict[str, Any]:
        """Get information about a user

        Args:
            user_id: Platform-specific user ID

        Returns:
            User information dict
        """
        pass

    @abstractmethod
    async def get_channel_info(self, channel_id: str) -> Dict[str, Any]:
        """Get information about a channel/chat

        Args:
            channel_id: Platform-specific channel ID

        Returns:
            Channel information dict
        """
        pass

    def register_callbacks(
        self,
        on_message: Optional[Callable] = None,
        on_command: Optional[Dict[str, Callable]] = None,
        on_callback_query: Optional[Callable] = None,
        **kwargs,
    ):
        """Register callback functions for different events

        Args:
            on_message: Callback for text messages
            on_command: Dict of command callbacks
            on_callback_query: Callback for button clicks
            **kwargs: Additional platform-specific callbacks
        """
        self.on_message_callback = on_message
        self.on_command_callbacks = on_command or {}
        self.on_callback_query_callback = on_callback_query

        # Store any additional callbacks
        for key, value in kwargs.items():
            setattr(self, f"{key}_callback", value)

    def log_error(self, message: str, exception: Optional[Exception] = None):
        """Standardized error logging

        Args:
            message: Error message
            exception: Optional exception to log
        """
        if exception:
            logger.error(f"{message}: {exception}")
        else:
            logger.error(message)

    def log_info(self, message: str):
        """Standardized info logging

        Args:
            message: Info message
        """
        logger.info(message)

    async def add_reaction(self, context: MessageContext, message_id: str, emoji: str) -> bool:
        """Add a reaction to an existing message.

        Default implementation returns False (unsupported).
        """
        return False

    async def remove_reaction(self, context: MessageContext, message_id: str, emoji: str) -> bool:
        """Remove a reaction from an existing message.

        Default implementation returns False (unsupported).
        """
        return False

    async def send_typing_indicator(self, context: MessageContext) -> bool:
        """Start or refresh a typing indicator for the current conversation."""

        return False

    async def clear_typing_indicator(self, context: MessageContext) -> bool:
        """Clear a previously started typing indicator for the conversation."""

        return False

    async def run_on_client_loop(self, coro):
        """Run a coroutine on the platform client's preferred event loop."""

        return await coro

    async def send_dm(self, user_id: str, text: str, **kwargs) -> Optional[str]:
        """Send a direct message to a user by their platform user ID.

        This is a convenience method for sending DMs without requiring a
        pre-existing MessageContext.  Subclasses should override with
        platform-specific DM-open + send logic.

        Args:
            user_id: Platform-specific user ID
            text: Message text
            **kwargs: Additional platform-specific arguments (e.g. blocks for Slack)

        Returns:
            Message ID of the sent message, or None on failure
        """
        logger.warning("send_dm not implemented for this platform")
        return None

    @abstractmethod
    def format_markdown(self, text: str) -> str:
        """Format markdown text for the specific platform

        Args:
            text: Text with common markdown formatting

        Returns:
            Platform-specific formatted text
        """
        pass
