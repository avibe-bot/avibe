"""One line in the main chat after an Agent outside Avibe had this computer bound.

Nobody at this computer was asked then, so its owner sees at once to whom it belongs and how to
undo it. The debt is written in the moment the account is accepted, before anything is bound, and
names the claim: it is paid only while this computer's binding is the one that claim made, however
it was finished, and void when another binding stands. Whoever comes first pays: the waiting half
of the command, a start of the service, or the first opening of the main chat, which on a new
computer does not exist before. It is not created for this: the main partner takes its model over
at that moment, and before setup there is none. The message id keeps a crash between posting and
settling from showing it twice.
"""
from __future__ import annotations

import asyncio
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
import json
import logging

from config import paths
from config.atomic_io import write_atomic

logger = logging.getLogger(__name__)


def _path():
    return paths.get_state_dir() / "binding-notice.json"


def owe(*, claim_id: str, host: str, email: str) -> None:
    write_atomic(_path(), json.dumps({"id": claim_id, "host": host, "email": email}))


def forget(claim_id: str) -> None:
    """Nothing came of it. Never another claim's debt."""
    if (_owed() or {}).get("id") == claim_id:
        _path().unlink(missing_ok=True)


def _owed() -> dict | None:
    try:
        debt = json.loads(_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return debt if isinstance(debt, dict) and all(isinstance(debt.get(k), str) for k in ("id", "host", "email")) else None


def _due() -> dict | None:
    """The debt, once the binding it speaks of stands."""
    from vibe.personal_claims import binding_from

    debt = _owed()
    if debt is None:
        return None
    came = binding_from(debt["id"])
    if came is False:
        forget(debt["id"])
    return debt if came else None


#: An address may hold signs that a chat reads as a link, a picture or a file of this computer.
_LETTERS = str.maketrans("[]<>`!:/\\", "［］＜＞＇！：／＼")


def _room() -> str | None:
    """The main partner's chat; before there is one, nothing is posted and the debt stays."""
    from sqlalchemy import select

    from core.bots import MAIN_BOT_HANDLE, bot_session_id
    from storage.db import get_cached_sqlite_engine
    from storage.models import agent_sessions

    room = bot_session_id(MAIN_BOT_HANDLE)
    with get_cached_sqlite_engine().connect() as conn:
        return conn.execute(select(agent_sessions.c.id).where(agent_sessions.c.id == room)).scalar_one_or_none()


async def deliver(translate: Callable[..., str]) -> bool:
    """Post the notice that is owed; True when it stands in the chat."""
    from core.message_mirror import persist_agent_message_async
    from modules.im.base import MessageContext

    try:
        debt = await asyncio.to_thread(_due)
        room = await asyncio.to_thread(_room) if debt else None
        if not debt or not room:
            return False
        failures: list = []
        context = MessageContext(user_id="avibe", channel_id=room, platform="avibe", platform_specific={"agent_session_id": room})
        await persist_agent_message_async(
            context, "notify", translate("remote_access.boundByAgent", host=debt["host"], email=debt["email"].translate(_LETTERS)),
            native_message_id=f"binding:{debt['id']}", error_sink=failures,
        )
        if failures:
            return False
        forget(debt["id"])
        return True
    except Exception:
        # Still owed; the next start tries again. No address in the log.
        logger.warning("Could not post the notice about the new binding", exc_info=True)
        return False


def deliver_now() -> bool:
    """For callers without a loop of their own to wait in; costs one look at a file when nothing is owed."""
    if not _path().exists():
        return False
    from config.v2_config import V2Config
    from vibe.i18n import t

    def post() -> bool:
        language = V2Config.load().language
        return asyncio.run(deliver(lambda key, **values: t(key, language, **values)))

    try:
        with ThreadPoolExecutor(1) as aside:  # The caller may stand in a running loop.
            return aside.submit(post).result()
    except Exception:
        logger.warning("Could not post the notice about the new binding", exc_info=True)
        return False
