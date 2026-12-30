"""Minimal Telegram Bot API helpers."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any, Optional

import aiohttp
from aiohttp_socks import ProxyConnector

from core.attachment_io import attachment_bytes
from .base import SendRejected
from .download_target import open_download_target


class TelegramFileTooLargeError(ValueError):
    """The streamed Telegram file exceeded its configured byte bound."""


def _api_url(bot_token: str, method: str) -> str:
    return f"https://api.telegram.org/bot{bot_token}/{method}"


def _file_url(bot_token: str, file_path: str) -> str:
    return f"https://api.telegram.org/file/bot{bot_token}/{file_path.lstrip('/')}"


async def call_api(
    bot_token: str,
    method: str,
    payload: Optional[dict[str, Any]] = None,
    *,
    timeout_seconds: int = 60,
    form: Optional[aiohttp.FormData] = None,
    proxy_url: Optional[str] = None,
) -> dict[str, Any]:
    # Transport exceptions can include the full request URL. Keep both the
    # message and rendered traceback independent of request/response text.
    failure = None
    try:
        timeout = aiohttp.ClientTimeout(total=timeout_seconds)
        connector = ProxyConnector.from_url(proxy_url) if proxy_url else None
        async with aiohttp.ClientSession(timeout=timeout, connector=connector) as session:
            body = {"data": form} if form is not None else {"json": payload or {}}
            async with session.post(_api_url(bot_token, method), **body) as resp:
                if isinstance(resp.status, int) and resp.status >= 500:
                    raise ConnectionError()
                data = await resp.json()
    except (aiohttp.ContentTypeError, ValueError):
        failure = ValueError("Invalid Telegram response")
    except (asyncio.TimeoutError, TimeoutError):
        failure = TimeoutError("Telegram request timed out")
    except Exception:
        failure = ConnectionError("Telegram request failed")
    # Raise outside the handler so the transport error is not retained as context.
    if failure is not None:
        raise failure from None
    if not isinstance(data, dict) or type(data.get("ok")) is not bool:
        raise ValueError("Invalid Telegram response")
    if not data["ok"]:
        # The rich-message fallback recognizes these two provider conditions.
        description = str(data.get("description") or "")
        if "method not found" in description.lower():
            raise SendRejected("method not found")
        if "RICH_MESSAGE_PHOTO_NO_MEDIA_FOUND" in description:
            raise SendRejected("RICH_MESSAGE_PHOTO_NO_MEDIA_FOUND")
        if method == "getMe" and data.get("error_code") in (401, 403):
            raise PermissionError("Telegram authorization failed")
        refused = SendRejected("Telegram API call failed")
        refused.reason = description  # For who sent it (``one_try.refusal``), never in a log: it can quote the text.
        raise refused
    return data


async def get_me(bot_token: str, proxy_url: Optional[str] = None) -> dict[str, Any]:
    return await call_api(bot_token, "getMe", proxy_url=proxy_url)


async def create_forum_topic(bot_token: str, chat_id: str, name: str, proxy_url: Optional[str] = None) -> dict[str, Any]:
    return await call_api(bot_token, "createForumTopic", {"chat_id": chat_id, "name": name}, proxy_url=proxy_url)


async def get_updates(bot_token: str, offset: Optional[int], timeout_seconds: int = 30, proxy_url: Optional[str] = None) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "timeout": timeout_seconds,
        "allowed_updates": ["message", "callback_query", "my_chat_member", "chat_member"],
    }
    if offset is not None:
        payload["offset"] = offset
    return await call_api(bot_token, "getUpdates", payload, timeout_seconds=timeout_seconds + 10, proxy_url=proxy_url)


async def download_file(bot_token: str, file_path: str, *, timeout_seconds: int = 60, proxy_url: Optional[str] = None) -> bytes:
    timeout = aiohttp.ClientTimeout(total=timeout_seconds)
    connector = None
    if proxy_url:
        connector = ProxyConnector.from_url(proxy_url)
    async with aiohttp.ClientSession(timeout=timeout, connector=connector) as session:
        async with session.get(_file_url(bot_token, file_path)) as resp:
            resp.raise_for_status()
            return await resp.read()


async def download_file_to_path(
    bot_token: str,
    file_path: str,
    target_path: Path | str,
    *,
    max_bytes: int | None = None,
    timeout_seconds: int = 60,
    proxy_url: Optional[str] = None,
    target_fd: int | None = None,
) -> int:
    """Stream one Bot API file to disk with header and byte-count bounds."""

    timeout = aiohttp.ClientTimeout(total=timeout_seconds)
    connector = ProxyConnector.from_url(proxy_url) if proxy_url else None
    target = Path(target_path)
    if target_fd is None:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.unlink(missing_ok=True)
    try:
        async with aiohttp.ClientSession(timeout=timeout, connector=connector) as session:
            async with session.get(_file_url(bot_token, file_path)) as resp:
                resp.raise_for_status()
                content_length = _positive_content_length(resp.headers.get("Content-Length"))
                if max_bytes is not None and content_length is not None and content_length > max_bytes:
                    raise TelegramFileTooLargeError("Downloaded file exceeds max_bytes")
                total = 0
                with open_download_target(
                    target,
                    target_fd=target_fd,
                    exclusive_path=True,
                ) as file_obj:
                    async for chunk in resp.content.iter_chunked(64 * 1024):
                        total += len(chunk)
                        if max_bytes is not None and total > max_bytes:
                            raise TelegramFileTooLargeError("Downloaded file exceeds max_bytes")
                        file_obj.write(chunk)
        return total
    except BaseException:
        if target_fd is None:
            target.unlink(missing_ok=True)
        raise


def _positive_content_length(value: object) -> int | None:
    try:
        parsed = int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    return parsed if parsed >= 0 else None


async def get_file(bot_token: str, file_id: str, proxy_url: Optional[str] = None) -> dict[str, Any]:
    return await call_api(bot_token, "getFile", {"file_id": file_id}, proxy_url=proxy_url)


async def delete_message(bot_token: str, chat_id: str, message_id: str, proxy_url: Optional[str] = None) -> dict[str, Any]:
    return await call_api(bot_token, "deleteMessage", {"chat_id": chat_id, "message_id": int(message_id)}, proxy_url=proxy_url)


async def set_message_reaction(
    bot_token: str,
    chat_id: str,
    message_id: str,
    emoji: str,
    *,
    is_big: bool = False,
    proxy_url: Optional[str] = None,
) -> dict[str, Any]:
    payload = {
        "chat_id": chat_id,
        "message_id": int(message_id),
        "reaction": [{"type": "emoji", "emoji": emoji}],
        "is_big": is_big,
    }
    return await call_api(bot_token, "setMessageReaction", payload, proxy_url=proxy_url)


async def clear_message_reaction(bot_token: str, chat_id: str, message_id: str, proxy_url: Optional[str] = None) -> dict[str, Any]:
    payload = {
        "chat_id": chat_id,
        "message_id": int(message_id),
        "reaction": [],
    }
    return await call_api(bot_token, "setMessageReaction", payload, proxy_url=proxy_url)


async def set_my_commands(
    bot_token: str,
    commands: list[dict[str, str]],
    *,
    scope: Optional[dict[str, Any]] = None,
    language_code: Optional[str] = None,
    proxy_url: Optional[str] = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {"commands": commands}
    if scope is not None:
        payload["scope"] = scope
    if language_code:
        payload["language_code"] = language_code
    return await call_api(bot_token, "setMyCommands", payload, proxy_url=proxy_url)


async def set_chat_menu_button(
    bot_token: str,
    *,
    menu_button: dict[str, Any],
    proxy_url: Optional[str] = None,
) -> dict[str, Any]:
    return await call_api(
        bot_token,
        "setChatMenuButton",
        {"menu_button": menu_button},
        proxy_url=proxy_url,
    )


async def send_multipart_file(
    bot_token: str,
    method: str,
    payload: dict[str, Any],
    file_path: str,
    field_name: str,
    proxy_url: Optional[str] = None,
) -> dict[str, Any]:
    form = aiohttp.FormData()
    for key, value in payload.items():
        if value is None:
            continue
        if isinstance(value, (dict, list)):
            form.add_field(key, json.dumps(value))
        else:
            form.add_field(key, str(value))
    path = Path(file_path)
    form.add_field(field_name, await attachment_bytes(path), filename=path.name)
    return await call_api(bot_token, method, form=form, proxy_url=proxy_url)
