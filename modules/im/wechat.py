"""WeChat personal messaging adapter via iLink bot protocol.

Implements BaseIMClient for WeChat using HTTP long-poll for inbound messages
and HTTP POST for outbound messages, with CDN upload/download for media.
"""

import asyncio
from concurrent.futures import Future
import json
import logging
import os
import re
import tempfile
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Dict, List, Optional, Set

if TYPE_CHECKING:
    import aiohttp
import base64

from .base import (
    SendRejected,
    BaseIMClient,
    BaseIMConfig,
    FileAttachment,
    FileDownloadResult,
    InlineKeyboard,
    MessageContext,
)
from config.atomic_io import write_atomic
from config.paths import get_state_dir
from core.live_database_files import DatabaseReadDenied
from vibe.i18n import t as i18n_t
from vibe.proxy import resolve_proxy
from modules.im import wechat_api as _wechat_api_mod
from modules.im.wechat_api import __getattr__ as __getattr__  # lazy aiohttp patch point
from modules.im import wechat_cdn as _wechat_cdn_mod
from modules.im.message_facts import (
    is_original_human_wechat_attachment,
    is_original_human_wechat_text,
    wechat_message_kind,
)
from modules.im.formatters.base_formatter import (
    hold_markdown_escapes,
    restore_held,
)
from modules.im.formatters.wechat_formatter import WeChatFormatter

logger = logging.getLogger(__name__)


class _WeChatPrepareRejected(SendRejected):
    """iLink explicitly refused to prepare a text message (not a transport timeout)."""


def _raise_if_wechat_api_error(resp: Optional[Dict[str, Any]], action: str) -> None:
    """Treat missing `ret` as success; raise only on explicit API errors."""

    if resp is None:
        raise RuntimeError(f"WeChat {action} failed: empty response")

    ret = resp.get("ret")
    errcode = resp.get("errcode")
    if ret in (None, 0) and errcode in (None, 0):
        return

    code = errcode if errcode not in (None, 0) else ret
    errmsg = resp.get("errmsg") or resp.get("msg", "")
    raise SendRejected(f"WeChat {action} failed: code={code} errmsg={errmsg}")


def _get_wechat_error_code(resp: Optional[Dict[str, Any]]) -> Any:
    if not resp:
        return None
    errcode = resp.get("errcode")
    if errcode not in (None, 0):
        return errcode
    return resp.get("ret")


def _is_session_expired_code(code: Any) -> bool:
    return str(code) == str(_SESSION_EXPIRED_ERRCODE)


def _get_updates_error_code(resp: Optional[Dict[str, Any]]) -> Any:
    code = _get_wechat_error_code(resp)
    return code if code not in (None, 0) else None


def _require_outbound_recipient(context: MessageContext) -> str:
    """Return the iLink recipient, or raise before an empty id can leave this process."""
    raw = getattr(context, "user_id", None)
    user_id = str(raw).strip() if raw is not None else ""
    if not user_id:
        raise ValueError("WeChat outbound send rejected: empty recipient user_id")
    return user_id


# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

_POLL_TIMEOUT_MS = 35000
_MIN_POLL_TIMEOUT_MS = 5000
_MAX_POLL_TIMEOUT_MS = 60000
_SHORT_RETRY_SECONDS = 2
_LONG_RETRY_SECONDS = 30
_MAX_CONSECUTIVE_FAILURES = 3
_RECEIVE_DRAIN_SECONDS = 1.5  # Inside MultiIMClient's two-second thread join.
_MAX_RECEIVE_ATTEMPTS = 5  # 2 + 4 + 8 + 16 seconds for transient failures before skipping one item.
_DEDUP_SET_MAX = 1000


def _wechat_declared_size_exceeds(file_info: Dict[str, Any], max_bytes: int | None) -> bool:
    if max_bytes is None:
        return False
    cdn_info = file_info.get("cdn_info")
    cdn_info = cdn_info if isinstance(cdn_info, dict) else {}
    wechat_item = file_info.get("wechat_item")
    wechat_item = wechat_item if isinstance(wechat_item, dict) else {}
    plaintext_values = (
        file_info.get("size"),
        cdn_info.get("file_size"),
        wechat_item.get("len"),
    )
    ciphertext_values = (
        cdn_info.get("file_size_ciphertext"),
        wechat_item.get("file_size_ciphertext"),
        wechat_item.get("mid_size"),
        wechat_item.get("video_size"),
    )
    for value in plaintext_values:
        size = _nonnegative_size(value)
        if size is not None and size > max_bytes:
            return True
    ciphertext_limit = _wechat_cdn_mod.aes_ecb_padded_size(max_bytes)
    for value in ciphertext_values:
        size = _nonnegative_size(value)
        if size is not None and size > ciphertext_limit:
            return True
    return False


def _nonnegative_size(value: object) -> int | None:
    try:
        size = int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    return size if size >= 0 else None
_DEDUP_CLEAN_INTERVAL_SECONDS = 300
_SESSION_EXPIRED_ERRCODE = -14
_CONTEXT_TOKEN_CACHE_VERSION = 1

# Regex patterns for stripping markdown
_MD_BOLD = re.compile(r"\*\*(.+?)\*\*")
_MD_ITALIC_STAR = re.compile(r"\*(.+?)\*")
_MD_ITALIC_UNDER = re.compile(r"_(.+?)_")
_MD_STRIKETHROUGH = re.compile(r"~~(.+?)~~")
_MD_INLINE_CODE = re.compile(r"`([^`]+)`")
_MD_CODE_FENCE = re.compile(r"```[\w]*\n?(.*?)```", re.DOTALL)
_MD_LINK = re.compile(r"\[([^\]]+)\]\(([^)]+)\)")
_MD_HEADING = re.compile(r"^#{1,6}\s+", re.MULTILINE)
_MD_IMAGE = re.compile(r"!\[([^\]]*)\]\([^)]+\)")
_MD_HR = re.compile(r"^---+$", re.MULTILINE)


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------


@dataclass
class WeChatConfig(BaseIMConfig):
    """Configuration for the WeChat iLink bot adapter."""

    bot_token: str = ""
    base_url: str = "https://api.ilink.bot"
    allowed_users: List[str] = field(default_factory=list)
    proxy_url: Optional[str] = None

    def validate(self) -> None:
        self.validate_required_string(self.bot_token, "wechat.bot_token")


# ---------------------------------------------------------------------------
# Low-level iLink API helpers
# ---------------------------------------------------------------------------


def _session_options(session: Optional["aiohttp.ClientSession"]) -> dict[str, Any]:
    # Preserve the standalone API signature when no transport pool is available.
    if session is None or getattr(session, "closed", False):
        return {}
    return {"session": session}


class _WeChatAPI:
    """Thin async wrapper delegating to the ``wechat_api`` module.

    The ``wechat_api`` module contains the correctly ported iLink HTTP API
    calls (proper URLs, headers, request bodies).  This class keeps the
    same interface that the rest of ``WeChatBot`` expects.
    """

    def __init__(self, timeout_total: int = 60):
        self._timeout_total = timeout_total

    async def get_updates(
        self,
        base_url: str,
        token: str,
        sync_buf: str,
        timeout_ms: int = _POLL_TIMEOUT_MS,
        proxy: Optional[str] = None,
        *, session: Optional["aiohttp.ClientSession"] = None,
    ) -> dict:
        """Long-poll for new messages."""
        return await _wechat_api_mod.get_updates(
            base_url,
            token,
            sync_buf,
            timeout_ms=timeout_ms,
            **_session_options(session),
        )

    async def send_message(
        self,
        base_url: str,
        token: str,
        to_user_id: str,
        context_token: str,
        item_list: List[Dict[str, Any]],
        proxy: Optional[str] = None,
        *, session: Optional["aiohttp.ClientSession"] = None,
    ) -> dict:
        """Send a message (one or more items) to a user."""
        return await _wechat_api_mod.send_message(
            base_url,
            token,
            to_user_id,
            context_token,
            item_list,
            **_session_options(session),
        )

    async def send_typing(
        self,
        base_url: str,
        token: str,
        to_user_id: str,
        typing_ticket: str,
        status: int = _wechat_api_mod.TYPING_START,
        proxy: Optional[str] = None,
        *, session: Optional["aiohttp.ClientSession"] = None,
    ) -> bool:
        """Send a typing indicator (best-effort)."""
        try:
            resp = await _wechat_api_mod.send_typing(
                base_url,
                token,
                to_user_id,
                typing_ticket,
                status=status,
                **_session_options(session),
            )
            _raise_if_wechat_api_error(resp, "send_typing")
            return True
        except Exception:
            return False

    async def get_config(
        self,
        base_url: str,
        token: str,
        ilink_user_id: str,
        context_token: Optional[str] = None,
        proxy: Optional[str] = None,
        *, session: Optional["aiohttp.ClientSession"] = None,
    ) -> dict:
        """Fetch per-user WeChat bot config."""

        return await _wechat_api_mod.get_config(
            base_url,
            token,
            ilink_user_id,
            context_token=context_token,
            **_session_options(session),
        )


