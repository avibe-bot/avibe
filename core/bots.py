"""Bots: an enabled Vibey Agent plus one permanent Session and a working directory (``docs/plans/bots.md``).

A Bot is no new table. Its fields live in its Agent's metadata under ``bot`` (D1), a key ordinary Agent create and
update can neither set nor clear (``core.vibe_agents.STORE_OWNED_METADATA_KEYS``); this module is its one writer.

- **Handle** (D2): lowercase ASCII, frozen once the Bot exists. It names the Session (``ses_<handle>``), the working
  directory (``~/.avibe/bots/<handle>/``), and every ``@<bot:handle>`` marker and ``--bot`` invocation.
- **Removing** the Bot role keeps the Agent, the Session, and the directory, hidden; the record keeps its handle with
  ``removed_at``, so setting the Agent as a Bot again reconnects them.
- **The main Bot** (D9) is the store-made ``main`` Agent (``VibeAgentStore.ensure_main_bot_agent``); it is always a
  Bot, and its Session is the released ``ses_main``.
- Bots are the instance Owner's (D1): every operation here requires the Owner.
- **Hide details** (D5): whether the Bot's conversation hides its execution process, Harness messages, and
  background tasks, so it reads like talking to a person. Kept on the Bot so every device agrees; on when absent.
- **Avatars** (D5): a custom Bot shows an emoji on a hue, an uploaded image, or its name's first character. The main
  Bot always shows the Vibey mascot (owner decision, 2026-11-03): changing it is refused, and an avatar stored before
  that is ignored, not cleared, so no migration rewrites the record.
- **At most eight custom Bots** (D12): ``create`` and ``set`` are refused while ``MAX_CUSTOM_BOTS`` current Bots count
  (``counts_toward_limit``). An install already over it keeps every Bot; only adding waits until one is removed.
- **Order by recent use** (D13): the main Bot first, then the Bots the user last sent a message, newest first, then
  those never messaged, in creation order. Nothing is stored for it: the newest ``user`` message in each Bot's
  Session decides, one indexed lookup per Bot. Records written before this keep a ``position`` nothing reads.
"""

from __future__ import annotations

import io
import json
import logging
import re
import subprocess
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Mapping, Optional

from sqlalchemy import func, or_, select, update
from sqlalchemy.engine import Connection

from config import paths
from config.json_time import json_loads
from core.vibe_agents import (
    BOT_METADATA_KEY,
    MAIN_BOT_HANDLE,
    VibeAgent,
    VibeAgentStore,
    agent_bot_record,
    bot_record_from_metadata,
    is_builtin_default_agent,
    is_main_bot_agent,
    normalize_agent_name,
)
from core import contact_labels
from core.bot_voices import BOT_VOICES, DEFAULT_BOT_VOICE, voice_in_force
from core.inbox_events import publish_bots_changed, publish_definitions_updated, publish_mailboxes_updated
from storage.agent_session_rows import (
    BOT_SESSION_ID_PREFIX,
    BOT_SESSION_METADATA_VALUE,
    MAIN_SESSION_METADATA_KEY,
    SYSTEM_BOT_HANDLES,
    bot_session_id_for_handle,
    bump_promoted_bots_gen,
    forget_promoted_bot_committed,
    is_bot_session,
    is_bot_session_id,
    note_promoted_bot_committed,
    reserve_write_lock,
    visible_bot_session_agent_id,
    visible_bot_session_ids,
)
from storage.agent_session_rows import hidden_bot_session_ids as stored_hidden_bot_session_ids
from storage.messages_service import canonical_message_timestamp
from storage.models import agent_sessions, agents, mail_names as mailbox_names, messages, scope_settings, scopes
from vibe.authorization import AuthorizationContext, require_instance_read, require_instance_role

logger = logging.getLogger(__name__)

BOT_BACKEND = "vibey"


def bot_chat_backend_supported(backend: Any) -> bool:
    """Single eligibility predicate for turning an ordinary chat into a partner: Vibey-only."""
    return str(backend or "").strip() == BOT_BACKEND
BOT_HANDLE_PATTERN = re.compile(r"^[a-z][a-z0-9-]{1,23}$")
BOT_HANDLE_MAX_LENGTH = 24
#: The hidden system Bots to come: the memory and operations Bots (D2, D10).
#: Handles kept for the built-in Bots: the main Bot and the system Bots (D2).
RESERVED_BOT_HANDLES = frozenset({MAIN_BOT_HANDLE, *SYSTEM_BOT_HANDLES})
#: Custom Bots a user can have at once (D12). Attention is limited, and the limit keeps Bots standing members
#: rather than ordinary conversations.
MAX_CUSTOM_BOTS = 8
DISPLAY_NAME_MAX_LENGTH = 64
AVATAR_FILENAME = "avatar.png"
AVATAR_SIZE = 256
AVATAR_MAX_UPLOAD_BYTES = 10 * 1024 * 1024
#: Code points in one emoji avatar. The longest RGI sequences (a kiss or a couple with two skin tones, such as
#: 🧑🏻‍❤️‍💋‍🧑🏼) have 10, a subdivision flag 7; the rest leaves room for longer sequences Unicode may add.
EMOJI_MAX_LENGTH = 16
HANDLE_SOURCE_MODEL = "model"
HANDLE_SOURCE_TRANSLITERATION = "transliteration"
GIT_INIT_TIMEOUT_SECONDS = 30


class BotError(ValueError):
    """A refused Bot operation: a stable ``code`` for every surface, the HTTP status it maps to, and details."""

    def __init__(self, code: str, message: str, *, status: int = 400, **details: Any) -> None:
        super().__init__(message)
        self.code = code
        self.status = status
        self.details = details


def _not_found(handle: str) -> BotError:
    return BotError("bot_not_found", f"Bot '{handle}' not found", status=404, handle=handle)


def _limit_reached(count: int, main_name: str) -> BotError:
    """``main`` is the main Bot's display name as stored: empty means the reader's localized default."""
    return BotError(
        "bot_limit_reached",
        f"You can have at most {MAX_CUSTOM_BOTS} Bots, not counting the main Bot, and you have {count}. Remove one "
        "with `vibe bot remove <handle>` to add another; a removed Bot keeps its conversation and memory, and setting "
        "it again reconnects them.",
        status=409,
        limit=MAX_CUSTOM_BOTS,
        count=count,
        main=main_name,
    )


def _main_avatar_locked() -> BotError:
    return BotError("bot_main_avatar", "The main Bot always shows the Vibey mascot; its avatar cannot be changed",
                    status=409)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


# --- identity ---------------------------------------------------------------------------------------------------


def bot_session_id(handle: str) -> str:
    return f"{BOT_SESSION_ID_PREFIX}{handle}"


def bot_handle_for_session_id(session_id: Any) -> Optional[str]:
    """The handle a Bot-namespace Session id names, or None for any other Session."""
    text = str(session_id or "")
    if not is_bot_session_id(text):
        return None
    handle = text[len(BOT_SESSION_ID_PREFIX):]
    return handle if BOT_HANDLE_PATTERN.fullmatch(handle) else None


def bot_directory(handle: str) -> Path:
    return paths.get_bot_dir(handle)


def is_valid_handle(handle: Any) -> bool:
    """D2's pattern, and no trailing hyphen: a new Bot's Agent is named after its handle, and an Agent name never
    ends in one, so such a handle could never be created."""
    return isinstance(handle, str) and BOT_HANDLE_PATTERN.fullmatch(handle) is not None and not handle.endswith("-")


def normalize_handle(text: Any) -> Optional[str]:
    """``text`` as a handle: lowercase ASCII letters, digits, and single hyphens, starting with a letter."""
    lowered = str(text or "").lower()
    candidate = re.sub(r"[^a-z0-9]+", "-", lowered).strip("-")
    candidate = re.sub(r"^[^a-z]+", "", candidate)
    candidate = candidate[:BOT_HANDLE_MAX_LENGTH].rstrip("-")
    return candidate if is_valid_handle(candidate) else None


