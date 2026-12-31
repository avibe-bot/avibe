"""Render execution-only metadata without changing canonical message content."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
import re
import unicodedata
from typing import Any, Collection, Mapping, Sequence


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


#: What turns the direction of a line: the facts behind such a name would be read in another order than they stand.
_TURNS = frozenset("\u061c\u200e\u200f\u202a\u202b\u202c\u202d\u202e\u2066\u2067\u2068\u2069")


def _token(value: Any) -> str:
    """One sanitized line, or empty when there is no value.

    Every line break a reader may honour (``str.splitlines``: VT, FF, NEL, U+2028, U+2029
    among them) and every other control character becomes a space first, so a definition
    name cannot add a line of its own.
    """
    joined = " ".join(str(value or "").splitlines())
    text = "".join(" " if unicodedata.category(char) == "Cc" else char for char in joined if char not in _TURNS).strip()
    return sanitize_identity(text) if text else ""


#: How an input no person typed begins (``AgentInputMetadata.render``).
def format_harness_time(current: datetime, *, compact: bool = False, seconds: bool = True) -> str:
    if current.tzinfo is None:
        current = current.astimezone()
    if compact:
        return current.strftime('%m-%d %H:%M')
    offset = current.strftime("%z")
    if len(offset) == 5:
        offset = f"{offset[:3]}:{offset[3:]}"
    return f"{current.strftime('%Y-%m-%d %H:%M:%S' if seconds else '%Y-%m-%d %H:%M')} UTC{offset}"


HARNESS_MARKER = "[Harness:"
RETRY_HARNESS_SOURCE = "retry"
#: Harness inputs whose stored text the chat never shows, so no search finds it: a Retry press draws
#: no row, and a Session that goes on after a failed Turn draws a sentence of the page's own.
UNSHOWN_HARNESS_SOURCES = (RETRY_HARNESS_SOURCE, "failure_continuation")
#: HOW TO TAKE AN INPUT. The line of an input holds facts only; each of these explains one of them and stands below it, at
#: most once in what the model still sees of its last 100 steps (``storage.in_sight``). Owner, 2026-12-27.
VOICE_HOW = "[voice: may contain speech-recognition errors]"
THROUGH_HOW = "[through: a line your user connected; Avibe cannot tell who speaks into it]"
UNREAD_HOW = "[unread: vibe inbox read prints them]"
NO_REPLY_HOW = "[no reply needed: if you do not do it, tell the sender]"
LATE_HOW = "[late: check that it still applies before acting]"
WRITE_BACK_HOW = ("[write back when done: also when you need a decision or when a problem changes the plan; not for progress. "
                  "vibe send with the address in its line.]")
HOW_SENTENCES = frozenset({VOICE_HOW, THROUGH_HOW, UNREAD_HOW, NO_REPLY_HOW, LATE_HOW, WRITE_BACK_HOW})
#: Body of a ``[Harness: Mail]`` notice (unread count at delivery).
MAIL_NOTICE_TEXT = "{count} unread {noun} from {origin}. `vibe inbox read` prints {pronoun}."
def unread_total(unread_senders: Sequence[tuple[str, int]], *, others: int = 0, strangers: int = 0) -> int:
    """How many kept messages wait: who sent them is what ``vibe inbox read`` tells."""
    counts = [count for _, count in unread_senders] + [others, strangers]
    return sum(count for count in counts if type(count) is int and count > 0)


def mail_notice_text(count: int, *, outside: int = 0, unproven: int = 0) -> str:
    """Format the unread-letter notice with exact singular/plural wording.

    ``outside`` of them came by ordinary mail, ``unproven`` of those from a domain that offers no proof.
    """
    if count == 1:
        origin = "an ordinary mail address" if outside else "another Avibe"
        text = MAIL_NOTICE_TEXT.format(count=1, noun="letter", origin=origin, pronoun="it")
    else:
        origin = "other Avibes" if not outside else "ordinary mail addresses" if outside >= count else "other Avibes and ordinary mail addresses"
        text = MAIL_NOTICE_TEXT.format(count=count, noun="letters", origin=origin, pronoun="them")
    if unproven:
        which = "It comes from a domain" if count == 1 else "One of them comes from a domain" if unproven == 1 else (
            f"{'All' if unproven >= count else unproven} of them come from domains")
        verb, who = ("offers", "it") if unproven == 1 else ("offer", "them")
        text += f" {which} that {verb} no proof of who sent {who}."
    return text


def mail_failure_notice_text(count: int, unfetched: int = 0) -> str:
    """Tell a sending Bot that letters ended without arriving, or may have, or that their files were not heard of. Count only: no address, no reason."""
    noun = "letter" if count == 1 else "letters"
    verb = "was" if count == 1 else "were"
    said = [f"{count} {noun} you sent {verb} not delivered, or that is not certain."] if count else []
    if unfetched:
        said.append(f"avibe.bot has not heard within seven days that the files of {unfetched} {'letter' if unfetched == 1 else 'letters'} you sent arrived, and has deleted those files there.")
    return " ".join([*said, "`vibe outbox` shows which."])


def counts_letters(text: str) -> bool:
    """Whether one of the two above wrote this, now or in any version before. No line about a mailbox or a contact begins like it."""
    return bool(re.match(r"(Mailbox: )?[0-9]+ (unread )?letters? |avibe\.bot has not heard ", text))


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
    "im_origin",
    "message_number",
    "answers",
    "answers_words",
    "message_sender",
    "failed_message_number",
    "failed_message_target",
    "failed_message_words",
    "old_command",
    "matter",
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


#: How the label of an input from a room of a chat app begins, bound to a partner: its line is that of a topic.
_IM_ROOM = "Topic "


#: In the line of whoever is no administrator. The line has the form of the user's own topics, and the prompt that tells them
#: apart is not always there: a room can be taken away while something from it waits, and old lines stay in memory.
_NOT_THE_USER = "not your user"


def _im_room_label(im: Mapping[str, Any]) -> str:
    """The address to answer, then who writes there. A room of the older experiment had no such address."""
    if im["platform"] == "avibe":
        return _im_label(im)
    number = im.get("number")
    ref = f"{im['room']}/{number}" if type(number) is int and number > 0 else im["room"]
    return ", ".join((f"{_IM_ROOM}{ref}", _im_label(im, address=False), *([] if im["role"] == "admin" else [_NOT_THE_USER])))


def _im_label(im: Mapping[str, Any], *, show_sender: bool = True, address: bool = True) -> str:
    # Native IDs are validated at admission. Never shorten a usable room address.
    fields = ["IM", im["platform"], *([f"room={im['room']}"] if address else [])]
    if im["platform"] == "avibe" and im["room"].startswith("avibe::channel::top"):
        if topic := im_name(im.get("topic")):
            fields.append(_TOPIC_FIELDS.format(title=topic))
    if channel := im_name(im.get("channel_name")):
        fields.append(f'channel="{channel}"')
    if address:
        fields.append(f"message={im['message_id']}")
    if im.get("is_reply"):
        fields.append("in_reply=true")
    if show_sender:
        name = im_name(im.get("sender_name"))
        quoted = f'"{name}"' if name else ""
        fields.append(f"sender={quoted}<{im['sender_id']}>")
    fields.append(f"role={im['role']}")
    return " ".join(fields)


#: How the line ends that says somebody is idle and owes an answer (``core.handlers.delegation_safety_net``). It says it all.
_NO_ANSWER = " has no answer"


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
        return _im_room_label(im)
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
        owed = spec.get("failed_message_number")
        who = _token(spec.get("failed_message_target")) or (bot.group(1) if bot else session)
        what = f"your {_named(owed, spec.get('failed_message_words'))}" if type(owed) is int and owed > 0 else "the work you gave it"
        parts = [f"{who} is idle, {what}{_NO_ANSWER}"]
    elif trigger == "agent_run" and source_kind == "callback" and isinstance(matter := spec.get("matter"), Mapping):
        return _matter(matter)
    elif trigger == "agent_run" and source_kind == "callback" and actor.startswith("vault:"):
        parts = ["Vault request", _token(actor[len("vault:") :])]
    elif trigger == "agent_run" and source_kind == "callback" and _NOTICE_ACTOR_MARKER in actor:
        # A run that asked for no callback still tells its sender when it did not complete.
        failed = spec.get("failed_message_number")
        if type(failed) is int and failed > 0:
            target = _token(spec.get("failed_message_target")) or (bot.group(1) if bot else session)
            parts = ["your message", _named(failed, spec.get("failed_message_words")), f"to {target}" if target else "", "did not complete"]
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
        reply = f", answers your {_named(answers, spec.get('answers_words'))}" if type(answers) is int and answers > 0 else ""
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


def _matter(news: Mapping[str, Any]) -> str:
    """What has happened to a matter that this Session waits for or has in hand (``core.handlers.matter_news``).

    Its name and its words are somebody's own. They are kept without a bracket (``storage.matters.plain``), and the name stands
    in quotes, so that no line of ours ever begins or ends with one."""
    kind, name, who = news.get("kind"), str(news.get("matter") or ""), _token(news.get("of"))
    words = f': "{news["words"]}"' if news.get("words") else ""
    if kind == "ask":
        waiting = news.get("waiting") or 1
        return f'{waiting} {"is" if waiting == 1 else "are"} waiting for your {name}, which still says "{news.get("line") or ""}"'
    if kind == "his":
        still = ", ".join(f'"{each["name"]}" after {each["address"]}' for each in news.get("waits") or ())
        return f"the user has written there since, and you still wait for the answer: {still}"
    if kind == "circle":
        ring = " -> ".join(f'"{each}"' for each in news.get("ring") or ())
        return f"nobody goes on here, each waits for the next: {ring}"
    if kind == "answered":
        return f"the user has answered {name}, which you waited for"
    if kind == "reset":
        return f'"{name}" of {who} has ended: its memory was reset; ask it again if you still need this'
    if kind == "left":
        return f'"{name}" of {who} has ended: it is no partner any more; ask it again if you still need this'
    if kind == "gone":
        return f"{who} is put away, and {name} with it"
    return f'"{name}" of {who} {"was dropped" if kind == "dropped" else "is done"}{words}{"; nobody waits for it" if kind == "nobody_waits" else ""}'


def _named(number: int, words: Any) -> str:
    """A message named by its number always brings its first words: a number alone is easily taken for another's. Owner, 2026-12-27."""
    return f'{number} "{words}"' if isinstance(words, str) and words else str(number)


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

    A Session reports to its sender when it is done, needs a decision, or hits a problem that changes the plan
    (owner wording, 2026-11-18); ``--no-reply`` says that nothing is asked. ``settles``: the receiver was waiting for a word
    of this sender, and this is one, whether it names a letter or not (``session_delegations.waited_for``).
    """
    if _token(spec.get("task_trigger_kind")) != "agent_run":
        return ""
    if isinstance(matter := spec.get("matter"), Mapping) and matter.get("written_at"):
        from storage.matters import whose

        return whose(matter["written_at"])  # What follows is what the Session told itself.
    source_kind = _token(spec.get("source_kind"))
    if source_kind not in {"agent", "cli"}:
        return ""
    receiver = _token(receiver)
    sender = _token(spec.get("source_actor")) if source_kind == "agent" else ""
    if sender == receiver:
        sender = ""
    if spec.get("no_reply") is True:
        return no_reply_hint(has_sender=bool(sender))
    if not sender:
        return ""
    command = send_command(_token(spec.get("message_sender")) or sender, number=spec.get("message_number"))
    if spec.get("settles") is True:
        return f"Write back if something is asked or still open, with {command}."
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
    """What stands below the line of a carried input, and how to report, each once."""
    merged = spec.get("harness_hints")
    hints = (
        [str(hint) for hint in merged]
        if isinstance(merged, (list, tuple))
        else [harness_hint(spec, receiver=spec.get("agent_session_id"))]
    )
    return tuple(dict.fromkeys(hint for hint in hints if hint.strip()))


def harness_members(spec: Mapping[str, Any]) -> tuple[tuple[str, str, str], ...]:
    """Each Delivery of a dispatched input, in FIFO order: its label, what ``harness_hint`` says of it, and how late it comes."""
    members = spec.get("harness_members")
    return tuple((str(label), str(hint), str(late)) for label, hint, late in members) if isinstance(members, (list, tuple)) else ()


#: The label of a letter that answers one of the reader's own (``harness_source``).
_ANSWERS = re.compile(r"message from \S+/[0-9]+, answers your [0-9]")


def _owed(label: str, hint: str) -> tuple[str, str]:
    """What a letter asks of its reader: the fact in its line, and the sentence that explains it.

    That somebody waits is a fact: a letter can be in work for hours, and the sentence be condensed away in the meantime.
    One that answers the reader can be a mere "thank you", for which "when done" made models thank in turn. Or it tells how
    to go on with a job, and its sender waits for that (Product, 2026-12-27). The record cannot tell the two apart.
    """
    if hint.startswith("No reply needed."):
        return "no reply needed", NO_REPLY_HOW if hint != no_reply_hint(has_sender=False) else ""
    if hint.startswith("Write back if "):
        return "write back if something is asked or still open", ""
    if hint.startswith("Write back with "):
        return ("write back if something is asked or still open", "") if _ANSWERS.match(label) else ("write back when done", WRITE_BACK_HOW)
    return "", ""


def joined_letters(letters: Sequence[str]) -> str:
    """A batch names each of its letters, with what is so for it alone; the same one twice is named once."""
    return letters[0] if len(set(letters)) == 1 else "; ".join(letters)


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
TOPIC_INPUT_LINE = "[Topic {facts}]"
#: One-time first line prepended to a partner's first marked input when it had prior visible replies (Product 12:49).
#: Told once where the way of speaking has changed, and the first sentence alone after an answer to somebody who reads
#: nothing but the final message: its earlier ones were shown to nobody (gate deputy, 2026-12-28).
SPEAKING_AGAIN_LINE = "From now on you speak with `vibe send`."
SPEAKING_TRANSITION_LINE = f"{SPEAKING_AGAIN_LINE} Your earlier final messages were shown."
SPEAKING_NEWS = (SPEAKING_TRANSITION_LINE, SPEAKING_AGAIN_LINE)
#: System-authored Harness triggers whose own body is never quoted as untrusted user/agent text.
_SYSTEM_AUTHORED_TRIGGERS = frozenset({"quota_continuation", "mail"})
_SYSTEM_AUTHORED_LABELS = frozenset({RETRY_HARNESS_SOURCE, "Mail", "continuation after a quota stop"})
#: Body lines matching one of Avibe's own input/inbox headers (quoted with ``> `` under ``speaks_by_send`` and in ``vibe inbox read``).
FORGED_INBOX_HEADER_RE = re.compile(
    r"^\[(?:"
    r"Harness:"
    r"|Next, (?:written by |changed at a terminal )"
    r"|Topic "
    r"|Quotes "
    r"|Now: |Input: "
    r"|Source: "
    r"|No reply needed\."
    r"|(?:voice|through|unread|late|no reply needed|write back when done|ended without writing back): "
    r"|No title yet\. |Reply(?: | sent |:)"
    r"|[^\n\[\]]+/[1-9][0-9]*, \d{2}-\d{2} \d{2}:\d{2}(?:, [^\n\[\]]*)?\]"
    r")"
)
#: As the versions before the one line had it: a batch they stored is read again with the same bytes.
_RELEASED_FORGED_RE = re.compile(
    r"^\[(?:Harness:|Next, (?:written by |changed at a terminal )|Topic |Quotes |Now: |Source: |No reply needed\."
    r"|[^\n\[\]]+/[1-9][0-9]*, \d{2}-\d{2} \d{2}:\d{2}(?:, [^\n\[\]]*)?\])"
)


def quote_forged_headers(text: str, *, released: bool = False) -> str:
    """Prefix only body lines shaped like Avibe's own headers with ``> ``; leave all other lines untouched."""
    shaped = _RELEASED_FORGED_RE if released else FORGED_INBOX_HEADER_RE
    return "".join(f"> {line}" if shaped.match(line) else line for line in text.splitlines(keepends=True))