wechat_api = _WeChatAPI()


# ---------------------------------------------------------------------------
# CDN helpers
# ---------------------------------------------------------------------------


class _WeChatCDN:
    """Thin async wrapper around iLink CDN upload/download."""

    def __init__(self, timeout_total: int = 120):
        self._timeout_total = timeout_total

    async def upload_file_to_cdn(
        self,
        base_url: str,
        token: str,
        cdn_base_url: str,
        to_user_id: str,
        file_path: str,
        media_type: int = _wechat_api_mod.UPLOAD_MEDIA_FILE,
        proxy: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        try:
            return await _wechat_cdn_mod.upload_file_to_cdn(
                base_url=base_url,
                token=token,
                cdn_base_url=cdn_base_url,
                to_user_id=to_user_id,
                file_path=file_path,
                media_type=media_type,
            )
        except DatabaseReadDenied:
            raise
        except Exception as exc:
            logger.error("CDN upload error: %s", exc)
            return None

    async def upload_image_to_cdn(
        self,
        base_url: str,
        token: str,
        cdn_base_url: str,
        to_user_id: str,
        file_path: str,
        proxy: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        try:
            return await _wechat_cdn_mod.upload_image_to_cdn(
                base_url=base_url,
                token=token,
                cdn_base_url=cdn_base_url,
                to_user_id=to_user_id,
                file_path=file_path,
            )
        except DatabaseReadDenied:
            raise
        except Exception as exc:
            logger.error("CDN image upload error: %s", exc)
            return None

    async def download_and_decrypt(
        self,
        base_url: str,
        token: str,
        cdn_base_url: str,
        file_info: Dict[str, Any],
        target_path: str,
        max_bytes: Optional[int] = None,
        timeout_seconds: int = 30,
        proxy: Optional[str] = None,
        target_fd: Optional[int] = None,
    ) -> FileDownloadResult:
        """Download and decrypt a CDN file to a local path."""
        cdn_info = file_info.get("cdn_info") or {}
        wechat_item = file_info.get("wechat_item") or {}
        encrypted_query_param = cdn_info.get("encrypt_query_param") or file_info.get("url", "")
        aes_key_b64 = cdn_info.get("aes_key", "")

        if not aes_key_b64:
            item_aes_hex = wechat_item.get("aeskey")
            if item_aes_hex:
                try:
                    aes_key_b64 = base64.b64encode(bytes.fromhex(item_aes_hex)).decode("ascii")
                except ValueError:
                    logger.error("Invalid WeChat image aeskey hex for file %s", file_info.get("name", ""))
                    return FileDownloadResult(False, "CDN download/decrypt failed")

        if not encrypted_query_param:
            logger.error("Missing encrypt_query_param for WeChat attachment: %s", file_info)
            return FileDownloadResult(False, "CDN download/decrypt failed")

        dest = Path(target_path)
        if target_fd is None:
            dest.parent.mkdir(parents=True, exist_ok=True)

        try:
            if aes_key_b64:
                await _wechat_cdn_mod.download_and_decrypt_to_path(
                    cdn_base_url,
                    encrypted_query_param,
                    aes_key_b64,
                    dest,
                    max_bytes=max_bytes,
                    timeout_seconds=timeout_seconds,
                    target_fd=target_fd,
                )
            else:
                await _wechat_cdn_mod.download_plain_to_path(
                    cdn_base_url,
                    encrypted_query_param,
                    dest,
                    max_bytes=max_bytes,
                    timeout_seconds=timeout_seconds,
                    target_fd=target_fd,
                )
            return FileDownloadResult(True)
        except ValueError as exc:
            if target_fd is None:
                dest.unlink(missing_ok=True)
            logger.warning("WeChat CDN download failed: %s", type(exc).__name__)
            reason = (
                "file_too_large"
                if str(exc) == "Downloaded file exceeds max_bytes"
                else None
            )
            return FileDownloadResult(False, "CDN download/decrypt failed", reason)
        except Exception as exc:
            if target_fd is None:
                dest.unlink(missing_ok=True)
            logger.warning("WeChat CDN download failed: %s", type(exc).__name__)
            return FileDownloadResult(False, "CDN download/decrypt failed")


wechat_cdn = _WeChatCDN()


# ---------------------------------------------------------------------------
# Main adapter
# ---------------------------------------------------------------------------


class WeChatBot(BaseIMClient):
    """WeChat personal messaging adapter via iLink bot protocol."""

    _MAX_IN_FLIGHT_MESSAGE_CALLBACK_TASKS = 100

    def __init__(self, config: WeChatConfig):
        super().__init__(config)
        self.config: WeChatConfig = config
        self.formatter = WeChatFormatter()

        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._stop_event: Optional[asyncio.Event] = None
        self._poll_task: Optional[asyncio.Task] = None
        self._draining_poll = False
        self._message_callback_tasks: Set[asyncio.Task[Any]] = set()

        # Context tokens per user (needed for replies)
        self._context_tokens: Dict[str, str] = {}
        self._context_token_observed_at: Dict[str, float] = {}
        #: The token map as last successfully written to disk, so a save that
        #: would change nothing can be skipped. See ``_save_context_tokens``.
        self._persisted_context_tokens: Dict[str, str] = {}
        self._typing_tickets: Dict[tuple[str, str], str] = {}

        # getUpdates cursor
        self._sync_buf: str = ""
        self._persisted_sync_buf: Optional[str] = None
        self._poll_timeout_ms: int = _POLL_TIMEOUT_MS
        self._session_expired_logged: bool = False
        self._connection_notified: bool = False
        self._session: Optional["aiohttp.ClientSession"] = None
        self._poll_session: Optional["aiohttp.ClientSession"] = None
        self._stopped: Optional[Future[None]] = None

        # Injected collaborators (set by controller)
        self.settings_manager: Any = None
        self.sessions: Any = None
        self._controller: Any = None

        # Extra callbacks captured via register_callbacks
        self._on_ready: Optional[Callable] = None
        self._on_settings_update: Optional[Callable] = None
        self._on_change_cwd: Optional[Callable] = None
        self._on_routing_update: Optional[Callable] = None
        self._on_resume_session: Optional[Callable] = None

        # Event deduplication
        self._seen_message_ids: Set[tuple[str, str]] = set()
        self._last_dedup_clean: float = time.monotonic()

    # ------------------------------------------------------------------
    # Lifecycle / injection
    # ------------------------------------------------------------------

    def set_settings_manager(self, settings_manager: Any) -> None:
        """Set the settings manager for user/channel tracking."""
        self.settings_manager = settings_manager
        self.sessions = getattr(settings_manager, "sessions", None)

    def set_controller(self, controller: Any) -> None:
        """Set the controller reference."""
        self._controller = controller

    # ------------------------------------------------------------------
    # i18n helpers
    # ------------------------------------------------------------------

    def _get_lang(self, channel_id: Optional[str] = None) -> str:
        if self._controller and hasattr(self._controller, "config"):
            if hasattr(self._controller, "_get_lang"):
                return self._controller._get_lang()
            return getattr(self._controller.config, "language", "en")
        return "en"

    def _t(self, key: str, channel_id: Optional[str] = None, **kwargs: Any) -> str:
        lang = self._get_lang(channel_id)
        return i18n_t(key, lang, **kwargs)

    # ------------------------------------------------------------------
    # Platform metadata
    # ------------------------------------------------------------------

    @property
    def _proxy_url(self) -> Optional[str]:
        return resolve_proxy(self.config.proxy_url)

    def get_default_parse_mode(self) -> str:
        """WeChat only supports plain text."""
        return "plain"

    def should_use_thread_for_reply(self) -> bool:
        """WeChat DMs have no thread concept."""
        return False

    def should_use_thread_for_dm_session(self) -> bool:
        """WeChat DMs have no thread concept."""
        return False

    def _plain_link(self, label: str, destination: str) -> str:
        """One markdown link as the plain text this platform can show.

        The wording comes from ``WeChatFormatter`` rather than a second opinion
        here, so the adapter and the formatter cannot disagree about what a link
        looks like on a platform that has none.
        """
        label = label.strip()
        destination = destination.strip()
        if destination.startswith("<") and destination.endswith(">"):
            destination = destination[1:-1].strip()
        elif destination:
            # A markdown destination cannot hold unescaped whitespace, so
            # anything past it is the optional title, which is not an address.
            destination = destination.split(maxsplit=1)[0]
        if not destination or destination == label:
            return label or destination
        return self.formatter.format_link(label, destination)

    def format_markdown(self, text: str) -> str:
        """Strip markdown formatting for WeChat plain text rendering.

        WeChat personal chat has no hyperlinks, so a link survives only as
        readable text - and an answer whose source the reader cannot open has
        lost its attribution, which is exactly what a cited answer is for. The
        address is therefore kept, and held behind a placeholder for the rest of
        the pass the way ``TelegramFormatter.render`` holds its code: a URL is
        full of characters the emphasis strippers match - ``_``, ``*``, a
        backtick - and rewriting a destination is worse than not showing one.
        """
        if not text:
            return text
        # Order matters: escapes before everything (a backslash escape says the
        # character it protects is not syntax, and every pass below is a
        # syntax pass - an escaped ``]`` would end a link label early and leak
        # the raw Markdown), then code fences before inline code, bold before
        # italic.
        result, escaped = hold_markdown_escapes(text)
        result = _MD_CODE_FENCE.sub(r"\1", result)
        result = _MD_IMAGE.sub(r"\1", result)
        held: Dict[str, str] = {}

        def hold_link(match: "re.Match[str]") -> str:
            token = f"\ue000WX{uuid.uuid4().hex}\ue001"
            held[token] = self._plain_link(match.group(1), match.group(2))
            return token

        result = _MD_LINK.sub(hold_link, result)
        result = _MD_BOLD.sub(r"\1", result)
        result = _MD_STRIKETHROUGH.sub(r"\1", result)
        result = _MD_ITALIC_STAR.sub(r"\1", result)
        result = _MD_ITALIC_UNDER.sub(r"\1", result)
        result = _MD_INLINE_CODE.sub(r"\1", result)
        result = _MD_HEADING.sub("", result)
        result = _MD_HR.sub("---", result)
        result = result.strip()
        result = restore_held(result, held)
        return restore_held(result, escaped)

    # ------------------------------------------------------------------
    # Callback registration
    # ------------------------------------------------------------------

    def register_callbacks(
        self,
        on_message: Optional[Callable] = None,
        on_command: Optional[Dict[str, Callable]] = None,
        on_callback_query: Optional[Callable] = None,
        **kwargs: Any,
    ) -> None:
        """Register callbacks, capturing WeChat-specific extras."""
        super().register_callbacks(on_message, on_command, on_callback_query, **kwargs)
        if "on_settings_update" in kwargs:
            self._on_settings_update = kwargs["on_settings_update"]
        if "on_change_cwd" in kwargs:
            self._on_change_cwd = kwargs["on_change_cwd"]
        if "on_routing_update" in kwargs:
            self._on_routing_update = kwargs["on_routing_update"]
        if "on_resume_session" in kwargs:
            self._on_resume_session = kwargs["on_resume_session"]
        if "on_ready" in kwargs:
            self._on_ready = kwargs["on_ready"]

    def register_handlers(self) -> None:
        """No-op: handlers are wired via register_callbacks."""
        pass

    # ------------------------------------------------------------------
    # Sending messages
    # ------------------------------------------------------------------

    def supports_message_editing(self, context: Optional[MessageContext] = None) -> bool:
        return False

    async def send_message(
        self,
        context: MessageContext,
        text: str,
        parse_mode: Optional[str] = None,
        reply_to: Optional[str] = None,
        subtext: Optional[str] = None,
    ) -> str:
        """Send a plain text message to a WeChat user.

        ``subtext`` (concise status-bubble footer) is part of the BaseIMClient
        contract; WeChat has no native footer styling, so it is accepted and
        ignored (no behavior change)."""
        if not text:
            raise ValueError("WeChat send_message requires non-empty text")

        user_id = _require_outbound_recipient(context)
        context_token = self._get_context_token(context)

        # Exact room sends already ran the formatter before byte splitting.
        formatted = text if (context.platform_specific or {}).get("exact_room") else self.format_markdown(text)
        item_list = [{"type": 1, "text_item": {"text": formatted}}]
        # An inbound message may replace the cached context while the POST is in flight.
        observed_at = (
            self._context_token_observed_at.get(user_id, 0)
            if context_token and self._context_tokens.get(user_id) == context_token
            else 0
        )

        try:
            resp = await wechat_api.send_message(
                self.config.base_url,
                self.config.bot_token,
                user_id,
                context_token,
                item_list,
                proxy=self._proxy_url,
                **self._session_kwargs(),
            )
            code = _get_wechat_error_code(resp)
            if _is_session_expired_code(code):
                self._mark_session_expired(code)
            if str(code) == "-2" and (resp.get("errmsg") or resp.get("msg")) == "prepare failed":
                now = time.time()
                age = f"{(now - observed_at) / 3600:.1f}" if 0 < observed_at <= now else "unknown"
                raise _WeChatPrepareRejected(
                    f"iLink refused text: code=-2 prepare failed; context_recorded_age_hours={age} "
                    f"text_bytes={len(formatted.encode('utf-8'))}. A new inbound WeChat message "
                    "can refresh the reply context."
                )
            _raise_if_wechat_api_error(resp, "send_message")
        except Exception as exc:
            logger.error("WeChat send_message error: %s", exc)
            raise

        # Generate a synthetic message ID (iLink may not return one)
        message_id = resp.get("message_id", "") if resp else ""
        if not message_id:
            message_id = f"wc-{uuid.uuid4().hex[:12]}"
        return message_id

    async def send_message_with_buttons(
        self,
        context: MessageContext,
        text: str,
        keyboard: InlineKeyboard,
        parse_mode: Optional[str] = None,
    ) -> str:
        """Send a message with button labels appended as text hints.

        WeChat personal messaging does not support inline buttons, so we
        render button labels as a text footer.
        """
        # Build button hint footer
        button_labels: List[str] = []
        for row in keyboard.buttons:
            for btn in row:
                button_labels.append(f"[{btn.text}]")

        footer = ""
        if button_labels:
            footer = f"\n\n---\nOptions: {' '.join(button_labels)}"

        return await self.send_message(context, text + footer, parse_mode=parse_mode)

    async def edit_message(
        self,
        context: MessageContext,
        message_id: str,
        text: Optional[str] = None,
        keyboard: Optional[InlineKeyboard] = None,
        parse_mode: Optional[str] = None,
        subtext: Optional[str] = None,
    ) -> bool:
        """WeChat does not support editing sent messages.

        ``subtext`` is accepted for the BaseIMClient contract and ignored."""
        return False

    async def answer_callback(
        self,
        callback_id: str,
        text: Optional[str] = None,
        show_alert: bool = False,
    ) -> bool:
        """WeChat does not support callback queries."""
        return False

    # ------------------------------------------------------------------
    # User / channel info
    # ------------------------------------------------------------------

    async def get_user_info(self, user_id: str) -> Dict[str, Any]:
        """Return basic user info. WeChat doesn't expose rich user profiles."""
        return {
            "id": user_id,
            "platform": "wechat",
        }

    async def get_channel_info(self, channel_id: str) -> Dict[str, Any]:
        """Return basic channel info (always DM for personal WeChat)."""
        return {
            "id": channel_id,
            "name": "WeChat DM",
            "type": "dm",
        }

    # ------------------------------------------------------------------
    # Typing indicator
    # ------------------------------------------------------------------

    async def _get_typing_ticket(self, user_id: str, context_token: str) -> str:
        cache_key = (user_id, context_token)
        cached = self._typing_tickets.get(cache_key) or self._typing_tickets.get((user_id, ""))
        if cached:
            return cached

        resp = await wechat_api.get_config(
            self.config.base_url,
            self.config.bot_token,
            user_id,
            context_token=context_token or None,
            proxy=self._proxy_url,
            **self._session_kwargs(),
        )
        _raise_if_wechat_api_error(resp, "get_config")

        typing_ticket = str(resp.get("typing_ticket") or "").strip()
        if not typing_ticket:
            raise RuntimeError(f"WeChat get_config failed: missing typing_ticket for {user_id}")

        self._typing_tickets[cache_key] = typing_ticket
        self._typing_tickets[(user_id, "")] = typing_ticket
        return typing_ticket

    async def send_typing_indicator(
        self,
        context: MessageContext,
    ) -> bool:
        """Send a typing indicator (best-effort, don't block on errors)."""
        user_id = _require_outbound_recipient(context)
        context_token = self._get_context_token(context)
        if not context_token:
            return False
        try:
            typing_ticket = await self._get_typing_ticket(user_id, context_token)
        except Exception as exc:
            logger.debug("Failed to fetch WeChat typing ticket for %s: %s", user_id, exc)
            return False

        ok = await wechat_api.send_typing(
            self.config.base_url,
            self.config.bot_token,
            user_id,
            typing_ticket,
            status=_wechat_api_mod.TYPING_START,
            proxy=self._proxy_url,
            **self._session_kwargs(),
        )
        if not ok:
            self._typing_tickets.pop((user_id, context_token), None)
            self._typing_tickets.pop((user_id, ""), None)
        return ok

    async def clear_typing_indicator(self, context: MessageContext) -> bool:
        """Cancel the active typing indicator for the current WeChat DM."""

        user_id = _require_outbound_recipient(context)
        context_token = self._get_context_token(context)
        if not context_token:
            return False

        try:
            typing_ticket = await self._get_typing_ticket(user_id, context_token)
        except Exception as exc:
            logger.debug("Failed to fetch WeChat typing ticket for cancel %s: %s", user_id, exc)
            return False

        ok = await wechat_api.send_typing(
            self.config.base_url,
            self.config.bot_token,
            user_id,
            typing_ticket,
            status=_wechat_api_mod.TYPING_CANCEL,
            proxy=self._proxy_url,
            **self._session_kwargs(),
        )
        if not ok:
            self._typing_tickets.pop((user_id, context_token), None)
            self._typing_tickets.pop((user_id, ""), None)
        return ok

    # ------------------------------------------------------------------
    # File operations
    # ------------------------------------------------------------------

    @staticmethod
    def _is_video_file(file_path: str, title: Optional[str] = None) -> bool:
        suffix = Path(title or file_path).suffix.lower()
        return suffix in {".mp4", ".mov", ".avi", ".mkv", ".webm", ".m4v"}

    async def upload_file_from_path(
        self,
        context: MessageContext,
        file_path: str,
        title: Optional[str] = None,
    ) -> str:
        """Upload a file via CDN and send it as a file message."""
        user_id = _require_outbound_recipient(context)
        if self._is_video_file(file_path, title):
            return await self.upload_video_from_path(context, file_path, title=title)

        cdn_meta = await wechat_cdn.upload_file_to_cdn(
            self.config.base_url,
            self.config.bot_token,
            getattr(self.config, "cdn_base_url", self.config.base_url),
            user_id,
            file_path,
            proxy=self._proxy_url,
        )
        if cdn_meta is None:
            logger.error("Failed to upload file to CDN: %s", file_path)
            return ""

        context_token = self._get_context_token(context)
        display_name = title or Path(file_path).name

        item_list = [
            {
                "type": 4,  # FILE
                "file_item": {
                    "media": {
                        "encrypt_query_param": cdn_meta.get("encrypt_query_param", ""),
                        "aes_key": cdn_meta.get("aes_key", ""),
                        "encrypt_type": 1,
                    },
                    "file_name": display_name,
                    "len": str(cdn_meta.get("file_size", 0)),
                },
            }
        ]

        try:
            resp = await wechat_api.send_message(
                self.config.base_url,
                self.config.bot_token,
                user_id,
                context_token,
                item_list,
                proxy=self._proxy_url,
                **self._session_kwargs(),
            )
            if _is_session_expired_code(_get_wechat_error_code(resp)):
                self._mark_session_expired(_get_wechat_error_code(resp))
            _raise_if_wechat_api_error(resp, "send file message")
        except Exception as exc:
            logger.error("WeChat send file message error: %s", exc)
            return ""

        return cdn_meta.get("file_id", f"wc-file-{uuid.uuid4().hex[:8]}")

    async def upload_image_from_path(
        self,
        context: MessageContext,
        file_path: str,
        title: Optional[str] = None,
    ) -> str:
        """Upload an image via CDN and send it as an image message."""
        user_id = _require_outbound_recipient(context)
        if self._is_video_file(file_path, title):
            return await self.upload_video_from_path(context, file_path, title=title)

        cdn_meta = await wechat_cdn.upload_image_to_cdn(
            self.config.base_url,
            self.config.bot_token,
            getattr(self.config, "cdn_base_url", self.config.base_url),
            user_id,
            file_path,
            proxy=self._proxy_url,
        )
        if cdn_meta is None:
            logger.error("Failed to upload image to CDN: %s", file_path)
            return ""

        context_token = self._get_context_token(context)

        item_list = [
            {
                "type": 2,  # IMAGE
                "image_item": {
                    "media": {
                        "encrypt_query_param": cdn_meta.get("encrypt_query_param", ""),
                        "aes_key": cdn_meta.get("aes_key", ""),
                        "encrypt_type": 1,
                    },
                    "mid_size": cdn_meta.get("file_size_ciphertext", 0),
                },
            }
        ]

        try:
            resp = await wechat_api.send_message(
                self.config.base_url,
                self.config.bot_token,
                user_id,
                context_token,
                item_list,
                proxy=self._proxy_url,
                **self._session_kwargs(),
            )
            if _is_session_expired_code(_get_wechat_error_code(resp)):
                self._mark_session_expired(_get_wechat_error_code(resp))
            _raise_if_wechat_api_error(resp, "send image message")
        except Exception as exc:
            logger.error("WeChat send image message error: %s", exc)
            return ""

        return cdn_meta.get("file_id", f"wc-img-{uuid.uuid4().hex[:8]}")

    async def upload_video_from_path(
        self,
        context: MessageContext,
        file_path: str,
        title: Optional[str] = None,
    ) -> str:
        """Upload a video via CDN and send it as a native video message."""

        user_id = _require_outbound_recipient(context)
        cdn_meta = await wechat_cdn.upload_file_to_cdn(
            self.config.base_url,
            self.config.bot_token,
            getattr(self.config, "cdn_base_url", self.config.base_url),
            user_id,
            file_path,
            media_type=_wechat_api_mod.UPLOAD_MEDIA_VIDEO,
        )
        if cdn_meta is None:
            logger.error("Failed to upload video to CDN: %s", file_path)
            return ""

        context_token = self._get_context_token(context)
        display_name = title or Path(file_path).name

        item_list = [
            {
                "type": 5,  # VIDEO
                "video_item": {
                    "media": {
                        "encrypt_query_param": cdn_meta.get("encrypt_query_param", ""),
                        "aes_key": cdn_meta.get("aes_key", ""),
                        "encrypt_type": 1,
                    },
                    "video_size": cdn_meta.get("file_size_ciphertext", 0),
                },
                "file_name": display_name,
            }
        ]

        try:
            resp = await wechat_api.send_message(
                self.config.base_url,
                self.config.bot_token,
                user_id,
                context_token,
                item_list,
                proxy=self._proxy_url,
                **self._session_kwargs(),
            )
            if _is_session_expired_code(_get_wechat_error_code(resp)):
                self._mark_session_expired(_get_wechat_error_code(resp))
            _raise_if_wechat_api_error(resp, "send video message")
        except Exception as exc:
            logger.error("WeChat send video message error: %s", exc)
            return ""

        return cdn_meta.get("file_id", f"wc-video-{uuid.uuid4().hex[:8]}")

    async def download_file_to_path(
        self,
        file_info: Dict[str, Any],
        target_path: str,
        max_bytes: Optional[int] = None,
        timeout_seconds: int = 30,
        target_fd: Optional[int] = None,
    ) -> FileDownloadResult:
        """Download a CDN file to a local path."""
        if _wechat_declared_size_exceeds(file_info, max_bytes):
            return FileDownloadResult(False, "File exceeds max_bytes", "file_too_large")
        result = await wechat_cdn.download_and_decrypt(
            self.config.base_url,
            self.config.bot_token,
            getattr(self.config, "cdn_base_url", self.config.base_url),
            file_info,
            target_path,
            max_bytes=max_bytes,
            timeout_seconds=timeout_seconds,
            proxy=self._proxy_url,
            target_fd=target_fd,
        )
        if isinstance(result, FileDownloadResult):
            return result
        return FileDownloadResult(bool(result), None if result else "CDN download/decrypt failed")

    async def download_file(
        self,
        file_info: Dict[str, Any],
        max_bytes: Optional[int] = None,
        timeout_seconds: int = 30,
    ) -> Optional[bytes]:
        """Download a CDN file into memory."""
        import tempfile

        with tempfile.NamedTemporaryFile(delete=False) as tmp:
            tmp_path = tmp.name

        try:
            result = await self.download_file_to_path(
                file_info,
                tmp_path,
                max_bytes=max_bytes,
                timeout_seconds=timeout_seconds,
            )
            if not result.success:
                return None
            return Path(tmp_path).read_bytes()
        finally:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass

    # ------------------------------------------------------------------
    # DM convenience
    # ------------------------------------------------------------------

    async def send_dm(self, user_id: str, text: str, **kwargs: Any) -> Optional[str]:
        """Send a direct message by user ID.

        For WeChat, every conversation is already a DM, so we just need a
        cached context_token for the user.
        """
        context_token = self._get_context_token_for_user(user_id)
        if not context_token:
            logger.warning(
                "No context_token cached for user %s; cannot send DM",
                user_id,
            )
            return None

        context = MessageContext(
            user_id=user_id,
            channel_id=user_id,
            thread_id=None,
            message_id=None,
            platform="wechat",
            platform_specific={"platform": "wechat", "is_dm": True, "context_token": context_token},
        )
        try:
            return await self.send_message(context, text)
        except _WeChatPrepareRejected:
            # send_message already logged the refusal. Don't replay a notification.
            return None
        except Exception as exc:
            logger.error("send_dm failed for user %s: %s", user_id, exc)
            return None

    # ------------------------------------------------------------------
    # Run / shutdown
    # ------------------------------------------------------------------

    def _session_kwargs(self, *, poll: bool = False) -> dict[str, Any]:
        # Controller-loop sends must never borrow the transport loop's pool.
        if asyncio.get_running_loop() is not self._loop:
            return {}
        return _session_options(self._poll_session if poll else self._session)

    async def _notify_connection_state(self, action: str) -> None:
        """Best-effort online-state notification for the iLink gateway."""
        if not self.config.bot_token:
            return
        try:
            if action == "start":
                if self._connection_notified:
                    return
                notify = _wechat_api_mod.notify_start
            elif action == "stop":
                if not self._connection_notified:
                    return
                self._connection_notified = False
                notify = _wechat_api_mod.notify_stop
            else:
                raise ValueError(f"unknown WeChat notify action: {action}")
            resp = await notify(self.config.base_url, self.config.bot_token, **self._session_kwargs())
            _raise_if_wechat_api_error(resp, f"notify_{action}")
            self._connection_notified = action == "start"
        except Exception as exc:
            logger.warning("WeChat notify_%s failed: %s", action, exc)

    def run(self) -> None:
        """Start the WeChat bot: validate config, run the async poll loop."""
        if not self.config.bot_token:
            logger.warning(
                "WeChat bot_token is not configured. "
                "The bot will idle until a token is set via the Web UI QR login. "
                "Access the setup wizard to complete WeChat configuration."
            )

        logger.info("Starting WeChat bot via iLink protocol...")

        try:
            asyncio.run(self._run_until_stopped())
        except KeyboardInterrupt:
            logger.info("WeChat bot shutting down (keyboard interrupt)...")

    async def _run_until_stopped(self) -> None:
        """Async startup + poll loop until ``stop()`` is signalled."""
        self._loop = asyncio.get_running_loop()
        self._stop_event = asyncio.Event()

        # Notify on_ready callback (starts UI server even without token)
        if self._on_ready:
            try:
                await self._on_ready()
            except Exception as exc:
                logger.error("on_ready callback failed: %s", exc, exc_info=True)

        if not self.config.bot_token:
            logger.info("WeChat bot idling (no bot_token). Complete QR login via the Web UI to activate.")
            await self._stop_event.wait()
            return

        # Load persisted sync buffer
        self._load_sync_buf()
        self._load_context_tokens()

        logger.info(
            "WeChat bot starting poll loop; session health is reported by the first poll"
        )

        import aiohttp

        # Cancelling an outstanding long poll discards its connection. Keep
        # that traffic separate so it can't consume the idle control socket.
        stopped = self._stopped = Future()
        try:
            async with (
                aiohttp.ClientSession(cookie_jar=aiohttp.DummyCookieJar(),
                                      connector=aiohttp.TCPConnector(keepalive_timeout=75)) as control,
                aiohttp.ClientSession(cookie_jar=aiohttp.DummyCookieJar()) as poll,
            ):
                self._session, self._poll_session = control, poll
                try:
                    await self._notify_connection_state("start")
                    self._draining_poll = False
                    self._poll_task = asyncio.create_task(self._poll_loop())
                    logger.info("WeChat bot started, entering poll loop")
                    await self._stop_event.wait()
                finally:
                    try:
                        drain_started = time.monotonic()
                        await self._stop_poll()
                        notify_started = time.monotonic()
                        await self._notify_connection_state("stop")
                    finally:
                        self._session = self._poll_session = None
        finally:
            stopped.set_result(None)
        logger.info(
            "Shutdown phase=wechat_stop drain_ms=%d notify_stop_ms=%d",
            round((notify_started - drain_started) * 1000), round((time.monotonic() - notify_started) * 1000),
        )
        logger.info("WeChat bot stopped")

    def stop(self) -> None:
        """Signal the bot to stop."""
        if self._stop_event is None:
            return
        if self._loop and self._loop.is_running():
            self._loop.call_soon_threadsafe(self._stop_event.set)
        else:
            self._stop_event.set()

    async def _stop_poll(self) -> None:
        task = self._poll_task
        if task and not task.done():
            if not self._draining_poll:
                self._draining_poll = True
                task.cancel()
            await asyncio.wait({task}, timeout=_RECEIVE_DRAIN_SECONDS + 0.1)

    async def shutdown(self) -> None:
        """Best-effort async shutdown for platform resources."""
        self.stop()
        if self._stopped is not None:
            # The transport loop owns the drain, stop POST and pool teardown.
            await asyncio.shield(asyncio.wrap_future(self._stopped))
        else:
            await self._notify_connection_state("stop")
        # Persist sync buffer so we don't re-process old messages on restart
        self._save_sync_buf()

    @staticmethod
    def _normalize_poll_timeout(timeout_ms: Any) -> int:
        try:
            value = int(timeout_ms)
        except (TypeError, ValueError):
            return _POLL_TIMEOUT_MS
        return max(_MIN_POLL_TIMEOUT_MS, min(_MAX_POLL_TIMEOUT_MS, value))

    def _mark_session_expired(self, errcode: Any) -> None:
        self._typing_tickets.clear()
        self._clear_context_tokens()
        if not self._session_expired_logged:
            logger.error(
                "WeChat session expired (errcode %s); re-authentication required via the Web UI QR login",
                errcode,
            )
            self._session_expired_logged = True

    def _mark_session_active(self) -> None:
        self._session_expired_logged = False

    # ------------------------------------------------------------------
    # Long-poll loop
    # ------------------------------------------------------------------

    async def _poll_loop(self) -> None:
        """Main message receiving loop via HTTP long-poll."""
        if self._stop_event is None:
            return

        consecutive_failures = 0
        failed_key = None
        attempts = 0

        while not self._stop_event.is_set():
            try:
                resp = await wechat_api.get_updates(
                    self.config.base_url,
                    self.config.bot_token,
                    self._sync_buf,
                    timeout_ms=self._poll_timeout_ms,
                    proxy=self._proxy_url,
                    **self._session_kwargs(poll=True),
                )

                errcode = _get_updates_error_code(resp)
                if errcode is not None:
                    ret = resp.get("ret", 0)
                    logger.warning(
                        "getUpdates error: ret=%s errcode=%s msg=%s",
                        ret,
                        errcode,
                        resp.get("errmsg") or resp.get("msg", ""),
                    )

                    # Handle session expired
                    if _is_session_expired_code(errcode):
                        self._mark_session_expired(errcode)

                    consecutive_failures += 1
                    if _is_session_expired_code(errcode):
                        await asyncio.sleep(_LONG_RETRY_SECONDS)
                        consecutive_failures = 0
                    elif consecutive_failures >= _MAX_CONSECUTIVE_FAILURES:
                        logger.warning(
                            "Multiple consecutive poll failures (%d); backing off to %ds",
                            consecutive_failures,
                            _LONG_RETRY_SECONDS,
                        )
                        await asyncio.sleep(_LONG_RETRY_SECONDS)
                        consecutive_failures = 0
                    else:
                        await asyncio.sleep(_SHORT_RETRY_SECONDS)
                    continue

                # Success path
                consecutive_failures = 0
                self._mark_session_active()

                suggested_timeout_ms = resp.get("longpolling_timeout_ms")
                if suggested_timeout_ms is not None:
                    next_timeout_ms = self._normalize_poll_timeout(suggested_timeout_ms)
                    if next_timeout_ms != self._poll_timeout_ms:
                        logger.info(
                            "WeChat long-poll timeout adjusted from %sms to %sms",
                            self._poll_timeout_ms,
                            next_timeout_ms,
                        )
                        self._poll_timeout_ms = next_timeout_ms

                msgs = resp.get("msgs", [])
                if not isinstance(msgs, list):
                    raise ValueError("Invalid WeChat batch")
                if msgs:
                    logger.info("Received %d message(s)", len(msgs))
                for msg in msgs:
                    if self._stop_event.is_set():
                        return
                    if not isinstance(msg, dict) or not msg.get("from_user_id") or msg.get("message_id") in (None, ""):
                        logger.warning("Ignoring WeChat item without a sender or native identity")
                        continue
                    key = (str(msg["from_user_id"]), str(msg["message_id"]))
                    self._maybe_clean_dedup_set()
                    if key in self._seen_message_ids:
                        continue
                    attempt = attempts + 1 if key == failed_key else 1
                    try:
                        if not await self._receive_one(msg, retry_available=attempt < _MAX_RECEIVE_ATTEMPTS):
                            # A cancelled controller callback is not a poison item.
                            await asyncio.sleep(_SHORT_RETRY_SECONDS)
                            break
                    except Exception:
                        attempts = attempt
                        failed_key = key
                        if attempts < _MAX_RECEIVE_ATTEMPTS:
                            logger.exception("Retrying WeChat batch after receive failure %d for %s", attempts, key[1])
                            await asyncio.sleep(_SHORT_RETRY_SECONDS * 2 ** (attempts - 1))
                            break
                        logger.exception("Skipping WeChat message after %d failed attempts: %s", attempts, key[1])
                        if self.sessions:
                            try:
                                self.sessions.try_record_processed_message(*self._disposition_key(*key))
                            except Exception:
                                logger.exception("Could not persist skipped WeChat message")
                    self._seen_message_ids.add(key)
                else:
                    # Only a fully handled batch can acknowledge the server cursor.
                    failed_key = None
                    new_buf = resp.get("get_updates_buf", "")
                    if new_buf and not self._stop_event.is_set():
                        self._sync_buf = new_buf
                        self._save_sync_buf()

            except asyncio.CancelledError:
                break
            except Exception as exc:
                logger.error("Poll loop error: %s", exc, exc_info=True)
                consecutive_failures += 1
                delay = (
                    _LONG_RETRY_SECONDS if consecutive_failures >= _MAX_CONSECUTIVE_FAILURES else _SHORT_RETRY_SECONDS
                )
                await asyncio.sleep(delay)
                if consecutive_failures >= _MAX_CONSECUTIVE_FAILURES:
                    consecutive_failures = 0

    # ------------------------------------------------------------------
    # Inbound message processing
    # ------------------------------------------------------------------

    async def _receive_one(self, msg: dict, *, retry_available: bool) -> bool:
        # Wait without forwarding poll cancellation into an in-flight write.
        receive = asyncio.create_task(self._process_inbound_message(msg, retry_available=retry_available))
        try:
            await asyncio.wait({receive})
        except asyncio.CancelledError:
            done, _ = await asyncio.wait({receive}, timeout=_RECEIVE_DRAIN_SECONDS)
            if not done:
                logger.warning("WeChat receive still pending at stop; leaving cursor for replay")
                receive.cancel()
            elif not receive.cancelled():
                receive.exception()
            raise
        if receive.cancelled():
            logger.warning("WeChat receive cancelled; retrying batch")
            return False
        receive.result()
        return True

    async def _wait_for_message_callback_capacity(self) -> None:
        while len(self._message_callback_tasks) >= self._MAX_IN_FLIGHT_MESSAGE_CALLBACK_TASKS:
            pending = tuple(self._message_callback_tasks)
            if not pending:
                return
            await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)

    async def _receive_callback(self, context: MessageContext, text: str) -> None:
        if not self.on_message_callback:
            raise RuntimeError("No WeChat message receiver registered")
        await self._wait_for_message_callback_capacity()
        # The controller may run on another thread. A committed Delivery releases
        # polling immediately, even if dispatch/indicators are still running.
        receipt: Future[bool] = Future()
        context.on_inbound_result = receipt.set_result
        task = asyncio.create_task(self.on_message_callback(context, text))
        self._message_callback_tasks.add(task)
        task.add_done_callback(self._handle_message_callback_task_done)
        try:
            await asyncio.wait({task, asyncio.wrap_future(receipt)}, return_when=asyncio.FIRST_COMPLETED)
        except asyncio.CancelledError:
            if not receipt.done():
                task.cancel()
            raise
        if receipt.done():
            if not receipt.result():
                raise RuntimeError("WeChat input was not admitted")
        else:
            # Normal return without a reservation: duplicate or policy disposition.
            task.result()

    def _handle_message_callback_task_done(self, task: asyncio.Task[Any]) -> None:
        self._message_callback_tasks.discard(task)
        try:
            task.result()
        except asyncio.CancelledError:
            return
        except Exception:
            logger.exception("WeChat message callback task failed")

    def _get_pending_bind_menu_hint_user(self, user_id: str) -> Any:
        manager = self.settings_manager
        if manager is None:
            return None
        store_getter = getattr(manager, "get_store", None)
        if not callable(store_getter):
            return None
        try:
            store = store_getter()
            user = store.get_user(user_id, platform="wechat")
            if user is None or not user.pending_bind_menu_hint:
                return None
            return user
        except Exception as exc:
            logger.warning("Failed to read WeChat bind menu hint for %s: %s", user_id, exc)
            return None

    def _clear_pending_bind_menu_hint(self, user_id: str, user: Any) -> None:
        manager = self.settings_manager
        if manager is None:
            return
        store_getter = getattr(manager, "get_store", None)
        if not callable(store_getter):
            return
        try:
            store = store_getter()
            user.pending_bind_menu_hint = False
            store.update_user_fields(user_id, platform="wechat", pending_bind_menu_hint=False)
            manager_reload = getattr(manager, "_reload_if_changed", None)
            if callable(manager_reload):
                manager_reload()
        except Exception as exc:
            logger.warning("Failed to clear WeChat bind menu hint for %s: %s", user_id, exc)

    async def _send_bind_menu_hint_if_pending(self, context: MessageContext) -> None:
        user = self._get_pending_bind_menu_hint_user(context.user_id)
        if user is None:
            return
        try:
            await self.send_message(context, self._t("bind.menuHintStart", context.channel_id))
        except Exception as exc:
            logger.warning("Failed to send WeChat bind menu hint to %s: %s", context.user_id, exc)
            return
        self._clear_pending_bind_menu_hint(context.user_id, user)

    @staticmethod
    def _disposition_key(user: str, message_id: str) -> tuple[str, str, str]:
        return f"im:wechat:{user}", "wechat:poll", message_id

    async def _process_inbound_message(self, msg: dict, *, retry_available: bool = False) -> None:
        """Convert an iLink message and wait for admission or a policy disposition."""
        message_id = str(msg.get("message_id", ""))
        from_user = msg.get("from_user_id", "")
        if not from_user:
            logger.debug("Skipping message with empty from_user_id")
            return

        # Commands and denials have no Delivery. A later failure in this batch
        # must not repeat a command or reinterpret a denial after a new binding.
        disposition = self._disposition_key(from_user, message_id)
        if self.sessions and self.sessions.has_processed_message(*disposition):
            return

        context_token = msg.get("context_token", "")
        logger.info(
            "Processing inbound message: id=%s from=%s has_context=%s items=%d",
            message_id,
            from_user,
            bool(context_token),
            len(msg.get("item_list", [])),
        )

        # Cache context_token for replies
        if context_token:
            self._remember_context_token(from_user, context_token)

        # Extract text from item_list
        text = self._extract_text(msg)

        # Build MessageContext
        context = MessageContext(
            user_id=from_user,
            channel_id=from_user,  # WeChat DM: channel == user
            thread_id=None,  # No threads in WeChat
            message_id=message_id,
            platform="wechat",
            inbound_retry_available=retry_available,
            platform_specific={
                "platform": "wechat",
                "message": msg,
                "is_dm": True,  # Always DM for personal messaging
                "context_token": context_token,
            },
            files=[],
        )

        # Handle media attachments
        await self._process_media_items(msg, context)
        context.is_original_human_text = is_original_human_wechat_text(msg, context.files)
        context.is_original_human_attachment = is_original_human_wechat_attachment(msg, context.files)
        context.message_kind = wechat_message_kind(msg, context.files)

        # Authorization check
        auth_result = self.check_authorization(
            user_id=from_user,
            channel_id=from_user,
            is_dm=True,
            text=text,
            settings_manager=self.settings_manager,
        )
        if not auth_result.allowed:
            if self.sessions:
                self.sessions.try_record_processed_message(*disposition)
            logger.info(
                "Dropping unauthorized WeChat message from=%s denial=%s",
                from_user,
                auth_result.denial,
            )
            denial_text = self.build_auth_denial_text(
                auth_result.denial,
                channel_id=from_user,
            )
            if denial_text:
                try:
                    await self.send_message(context, denial_text)
                except Exception as exc:
                    logger.error("Failed to send auth denial: %s", exc)
            return

        await self._send_bind_menu_hint_if_pending(context)

        # Try slash command dispatch first
        allow_plain_bind = self.should_allow_plain_bind(
            user_id=from_user,
            is_dm=True,
            settings_manager=self.settings_manager,
        )
        if await self.dispatch_text_command(
            context,
            text,
            allow_plain_bind=allow_plain_bind,
        ):
            if self.sessions:
                self.sessions.try_record_processed_message(*disposition)
            return

        await self._receive_callback(context, text)
        if context.on_inbound_result is not None and self.sessions:
            # A policy disposition (e.g. disabled Agent) has no Delivery to
            # suppress a repeat notice if a later item interrupts this batch.
            self.sessions.try_record_processed_message(*disposition)

    # ------------------------------------------------------------------
    # Text / media extraction
    # ------------------------------------------------------------------

    @staticmethod
    def _extract_text(msg: dict) -> str:
        """Extract text content from iLink message item_list.

        The ``type`` field is an integer: 1=TEXT, 2=IMAGE, 3=VOICE, 4=FILE, 5=VIDEO.
        """
        text_parts: List[str] = []
        quoted_title = ""
        for item in msg.get("item_list", []):
            item_type = item.get("type", 0)
            if item_type == 1 or item_type in ("TEXT", "text"):
                text_item = item.get("text_item") or {}
                content = text_item.get("text") or item.get("content", "")
                if content:
                    text_parts.append(str(content))
                ref_msg = item.get("ref_msg") or {}
                quoted_title = quoted_title or str(ref_msg.get("title") or "").strip()
                continue
            if item_type == 3 or item_type in ("VOICE", "voice"):
                voice_item = item.get("voice_item") or {}
                content = voice_item.get("text", "")
                if content:
                    playtime_ms = voice_item.get("playtime")
                    seconds = 0.0
                    try:
                        seconds = max(0.0, float(str(playtime_ms)) / 1000.0)
                    except (TypeError, ValueError):
                        seconds = 0.0
                    prefix = f"[Voice {seconds:.1f}s] " if seconds > 0 else "[Voice] "
                    text_parts.append(prefix + str(content))

        text = " ".join(text_parts).strip()
        if quoted_title:
            if text:
                return f"{text}\n[Quoted message: {quoted_title}]"
            return f"[Quoted message: {quoted_title}]"
        return text

    @staticmethod
    def _extract_reference_media_item(msg: dict) -> Optional[dict]:
        for item in msg.get("item_list", []):
            if item.get("type", 0) not in (1, "TEXT", "text"):
                continue
            ref_msg = item.get("ref_msg") or {}
            ref_item = ref_msg.get("message_item") or {}
            ref_type = ref_item.get("type", 0)
            if ref_type == 2 and (ref_item.get("image_item") or {}).get("media", {}).get("encrypt_query_param"):
                return ref_item
            if ref_type == 5 and (ref_item.get("video_item") or {}).get("media", {}).get("encrypt_query_param"):
                return ref_item
            if ref_type == 4 and (ref_item.get("file_item") or {}).get("media", {}).get("encrypt_query_param"):
                return ref_item
            if ref_type == 3:
                voice_item = ref_item.get("voice_item") or {}
                if (voice_item.get("media") or {}).get("encrypt_query_param") and not voice_item.get("text"):
                    return ref_item
        return None

    async def _process_media_items(
        self,
        msg: dict,
        context: MessageContext,
    ) -> None:
        """Populate context.files from media items in the message."""
        if context.files is None:
            context.files = []

        processed_any = False

        for item in msg.get("item_list", []):
            item_type = item.get("type", 0)
            item_data: Dict[str, Any] = {}
            media: Dict[str, Any] = {}
            file_name = ""
            size: Optional[int] = None
            mimetype = "application/octet-stream"

            if item_type == 2:
                item_data = item.get("image_item") or {}
                media = item_data.get("media") or {}
                file_name = item.get("file_name", "") or "wechat_image.jpg"
                mimetype = "image/jpeg"
            elif item_type == 3:
                item_data = item.get("voice_item") or {}
                media = item_data.get("media") or {}
                file_name = item.get("file_name", "") or "wechat_voice.silk"
                mimetype = "audio/silk"
            elif item_type == 4:
                item_data = item.get("file_item") or {}
                media = item_data.get("media") or {}
                file_name = item_data.get("file_name", "") or item.get("file_name", "")
                try:
                    size = int(item_data.get("len", 0)) or None
                except (TypeError, ValueError):
                    size = None
                mimetype = "application/octet-stream"
            elif item_type == 5:
                item_data = item.get("video_item") or {}
                media = item_data.get("media") or {}
                file_name = item.get("file_name", "") or "wechat_video.mp4"
                mimetype = "video/mp4"
            else:
                continue

            attachment = FileAttachment(
                name=file_name or f"wechat_{item_type}_attachment",
                mimetype=mimetype,
                url=media.get("encrypt_query_param", ""),
                size=size,
            )
            # Store CDN info for later download
            attachment.__dict__["cdn_info"] = media
            attachment.__dict__["wechat_item"] = item_data
            context.files.append(attachment)
            processed_any = True

        if not processed_any:
            ref_item = self._extract_reference_media_item(msg)
            if ref_item:
                await self._process_media_items({"item_list": [ref_item]}, context)

    # ------------------------------------------------------------------
    # Deduplication
    # ------------------------------------------------------------------

    def _maybe_clean_dedup_set(self) -> None:
        """Periodically trim the dedup set to avoid unbounded growth."""
        now = time.monotonic()
        if now - self._last_dedup_clean < _DEDUP_CLEAN_INTERVAL_SECONDS:
            return

        self._last_dedup_clean = now
        if len(self._seen_message_ids) > _DEDUP_SET_MAX:
            # Keep the most recent half by clearing the whole set.
            # This is a simple strategy; messages arriving during the clean
            # window are unlikely to be duplicates.
            excess = len(self._seen_message_ids) - _DEDUP_SET_MAX // 2
            # Sets don't have ordering, so just discard arbitrary elements
            to_remove = list(self._seen_message_ids)[:excess]
            for mid in to_remove:
                self._seen_message_ids.discard(mid)
            logger.debug(
                "Dedup set trimmed: removed %d, remaining %d",
                len(to_remove),
                len(self._seen_message_ids),
            )

    # ------------------------------------------------------------------
    # Sync buffer persistence
    # ------------------------------------------------------------------

    def _get_sync_buf_path(self) -> Path:
        """Return the path for persisting the getUpdates cursor."""
        state_dir = get_state_dir()
        state_dir.mkdir(parents=True, exist_ok=True)
        return state_dir / "wechat_sync_buf.json"

    def _load_sync_buf(self) -> None:
        """Load the persisted sync buffer from disk."""
        path = self._get_sync_buf_path()
        if not path.is_file():
            return
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            self._sync_buf = data.get("sync_buf", "")
            self._persisted_sync_buf = self._sync_buf
            if self._sync_buf:
                logger.info("Loaded persisted sync buffer (%d chars)", len(self._sync_buf))
        except Exception as exc:
            logger.warning("Failed to load sync buffer: %s", exc)

    def _save_sync_buf(self) -> None:
        """Persist a changed cursor; a failed write remains eligible for retry."""
        sync_buf = self._sync_buf
        if not sync_buf or sync_buf == self._persisted_sync_buf:
            return
        try:
            path = self._get_sync_buf_path()
            write_atomic(path, json.dumps({"sync_buf": sync_buf}, ensure_ascii=False))
            self._persisted_sync_buf = sync_buf
        except Exception as exc:
            logger.warning("Failed to save sync buffer: %s", exc)

    # ------------------------------------------------------------------
    # Context token helpers
    # ------------------------------------------------------------------

    def _get_context_token_cache_path(self) -> Path:
        state_dir = get_state_dir()
        state_dir.mkdir(parents=True, exist_ok=True)
        return state_dir / "wechat_context_tokens.json"

    def _load_context_tokens(self) -> None:
        path = self._get_context_token_cache_path()
        if not path.is_file():
            return
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            raw_tokens = data.get("tokens") if isinstance(data, dict) else None
            if not isinstance(raw_tokens, dict):
                return

            loaded_tokens: Dict[str, str] = {}
            loaded_observed_at: Dict[str, float] = {}
            for user_id, record in raw_tokens.items():
                token = ""
                observed_at = 0.0
                if isinstance(record, dict):
                    token = str(record.get("context_token") or "")
                    try:
                        observed_at = float(record.get("observed_at") or 0)
                    except (TypeError, ValueError):
                        observed_at = 0.0
                elif isinstance(record, str):
                    token = record
                if not user_id or not token:
                    continue
                loaded_tokens[str(user_id)] = token
                loaded_observed_at[str(user_id)] = observed_at

            self._context_tokens.update(loaded_tokens)
            self._context_token_observed_at.update(loaded_observed_at)
            # What we just read *is* what is on disk, so a restarted process
            # seeing the same tokens again has nothing to write. Entries the
            # loop above skipped are simply absent here, which only makes the
            # next save happen — never makes a needed one be skipped.
            self._persisted_context_tokens = dict(loaded_tokens)
            if loaded_tokens:
                logger.info("Loaded persisted WeChat context tokens for %d user(s)", len(loaded_tokens))
        except Exception as exc:
            logger.warning("Failed to load WeChat context tokens: %s", exc)

    def _save_context_tokens(self) -> None:
        """Persist the token map, but only when it differs from what is on disk.

        This is reached from ``_process_inbound_message`` for every message
        carrying a ``context_token``, on the single WeChat polling loop — and a
        user's token is the same on message after message, so almost every one
        of those calls used to rewrite a byte-identical document. That was
        merely wasteful while the write was a bare temp-file rename; routing it
        through ``write_atomic`` put two durability barriers in front of the
        next message in the batch, which is a cost this cache has no use for.
        It is re-learned from the next inbound message, so it never needed to
        survive a power loss.

        The comparison is against what was last *successfully written*, not
        against the live map, so a failed write is retried on the next message
        instead of being latched shut.
        """

        tokens = {user_id: token for user_id, token in self._context_tokens.items() if token}
        if tokens == self._persisted_context_tokens:
            return
        try:
            path = self._get_context_token_cache_path()
            payload = {
                "version": _CONTEXT_TOKEN_CACHE_VERSION,
                "tokens": {
                    user_id: {
                        "context_token": token,
                        "observed_at": self._context_token_observed_at.get(user_id, 0),
                    }
                    for user_id, token in tokens.items()
                },
            }
            write_atomic(path, json.dumps(payload, ensure_ascii=False))
        except Exception as exc:
            logger.warning("Failed to save WeChat context tokens: %s", exc)
            return
        self._persisted_context_tokens = tokens

    def _remember_context_token(self, user_id: str, context_token: str) -> None:
        if not user_id or not context_token:
            return
        self._context_tokens[user_id] = context_token
        self._context_token_observed_at[user_id] = time.time()
        self._save_context_tokens()

    def _clear_context_tokens(self) -> None:
        if not self._context_tokens and not self._context_token_observed_at:
            return
        self._context_tokens.clear()
        self._context_token_observed_at.clear()
        self._save_context_tokens()

    def _get_context_token_for_user(self, user_id: str) -> str:
        token = self._context_tokens.get(user_id, "")
        if token:
            return token
        self._load_context_tokens()
        return self._context_tokens.get(user_id, "")

    def _get_context_token(self, context: MessageContext) -> str:
        """Resolve the context_token for a given message context.

        Tries platform_specific first, then falls back to the cached map.
        """
        ps = context.platform_specific or {}
        token = ps.get("context_token", "")
        if token:
            return token
        return self._get_context_token_for_user(context.user_id)

    # ------------------------------------------------------------------
    # Reactions (unsupported)
    # ------------------------------------------------------------------

    async def add_reaction(
        self,
        context: MessageContext,
        message_id: str,
        emoji: str,
    ) -> bool:
        """WeChat personal messaging does not support reactions."""
        return False

    async def remove_reaction(
        self,
        context: MessageContext,
        message_id: str,
        emoji: str,
    ) -> bool:
        """WeChat personal messaging does not support reactions."""
        return False