def ascii_name_handle(display_name: str) -> Optional[str]:
    """D2 step 1: an ASCII display name, normalized (``Researcher`` to ``researcher``)."""
    name = str(display_name or "").strip()
    return normalize_handle(name) if name.isascii() else None


def transliterated_handle(display_name: str) -> Optional[str]:
    """D2 step 3: the display name transliterated with ``anyascii`` (``小爱`` to ``xiaoai``)."""
    from anyascii import anyascii

    return normalize_handle(anyascii(str(display_name or "")))


def model_handle(text: Any) -> Optional[str]:
    """A model's proposal, accepted only if it is a handle once trimmed of quoting (``CSO`` reads as ``cso``)."""
    candidate = str(text or "").strip().strip("`'\"").strip().removeprefix("@").lower()
    return candidate if is_valid_handle(candidate) else None


def _with_suffix(base: str, number: int) -> str:
    suffix = f"-{number}"
    return base[: BOT_HANDLE_MAX_LENGTH - len(suffix)].rstrip("-") + suffix


def handle_taken(conn: Connection, handle: str, *, agent_id: Optional[str] = None) -> bool:
    """Whether ``handle`` already names something other than ``agent_id``'s Bot.

    A handle is a Session id, a directory, and an Agent name at once, so any of them in use takes it: another Agent
    named so, another Agent's Bot record (removed ones too, since setting them again reconnects), a ``ses_<handle>``
    Session not run by ``agent_id``, or an existing directory, which is someone's memory. A Bot reconnecting to its
    own record's handle never asks.
    """
    owner_rows = conn.execute(
        select(agents.c.id).where(
            (agents.c.normalized_name == handle)
            | (func.json_extract(agents.c.metadata_json, f"$.{BOT_METADATA_KEY}.handle") == handle)
        )
    ).scalars().all()
    if any(owner != agent_id for owner in owner_rows):
        return True
    session_agent = conn.execute(
        select(agent_sessions.c.agent_id).where(agent_sessions.c.id == bot_session_id(handle)).limit(1)
    ).first()
    if session_agent is not None and (agent_id is None or session_agent[0] != agent_id):
        return True
    # Named mailboxes survive removal of the Agent, Session and directory.
    if conn.scalar(select(mailbox_names.c.name).filter_by(bot=handle).limit(1)) is not None:
        return True
    return bot_directory(handle).exists()


def free_handle(conn: Connection, base: str, *, agent_id: Optional[str] = None) -> str:
    """``base``, or ``base-2``, ``base-3``... skipping reserved handles and taken ones (D2 step 4)."""
    if not is_valid_handle(base):
        raise BotError("bot_handle_invalid", f"'{base}' is not a valid Bot handle", handle=base)
    candidate, number = base, 1
    while candidate in RESERVED_BOT_HANDLES or handle_taken(conn, candidate, agent_id=agent_id):
        number += 1
        candidate = _with_suffix(base, number)
    return candidate


def require_new_handle(conn: Connection, handle: str, *, agent_id: Optional[str] = None) -> str:
    """A handle a caller chose: valid, not reserved, and free. Never suffixed: the caller asked for this one."""
    if not is_valid_handle(handle):
        raise BotError(
            "bot_handle_invalid",
            f"'{handle}' is not a valid Bot handle: 2 to 24 lowercase letters, digits, or hyphens, starting with a "
            "letter and not ending with a hyphen",
            handle=handle,
        )
    if handle in RESERVED_BOT_HANDLES:
        raise BotError("bot_handle_reserved", f"Bot handle '{handle}' is reserved", handle=handle)
    if handle_taken(conn, handle, agent_id=agent_id):
        raise BotError("bot_handle_taken", f"Bot handle '{handle}' is already taken", status=409, handle=handle)
    return handle


def fallback_handle_base(display_name: str) -> str:
    """The handle base without a model: the normalized ASCII name, else the transliteration, else ``bot``."""
    return ascii_name_handle(display_name) or transliterated_handle(display_name) or "bot"


# --- the Bot ----------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Bot:
    handle: str
    display_name: str
    avatar: Optional[dict[str, Any]]
    agent: VibeAgent
    hide_details: bool = True
    #: When the user last sent this Bot a message (D13), read only for the display order (``list_bots_by_recent_use``).
    last_user_message_at: Optional[str] = None
    removal_counts: Optional[dict[str, int]] = None
    #: The voice it speaks with (``core/bot_voices.py``): the one chosen, else the default.
    voice: str = DEFAULT_BOT_VOICE
    #: The user's own labels on it (``core/contact_labels.py``): the word and when it was made. Read with the display order.
    labels: Mapping[str, str] = field(default_factory=dict)
    #: Non-None when this partner kept an existing ordinary chat's Session id (``from-chat``).
    kept_session_id: Optional[str] = None
    #: Origin metadata when promoted from an ordinary chat; None for ordinary Bots.
    from_chat: Optional[dict[str, Any]] = None
    #: Live active name of the chat's former Project (None if it had none or the Project was archived/deleted).
    from_chat_project_name: Optional[str] = None
    #: Returned ordinary chat placement details populated by ``remove_bot`` for ``from_chat`` partners.
    returned_chat: Optional[dict[str, Any]] = None

    @property
    def builtin(self) -> bool:
        return is_main_bot_agent(self.agent)

    @property
    def session_id(self) -> str:
        return self.kept_session_id or bot_session_id(self.handle)

    @property
    def directory(self) -> Path:
        return bot_directory(self.handle)

    @property
    def session_workdir(self) -> str:
        if self.from_chat:
            kept = str(self.from_chat.get("workdir") or "").strip()
            if kept:
                return kept
        return str(self.directory)

    @property
    def role(self) -> str:
        return str(self.agent.description or "")

    def avatar_payload(self) -> Optional[dict[str, Any]]:
        if self.builtin:
            # Whatever an earlier version let the user store, the main Bot is the mascot.
            return {"kind": "mascot"}
        avatar = self.avatar or {}
        if avatar.get("kind") == "emoji":
            return {"kind": "emoji", "emoji": avatar.get("emoji"), "hue": avatar.get("hue")}
        if avatar.get("kind") == "image":
            image = self.directory / AVATAR_FILENAME
            try:
                version = int(image.stat().st_mtime_ns)
            except OSError:
                version = None
            if version is not None:
                return {"kind": "image", "url": f"/api/bots/{self.handle}/avatar?v={version}"}
        return None

    def roster_payload(self) -> dict[str, Any]:
        return {
            "handle": self.handle,
            # Empty means the main Bot's localized default name (D5).
            "display_name": self.display_name,
            "avatar": self.avatar_payload(),
            "session_id": self.session_id,
            "builtin": self.builtin,
        }

    def to_payload(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            **self.roster_payload(),
            "role": self.role,
            "agent_name": self.agent.name,
            "hide_details": self.hide_details,
            "voice": self.voice,
            # The order Bots were added in, for a pick whose faces never move.
            "created_at": canonical_message_timestamp(self.agent.created_at),
            "last_user_message_at": self.last_user_message_at,
        }
        if self.labels:
            payload["labels"] = dict(self.labels)
        if self.from_chat is not None:
            payload["from_chat"] = {
                "title": str(self.from_chat.get("title") or "").strip() or None,
                "project_name": self.from_chat_project_name,
            }
        return payload


def bot_from_agent(agent: VibeAgent) -> Optional[Bot]:
    """The Bot an Agent is, or None: archived, a removed role, or no Bot record."""
    if agent.archived_at is not None:
        return None
    record = agent_bot_record(agent)
    if record is None:
        return None
    avatar = record.get("avatar")
    kept_sid = _kept_session_id(record)
    from_chat = dict(record["from_chat"]) if isinstance(record.get("from_chat"), dict) else None
    return Bot(
        handle=str(record["handle"]),
        display_name=str(record.get("display_name") or ""),
        avatar=dict(avatar) if isinstance(avatar, dict) else None,
        agent=agent,
        # Records written before the switch existed have no value: details stay hidden.
        hide_details=record.get("hide_details") is not False,
        voice=voice_in_force(record.get("voice")),
        kept_session_id=kept_sid,
        from_chat=from_chat,
    )