def _named_topic(ref: str, title: str | None) -> str:
    clean_title = im_name(title) if title else ""
    return f'{ref} "{clean_title}"' if clean_title else ref


def format_topic_header(address: str, number: int | None = None, *, title: str | None = None, facts: Sequence[str] = ()) -> str:
    """Render the single authoritative ``[Topic ...]`` line for an owner message into a partner's room."""
    target = str(address or "").strip()
    ref = f"{target}/{number}" if type(number) is int and number > 0 else target
    named = _named_topic(ref, title)
    return TOPIC_INPUT_LINE.format(facts=", ".join(filter(None, (named, *facts))))


@dataclass(frozen=True)
class MentionedEntry:
    """One topic or Session named by ``#<id>`` in a person's input."""

    address: str
    title: str | None = None
    #: Only set when it is another partner's topic.
    partner: str | None = None


_TOPIC_HEADER_PREFIX_RE = re.compile(r'^Topic (?P<addr>[^\s/\],"]+?)(?:/[1-9][0-9]*)?(?: "(?P<title>[^"]*)")?(?=, |$)')
_MENTION_ITEM_RE = re.compile(r'(?P<addr>[^\s,\[\]"]+)(?: "(?P<title>[^"]*)")?(?: of [a-z0-9-]+)?')


