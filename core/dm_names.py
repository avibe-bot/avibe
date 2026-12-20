"""Best-effort DM nicknames shared by bind, admission and transport readiness."""

from __future__ import annotations

import asyncio
import logging
import re
from typing import Any

from config.v2_settings import SettingsStore, dm_display_name
from modules.im.user_info import UserInfoBackoff
from storage.agent_session_rows import reserve_write_lock
from storage.db import get_cached_sqlite_engine
from storage.settings_service import fill_dm_display_name

logger = logging.getLogger(__name__)
_LOOKUP_SECONDS = 3
_RETRY_SECONDS = 6 * 3600
_BACKFILL_LIMIT = 20
_LOOKUP_PLATFORMS = {"slack", "discord", "lark", "feishu"}
_NATIVE_USER_ID = re.compile(r"[a-zA-Z0-9_~-]{1,256}")


def _unnamed(platform: str, deferred: set[str]) -> list[str]:
    users = SettingsStore.get_instance().get_users_for_platform(platform)
    result = []
    for uid, user in users.items():
        if uid in deferred or not user.enabled or user.display_name or user.display_name_custom:
            continue
        # Only pass native identifiers to adapters that interpolate a path segment.
        if _NATIVE_USER_ID.fullmatch(uid):
            result.append(uid)
            if len(result) == _BACKFILL_LIMIT:
                break
    return result


def _store(platform: str, uid: str, name: str) -> None:
    with get_cached_sqlite_engine().begin() as conn:
        reserve_write_lock(conn)
        fill_dm_display_name(conn, platform, uid, name)


class DMNames:
    """Controller-loop only. Cache a name, never the rest of a profile."""

    def __init__(self) -> None:
        self._cache: dict[tuple[str, str], tuple[float, str]] = {}
        self._tasks: dict[str, asyncio.Task] = {}
        self._refreshes: dict[str, asyncio.Task] = {}
        self._cleared: dict[str, set[str]] = {}
        self._closed = False

    async def lookup(self, client: Any, platform: str, uid: str, data: dict | None = None) -> str:
        if platform == "telegram":
            sender = ((data or {}).get("raw_message") or {}).get("from") or {}
            if str(sender.get("id")) != uid:
                return ""
            return dm_display_name(uid, sender.get("first_name")) or dm_display_name(uid, sender.get("username"))

        key = platform, uid
        loop = asyncio.get_running_loop()
        cached = self._cache.get(key)
        if cached and cached[0] > loop.time():
            return cached[1]
        # Reserve before yielding so simultaneous admission and startup share one attempt.
        attempt = (loop.time() + _RETRY_SECONDS, "")
        self._cache[key] = attempt
        backoff = getattr(client, "user_info_backoff", None)
        try:
            info = await asyncio.wait_for(client.get_user_info(uid), timeout=_LOOKUP_SECONDS)
            for field in ("display_name", "display_name_normalized", "real_name", "real_name_normalized", "name"):
                if name := dm_display_name(uid, info.get(field)):
                    if self._cache.get(key) is attempt:
                        self._cache[key] = (float("inf"), name)
                    return name
        except asyncio.CancelledError:
            if self._cache.get(key) is attempt:
                del self._cache[key]
            raise
        except asyncio.TimeoutError:
            # wait_for cancels the adapter before it can record the timeout.
            if isinstance(backoff, UserInfoBackoff) and self._cache.get(key) is attempt:
                backoff.fail(uid)
        except Exception:
            logger.debug("DM name unavailable on %s", platform)
        # Don't let the reservation mask a shorter adapter cooldown in Settings.
        if isinstance(backoff, UserInfoBackoff) and self._cache.get(key) is attempt:
            if remaining := backoff.remaining(uid):
                self._cache[key] = (loop.time() + remaining, "")
        return ""

    def start(self, platform: str, client: Any) -> None:
        if self._closed or platform not in _LOOKUP_PLATFORMS or client is None:
            return
        if platform not in self._tasks or self._tasks[platform].done():
            self._tasks[platform] = asyncio.create_task(self._backfill(platform, client))

    def refresh(self, platform: str, client: Any, ids: list[str]) -> None:
        """Owner clears run separately from the startup queue, one at a time."""
        if self._closed or platform not in _LOOKUP_PLATFORMS or client is None:
            return
        pending = self._cleared.setdefault(platform, set())
        for uid in ids[:_BACKFILL_LIMIT]:
            if len(pending) < _BACKFILL_LIMIT and _NATIVE_USER_ID.fullmatch(uid):
                pending.add(uid)
        if platform not in self._refreshes or self._refreshes[platform].done():
            self._refreshes[platform] = asyncio.create_task(self._refresh(platform, client, pending))

    async def _refresh(self, platform: str, client: Any, pending: set[str]) -> None:
        while pending:
            uid = pending.pop()
            try:
                user = await asyncio.to_thread(lambda: SettingsStore.get_instance().get_user(uid, platform))
                if not user or not user.enabled or user.display_name or user.display_name_custom:
                    continue
                if not self._cache.get((platform, uid), (0, ""))[1]:
                    self._cache.pop((platform, uid), None)
                    retry = getattr(client, "retry_user_info", None)
                    if retry:
                        retry(uid)
                name = await self.lookup(client, platform, uid)
                if name:
                    await asyncio.to_thread(_store, platform, uid, name)
            except Exception:
                logger.debug("DM name refresh unavailable on %s", platform)

    async def _backfill(self, platform: str, client: Any) -> None:
        try:
            now = asyncio.get_running_loop().time()
            deferred = {uid for (p, uid), (until, name) in self._cache.items()
                        if p == platform and not name and until > now}
            users = await asyncio.to_thread(_unnamed, platform, deferred)
            for uid in users:
                name = await self.lookup(client, platform, uid)
                if name:
                    await asyncio.to_thread(_store, platform, uid, name)
        except Exception:
            logger.debug("DM name backfill unavailable on %s", platform)

    async def stop(self, platform: str | None = None) -> None:
        if platform is None:
            self._closed = True
        self._cache = {k: v for k, v in self._cache.items() if platform and k[0] != platform}
        tasks = []
        for group in (self._tasks, self._refreshes):
            tasks.extend(group.pop(p) for p in list(group) if platform is None or p == platform)
        self._cleared = {p: ids for p, ids in self._cleared.items() if platform and p != platform}
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