def bot_voice(conn: Connection, handle: str) -> Optional[str]:
    """The voice a Bot's words are read aloud in, wherever they are read; None when no such Bot is there."""
    agent_id = visible_bot_session_agent_id(conn, bot_session_id_for_handle(conn, handle))
    row = conn.execute(select(agents).where(agents.c.id == agent_id)).mappings().one_or_none() if agent_id else None
    bot = bot_from_agent(VibeAgentStore._from_row(row)) if row else None
    return bot.voice if bot else None


def voice_target_refusal(agent: VibeAgent) -> Optional[str]:
    """Why voice hardware cannot talk with this Bot's Agent, or None when it can.

    The one eligibility rule shared by the voice runtime (``DeviceChat.target``) and the Owner's
    voice hardware settings, so the page never offers or accepts a target the runtime refuses.
    """
    if not agent.enabled or agent.archived_at is not None:
        return "device_target_disabled"
    if agent.backend != "vibey":
        return "device_target_backend"
    if not agent.model or not agent.model.strip():
        return "device_target_model"
    return None


def bot_display_name(agent: VibeAgent, language: str) -> Optional[str]:
    """The name the Workbench shows for the Bot an Agent is, or None when it is no Bot.

    The main Bot's empty display name reads as its localized default (D5), as it does in the Web.
    """
    bot = bot_from_agent(agent)
    if bot is None:
        return None
    if bot.display_name:
        return bot.display_name
    if not bot.builtin:
        return None
    from vibe.i18n import t

    return t("error.bots.mainBotDefaultName", language)


def _record_profile_change(conn: Connection, before: Bot, after: Bot, caller: str, language: str) -> None:
    from storage import messages_service
    from vibe.i18n import t

    def name(bot: Bot) -> str:
        # Old records may predate display name normalization.
        return " ".join((bot_display_name(bot.agent, language) or bot.handle).split())

    old, new = name(before), name(after)
    picture = before.avatar != after.avatar
    if old == new and not picture:
        return
    relation = "self" if caller == before.session_id else "other"
    if relation == "self":
        actor = old
    else:
        # Never copy a private Session title or ID into a shared chat.
        actor = t("bots.changedBy.session", language)
        agent_id = visible_bot_session_agent_id(conn, caller)
        if agent_id:
            row = conn.execute(select(agents).where(agents.c.id == agent_id)).mappings().one()
            partner = bot_from_agent(VibeAgentStore._from_row(row))
            if partner:
                actor = name(partner)
    change = "both" if picture and old != new else "avatar" if picture else "name"
    # Substitute once: braces inside a display name are data, not placeholders.
    text = t(f"bots.changedBy.{relation}.{change}", language).format(actor=actor, old=old, new=new)
    messages_service.append(
        conn, scope_id=None, session_id=before.session_id, platform="avibe", author="system",
        message_type="notify", text=text, read_on_insert=True,
        metadata={"event": messages_service.BOT_PROFILE_EVENT},
    )


def _creation_order(bot: Bot) -> tuple[int, str, str]:
    return (0 if bot.builtin else 1, canonical_message_timestamp(bot.agent.created_at) or "", bot.handle)


def _kept_session_id(record: dict[str, Any]) -> str | None:
    return str(record.get("session_id") or "").strip() or None


def _bot_agents(*columns):
    return select(*columns).where(
        agents.c.archived_at.is_(None),
        func.json_extract(agents.c.metadata_json, f"$.{BOT_METADATA_KEY}.handle").is_not(None),
    )


def enabled_bot_session_ids(conn: Connection) -> frozenset[str]:
    """Badge identity only: no prompts, profile construction or Project lookups."""
    rows = conn.execute(_bot_agents(agents.c.enabled, agents.c.metadata_json))
    return frozenset(
        _kept_session_id(record) or bot_session_id(str(record["handle"]))
        for enabled, raw in rows
        if enabled and (record := bot_record_from_metadata(json_loads(raw, {})))
    )


def _agent_rows(conn: Connection) -> list[VibeAgent]:
    rows = conn.execute(_bot_agents(agents)).mappings().all()
    return [VibeAgentStore._from_row(row) for row in rows]


def _hydrate_from_chat_projects(conn: Connection, bots: list[Bot]) -> list[Bot]:
    """Populate live active Project names for partners promoted from ordinary chats."""
    from storage import project_access_service

    scope_ids = sorted(
        {
            project_access_service.project_scope_id(str(bot.from_chat["project_id"]))
            for bot in bots
            if bot.from_chat and bot.from_chat.get("project_id")
        }
    )
    if not scope_ids:
        return bots
    rows = conn.execute(
        select(
            scopes.c.native_id,
            func.coalesce(func.nullif(scopes.c.display_name, ""), scopes.c.native_id).label("name"),
        )
        .select_from(scopes.outerjoin(scope_settings, scope_settings.c.scope_id == scopes.c.id))
        .where(
            scopes.c.id.in_(scope_ids),
            scopes.c.platform == "avibe",
            scopes.c.scope_type == "project",
            or_(scope_settings.c.enabled.is_(None), scope_settings.c.enabled != 0),
        )
    ).all()
    active_names = {str(native_id): str(name) for native_id, name in rows if native_id and name}
    return [
        replace(bot, from_chat_project_name=active_names.get(str(bot.from_chat.get("project_id") or "")))
        if bot.from_chat
        else bot
        for bot in bots
    ]


def list_bots_in(conn: Connection) -> list[Bot]:
    """Every Bot, the main Bot first, then in creation order: its Agent's."""
    bots = [bot for bot in map(bot_from_agent, _agent_rows(conn)) if bot is not None]
    return sorted(_hydrate_from_chat_projects(conn, bots), key=_creation_order)


def list_visible_bots_in(conn: Connection) -> list[Bot]:
    visible = visible_bot_session_ids(conn)
    return [bot for bot in list_bots_in(conn) if bot.session_id in visible]


def last_user_messages(conn: Connection, session_ids: Iterable[str]) -> dict[str, tuple[str, str]]:
    """The newest message the user sent into each of these Sessions, as ``(created_at, id)`` by Session id; a Session
    without one is absent.

    Only the user's own messages are ``user``-typed, whatever device or platform sent them: Harness inputs, other Bots'
    ``--bot`` messages, and Agent runs are ``harness``, and replies are the Agent's. Message times may be whole seconds,
    so the time-sortable id breaks ties, as the transcript's order does. One statement, and one index lookup per
    Session (``ix_messages_session_type_created_id``): its cost does not grow with history.
    """
    ids = sorted({str(session_id) for session_id in session_ids if session_id})
    if not ids:
        return {}
    newest = (
        select(messages.c.id)
        .where(messages.c.session_id == agent_sessions.c.id, messages.c.type == "user")
        .order_by(messages.c.created_at.desc(), messages.c.id.desc())
        .limit(1)
        .correlate(agent_sessions)
        .scalar_subquery()
    )
    rows = conn.execute(
        select(agent_sessions.c.id, messages.c.created_at, messages.c.id)
        .select_from(agent_sessions.join(messages, messages.c.id == newest))
        .where(agent_sessions.c.id.in_(ids))
    ).all()
    return {session_id: (str(at), str(message_id)) for session_id, at, message_id in rows}


def list_bots_by_recent_use(conn: Connection, *, visible_only: bool = False) -> list[Bot]:
    """Every Bot in display order (D13): the main Bot first; then the Bots the user last sent a message, newest first;
    then those never messaged, in creation order. Every Web surface that lists Bots shows this order."""
    bots = list_visible_bots_in(conn) if visible_only else list_bots_in(conn)
    latest = last_user_messages(conn, (bot.session_id for bot in bots))
    bots = [
        replace(bot, last_user_message_at=latest[bot.session_id][0]) if bot.session_id in latest else bot
        for bot in bots
    ]
    labels = contact_labels.here(conn)
    bots = [replace(bot, labels=labels[bot.handle]) if labels.get(bot.handle) else bot for bot in bots]
    main = [bot for bot in bots if bot.builtin]
    messaged = sorted(
        (bot for bot in bots if not bot.builtin and bot.session_id in latest),
        key=lambda bot: latest[bot.session_id],
        reverse=True,
    )
    never = [bot for bot in bots if not bot.builtin and bot.session_id not in latest]
    return main + messaged + never