def _titles_in_fact_line(line: str) -> list[tuple[str, str]]:
    """Extract ``(address, title)`` pairs spoken by one Avibe facts line (room header and/or ``mentions``)."""
    if not (line.startswith("[") and line.endswith("]")):
        return []
    inner = line[1:-1]
    found: list[tuple[str, str]] = []
    pos = 0
    if inner.startswith("Topic "):
        match = _TOPIC_HEADER_PREFIX_RE.match(inner)
        if match is None:
            return []
        if match.group("title") is not None:
            found.append((match.group("addr"), match.group("title")))
        pos = match.end()
    elif inner.startswith("Now: "):
        pos = 5
    elif inner.startswith("Input: "):
        pos = 7
    else:
        return []

    in_quotes = False
    mentions_start: int | None = None
    if inner[pos:].startswith("mentions "):
        mentions_start = pos + len("mentions ")
    else:
        idx, length = pos, len(inner)
        while idx < length:
            ch = inner[idx]
            if ch == '"':
                in_quotes = not in_quotes
            elif not in_quotes and inner.startswith(", mentions ", idx):
                mentions_start = idx + len(", mentions ")
                break
            idx += 1
    if mentions_start is None:
        return found

    cursor, length = mentions_start, len(inner)
    while cursor < length:
        if inner.startswith("quotes ", cursor):
            break
        match = _MENTION_ITEM_RE.match(inner, cursor)
        if match is None:
            break
        if match.group("title") is not None:
            found.append((match.group("addr"), match.group("title")))
        cursor = match.end()
        if cursor == length:
            break
        if inner.startswith(", ", cursor):
            cursor += 2
        else:
            break
    return found


