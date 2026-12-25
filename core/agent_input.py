"""Render execution-only metadata without changing canonical message content."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
import json
import re
import unicodedata
from typing import Any, Mapping, Sequence


# Released wire titles must remain recognizable even if translations change.
_LEGACY_ATTACHMENT_ERROR_TITLES = (
    "Attachment Download Errors",
    "\u9644\u4ef6\u4e0b\u8f7d\u9519\u8bef",
)


def _matches_original_body(text: str, original: str) -> bool:
    if text == original:
        return True
    blocks = tuple(f"[{title}]\n" for title in _LEGACY_ATTACHMENT_ERROR_TITLES)
    if text.startswith(original + "\n\n"):
        return text[len(original) + 2 :].startswith(blocks)
    return not original.strip() and text.startswith(blocks)


def sanitize_identity(value: str) -> str:
    token = (value or "").replace("\n", " ").replace("\r", " ").strip()
    token = token.replace("[", "(").replace("]", ")").replace("<", "(").replace(">", ")")
    return token[:80] or "unknown"


def without_legacy_metadata(text: str, *, original: str, user_id: str) -> str:
    """Remove a released IM prefix only when the immutable body proves its extent."""
    if _matches_original_body(text, original):
        return text
    time_line = r"\[Current Time: \d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2} UTC[+-]\d{2}:\d{2}\]\n"
    identity_line = rf"\[[^\[\]<>\n]{{1,80}}<{re.escape(sanitize_identity(user_id))}>\]\n"
    # A user-authored first line may look like metadata. The immutable body,
    # not a greedy match, decides which released prefix was actually added.
    for prefix in (time_line + identity_line, time_line, identity_line):
        match = re.match(prefix, text)
        if match is not None:
            body = text[match.end() :]
            if _matches_original_body(body, original):
                return body
    return text


def _token(value: Any) -> str:
    """One sanitized line, or empty when there is no value.

    Every line break a reader may honour (``str.splitlines``: VT, FF, NEL, U+2028, U+2029
    among them) and every other control character becomes a space first, so a definition
    name cannot add a line of its own.
    """
    joined = " ".join(str(value or "").splitlines())
    text = "".join(" " if unicodedata.category(char) == "Cc" else char for char in joined).strip()
    return sanitize_identity(text) if text else ""


#: How an input no person typed begins (``AgentInputMetadata.render``).
def format_harness_time(current: datetime, *, compact: bool = False) -> str:
    if current.tzinfo is None:
        current = current.astimezone()
    if compact:
        return current.strftime('%m-%d %H:%M')
    offset = current.strftime("%z")
    if len(offset) == 5:
        offset = f"{offset[:3]}:{offset[3:]}"
    return f"{current.strftime('%Y-%m-%d %H:%M:%S')} UTC{offset}"


HARNESS_MARKER = "[Harness:"
RETRY_HARNESS_SOURCE = "retry"
#: Harness inputs whose stored text the chat never shows, so no search finds it: a Retry press draws
#: no row, and a Session that goes on after a failed Turn draws a sentence of the page's own.
UNSHOWN_HARNESS_SOURCES = (RETRY_HARNESS_SOURCE, "failure_continuation")
#: The line a dictated input carries, after its time and sender lines (``AgentInputMetadata.render``).
VOICE_INPUT_LINE = "[Input: voice dictation; may contain speech-recognition errors]"
#: Body of a ``[Harness: Mail]`` notice (unread count at delivery).
MAIL_NOTICE_TEXT = "{count} unread {noun} from {origin}. `vibe inbox read` prints {pronoun}."
#: Turn-start unread kept-message count line.
UNREAD_COUNT_LINE = "[{total} unread that can wait: {senders}. `vibe inbox read` prints them.]"
#: At most this many newest senders are named individually; the rest fold into ``others N``.
UNREAD_NAMED_LIMIT = 5


def unread_count_line(unread_senders: Sequence[tuple[str, int]], *, others: int = 0) -> str | None:
    """Format the Turn-start unread-count line, or ``None`` when no positive counts exist."""
    parts: list[str] = []
    total = 0
    extra = others if type(others) is int and others > 0 else 0
    for sender, count in unread_senders:
        if type(count) is not int or count <= 0:
            continue
        if len(parts) < UNREAD_NAMED_LIMIT:
            label = _token(sender) if isinstance(sender, str) and sender.strip() else "(the CLI)"
            parts.append(f"{label} {count}")
        else:
            extra += count
        total += count
    if others > 0 and type(others) is int:
        total += others
    if extra > 0:
        parts.append(f"others {extra}")
    if not parts:
        return None
    return UNREAD_COUNT_LINE.format(total=total, senders=", ".join(parts))


def mail_notice_text(count: int) -> str:
    """Format the unread-letter notice with exact singular/plural wording."""
    if count == 1:
        return MAIL_NOTICE_TEXT.format(count=1, noun="letter", origin="another Avibe", pronoun="it")
    return MAIL_NOTICE_TEXT.format(count=count, noun="letters", origin="other Avibes", pronoun="them")


def mail_failure_notice_text(count: int) -> str:
    """Tell a sending Bot that letters ended without arriving, or may have. Count only: no address, no reason."""
    noun = "letter" if count == 1 else "letters"
    verb = "was" if count == 1 else "were"
    return f"{count} {noun} you sent {verb} not delivered, or that is not certain. `vibe outbox` shows which."


@dataclass(frozen=True)
class OwnerReply:
    """Verified snapshot references, never inferred from current Session history."""
    case: str
    slots: dict[str, Any]

    @classmethod
    def batch(cls, facts: Any) -> tuple[OwnerReply, ...]:
        if not isinstance(facts, list):
            return ()
        replies = []
        for fact in facts:
            if not isinstance(fact, dict) or not isinstance(fact.get('sent'), str):
                continue
            if not isinstance(fact.get('id'), str) or not re.fullmatch(r'[\w.-]{1,256}', fact['id']):
                continue
            if not fact.get('r'):
                case = 'unknown'
            elif not fact.get('k'):
                case = 'current'
            elif fact.get('withdrawn') and fact.get('frozen_on_held'):
                case = 'withdrawn'
            elif fact.get('tap'):
                case = 'tap'
            else:
                case = 'split' if fact.get('split') else 'stale_older'
            try:
                sent = datetime.fromisoformat(fact['sent'].replace('Z', '+00:00'))
                slots = dict(fact, T=format_harness_time(sent.astimezone()))
            except (ValueError, OSError, OverflowError):
                continue
            replies.append(cls(case, slots))
        return tuple(replies)

    def line(self, include_time_info: bool) -> str | None:
        from core import revision_reply_lines

        try:
            return revision_reply_lines.render(self.case, self.slots, set=revision_reply_lines.DEFAULT_SET,
                                               include_time_info=include_time_info)
        except (ValueError, TypeError, KeyError):
            return None


#: A Bot's permanent Session id, ``ses_<handle>`` (``core.bots.BOT_HANDLE_PATTERN``).
_BOT_SESSION = re.compile(r"ses_([a-z][a-z0-9-]{1,23})")

#: The dispatch provenance a ``[Harness: ...]`` label is built from: all a merged batch's
#: Message keeps of each later Delivery's provenance (``merged_harness_sources``).
HARNESS_SOURCE_FIELDS = (
    "task_trigger_kind",
    "task_execution_id",
    "task_definition_id",
    "task_definition_name",
    "source_kind",
    "source_actor",
    "source_session_id",
    "source_session_title",
    "parent_run_id",
    "callback_session_id",
    "callback_mode",
    "no_reply",
    "suppress_report_hint",
    "im_origin",
    "message_number",
    "answers",
    "message_sender",
    "failed_message_number",
    "failed_message_target",
)
#: ``source_actor`` of a failure notice: ``<run>:notice:<status>`` (``core.scheduled_tasks``).
_NOTICE_ACTOR_MARKER = ":notice:"


def im_dispatch_text(origin: Mapping[str, Any], text: str, *, batch: bool = False) -> str:
    """Every line is quoted. Only a merged body needs its own attribution."""
    prefix = f"<{origin['sender_id']}> " if batch else "> "
    return prefix + "\n> ".join(text.splitlines())


def recovered_steer_text(metadata: Mapping[str, Any], text: str) -> str:
    """Accepted steers retain display text, not the Turn's dispatch copy.

    A merged Message joins nonempty bodies with LF. Slice by the original
    lengths, never by looking for a delimiter an author could type.
    """
    provenance = metadata.get("scheduled_provenance")
    spec = provenance.get("platform_specific") if isinstance(provenance, Mapping) else None
    sources = metadata.get("merged_harness_sources") or [spec]
    origins = [source.get("im_origin") if isinstance(source, Mapping) else None for source in sources]
    if not any(origins):
        return text
    if not all(isinstance(origin, Mapping) and origin for origin in origins):
        # Incomplete attribution: quote the whole batch without guessing boundaries.
        return "> " + "\n> ".join(text.splitlines())
    parts = []
    offset = 0
    for origin in origins:
        size = origin["body_chars"]
        parts.append(im_dispatch_text(origin, text[offset : offset + size], batch=len(origins) > 1))
        if size:
            offset += size + 1
    return "\n".join(parts)


def im_name(value: Any) -> str:
    """Untrusted display text cannot close a field, introduce a label or reorder the line."""
    name = _token(value).translate(str.maketrans({'"': "'", "\\": "/", "=": ":", ";": ","}))
    return "".join(char for char in name if unicodedata.category(char) != "Cf").strip()


# This audience must stay true. Before adding another person or another
# Bot's speech (T7), change the field and probe the line on three model families.
_TOPIC_FIELDS = 'topic="{title}" audience=owner-only'


def _im_label(im: Mapping[str, Any], *, show_sender: bool = True) -> str:
    # Native IDs are validated at admission. Never shorten a usable room address.
    fields = ["IM", im["platform"], f"room={im['room']}"]
    from storage.agent_session_rows import is_partner_topic
    if im["platform"] == "avibe" and (im["room"].startswith("avibe::channel::top_") or is_partner_topic(im.get('channel_id'))):
        if topic := im_name(im.get("topic")):
            fields.append(_TOPIC_FIELDS.format(title=topic))
    if channel := im_name(im.get("channel_name")):
        fields.append(f'channel="{channel}"')
    fields.append(f"message={im['message_id']}")
    if im.get("is_reply"):
        fields.append("in_reply=true")
    if show_sender:
        name = im_name(im.get("sender_name"))
        quoted = f'"{name}"' if name else ""
        fields.append(f"sender={quoted}<{im['sender_id']}>")
    fields.append(f"role={im['role']}")
    return " ".join(fields)


def harness_source(
    spec: Mapping[str, Any], *, speaks_by_send: bool = False,
) -> str:
    """The label of the ``[Harness: ...]`` line for an input no person typed.

    Read from the dispatch provenance the scheduler writes (``task_trigger_kind`` and the
    run's ``source_kind``), never from the text, so a prompt that quotes a user cannot
    pass for one. Every id and name is one sanitized line; a name is quoted.
    """
    im = spec.get("im_origin")
    if isinstance(im, Mapping):
        return _im_label(im)
    marked = speaks_by_send or spec.get("speaks_by_send") is True
    trigger = _token(spec.get("task_trigger_kind"))
    if trigger == "quota_continuation":
        return "continuation after a quota stop"
    run_id = _token(spec.get("task_execution_id"))
    definition = _token(spec.get("task_definition_id"))
    name = _token(spec.get("task_definition_name")).replace('"', "'")
    name = f'"{name}"' if name else ""
    source_kind = _token(spec.get("source_kind"))
    actor = str(spec.get("source_actor") or "").strip()
    # The Agent Session that authored the input: a callback names the delegated run's
    # Session, an agent-authored run its caller (``source_actor``). A Bot's Session is
    # ``ses_<handle>``, a namespace generated ids never enter (``docs/plans/bots.md`` D2),
    # so it is named as the Bot.
    session = _token(spec.get("source_session_id")) or (_token(actor) if source_kind == "agent" else "")
    bot = _BOT_SESSION.fullmatch(session)
    origin = f"from {_mention(session)}" if session else ""
    if trigger == "watch":
        parts = ["Watch", definition, name]
    elif trigger == "scheduled":
        parts = ["Task", definition, name]
    elif trigger == "mail":
        parts = ["Mail"]
    elif trigger == "hook":
        # The one hook a definition still queues is a Task's on-failure Agent turn. A bare
        # one is a ``hook_send`` run an earlier release queued: ``vibe hook send`` now
        # enqueues an Agent run from the CLI, labelled as one.
        parts = ["Task", definition, name, "on-failure"] if definition else ["hook send", run_id]
    elif trigger == "webhook":
        parts = ["webhook", definition, name]
    elif trigger == "agent_run" and source_kind == "callback" and actor.startswith("delegation-idle:"):
        title = _token(spec.get("source_session_title")).replace('"', "'")
        if bot:
            parts = ["read receipt", origin]
        else:
            parts = ["read receipt", origin, f'"{title}"' if title else ""]
    elif trigger == "agent_run" and source_kind == "callback" and actor.startswith("vault:"):
        parts = ["Vault request", _token(actor[len("vault:") :])]
    elif trigger == "agent_run" and source_kind == "callback" and _NOTICE_ACTOR_MARKER in actor:
        # A run that asked for no callback still tells its sender when it did not complete.
        failed = spec.get("failed_message_number")
        if type(failed) is int and failed > 0:
            target = _token(spec.get("failed_message_target")) or (bot.group(1) if bot else session)
            parts = ["your message", str(failed), f"to {target}" if target else "", "did not complete"]
        else:
            parent = _token(spec.get("parent_run_id")) or _token(actor.split(":", 1)[0])
            parts = ["agent run", parent, "did not complete", origin.replace("from ", "in ", 1)]
    elif trigger == "agent_run" and source_kind == "callback":
        # A terminal callback's actor is ``<run>:terminal:<status>``; the run is the parent.
        parent = _token(spec.get("parent_run_id")) or _token(actor.split(":", 1)[0])
        parts = ["callback of run", parent, origin]
    elif (
        trigger == "agent_run"
        and source_kind in {"agent", "cli"}
        and type(number := spec.get("message_number")) is int
        and number > 0
    ):
        if source_kind == "cli":
            if marked:
                from core.speaking_texts import cli_input_source

                return cli_input_source(number=number)
            return f"message {number} from the CLI"
        sender = _token(spec.get("message_sender")) or (bot.group(1) if bot else session)
        if not sender:
            return f"message {number}"
        answers = spec.get("answers")
        reply = f", answers your {answers}" if type(answers) is int and answers > 0 else ""
        return f"message from {sender}/{number}{reply}"
    elif trigger == "agent_run":
        if marked and not origin and source_kind == "cli":
            from core.speaking_texts import cli_input_source

            parts = [cli_input_source(run_id=run_id)]
        else:
            parts = ["agent run", run_id, origin or ("from the CLI" if source_kind == "cli" else "")]
    else:
        parts = [trigger or "background input", run_id, origin]
    return " ".join(part for part in parts if part)


def _mention(session: str) -> str:
    """How a Session is named in a label."""
    bot = _BOT_SESSION.fullmatch(session)
    return f"@<bot:{bot.group(1)}>" if bot else f"#<{session}>"


def send_command(address: str, *, number: Any = None) -> str:
    """The command that writes to a Session, or answers its message ``number``.

    ``address`` is what ``core.send_address.sender_address`` found for that Session, else its id:
    a handle read off the id alone may reach another Session.
    """
    if type(number) is int and number > 0:
        address = f"{address}/{number}"
    return f"`vibe send {address} <<'MSG_END'`"


def no_reply_hint(*, has_sender: bool) -> str:
    """The marker of a message that wants no answer.

    The plain words kept Agents silent even about work they had not done. They remain where
    no Session sent the message, so that nobody can be told.
    """
    return "No reply needed. If you do not do it, tell the sender." if has_sender else "No reply needed."


def is_workbench_owner(platform: str | None, user_id: str | None, metadata: Any) -> bool:
    """Presentation only: match the sender to this input's admission snapshot."""
    if platform != "avibe":
        return False
    if user_id == "local":
        return True
    principal = metadata.get("resource_user_context") if isinstance(metadata, Mapping) else None
    # Maintenance access can grant the owner role without being the owner's own login.
    if not isinstance(principal, Mapping) or principal.get("vibe_instance_role") != "owner":
        return False
    if principal.get("vibe_instance_access_source") != "owner":
        return False
    subject = principal.get("sub")
    return isinstance(subject, str) and bool(subject) and user_id == f"remote:{subject}"


def is_voice_input(metadata: Any) -> bool:
    """Whether a person's input was dictated: its message metadata says ``input: 'voice'``.

    The hold-to-talk surfaces set it (``ui/src/lib/voiceMessage.ts``); anything else,
    including no metadata at all, is typed.
    """
    return isinstance(metadata, Mapping) and metadata.get("input") == "voice"


def harness_hint(spec: Mapping[str, Any], *, receiver: Any = None) -> str:
    """Where a dispatched Agent Run's result should be reported.

    Successful callbacks are retired. A delegated Session reports to its sender when
    it is done, needs a decision, or hits a problem that changes the plan (owner wording,
    2026-11-18); ``--no-reply`` replaces that hint with an explicit receipt
    suppression marker. The sender-Session prefix rule still suppresses the hint.
    """
    im = spec.get('im_origin')
    if isinstance(im, Mapping) and im.get('invite_title'):
        from storage.agent_session_rows import is_partner_topic
        if im.get('platform') == 'avibe' and is_partner_topic(sid := im.get('channel_id')):
            return f"Once the subject is clear, title this topic: vibe session update --session-id {sid} --title 'short title' --if-untitled"
    if _token(spec.get("task_trigger_kind")) != "agent_run":
        return ""
    source_kind = _token(spec.get("source_kind"))
    if source_kind not in {"agent", "cli"}:
        return ""
    receiver = _token(receiver)
    sender = _token(spec.get("source_actor")) if source_kind == "agent" else ""
    if sender == receiver:
        sender = ""
    if spec.get("no_reply") is True:
        return no_reply_hint(has_sender=bool(sender))
    if not sender or spec.get("suppress_report_hint") is True:
        return ""
    command = send_command(_token(spec.get("message_sender")) or sender, number=spec.get("message_number"))
    return (
        f"Write back with {command} when the work is done, when you need a decision, "
        "or when a problem changes the plan; not for progress."
    )


def released_harness_hint(spec: Mapping[str, Any], *, receiver: Any = None) -> str:
    """``harness_hint`` as releases before ``vibe send`` guidance wrote it, to recognize it in stored inputs."""
    hint = harness_hint(spec, receiver=receiver)
    if hint.startswith("No reply needed."):
        return no_reply_hint(has_sender=False)
    if not hint.startswith("Write back with "):
        return hint
    sender = _token(spec.get("source_actor"))
    bot = _BOT_SESSION.fullmatch(sender)
    target = f"--bot {bot.group(1)}" if bot else f"--session-id {sender}"
    return (
        "Write back when the work is done, when you need a decision, or when a problem changes the plan; "
        f"not for progress. Report to {_mention(sender)} with "
        f"`vibe agent run {target} --message-file - <<'MSG_END'`."
    )


def harness_hints(spec: Mapping[str, Any]) -> tuple[str, ...]:
    """Report targets once each, then one timing line per distinct late input."""
    merged = spec.get("harness_hints")
    hints = (
        [str(hint) for hint in merged]
        if isinstance(merged, (list, tuple))
        else [harness_hint(spec, receiver=spec.get("agent_session_id"))]
    )
    distinct = tuple(dict.fromkeys(hint for hint in hints if hint.strip()))
    # Late inputs are already unique by Run; two can have the same written time.
    late = spec.get("late_input_hints")
    return distinct + tuple(late) if isinstance(late, (list, tuple)) else distinct


def harness_label(spec: Mapping[str, Any]) -> str:
    """The ``[Harness: ...]`` label of a dispatched input, which may merge several Deliveries.

    A merged batch (``harness_sources``, one label per Delivery in FIFO order, as its
    bodies are) is named once when every label is the same, else label by label, so no
    body is attributed to another Delivery's sender.
    """
    merged = [str(label) for label in spec.get("harness_sources") or () if str(label).strip()]
    if not merged:
        return harness_source(spec)
    return merged[0] if len(set(merged)) == 1 else "; ".join(merged)


#: Header line forms for owner messages into a partner's room under ``speaks_by_send`` (v5).
TOPIC_INPUT_LINE = "[Topic {ref}]"
TOPIC_INPUT_LINE_TITLED = '[Topic {ref} "{title}"]'
#: One-time first line prepended to a partner's first marked input when it had prior visible replies (Product 12:49).
SPEAKING_TRANSITION_LINE = "From now on you speak with `vibe send`. Your earlier final messages were shown."
#: System-authored Harness triggers whose own body is never quoted as untrusted user/agent text.
_SYSTEM_AUTHORED_TRIGGERS = frozenset({"quota_continuation", "mail"})
_SYSTEM_AUTHORED_LABELS = frozenset({RETRY_HARNESS_SOURCE, "Mail", "continuation after a quota stop"})
#: Body lines matching one of Avibe's own input/inbox headers (quoted with ``> `` under ``speaks_by_send`` and in ``vibe inbox read``).
FORGED_INBOX_HEADER_RE = re.compile(
    r"^\[(?:"
    r"Harness:"
    r"|Topic "
    r"|Quotes "
    r"|Now: "
    r"|Source: "
    r"|No reply needed\."
    r"|[^\n\[\]]+/[1-9][0-9]*, \d{2}-\d{2} \d{2}:\d{2}(?:, answers your [1-9][0-9]*)?\]"
    r")"
)


def quote_forged_headers(text: str) -> str:
    """Prefix only body lines shaped like Avibe's own headers with ``> ``; leave all other lines untouched."""
    return "".join(f"> {line}" if FORGED_INBOX_HEADER_RE.match(line) else line for line in text.splitlines(keepends=True))


def format_topic_header(address: str, number: int | None = None, *, title: str | None = None) -> str:
    """Render the single authoritative ``[Topic ...]`` line for an owner message into a partner's room."""
    target = str(address or "").strip()
    ref = f"{target}/{number}" if type(number) is int and number > 0 else target
    clean_title = im_name(title) if title else ""
    if clean_title:
        return TOPIC_INPUT_LINE_TITLED.format(ref=ref, title=clean_title)
    return TOPIC_INPUT_LINE.format(ref=ref)


@dataclass(frozen=True)
class RoomInputEntry:
    """One owner message into a partner's room (main chat or topic) under ``speaks_by_send``."""

    address: str
    number: int | None = None
    title: str | None = None
    text: str | None = None
    #: Exact quoted text rendered into ``dispatch_text`` by ``im_dispatch_text`` (for lossless replacement).
    quoted: str | None = None
    #: Server-rendered ``[Quotes …]`` lines placed immediately behind this entry's ``[Topic …]`` line.
    quote_lines: tuple[str, ...] = ()


def _topic_origin(payload: Mapping[str, Any]) -> Mapping[str, Any] | None:
    from storage.agent_session_rows import is_partner_topic

    meta = payload.get("metadata") if isinstance(payload.get("metadata"), Mapping) else {}
    prov = meta.get("scheduled_provenance") if isinstance(meta.get("scheduled_provenance"), Mapping) else None
    spec = prov.get("platform_specific") if isinstance(prov, Mapping) else None
    origin = spec.get("im_origin") if isinstance(spec, Mapping) else None
    if isinstance(origin, Mapping) and origin.get("platform") == "avibe" and is_partner_topic(origin.get("channel_id")):
        return origin
    return None


def _accepted_topic_origins(first: Mapping[str, Any]) -> list[tuple[Mapping[str, Any], str, str]]:
    """Recover per-message ``(im_origin, raw_text, quoted_text)`` from an accepted Message after snapshot erasure."""
    from storage.agent_session_rows import is_partner_topic

    meta = first.get("metadata") if isinstance(first.get("metadata"), Mapping) else {}
    merged = meta.get("merged_harness_sources")
    full_text = str(first.get("text") or "")
    if isinstance(merged, list) and len(merged) > 1:
        origins = [item.get("im_origin") if isinstance(item, Mapping) else None for item in merged]
        if all(
            isinstance(origin, Mapping)
            and origin.get("platform") == "avibe"
            and is_partner_topic(origin.get("channel_id"))
            and type(origin.get("body_chars")) is int
            and origin["body_chars"] >= 0
            for origin in origins
        ):
            out: list[tuple[Mapping[str, Any], str, str]] = []
            offset = 0
            for origin in origins:
                size = origin["body_chars"]
                part = full_text[offset : offset + size]
                out.append((origin, part, im_dispatch_text(origin, part, batch=True)))
                if size:
                    offset += size + 1
            return out
        return []
    origin = _topic_origin(first)
    if origin is not None:
        return [(origin, full_text, im_dispatch_text(origin, full_text, batch=False))]
    return []


def resolve_room_inputs(
    conn: Any,
    session_id: str,
    deliveries: Sequence[Mapping[str, Any]],
    payloads: Sequence[Mapping[str, Any]],
    *,
    first: Mapping[str, Any] | None = None,
    speaks_by_send: bool = False,
) -> tuple[RoomInputEntry, ...]:
    """Resolve ``[Topic ADDRESS/NUMBER]`` entries for an owner's input batch under ``speaks_by_send``.

    Works both live (from Delivery snapshots) and after acceptance/restart (from ``first``
    restored via ``execution_delivery_payload``). Returns ``()`` whenever the mark is off or
    the batch is not an owner's message into a partner's main chat or topic.
    """
    if not speaks_by_send or not deliveries:
        return ()
    from core.bots import bot_handle_for_session_id
    from storage import room_numbers
    from storage.agent_session_rows import is_bot_session_id

    # 1. Partner-topic owner inputs (live batch from snapshots, or accepted Message via `first`).
    origins: list[tuple[Mapping[str, Any], str, str]] = []
    if payloads and not deliveries[0].get("message_id"):
        is_batch = len(payloads) > 1
        for payload in payloads:
            origin = _topic_origin(payload)
            if origin is None:
                origins = []
                break
            raw_text = str(payload.get("text") or "")
            origins.append((origin, raw_text, im_dispatch_text(origin, raw_text, batch=is_batch)))
    if not origins and first is not None:
        origins = _accepted_topic_origins(first)
    if origins:
        topic_ids = sorted({str(origin["channel_id"]) for origin, _, _ in origins})
        native_ids = sorted({str(origin["message_id"]) for origin, _, _ in origins if origin.get("message_id")})
        titles = {
            row[0]: (row[1] or "")
            for row in conn.exec_driver_sql(
                "SELECT id, title FROM agent_sessions WHERE id IN (SELECT value FROM json_each(?))",
                (json.dumps(topic_ids),),
            ).all()
        }
        numbers: dict[tuple[str, str], int] = {}
        if native_ids:
            for sid, native_mid, num in conn.exec_driver_sql(
                """SELECT m.session_id, m.native_message_id, n.number
                   FROM messages m
                   JOIN agent_messages n
                     ON n.room_message_id = m.id AND n.receiver_session_id = m.session_id
                   WHERE m.platform = 'avibe' AND m.scope_id IS NULL
                     AND n.held_state = 'room'
                     AND m.session_id IN (SELECT value FROM json_each(?))
                     AND m.native_message_id IN (SELECT value FROM json_each(?))""",
                (json.dumps(topic_ids), json.dumps(native_ids)),
            ).all():
                if type(num) is int and num > 0:
                    numbers[(sid, native_mid)] = num
        entries: list[RoomInputEntry] = []
        for origin, text_body, quoted_body in origins:
            tid = str(origin["channel_id"])
            nmid = str(origin.get("message_id") or "")
            stored_title = titles.get(tid, "").strip()
            raw_title = stored_title or ("" if origin.get("topic") == "New topic" else str(origin.get("topic") or "").strip())
            entries.append(
                RoomInputEntry(
                    address=tid,
                    number=numbers.get((tid, nmid)),
                    title=raw_title or None,
                    text=text_body,
                    quoted=quoted_body,
                )
            )
        return tuple(entries)

    # 2. Main-chat owner inputs into a partner's permanent Session (live or accepted).
    lead = first if first is not None else (payloads[0] if payloads else {})
    if lead.get("source") == "user" and lead.get("platform") == "avibe" and is_bot_session_id(session_id):
        handle = bot_handle_for_session_id(session_id)
        if handle:
            msg_id = str(deliveries[0].get("message_id") or deliveries[0].get("id") or "")
            num = room_numbers.number_for(conn, session_id, msg_id) if msg_id else None
            return (RoomInputEntry(address=handle, number=num),)
    return ()


def _replace_segment(text: str, needles: Sequence[str], replacement: str) -> str:
    """Replace the exact quoted body inside ``text`` while keeping any system prefix and trailing lines intact."""
    for needle in needles:
        if not needle:
            continue
        pos = text.find(needle)
        if pos >= 0:
            return text[:pos] + replacement + text[pos + len(needle) :]
    return text


_HOST_PREFIX_TAGS = ("<environment>\n", "<instructions_notice>\n", "<fork>\n")


def has_unnumbered_topic_header(message: Any, session_id: str) -> bool:
    """Fast O(1) check whether a rendered UserMessage carries an unnumbered main-chat ``[Topic handle]`` line."""
    from core.bots import bot_handle_for_session_id
    from core.agent_core.messages import TextBlock

    handle = bot_handle_for_session_id(session_id)
    if not handle:
        return False
    expected = format_topic_header(handle, None)
    for block in getattr(message, "content", ()):
        if isinstance(block, TextBlock) and block.text:
            if block.text.startswith(_HOST_PREFIX_TAGS):
                continue
            for line in block.text.splitlines():
                if line == expected:
                    return True
                if line.startswith("[Topic "):
                    return False
            return False
    return False


def stamp_speaking_transition(message: Any) -> Any:
    """Prepend ``SPEAKING_TRANSITION_LINE`` as the first line of the input text block (idempotent)."""
    from dataclasses import replace
    from core.agent_core.messages import TextBlock

    blocks = list(message.content)
    prefix = SPEAKING_TRANSITION_LINE + "\n"
    for idx, block in enumerate(blocks):
        if isinstance(block, TextBlock) and block.text:
            if block.text.startswith(_HOST_PREFIX_TAGS):
                continue
            if block.text.startswith(prefix) or block.text == SPEAKING_TRANSITION_LINE:
                return message
            blocks[idx] = TextBlock(prefix + block.text)
            new_content = tuple(blocks)
            if hasattr(message, "header") and isinstance(message.header, str):
                return replace(message, content=new_content, header=prefix + message.header)
            return replace(message, content=new_content)
    return replace(message, content=(*blocks, TextBlock(SPEAKING_TRANSITION_LINE)))


def stamp_main_room_number(message: Any, session_id_or_metadata: Any, number: int | None) -> Any:
    """Fill a main-chat ``[Topic handle]`` line with its committed ``room_numbers`` number."""
    if type(number) is not int or number <= 0:
        return message
    if isinstance(session_id_or_metadata, str):
        from core.bots import bot_handle_for_session_id

        handle = bot_handle_for_session_id(session_id_or_metadata)
        if not handle:
            return message
        old_line = format_topic_header(handle, None)
        new_line = format_topic_header(handle, number)
    else:
        metadata = session_id_or_metadata
        if metadata is None or len(metadata.room_entries) != 1 or metadata.room_entries[0].number is not None:
            return message
        entry = metadata.room_entries[0]
        old_line = format_topic_header(entry.address, None, title=entry.title)
        new_line = format_topic_header(entry.address, number, title=entry.title)
    from dataclasses import replace
    from core.agent_core.messages import TextBlock

    blocks = list(message.content)
    for idx, block in enumerate(blocks):
        if isinstance(block, TextBlock) and block.text:
            if block.text.startswith(_HOST_PREFIX_TAGS):
                continue
            lines = block.text.splitlines(keepends=True)
            for line_idx, line in enumerate(lines):
                if line.rstrip("\r\n") == old_line:
                    ending = line[len(old_line) :]
                    lines[line_idx] = new_line + ending
                    blocks[idx] = TextBlock("".join(lines))
                    new_content = tuple(blocks)
                    if hasattr(message, "header") and isinstance(message.header, str):
                        return replace(message, content=new_content, header=message.header.replace(old_line, new_line, 1))
                    return replace(message, content=new_content)
            break
    return message


_ROOM_REF = re.compile(r"[A-Za-z0-9_.-]{1,256}@[1-9][0-9]*", re.ASCII)


def _valid_room_ref(value: Any) -> str | None:
    """Validate ``<message id>@<positive integer>`` before inserting into the offer line."""
    if isinstance(value, str) and _ROOM_REF.fullmatch(value):
        return value
    return None


@dataclass(frozen=True)
class AgentInputMetadata:
    """Stable sender facts; the clock and display switches are evaluated on send.

    ``harness_source`` names what sent an input no person typed, as ``harness_label()``
    labels it. Its line comes first and no display switch hides it: a model must never read
    such an input as the user's own words.
    """

    user_id: str | None = None
    user_name: str | None = None
    harness_source: str | None = None
    #: Lines after the ``[Harness: ...]`` one: where the result of an Agent run goes (``harness_hints``).
    harness_hints: tuple[str, ...] = ()
    #: The block the first turn after a backend switch carries ahead of everything else
    #: (``core/session_handoff.py``); it is context for the model, not part of the input.
    handoff: str | None = None
    #: The person dictated this input (``is_voice_input``). A batch never mixes dictated and
    #: typed inputs (``storage.message_deliveries.message_merge_identity``), so one flag covers it.
    voice: bool = False
    #: Human terminal, resolved at admission; absent for Harness inputs.
    source: str | None = None
    workbench_owner: bool = False
    im_origin: Mapping[str, Any] | None = None
    replies: tuple[OwnerReply, ...] = ()
    stop_fact: str | None = None
    #: Execution-only ``<message id>@<revision>`` offer for eligible Harness batches; never from sender metadata.
    room_ref: str | None = None
    #: Unread kept-message counts ``(sender, count)`` attached only to new Turn starts (never steers).
    unread_senders: tuple[tuple[str, int], ...] = ()
    #: Total unread kept messages from additional senders beyond ``unread_senders``.
    unread_others: int = 0
    #: Owner messages into a partner's room (main chat or topic) under ``speaks_by_send``; empty when mark is off.
    room_entries: tuple[RoomInputEntry, ...] = ()
    #: Whether the receiving Turn runs under ``speaks_by_send`` (enables header-line quoting on untrusted bodies).
    speaks_by_send: bool = False
    #: True for Harness inputs whose body Avibe itself authored (e.g. quota notes, mail counts).
    system_authored: bool = False

    def quotes_body(self) -> bool:
        """Whether ``render`` quotes header-shaped lines in ``text`` (for carry-render header slicing)."""
        return (
            self.speaks_by_send
            and not self.room_entries
            and not self.system_authored
            and self.harness_source not in _SYSTEM_AUTHORED_LABELS
        )

    def render(self, text: str, config: Any, *, now: datetime | None = None) -> str:
        lines: list[str] = [self.handoff.rstrip() + "\n"] if self.handoff and self.handoff.strip() else []
        if self.stop_fact:
            lines.append(self.stop_fact)
        if self.room_entries:
            first = self.room_entries[0]
            lines.append(format_topic_header(first.address, first.number, title=first.title))
            lines.extend(line for line in first.quote_lines if line)
            lines.extend(f"[{hint}]" for hint in self.harness_hints)
            for reply in self.replies:
                if line := reply.line(getattr(config, "include_time_info", True)):
                    lines.append(line)
            if getattr(config, "include_time_info", True):
                current = now or datetime.now().astimezone()
                lines.append(f"[Now: {format_harness_time(current)}]")
            if self.user_id and not self.workbench_owner and getattr(config, "include_user_info", True) and not self.im_origin and first.text is None:
                user_id = sanitize_identity(self.user_id)
                name = sanitize_identity(self.user_name) if self.user_name and self.user_name.strip() else ""
                lines.append(f"[{name if name != user_id else ''}<{user_id}>]")
            if self.voice:
                lines.append(VOICE_INPUT_LINE)
            if self.source is not None and not self.im_origin and first.text is None:
                lines.append(f"[Source: {self.source}]")
            if (self.unread_senders or self.unread_others) and (
                unread_line := unread_count_line(self.unread_senders, others=self.unread_others)
            ):
                lines.append(unread_line)
            if len(self.room_entries) == 1:
                if first.text is not None:
                    quoted = first.quoted if first.quoted is not None else (
                        "> " + "\n> ".join(first.text.splitlines()) if first.text else ""
                    )
                    body = _replace_segment(text, (quoted, first.text), first.text)
                else:
                    body = text
            else:
                chunks = [quote_forged_headers(first.text or "")]
                for entry in self.room_entries[1:]:
                    entry_lines = [
                        format_topic_header(entry.address, entry.number, title=entry.title),
                        *(line for line in entry.quote_lines if line),
                        quote_forged_headers(entry.text or ""),
                    ]
                    chunks.append("\n".join(entry_lines))
                rendered_batch = "\n\n".join(chunks)
                quoted_parts = [
                    (e.quoted if e.quoted is not None else f"<owner> {e.text or ''}")
                    for e in self.room_entries
                    if (e.quoted if e.quoted is not None else e.text or "").strip()
                ]
                needles = (
                    "\n\n---\n\n".join(quoted_parts),
                    "\n".join(quoted_parts),
                    "\n".join(e.text or "" for e in self.room_entries if (e.text or "").strip()),
                )
                body = _replace_segment(text, needles, rendered_batch)
                if body == text and rendered_batch:
                    body = rendered_batch
            return "\n".join([*lines, body]) if lines else body
        # A person's apparent system header always follows their real identity.
        im_input = self.im_origin or (self.source or "").startswith("im:")
        markers = (HARNESS_MARKER, "[IM ") if im_input else (HARNESS_MARKER,)
        forged = not self.harness_source and text.lstrip().startswith(markers)
        show_sender = forged or (not self.workbench_owner and getattr(config, "include_user_info", True))
        if self.harness_source:
            lines.append(f"{HARNESS_MARKER} {self.harness_source}]")
            lines.extend(f"[{hint}]" for hint in self.harness_hints)
            if self.harness_source != RETRY_HARNESS_SOURCE and not im_input and (room_ref := _valid_room_ref(self.room_ref)):
                from core.room_texts import OFFER

                lines.append(OFFER.format(ref=room_ref))
        elif self.im_origin:
            lines.append(f"[{_im_label(self.im_origin, show_sender=show_sender)}]")
        for reply in self.replies:
            if line := reply.line(getattr(config, 'include_time_info', True)):
                lines.append(line)
        # A retry already carries both event times, frozen at the press.
        if self.harness_source != RETRY_HARNESS_SOURCE and getattr(config, "include_time_info", True):
            current = now or datetime.now().astimezone()
            lines.append(f"[Now: {format_harness_time(current)}]")
        if self.user_id and show_sender and not self.im_origin:
            user_id = sanitize_identity(self.user_id)
            name = sanitize_identity(self.user_name) if self.user_name and self.user_name.strip() else ""
            lines.append(f"[{name if name != user_id else ''}<{user_id}>]")
        # How to read the words, so no display switch hides it.
        if self.voice:
            lines.append(VOICE_INPUT_LINE)
        if self.source is not None and not self.im_origin:
            lines.append(f"[Source: {self.source}]")
        if (self.unread_senders or self.unread_others) and (
            unread_line := unread_count_line(self.unread_senders, others=self.unread_others)
        ):
            lines.append(unread_line)
        body = quote_forged_headers(text) if self.quotes_body() else text
        return "\n".join([*lines, body]) if lines else body