def counts_toward_limit(bot: Bot) -> bool:
    """Whether ``bot`` takes one of the ``MAX_CUSTOM_BOTS`` places: a current custom Bot (D12).

    The main Bot and the system Bots do not count. A removed Bot is not a current Bot, so it frees its place, and
    setting it again takes one.
    """
    return not bot.builtin and bot.handle not in SYSTEM_BOT_HANDLES


def bot_limit_payload(bots: Iterable[Bot]) -> dict[str, int]:
    """The limit as the Web reads it beside the Bot list: the places ``bots`` take, and how many there are."""
    return {"count": sum(1 for bot in bots if counts_toward_limit(bot)), "max": MAX_CUSTOM_BOTS}


def require_room_for_bot(conn: Connection) -> None:
    """Refuse adding a Bot once ``MAX_CUSTOM_BOTS`` count. Run it under the write lock of the transaction that adds
    the Bot, so two adds racing for the last place cannot both take it."""
    bots = list_bots_in(conn)
    count = bot_limit_payload(bots)["count"]
    if count >= MAX_CUSTOM_BOTS:
        raise _limit_reached(count, next((bot.display_name for bot in bots if bot.builtin), ""))


def hidden_bot_session_ids(conn: Connection, context: AuthorizationContext | None) -> list[str]:
    """Retained Bot conversations that are not on this reader's roster."""
    return sorted(stored_hidden_bot_session_ids(conn, can_read=context is None or context.can_read_instance))


# --- directories ------------------------------------------------------------------------------------------------


def ensure_bot_directory(handle: str) -> Path:
    """The Bot's working directory: created with ``git init`` and nothing else (D7). Idempotent."""
    directory = bot_directory(handle)
    directory.mkdir(parents=True, exist_ok=True)
    if not (directory / ".git").exists():
        init_bot_repository(directory)
    return directory


def init_bot_repository(directory: Path) -> bool:
    from core.bot_git import bot_git_environment
    from core.git_binary import resolve_git

    git = resolve_git()
    if git is None:
        logger.warning("Git is unavailable; the Bot directory %s starts without history", directory)
        return False
    try:
        result = subprocess.run(
            [str(git.path), "-c", "init.defaultBranch=main", "init", "--quiet", str(directory)],
            check=False,
            capture_output=True,
            text=True,
            env=bot_git_environment(),
            timeout=GIT_INIT_TIMEOUT_SECONDS,
        )
    except (OSError, subprocess.SubprocessError):
        logger.warning("git init failed for the Bot directory %s", directory, exc_info=True)
        return False
    if result.returncode != 0:
        logger.warning("git init failed for the Bot directory %s: %s", directory, result.stderr.strip())
        return False
    return True


# --- validation -------------------------------------------------------------------------------------------------


def _clean_display_name(value: Any, *, required: bool) -> str:
    name = " ".join(str(value or "").split())
    if not name and required:
        raise BotError("bot_display_name_required", "A Bot needs a display name")
    if len(name) > DISPLAY_NAME_MAX_LENGTH:
        raise BotError(
            "bot_display_name_too_long", f"A Bot's display name has at most {DISPLAY_NAME_MAX_LENGTH} characters"
        )
    return name


def clean_emoji_avatar(value: Any) -> Optional[dict[str, Any]]:
    """An emoji avatar (``{"emoji": ..., "hue": 0-359}``), or None to clear it."""
    if value is None:
        return None
    if not isinstance(value, Mapping):
        raise BotError("bot_avatar_invalid", "An avatar is an object with an emoji and a hue")
    emoji = str(value.get("emoji") or "").strip()
    hue = value.get("hue")
    if (
        not emoji
        or len(emoji) > EMOJI_MAX_LENGTH
        or any(char.isspace() or ord(char) < 32 for char in emoji)
        or isinstance(hue, bool)
        or not isinstance(hue, int)
        or not 0 <= hue < 360
    ):
        raise BotError("bot_avatar_invalid", "An emoji avatar needs one emoji and a hue from 0 to 359")
    return {"kind": "emoji", "emoji": emoji, "hue": hue}


def scaled_avatar_png(data: bytes) -> bytes:
    """An uploaded image as a ``AVATAR_SIZE`` square PNG, center-cropped (D5)."""
    from PIL import Image, ImageOps, UnidentifiedImageError

    from core.media_types import registered_image_formats

    if not data:
        raise BotError("bot_avatar_invalid", "The avatar upload is empty")
    if len(data) > AVATAR_MAX_UPLOAD_BYTES:
        raise BotError("bot_avatar_too_large", "The avatar upload is larger than 10 MB", status=413)
    try:
        with Image.open(io.BytesIO(data), formats=registered_image_formats()) as image:
            image = ImageOps.exif_transpose(image)
            image = image.convert("RGBA")
            image = ImageOps.fit(image, (AVATAR_SIZE, AVATAR_SIZE), Image.Resampling.LANCZOS)
            output = io.BytesIO()
            image.save(output, format="PNG", optimize=True)
            return output.getvalue()
    except (UnidentifiedImageError, OSError, ValueError, Image.DecompressionBombError) as exc:
        raise BotError("bot_avatar_invalid", "The avatar upload is not a readable image") from exc


# --- the service ------------------------------------------------------------------------------------------------