def title_in_sight(lines: Collection[str], address: str, title: str) -> bool:
    """Whether one of these header lines still says what a topic or Session is called now."""
    target = im_name(title)
    last: str | None = None
    for line in lines:
        for addr, seen in _titles_in_fact_line(line):
            if addr == address:
                last = seen
    return last is not None and last == target


def _format_mentions(
    entries: Sequence[MentionedEntry],
    in_sight: Collection[str],
    *,
    already_named: Mapping[str, str] | None = None,
) -> tuple[str | None, bool]:
    """Render ``mentions`` items in order, deduplicated by address; return ``(text, any_title_shown)``."""
    if not entries:
        return None, False
    seen: set[str] = set()
    parts: list[str] = []
    any_title = False
    for entry in entries:
        addr = str(entry.address or "").strip()
        if not addr or addr in seen:
            continue
        seen.add(addr)
        clean_title = im_name(entry.title) if entry.title else ""
        if clean_title and ((already_named or {}).get(addr) == clean_title or title_in_sight(in_sight, addr, clean_title)):
            show_title = None
        else:
            show_title = clean_title or None
        if show_title:
            any_title = True
        item = _named_topic(addr, show_title)
        partner = im_name(entry.partner) if entry.partner else ""
        if partner:
            item = f"{item} of {partner}"
        parts.append(item)
    return (", ".join(parts) if parts else None), any_title