class BotService:
    """Bot operations over the Agent catalog, Sessions, and directories. Owner only (D1)."""

    def __init__(self, store: Optional[VibeAgentStore] = None) -> None:
        self._own_store = store is None
        self.store = store or VibeAgentStore()
        self.engine = self.store.engine

    def close(self) -> None:
        if self._own_store:
            self.store.close()

    def __enter__(self) -> "BotService":
        return self

    def __exit__(self, *_exc: Any) -> None:
        self.close()

    # reads

    @staticmethod
    def roster(conn: Connection, *, authorization_context: AuthorizationContext) -> list[Bot]:
        require_instance_read(authorization_context)
        return list_bots_by_recent_use(conn, visible_only=True)

    @staticmethod
    def roster_avatar_path(conn: Connection, handle: str, *, authorization_context: AuthorizationContext) -> Path:
        require_instance_read(authorization_context)
        if visible_bot_session_agent_id(conn, bot_session_id_for_handle(conn, handle)) is None:
            raise _not_found(handle)
        return BotService._avatar_file(BotService._require_bot(conn, handle))

    def list_bots(self, *, authorization_context: Any = None) -> list[Bot]:
        require_instance_role(authorization_context, "member")
        with self.engine.connect() as conn:
            return list_bots_by_recent_use(conn)

    def get_bot(self, handle: str, *, authorization_context: Any = None) -> Bot:
        require_instance_role(authorization_context, "member")
        with self.engine.connect() as conn:
            return self._require_bot(conn, handle)

    @staticmethod
    def _require_bot(conn: Connection, handle: str) -> Bot:
        handle = str(handle or "").strip()
        for bot in list_bots_by_recent_use(conn):
            if bot.handle == handle:
                return bot
        raise _not_found(handle)

    # the Bot's Session and directory

    def _read_only_engine(self):
        from storage.db import (
            get_cached_sqlite_engine,
            is_migration_lock_held_by_current_thread,
            resolve_sqlite_path,
        )

        db_path = getattr(self.store, "db_path", None)
        url = getattr(self.engine, "url", None)
        if (
            isinstance(db_path, Path)
            and not getattr(self.store, "_owns_engine", False)
            and not is_migration_lock_held_by_current_thread(db_path)
            and url is not None
            and url.query.get("mode") != "ro"
            and url.database
            and url.database != ":memory:"
        ):
            try:
                if Path(url.database).resolve() == resolve_sqlite_path(db_path).resolve():
                    return get_cached_sqlite_engine(db_path, read_only=True)
            except OSError:
                pass
        return self.engine

    def ensure_home(self, bot: Bot, *, authorization_context: Any = None) -> dict[str, Any]:
        """Prepare the Bot's directory and Session, creating what is missing; returns the Session payload."""
        from storage import workbench_sessions_service

        context = require_instance_role(authorization_context, "member")
        directory = bot_directory(bot.handle)
        expected_workdir = bot.session_workdir
        if (
            directory.is_dir()
            and (directory / ".git").exists()
            and workbench_sessions_service.desktop_mini_owner_key(context) is not None
        ):
            with self._read_only_engine().connect() as conn:
                row = conn.execute(
                    select(agent_sessions).where(agent_sessions.c.id == bot.session_id)
                ).mappings().first()
                if row is not None:
                    try:
                        needs_repair = workbench_sessions_service._bot_session_repairs(
                            row,
                            session_id=bot.session_id,
                            agent={"id": bot.agent.id, "name": bot.agent.name},
                            workdir=expected_workdir,
                            location=None,
                            legacy_builtin=False,
                        )
                    except (
                        workbench_sessions_service.MainSessionArchivedError,
                        workbench_sessions_service.MainSessionInvariantError,
                    ):
                        needs_repair = True
                    if not needs_repair:
                        try:
                            return workbench_sessions_service.get_session(
                                conn, bot.session_id, authorization_context=context
                            )
                        except LookupError:
                            pass
        directory = ensure_bot_directory(bot.handle)
        expected_workdir = bot.session_workdir if bot.from_chat else str(directory)
        with self.engine.begin() as conn:
            return workbench_sessions_service.ensure_bot_session(
                conn,
                session_id=bot.session_id,
                agent={"id": bot.agent.id, "name": bot.agent.name},
                workdir=expected_workdir,
                title=bot.display_name or None,
                authorization_context=context,
            )

    def ensure_main_bot(self, *, authorization_context: Any = None) -> Bot:
        """The main Bot with its Agent, directory, and ``ses_main``, created or repaired on use."""
        require_instance_role(authorization_context, "member")
        bot = bot_from_agent(self.store.ensure_main_bot_agent())
        if bot is None:
            raise BotError("bot_main_unavailable", "The main Bot's Agent is unavailable", status=409)
        self.ensure_home(bot, authorization_context=authorization_context)
        return bot

    # writes

    def create_bot(
        self,
        *,
        display_name: Any,
        handle: Optional[str] = None,
        role: Any = None,
        avatar: Any = None,
        model: Optional[str] = None,
        reasoning_effort: Optional[str] = None,
        authorization_context: Any = None,
    ) -> Bot:
        """A new Vibey Agent and its Bot (D4 ``create``): its directory and Session are created with it.

        The Agent is named after the handle. Its role is its description (D1). Without a model it follows the
        main Bot's model and effort (D5).
        """
        context = require_instance_role(authorization_context, "member")
        # Said first, since nothing else about this request can succeed; decided again under the lock below.
        with self.engine.connect() as conn:
            require_room_for_bot(conn)
        name = _clean_display_name(display_name, required=True)
        avatar_record = clean_emoji_avatar(avatar)
        if not str(model or "").strip():
            # The main Bot's model, or Vibey's while the main Bot has none yet.
            for follows in (self.store.get_main_bot_agent(), self.store.get_builtin_default_agent_for_backend("vibey")):
                if follows is not None and str(follows.model or "").strip():
                    model, reasoning_effort = follows.model, reasoning_effort or follows.reasoning_effort
                    break
        requested = str(handle or "").strip() or None
        chosen: dict[str, str] = {}

        def claim(conn: Connection, agent: VibeAgent) -> None:
            # Decided under the writer lock, in the inserting transaction, so two creates cannot take one handle, and
            # two adds cannot take the last place.
            require_room_for_bot(conn)
            if requested is not None:
                resolved = require_new_handle(conn, requested)
            else:
                resolved = free_handle(conn, fallback_handle_base(name))
            if resolved != agent.normalized_name:
                raise _HandleMoved(resolved)
            chosen["handle"] = resolved

        base = requested or fallback_handle_base(name)
        for _attempt in range(5):
            with self.engine.connect() as conn:
                candidate = require_new_handle(conn, base) if requested else free_handle(conn, base)
            try:
                agent = self.store._create(
                    name=candidate,
                    backend=BOT_BACKEND,
                    description=str(role or "").strip() or None,
                    model=model,
                    reasoning_effort=reasoning_effort,
                    store_metadata={
                        BOT_METADATA_KEY: {
                            "handle": candidate,
                            "display_name": name,
                            "avatar": avatar_record,
                        }
                    },
                    user_context=context,
                    before_insert=claim,
                )
            except _HandleMoved:
                continue
            break
        else:
            raise BotError("bot_handle_taken", "Could not reserve a Bot handle; try again", status=409)
        bot = bot_from_agent(agent)
        assert bot is not None
        self.ensure_home(bot, authorization_context=context)
        publish_bots_changed(bot.handle)
        return bot

    def set_bot(
        self,
        agent_name: str,
        *,
        display_name: Any,
        avatar: Any = ...,
        authorization_context: Any = None,
    ) -> Bot:
        """Make an existing enabled Vibey Agent a Bot (D4 ``set``).

        Its handle is its Agent name, or the handle it had if it was a Bot before, which reconnects its Session and
        directory (D1). So does its avatar, unless one is given; None gives it the default.
        """
        context = require_instance_role(authorization_context, "member")
        name = _clean_display_name(display_name, required=True)
        avatar_record = None if avatar is ... else clean_emoji_avatar(avatar)
        try:
            normalized = normalize_agent_name(agent_name)
        except ValueError as exc:
            raise BotError("bot_agent_not_found", f"Agent '{agent_name}' not found", status=404) from exc
        with self.engine.begin() as conn:
            reserve_write_lock(conn)
            row = conn.execute(select(agents).where(agents.c.normalized_name == normalized).limit(1)).mappings().first()
            if row is None or row["archived_at"] is not None:
                raise BotError("bot_agent_not_found", f"Agent '{agent_name}' not found", status=404)
            agent = VibeAgentStore._from_row(row)
            VibeAgentStore._require_manageable_agent(conn, agent, user_context=context)
            if agent.backend != BOT_BACKEND:
                raise BotError(
                    "bot_agent_backend", f"Only Vibey Agents can be Bots; '{agent.name}' runs on {agent.backend}"
                )
            if is_builtin_default_agent(agent):
                # Vibey stays an ordinary worker: listed among Agents, mentionable, and the default (bots.md D9).
                raise BotError("bot_agent_builtin", f"The built-in Agent '{agent.name}' cannot be a Bot", status=409)
            if _is_default_agent(conn, agent):
                raise BotError(
                    "bot_agent_default", f"Agent '{agent.name}' is the default Agent; choose another default first",
                    status=409,
                )
            if not agent.enabled:
                raise BotError("bot_agent_disabled", f"Agent '{agent.name}' is disabled", status=409)
            if agent_bot_record(agent) is not None:
                raise BotError("bot_agent_is_bot", f"Agent '{agent.name}' is already a Bot", status=409)
            require_room_for_bot(conn)
            previous = agent.metadata.get(BOT_METADATA_KEY)
            previous = dict(previous) if isinstance(previous, dict) else {}
            handle = str(previous.get("handle") or "")
            if not is_valid_handle(handle):
                handle = free_handle(conn, normalize_handle(agent.normalized_name) or fallback_handle_base(name),
                                     agent_id=agent.id)
            record = {
                "handle": handle,
                "display_name": name,
                "avatar": previous.get("avatar") if avatar is ... else avatar_record,
            }
            # Setting a removed Bot again reconnects its conversation as the user left it.
            if isinstance(previous.get("hide_details"), bool):
                record["hide_details"] = previous["hide_details"]
            if previous.get("voice"):
                record["voice"] = previous["voice"]
            self._write_record(conn, agent, record)
            self._sync_session_title(conn, bot_session_id(handle), name)
            from storage.bot_removal import resume_removed_work
            from storage.workbench_sessions_service import ensure_bot_session, sync_bot_route

            if previous.get("pause_id"):
                # Repair visibility before testing whether another removed Bot blocks the return.
                ensure_bot_session(conn, session_id=bot_session_id(handle), agent={"id": agent.id, "name": agent.name},
                                   workdir=str(bot_directory(handle)), title=name, authorization_context=context)
            sync_bot_route(conn, bot_session_id(handle), agent_id=agent.id)
            changed = resume_removed_work(conn, agent.id, previous)
            # A Bot set again reconnects its conversation, and with it when the user last wrote there.
            bot = self._require_bot(conn, handle)
        self.ensure_home(bot, authorization_context=context)
        for kind in changed:
            publish_definitions_updated(definition_type=kind)
        publish_bots_changed(bot.handle)
        return bot

    def update_bot(
        self,
        handle: str,
        *,
        display_name: Any = ...,
        avatar: Any = ...,
        hide_details: Any = ...,
        voice: Any = ...,
        labels: Any = ...,
        caller_session_id: str | None = None,
        authorization_context: Any = None,
    ) -> Bot:
        """Change a Bot's profile or conversation settings (D5 ``PATCH``). Its place follows use (D13)."""
        context = require_instance_role(authorization_context, "member")
        if caller_session_id:
            from core.mention_resolution import _configured_language
            from storage.message_revisions import optional

            language = _configured_language()  # Read configuration before taking the write lock.
        with self.engine.begin() as conn:
            reserve_write_lock(conn)
            bot = self._require_bot(conn, handle)
            VibeAgentStore._require_manageable_agent(conn, bot.agent, user_context=context)
            if avatar is not ... and bot.builtin:
                raise _main_avatar_locked()
            record = dict(agent_bot_record(bot.agent) or {})
            if display_name is not ...:
                record["display_name"] = _clean_display_name(display_name, required=not bot.builtin)
            if avatar is not ...:
                record["avatar"] = clean_emoji_avatar(avatar)
            if hide_details is not ...:
                if not isinstance(hide_details, bool):
                    raise BotError("bot_hide_details_invalid", "Hide details is on or off")
                record["hide_details"] = hide_details
            if voice is not ...:
                if voice is None:
                    record.pop("voice", None)  # As if never chosen: the default, whichever it is then.
                elif isinstance(voice, str) and voice in BOT_VOICES:
                    record["voice"] = voice
                else:
                    raise BotError("bot_voice_invalid", f"No such voice; choose one of {', '.join(BOT_VOICES)}")
            if labels is not ...:
                try:
                    contact_labels.edit_here(conn, bot.handle, labels)
                except ValueError as exc:
                    raise BotError("bot_labels_invalid", str(exc)) from None
            self._write_record(conn, bot.agent, record)
            if display_name is not ...:
                self._sync_session_title(conn, bot.session_id, record["display_name"])
            updated = self._require_bot(conn, handle)
            if caller_session_id:
                with optional(conn):
                    _record_profile_change(conn, bot, updated, caller_session_id, language)
        publish_bots_changed(handle)
        return updated

    def _removable(self, conn, handle, context):
        bot = self._require_bot(conn, handle)
        if bot.builtin:
            raise BotError("bot_main_not_removable", "The main Bot cannot be removed", status=409)
        VibeAgentStore._require_manageable_agent(conn, bot.agent, user_context=context)
        return bot

    def removal_preview(self, handle: str, *, authorization_context: Any = None) -> dict[str, int]:
        from storage.bot_removal import removal_counts

        context = require_instance_role(authorization_context, "member")
        with self.engine.connect() as conn:
            conn.exec_driver_sql("BEGIN")
            return removal_counts(conn, self._removable(conn, handle, context))

    def promote_chat(
        self,
        session_id: str,
        *,
        display_name: Any,
        authorization_context: Any = None,
    ) -> tuple[Bot, dict[str, Any]]:
        """Turn an active ordinary Vibey chat into a partner, keeping its Session id, memory, Tasks and Watches."""
        from storage import empty_topic, project_access_service
        from storage.workbench_sessions_service import sync_bot_route

        context = require_instance_role(authorization_context, "member")
        sid = str(session_id or "").strip()
        if not sid:
            raise BotError("bot_chat_not_eligible", "Only an ordinary chat can become a partner", status=409)
        name = _clean_display_name(display_name, required=True)

        def _validate_chat(conn: Connection) -> tuple[Mapping[str, Any], Optional[str]]:
            row = conn.execute(select(agent_sessions).where(agent_sessions.c.id == sid).limit(1)).mappings().first()
            if row is None or not empty_topic.visible_to_context(row["metadata_json"], context):
                raise BotError("bot_chat_not_found", f"Session '{sid}' not found", status=404, session_id=sid)
            if row["status"] != "active" or row["visibility"] not in ("foreground", "background"):
                raise BotError("bot_chat_not_eligible", "Only an active chat can become a partner", status=409)
            if is_bot_session(conn, sid):
                raise BotError("bot_chat_already_bot", "This chat is already a partner", status=409)
            origin_project_id: Optional[str] = None
            if row["scope_id"] is not None:
                origin_project_id = project_access_service.project_id_from_scope_id(row["scope_id"])
                if origin_project_id is None:
                    raise BotError("bot_chat_not_eligible", "Only an ordinary Workbench chat can become a partner", status=409)
            if not bot_chat_backend_supported(row["agent_backend"]):
                raise BotError(
                    "bot_chat_backend",
                    f"Only Vibey chats can become partners; this chat runs on {row['agent_backend']}",
                    status=409,
                    backend=str(row["agent_backend"] or ""),
                )
            return row, origin_project_id

        with self.engine.connect() as conn:
            require_room_for_bot(conn)
            preview_row, _ = _validate_chat(conn)
            prior_agent: Optional[VibeAgent] = None
            if preview_row["agent_id"]:
                prior_row = conn.execute(
                    select(agents).where(agents.c.id == preview_row["agent_id"]).limit(1)
                ).mappings().first()
                if prior_row is not None:
                    prior_agent = VibeAgentStore._from_row(prior_row)

        origin_title = " ".join(str(preview_row["title"] or "").split()) or None
        model = str(preview_row["model"] or "").strip() or (
            str(prior_agent.model or "").strip() if prior_agent is not None else ""
        ) or None
        reasoning_effort = str(preview_row["reasoning_effort"] or "").strip() or (
            str(prior_agent.reasoning_effort or "").strip() if prior_agent is not None else ""
        ) or None
        if not model:
            for follows in (self.store.get_main_bot_agent(), self.store.get_builtin_default_agent_for_backend(BOT_BACKEND)):
                if follows is not None and str(follows.model or "").strip():
                    model = follows.model
                    reasoning_effort = reasoning_effort or follows.reasoning_effort
                    break
        system_prompt = (
            prior_agent.system_prompt
            if prior_agent is not None and not is_builtin_default_agent(prior_agent) and prior_agent.system_prompt
            else None
        )

        transition: dict[str, Any] = {}
        promoted: dict[str, Bot] = {}
        base = fallback_handle_base(name)

        def before_insert(conn: Connection, agent: VibeAgent) -> None:
            require_room_for_bot(conn)
            row, origin_project_id = _validate_chat(conn)
            resolved = free_handle(conn, base)
            if resolved != agent.normalized_name:
                raise _HandleMoved(resolved)
            kept_workdir = str(row["workdir"] or "").strip() or str(bot_directory(resolved))
            from_chat_record = {
                "scope_id": row["scope_id"],
                "project_id": origin_project_id,
                "title": " ".join(str(row["title"] or "").split()) or None,
                "agent_id": row["agent_id"],
                "agent_name": row["agent_name"],
                "workdir": kept_workdir,
                "session_id": sid,
            }
            agent.metadata[BOT_METADATA_KEY]["from_chat"] = from_chat_record
            transition.clear()
            transition.update(
                session_id=sid,
                previous_scope_id=row["scope_id"],
                previous_project_id=origin_project_id,
                pinned=bool(row["pinned"]),
                kept_workdir=kept_workdir,
                session_anchor=sid,
                raw_metadata=row["metadata_json"],
                was_empty=False,
            )

        def after_insert(conn: Connection, agent: VibeAgent) -> None:
            raw = transition["raw_metadata"]
            try:
                meta = json.loads(raw) if isinstance(raw, str) and raw else {}
            except (TypeError, ValueError):
                meta = {}
            if not isinstance(meta, dict):
                meta = {}
            removed_owner = meta.pop(empty_topic.OPENED_EMPTY_BY_KEY, None)
            removed_token = meta.pop(empty_topic.OPENED_EMPTY_TOKEN_KEY, None)
            if removed_owner is not None or removed_token is not None:
                transition["was_empty"] = True
                if isinstance(removed_owner, str) and removed_owner:
                    empty_topic.forget_candidate(conn, removed_owner, sid)
                empty_topic.forget_private_index(conn, sid)
            meta[MAIN_SESSION_METADATA_KEY] = BOT_SESSION_METADATA_VALUE
            now_z = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            conn.execute(
                update(agent_sessions)
                .where(agent_sessions.c.id == sid)
                .values(
                    agent_id=agent.id,
                    agent_name=agent.name,
                    scope_id=None,
                    visibility="foreground",
                    title=name,
                    workdir=transition["kept_workdir"],
                    session_anchor=transition["session_anchor"],
                    metadata_json=json.dumps(meta, ensure_ascii=False, sort_keys=True, separators=(",", ":")),
                    updated_at=now_z,
                )
            )
            sync_bot_route(conn, sid, agent_id=agent.id)
            bump_promoted_bots_gen(conn)
            promoted["bot"] = self._require_bot(conn, agent.normalized_name)

        for _attempt in range(5):
            with self.engine.connect() as conn:
                candidate = free_handle(conn, base)
            try:
                self.store._create(
                    name=candidate,
                    backend=BOT_BACKEND,
                    description=origin_title,
                    model=model,
                    reasoning_effort=reasoning_effort,
                    system_prompt=system_prompt,
                    store_metadata={
                        BOT_METADATA_KEY: {
                            "handle": candidate,
                            "display_name": name,
                            "avatar": None,
                            "session_id": sid,
                        }
                    },
                    user_context=context,
                    before_insert=before_insert,
                    after_insert=after_insert,
                )
            except _HandleMoved:
                continue
            break
        else:
            raise BotError("bot_handle_taken", "Could not reserve a Bot handle; try again", status=409)

        if transition.get("was_empty"):
            empty_topic.note_public_committed(self.engine, sid)
        bot = promoted["bot"]
        note_promoted_bot_committed(self.engine, sid, bot.handle)
        ensure_bot_directory(bot.handle)
        publish_bots_changed(
            bot.handle,
            moved={"session_id": sid, "previous_project_id": transition.get("previous_project_id")},
        )
        return bot, {
            "session_id": sid,
            "previous_scope_id": transition.get("previous_scope_id"),
            "previous_project_id": transition.get("previous_project_id"),
            "pinned": bool(transition.get("pinned")),
            "was_empty": bool(transition.get("was_empty")),
        }

    def remove_bot(self, handle: str, *, authorization_context: Any = None) -> Bot:
        """Drop the Bot role. Ordinary Bots keep a hidden Session; promoted chats return to being ordinary chats."""
        from uuid import uuid4
        from storage import project_access_service
        from storage.background_turn_runs import run_update_event_transaction
        from storage.bot_removal import removal_counts

        context = require_instance_role(authorization_context, "member")
        returned_chat: Optional[dict[str, Any]] = None
        with run_update_event_transaction(self.engine) as conn:
            reserve_write_lock(conn)
            bot = self._removable(conn, handle, context)
            record = dict(agent_bot_record(bot.agent) or {})
            from core import mail_names

            now = datetime.now(timezone.utc)
            if bot.from_chat is not None:
                counts = removal_counts(conn, bot, pause_id=None)
                origin = bot.from_chat
                origin_project_id = str(origin.get("project_id") or "").strip() or None
                restored_project_id = (
                    origin_project_id
                    if origin_project_id and project_access_service.is_active_project(conn, origin_project_id)
                    else None
                )
                restored_scope_id = (
                    project_access_service.project_scope_id(restored_project_id)
                    if restored_project_id
                    else None
                )
                restored_agent_id: Optional[str] = None
                restored_agent_name: Optional[str] = None
                origin_agent_id = str(origin.get("agent_id") or "").strip() or None
                if origin_agent_id:
                    candidate_row = conn.execute(
                        select(agents).where(agents.c.id == origin_agent_id).limit(1)
                    ).mappings().first()
                    if candidate_row is not None:
                        candidate_agent = VibeAgentStore._from_row(candidate_row)
                        if (
                            candidate_agent.archived_at is None
                            and candidate_agent.enabled
                            and candidate_agent.backend == BOT_BACKEND
                            and agent_bot_record(candidate_agent) is None
                        ):
                            restored_agent_id = candidate_agent.id
                            restored_agent_name = candidate_agent.name
                if restored_agent_id is None:
                    fallback_row = conn.execute(
                        select(agents)
                        .where(
                            agents.c.backend == BOT_BACKEND,
                            agents.c.archived_at.is_(None),
                            agents.c.enabled.is_(True),
                            agents.c.source == "builtin",
                            func.json_extract(agents.c.metadata_json, "$.builtin_default") == 1,
                        )
                        .limit(1)
                    ).mappings().first()
                    if fallback_row is not None:
                        restored_agent_id = str(fallback_row["id"])
                        restored_agent_name = str(fallback_row["name"])
                    else:
                        restored_agent_id = None
                        restored_agent_name = str(origin.get("agent_name") or BOT_BACKEND)

                session_row = conn.execute(
                    select(agent_sessions).where(agent_sessions.c.id == bot.session_id).limit(1)
                ).mappings().first()
                restored_title = str(origin.get("title") or "").strip() or (
                    str(session_row["title"]).strip() if session_row and session_row["title"] else None
                )
                if session_row is not None:
                    try:
                        meta = json.loads(session_row["metadata_json"] or "{}")
                    except (TypeError, ValueError):
                        meta = {}
                    if not isinstance(meta, dict):
                        meta = {}
                    meta.pop(MAIN_SESSION_METADATA_KEY, None)
                    conn.execute(
                        update(agent_sessions)
                        .where(agent_sessions.c.id == bot.session_id)
                        .values(
                            scope_id=restored_scope_id,
                            agent_id=restored_agent_id,
                            agent_name=restored_agent_name,
                            title=restored_title,
                            metadata_json=json.dumps(meta, ensure_ascii=False, sort_keys=True, separators=(",", ":")),
                            updated_at=now.strftime("%Y-%m-%dT%H:%M:%SZ"),
                        )
                    )
                    returned_chat = {
                        "session_id": bot.session_id,
                        "scope_id": restored_scope_id,
                        "project_id": restored_project_id,
                        "title": restored_title,
                        "visibility": str(session_row["visibility"] or "foreground"),
                        "pinned": bool(session_row["pinned"]),
                    }
                record["removed_at"] = now.isoformat()
                record.pop("session_id", None)
                self._write_record(conn, bot.agent, record)
                # Preserve historical topic/partner turn privacy after the chat returns to a
                # Viewer-readable Project: mark turns that spoke by send or handled topic input
                # so private_steps and search filtering continue to hide them independently of
                # whether the Session is currently a partner.
                conn.exec_driver_sql(
                    """UPDATE session_turns
                       SET terminal_evidence_json = json_set(
                           CASE WHEN json_valid(terminal_evidence_json)
                                 AND json_type(terminal_evidence_json) = 'object'
                                THEN terminal_evidence_json ELSE '{}' END,
                           '$.partner_private', json('true')
                       )
                       WHERE session_id = ?
                         AND (
                             json_type(CASE WHEN json_valid(terminal_evidence_json) THEN terminal_evidence_json END, '$.speaks_by_send') = 'true'
                             OR EXISTS (
                                 SELECT 1 FROM message_deliveries d
                                 WHERE d.turn_id = session_turns.id
                                   AND (d.room_id IS NOT NULL OR d.id LIKE 'topic:%')
                             )
                         )""",
                    (bot.session_id,),
                )
                # Fence any pending partner-topic deliveries (queued or interrupt_waiting)
                # before the chat returns to a Project so they cannot start in the ordinary chat.
                from core.session_turns import SessionTurnManager
                from storage import message_deliveries as md_store

                pending_topic_rows = conn.exec_driver_sql(
                    """SELECT id, state FROM message_deliveries
                       WHERE session_id = ?
                         AND state IN ('queued', 'interrupt_waiting')
                         AND (room_id IS NOT NULL OR id LIKE 'topic:%')""",
                    (bot.session_id,),
                ).all()
                for pending_did, pending_state in pending_topic_rows:
                    if pending_state == "interrupt_waiting":
                        SessionTurnManager.retire_waiting_successor(
                            conn, bot.session_id, str(pending_did), reason="partner_removed",
                        )
                    else:
                        md_store.retire_queued_with_run(conn, bot.session_id, str(pending_did))
                from storage import matters

                matters.session_ended(conn, bot.session_id, how="left")
                conn.exec_driver_sql(
                    """UPDATE run_definitions
                       SET metadata_json = json_set(
                           metadata_json,
                           '$.watch_target.partner_private', json('true')
                       )
                       WHERE definition_type = 'watch'
                         AND session_id = ?
                         AND json_valid(metadata_json)
                         AND json_type(metadata_json, '$.watch_target.speaks_by_send') = 'true'""",
                    (bot.session_id,),
                )
                # What has ended and still waits to be told carries the words of a private command: only that it ended is told here.
                from storage import background as bg_store, background_turn_runs as bg_runs
                from storage.job_watch_privacy import only_that_it_ended
                from storage.models import agent_runs, run_definitions

                private_job_runs = conn.execute(
                    select(agent_runs)
                    .join(run_definitions, run_definitions.c.id == agent_runs.c.definition_id)
                    .where(
                        run_definitions.c.definition_type == "watch",
                        run_definitions.c.session_id == bot.session_id,
                        func.json_valid(run_definitions.c.metadata_json) == 1,
                        func.json_type(run_definitions.c.metadata_json, "$.watch_target.partner_private") == "true",
                        agent_runs.c.run_type != "watch_runtime",  # The command itself, which goes on.
                        # Behind a long Turn it is claimed, and its words stand in the queue.
                        agent_runs.c.status.in_(("pending", "queued", "running", "processing")),
                    )
                ).mappings().all()
                for run in private_job_runs:
                    told = only_that_it_ended(dict(run), run["definition_id"])
                    if run["delivery_id"]:
                        if not md_store.retire_queued_with_run(conn, bot.session_id, str(run["delivery_id"])):
                            continue  # The partner has it already.
                    elif run["status"] in ("running", "processing"):  # On its way into the queue, which asks whether it was cancelled.
                        if not bg_runs.cancel_bound_run(conn, run["id"], bot.session_id, None):
                            continue
                    if run["delivery_id"] or run["status"] in ("running", "processing"):
                        told.update(id=uuid4().hex[:12], delivery_id=None, status="queued", started_at=None)
                    bg_store.enqueue_run_in_connection(conn, told)
                conn.execute(
                    update(agents)
                    .where(agents.c.id == bot.agent.id)
                    .values(archived_at=now.isoformat(), enabled=False, updated_at=now.isoformat())
                )
                bump_promoted_bots_gen(conn)
                closed = mail_names.close_mailbox(conn, handle, now, removed=True)
            else:
                record["pause_id"] = f"{bot.agent.id}:{uuid4().hex}"
                counts = removal_counts(conn, bot, pause_id=record["pause_id"])
                record["removed_at"] = now.isoformat()
                self._write_record(conn, bot.agent, record)
                closed = mail_names.close_mailbox(conn, handle, now, removed=True)
        if closed:
            publish_mailboxes_updated()
        if returned_chat is not None:
            forget_promoted_bot_committed(self.engine, returned_chat["session_id"], handle)
        for kind, key in (("scheduled", "tasks"), ("watch", "watches")):
            if counts[key]:
                publish_definitions_updated(definition_type=kind)
        publish_bots_changed(
            handle,
            moved=(
                {"session_id": returned_chat["session_id"], "project_id": returned_chat["project_id"]}
                if returned_chat is not None
                else None
            ),
        )
        return replace(bot, removal_counts=counts, returned_chat=returned_chat)

    def set_avatar_image(self, handle: str, data: bytes, *, authorization_context: Any = None) -> Bot:
        """Store an uploaded avatar as ``avatar.png`` in the Bot's directory, scaled to 256px (D5)."""
        bot = self.get_bot(handle, authorization_context=authorization_context)
        if bot.builtin:
            # Refused before anything is written: the main Bot's directory gets no avatar it would never show.
            raise _main_avatar_locked()
        png = scaled_avatar_png(data)
        directory = ensure_bot_directory(bot.handle)
        target = directory / AVATAR_FILENAME
        temporary = directory / f".{AVATAR_FILENAME}.tmp"
        temporary.write_bytes(png)
        temporary.replace(target)
        with self.engine.begin() as conn:
            reserve_write_lock(conn)
            bot = self._require_bot(conn, handle)
            record = dict(agent_bot_record(bot.agent) or {})
            record["avatar"] = {"kind": "image"}
            self._write_record(conn, bot.agent, record)
            updated = self._require_bot(conn, handle)
        publish_bots_changed(handle)
        return updated

    def avatar_path(self, handle: str, *, authorization_context: Any = None) -> Path:
        return self._avatar_file(self.get_bot(handle, authorization_context=authorization_context))

    @staticmethod
    def _avatar_file(bot: Bot) -> Path:
        path = bot.directory / AVATAR_FILENAME
        if bot.builtin or (bot.avatar or {}).get("kind") != "image" or not path.is_file():
            raise BotError("bot_avatar_missing", f"Bot '{bot.handle}' has no uploaded avatar", status=404)
        return path

    # internals

    @staticmethod
    def _write_record(conn: Connection, agent: VibeAgent, record: dict[str, Any]) -> None:
        current = conn.execute(select(agents.c.metadata_json).where(agents.c.id == agent.id)).scalar_one()
        try:
            metadata = json.loads(current or "{}")
        except (TypeError, ValueError):
            metadata = {}
        if not isinstance(metadata, dict):
            metadata = {}
        metadata[BOT_METADATA_KEY] = record
        conn.execute(
            update(agents)
            .where(agents.c.id == agent.id)
            .values(metadata_json=json.dumps(metadata, ensure_ascii=False, separators=(",", ":")), updated_at=_now())
        )

    @staticmethod
    def _sync_session_title(conn: Connection, session_id: str, display_name: str) -> None:
        """A Bot's Session is titled by its display name; the main Bot's empty name clears it (the UI's default)."""
        conn.execute(
            update(agent_sessions)
            .where(agent_sessions.c.id == session_id)
            .values(
                title=display_name or None,
                updated_at=datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            )
        )


def _is_default_agent(conn: Connection, agent: VibeAgent) -> bool:
    """Whether the instance's recorded default Agent is ``agent``: new chats start on it, so it cannot be a Bot."""
    name = VibeAgentStore._default_agent_name(conn)
    try:
        return bool(name) and normalize_agent_name(name) == agent.normalized_name
    except ValueError:
        return False


class _HandleMoved(Exception):
    """The handle checked before the insert was taken by the time the insert held the lock."""

    def __init__(self, handle: str) -> None:
        super().__init__(handle)
        self.handle = handle