@dataclass(frozen=True)
class RoomInputEntry:
    """The room a person's words to a partner were said in (main chat or topic), under ``speaks_by_send``."""

    address: str
    number: int | None = None
    title: str | None = None
    #: A topic nobody has named yet: how to name it.
    hint: str | None = None


def topic_title_hint(address: str) -> str:
    # The option keeps a title the user has given since. Who still sees the line without it is told once more.
    return f"No title yet. Once the subject is clear: vibe topic title {address} 'short title' --if-untitled"


def resolve_room_input(
    conn: Any, session_id: str, delivery: Mapping[str, Any], first: Mapping[str, Any],
) -> RoomInputEntry | None:
    """The room of a person's input, live or from its accepted Message. None for any other input.

    A batch has one room and becomes one Message, so its first Delivery speaks for all.
    """
    from core.input_source import IM_PLATFORMS
    from storage import room_numbers, rooms, topic_list

    topic = rooms.topic_of(delivery)
    if first.get("platform") in IM_PLATFORMS and first.get("source") == "user":
        return RoomInputEntry(rooms.address_of(session_id, conn=conn))  # His message there has no number of ours.
    if first.get("platform") != "avibe" or not (topic or first.get("source") == "user"):
        return None
    title = hint = None
    if topic:
        # Until somebody names it, its first words stand in the list. They are no title, and he just said them.
        title = topic_list.given_title(conn, topic)
        hint = None if title else topic_title_hint(topic)
    shown = rooms.shown_id(str(delivery.get("message_id") or delivery["id"]))
    return RoomInputEntry(topic or rooms.address_of(session_id, conn=conn), room_numbers.number_for(conn, topic or session_id, shown), title, hint)


_HOST_PREFIX_TAGS = ("<environment>\n", "<instructions_notice>\n", "<fork>\n")


def stamp_speaking_transition(message: Any, line: str = SPEAKING_TRANSITION_LINE) -> Any:
    """Prepend ``line`` as the first line of the input text block (idempotent)."""
    from dataclasses import replace
    from core.agent_core.messages import TextBlock

    blocks = list(message.content)
    prefix = line + "\n"
    for idx, block in enumerate(blocks):
        if isinstance(block, TextBlock) and block.text:
            if block.text.startswith(_HOST_PREFIX_TAGS):
                continue
            if block.text.startswith(prefix) or block.text == line:
                return message
            blocks[idx] = TextBlock(prefix + block.text)
            new_content = tuple(blocks)
            if hasattr(message, "header") and isinstance(message.header, str):
                return replace(message, content=new_content, header=prefix + message.header)
            return replace(message, content=new_content)
    return replace(message, content=(*blocks, TextBlock(line)))


def stamp_room_number(message: Any, address: str, number: int | None) -> Any:
    """Fill the ``[Topic ADDRESS]`` line with the number the words got when they were shown."""
    from dataclasses import replace
    from core.agent_core.messages import TextBlock

    if type(number) is not int or number <= 0:
        return message
    # The address closes the bracket, or a title or the next fact follows it. A numbered line has a slash there.
    unnumbered = re.compile(rf'\[Topic {re.escape(address)}(?=\]| "|,)')
    blocks = list(message.content)
    for idx, block in enumerate(blocks):
        if isinstance(block, TextBlock) and block.text:
            if block.text.startswith(_HOST_PREFIX_TAGS):
                continue
            lines = block.text.splitlines(keepends=True)
            for at, line in enumerate(lines):
                if not line.startswith("[Topic "):
                    continue
                if unnumbered.match(line):
                    lines[at] = unnumbered.sub(f"[Topic {address}/{number}", line, count=1)
                    blocks[idx] = TextBlock("".join(lines))
                    header = getattr(message, "header", None)
                    return replace(message, content=tuple(blocks),
                                   **({"header": header.replace(line.rstrip("\r\n"), lines[at].rstrip("\r\n"), 1)}
                                      if isinstance(header, str) else {}))
                break
            break
    return message


@dataclass(frozen=True)
class ComposedInput:
    """An input as the model gets it, and what of it is Avibe's. Only who writes it can tell: a body may say the same words."""

    text: str
    #: All that stands before the body.
    header: str = ""
    #: The one line of facts in it.
    line: str = ""
    #: The sentences, and the line if it names a topic, that need not come again while the model sees them (``storage.in_sight``).
    said: tuple[str, ...] = ()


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
    #: Each Delivery of it: label, hint, how late (``harness_members``).
    harness_members: tuple[tuple[str, str, str], ...] = ()
    harness_late_warning: bool = False
    #: The header lines the model still sees of its last 100 steps, oldest first (``storage.in_sight``). A sentence or a
    #: title that stands there is not said again. Empty where nobody knows: then everything is said.
    in_sight: tuple[str, ...] = ()
    #: The block the first turn after a backend switch carries ahead of everything else
    #: (``core/session_handoff.py``); it is context for the model, not part of the input.
    handoff: str | None = None
    #: The person dictated this input (``is_voice_input``). A batch never mixes dictated and
    #: typed inputs (``storage.message_deliveries.message_merge_identity``), so one flag covers it.
    voice: bool = False
    #: Registered Surface facts from durable admission, never caller metadata.
    surface: tuple[str, str] | None = None
    #: An original managed device input attested while hydrating its Delivery.
    original_hardware_input: bool = False
    #: Human terminal, resolved at admission; absent for Harness inputs.
    source: str | None = None
    workbench_owner: bool = False
    im_origin: Mapping[str, Any] | None = None
    replies: tuple[OwnerReply, ...] = ()
    stop_fact: str | None = None
    #: What stands before the input itself: a plan this input answers, and which plans of the last slip were not kept.
    plans: tuple[str, ...] = ()
    #: Unread kept-message counts ``(sender, count)`` attached only to new Turn starts (never steers).
    unread_senders: tuple[tuple[str, int], ...] = ()
    #: Total unread kept messages from additional senders beyond ``unread_senders``.
    unread_others: int = 0
    #: Unread letters of Avibes nobody here knows. They woke nobody, and only their number is told.
    unread_strangers: int = 0
    #: The room a person's words to a partner were said in, under ``speaks_by_send``; None when the mark is off.
    room: RoomInputEntry | None = None
    #: In which Project its topic stands, where the Agent does not know it yet (``storage.topic_place``).
    place: str | None = None
    #: Topics or Sessions named by ``#<id>`` in this input, ready to be said behind "mentions".
    mentions: tuple[MentionedEntry, ...] = ()
    #: The messages whose words stand in this input, ready to be said behind "quotes" (``storage.message_quotes.named``).
    quotes: str | None = None
    #: What this person has put on messages here a moment before these words (``core.reactions``), one line each.
    ticked: tuple[str, ...] = ()
    #: ``> `` and the words this input quotes (``storage.message_quotes.heard``), the last line before its own.
    quoted: str | None = None
    #: Whether the receiving Turn runs under ``speaks_by_send`` (enables header-line quoting on untrusted bodies).
    speaks_by_send: bool = False
    #: True for Harness inputs whose body Avibe itself authored (e.g. quota notes, mail counts).
    system_authored: bool = False

    def quotes_body(self) -> bool:
        """Whether ``render`` quotes header-shaped lines in ``text`` (for carry-render header slicing)."""
        return (
            self.speaks_by_send
            and not self.room
            and not self.system_authored
            and self.harness_source not in _SYSTEM_AUTHORED_LABELS
        )

    def letters(self) -> tuple[str, ...]:
        """The piece of the line that is each letter's own, where there are several. One taken back takes its piece along."""
        if len(self.harness_members) < 2:
            return ()
        return tuple(
            ", ".join(filter(None, (label, late.removesuffix("."), _owed(label, hint)[0])))
            for label, hint, late in self.harness_members
        )

    def _facts(self, config: Any, *, show_sender: bool) -> tuple[list[str], list[str]]:
        """What is so for an input a person typed, behind its time, and the sentences that explain it."""
        facts, how = [], []
        if self.source is not None and not self.im_origin:
            facts.extend(part for part in self.source.split("; ") if part not in ("unknown", "surface=main"))
        if self.voice:
            facts.append("voice")
            how.append(VOICE_HOW)
        if self.surface:
            kind, name = self.surface
            facts.append(f'through the {im_name(kind).replace("_", " ")[:32]} "{im_name(name)[:120]}"')
            how.append(THROUGH_HOW)
        if self.user_id and show_sender and not self.im_origin:
            user_id = _token(self.user_id) or "unknown"
            name = im_name(self.user_name)
            facts.append("from " + (f'"{name}" ' if name and name != user_id else "") + f"<{user_id}>")
        return facts, how

    def render(self, text: str, config: Any, *, now: datetime | None = None) -> str:
        return self.compose(text, config, now=now).text

    def compose(self, text: str, config: Any, *, now: datetime | None = None) -> ComposedInput:
        """One line of facts, the sentences the model does not see any more, then what belongs to this input alone."""
        current = now or datetime.now().astimezone()
        with_time = getattr(config, "include_time_info", True)
        time = format_harness_time(current, seconds=False) if with_time else ""
        lines: list[str] = [self.handoff.rstrip() + "\n"] if self.handoff and self.handoff.strip() else []
        if self.stop_fact:
            lines.append(self.stop_fact)
        lines.extend(self.plans)
        before = len(lines)
        unread = unread_total(self.unread_senders, others=self.unread_others, strangers=self.unread_strangers)
        waiting = [f"{unread} unread"] if unread else []
        how: list[str] = []
        own: list[str] = []
        title = None
        if self.room:
            title = self.room.title if self.room.title and not title_in_sight(self.in_sight, self.room.address, self.room.title) else None
        already_named = {self.room.address: im_name(title)} if (self.room and title) else {}
        mentions_fact, mentioned_title = _format_mentions(self.mentions, self.in_sight, already_named=already_named)
        if mentions_fact:
            waiting.append(f"mentions {mentions_fact}")
        if self.quotes:
            waiting.append(f"quotes {self.quotes}")  # Always the last fact: its numbers have commas between them.
        body = text
        if self.room:
            show_sender = not self.workbench_owner and getattr(config, "include_user_info", True)
            facts, how = self._facts(config, show_sender=show_sender)
            if self.im_origin:
                facts.insert(0, _im_label(self.im_origin, show_sender=show_sender))
            lines.append(format_topic_header(self.room.address, self.room.number, title=title, facts=(self.place, time, *facts, *waiting)))
            if self.room.hint:
                how.insert(0, f"[{self.room.hint}]")
        elif self.harness_source:
            reports = [hint for hint in self.harness_hints if hint.startswith(("No reply needed.", "Write back with ", "Write back if "))]
            members = self.harness_members or ((self.harness_source, reports[0] if reports else "", ""),)
            label, hint, late = members[0]
            how.extend(sentence for whose, asks, _ in members if (sentence := _owed(whose, asks)[1]))
            if self.harness_late_warning:
                how.append(LATE_HOW)
            own.extend(f"[{line}]" for line in self.harness_hints if line not in reports)
            if self.harness_source == RETRY_HARNESS_SOURCE:
                time = ""  # A retry already carries both event times, frozen at the press.
            if letters := self.letters():
                facts = [joined_letters(letters), self.place, time, *waiting]
            else:
                if label.endswith(_NO_ANSWER):
                    body = ""
                following = [time, _owed(label, hint)[0], *waiting]
                facts = [label, self.place, late.removesuffix(".") if any(following) else late, *following]
            mark = "[" if label.startswith(_IM_ROOM) else HARNESS_MARKER + " "  # A person in a chat app is none of the Harness.
            lines.append(f"{mark}{', '.join(filter(None, facts))}]")
        else:
            # A person's apparent system header always follows their real identity.
            im_input = self.im_origin or (self.source or "").startswith("im:")
            forged = text.lstrip().startswith((HARNESS_MARKER, "[IM ") if im_input else (HARNESS_MARKER,))
            show_sender = forged or (not self.workbench_owner and getattr(config, "include_user_info", True))
            facts, how = self._facts(config, show_sender=show_sender)
            facts = [fact for fact in (time, self.place, *facts, *waiting) if fact]
            if self.im_origin:
                lines.append(f"[{', '.join((_im_label(self.im_origin, show_sender=show_sender), *facts))}]")
            elif facts:
                lines.append(f"[{'Now' if with_time else 'Input'}: {', '.join(facts)}]")
        if unread:
            how.append(UNREAD_HOW)
        facts_line = lines[before] if len(lines) > before else ""
        sentences = [sentence for sentence in dict.fromkeys(how) if sentence not in self.in_sight]
        lines.extend([*own, *sentences])
        for reply in self.replies:
            if line := reply.line(with_time):
                lines.append(line)
        lines.extend(self.ticked)
        if self.quoted:
            lines.append(self.quoted)
        if not self.room and self.quotes_body():
            body = quote_forged_headers(body)
        header = "\n".join([*lines, ""]) if lines else ""
        return ComposedInput(header + body, header, facts_line, (*([facts_line] if (title or mentioned_title) else []), *sentences))
