"""What becomes of the last text of a Turn, which nobody reads in a Session that speaks with ``vibe send``.

THE NET, always there: where a person wrote and was told nothing, and the last text has words, they come back once. A Turn
that a letter, a Watch or a Task began by itself may end in silence, and so may one that chose it. Where words stand there
again, the model has not learnt to speak, and he is shown them (``unsaid``).
THE SLIP, behind a switch of its own (owner, 2026-12-27): that text is one JSON object, what the Session has in hand, by
name, and what it waits for (``storage.matters``; owner, 2026-12-29).

ONE RULE FOR EVERY PROGRAM (owner, 2026-12-30): ``end_of_turn``, called once where all their Turns end. They differ in how their
last text is got, and in the way back: Vibey's Turn goes on for one step, that of any other program is over with that text.
"""
from __future__ import annotations

from contextlib import suppress
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from functools import cache
import json
import logging
import re
from typing import Any, Iterable, Mapping, Sequence

from sqlalchemy import text as sql
from sqlalchemy.engine import Connection, Engine

from core.reply_enhancer import add_reply_attachments, strip_silent_blocks
from storage.models import MESSAGE_TURN_ID_SQL

logger = logging.getLogger(__name__)

#: ``did`` is asked for no more. A Session that remembers the older words still writes it, and its text stays a slip.
KEYS = ("doing", "did", "next")
#: ``author_name`` of the line that comes back. Its row stands in the memory of the Session, not in a chat.
NET = "closing_net"
#: Of the line for an answer that its provider broke off (``broken_off``). The work was not done by then, so it is not ``NET``.
BROKEN_OFF = "broken_off"
#: Something in brackets that may be JSON. It is a slip if it is an object that opens with one of the keys, or a line that is
#: the empty one. Anything else is words with all that stands in it: ``{"answer": {"next": 1}}`` is an answer.
_OPENS = re.compile(r'\{(?=\s*["\[{}])|\[(?=\s*(?:["\[\]{}\d-]|true\b|false\b|null\b))')
_SLIP = re.compile(r'\{\s*"(?:doing|did|next)"\s*:|(?:(?<=\n)|(?<!.))\{\s*\}(?=[ \t]*(?:\n|\Z))', re.DOTALL)
#: Where one may begin that a text ends with.
_HABIT = re.compile(r'\{\s*"(?:doing|did|next)"\s*:')
_JSON = json.JSONDecoder(strict=False)
_FENCE = re.compile(r'(?:(?<=\n)|(?<![\s\S]))[ \t]*```[A-Za-z]*\Z')
#: The end of a sentence, in bold or in brackets too. Words that end otherwise point at what follows: "like this:", "### Example".
_SENTENCE = re.compile(r"""[.!?。！？][*_~)\]}）】》」』"'”’]*\Z""")
#: The empty slip and one without a plan, in a fence too. Shown to somebody it may be an answer; nothing is lost with it.
_SAYS_NOTHING = re.compile(r'\s*(?:```[A-Za-z]*\s*)?\{\s*(?:"next"\s*:\s*(?:null|\{\s*(?:"[^"]*"\s*:\s*null\s*(?:,\s*)?)*\})\s*)?\}\s*(?:```\s*)?')
_FENCED_END = re.compile(r"\s*```[ \t]*(?=\n|\Z)")
#: One command that sends words, in a fence too, and nothing beside it: to whom, the word it ends on, and what it says.
_SENDS = re.compile(r"""\s*(?:```[A-Za-z]*[ \t]*\n\s*)?vibe send (\S+) <<(['"]?)(\w+)\2[ \t]*\n(.*?)(?<=\n)\3(?:[ \t]*\n[ \t]*```)?\s*""", re.DOTALL)
#: Never fails on what it starts, so that a text without an end is walked once: an open string ends with the text.
_BRACKETS = re.compile(r'"(?:[^"\\]+|\\.?)*(?:"|\Z)|[\[\]{}]', re.DOTALL)


@dataclass(frozen=True)
class Slip:
    """``prose``: what is left of a text without its slips. Where it is the last one, words meant for somebody.

    ``broken``: a slip stood there that nobody can read, or half of one.
    """

    facts: Mapping[str, Any] = field(default_factory=dict)
    prose: str = ""
    broken: bool = False


def _behind(text: str, opening: int, limit: int) -> int | None:
    """Where what opens there ends, valid or not. None when the text ends first."""
    depth = 0
    for token in _BRACKETS.finditer(text, opening, limit):
        if token.group() in ("{", "["):
            depth += 1
        elif token.group() in ("}", "]"):
            depth -= 1
            if not depth:
                return token.end()
    return None


def _unfenced(words: str) -> str:
    """Without the opening of a fence at its end."""
    kept, _, last = words.rstrip().rpartition("\n")
    return kept if re.fullmatch(r"[ \t]*```[A-Za-z]*", last) else words


def read(said: str) -> Slip:
    """Part a text into its slips and its words, with good will: a fence is allowed, words before or behind it too.

    Nobody is shown a slip that was cut off or that is no valid JSON, and none is taken. Every sign is looked at a fixed
    number of times, whatever the text is.
    """
    slips, words, broken = [], [], False
    at = begin = 0  # Where the words begin that are not parted yet, and where to look on.
    while opening := _OPENS.search(said, begin):
        start = opening.start()
        if not _SLIP.match(said, start):
            if (end := _behind(said, start, len(said))) is None:
                broken = broken or _SLIP.search(said, start) is not None  # It may stand inside an answer: it is not taken.
                break
            begin = end
            continue
        before = said[at:start]
        fenced = (inside := _unfenced(before)) != before
        fence = said.find("\n```", start) if fenced else -1  # A fence bounds what stands in it, also without its last bracket.
        end = _behind(said, start, len(said) if fence < 0 else fence)
        if end is None:
            broken = True
            end = len(said) if fence < 0 else fence + 4
            words.append(inside)
        else:
            try:
                # Models write line breaks in a string.
                slips.append(_known(json.loads(said[start:end], strict=False)))
            except (ValueError, RecursionError):
                broken = True
            if fenced and (closing := _FENCED_END.match(said, end)):
                before, end = inside, closing.end()
            words.append(before)
        at = begin = end
    rest = said[at:]
    cut = rest.rfind("{")
    if cut >= 0 and len(rest) - cut < 40 and any(f'{{"{key}":'.startswith("".join(rest[cut:].split())) for key in KEYS):
        rest, broken = _unfenced(rest[:cut]), True  # Cut inside its first key.
    words.append(rest)
    return Slip(joined(slips), "\n".join(part for word in words if (part := word.strip())), broken)


@cache
def _example() -> dict:
    """The slip the prompt shows. A small model copied it whole, 1 of 65 Turns (Grok 4.6, 2026-12-31): then a Session has "rc36" in
    hand, on its page too, and nobody ever ends it."""
    from core.speaking_texts import CLOSING_SLIP

    text = CLOSING_SLIP.format()
    return _JSON.raw_decode(text, text.index("{"))[0]


def _own(part: dict, key: str) -> dict:
    """Without the example, where all of it stands there word for word. One entry alone can be meant: who really had the test machine
    ends that with just these words, and somebody waits for it."""
    example = _example()[key]
    return {name: said for name, said in part.items() if name not in example} if example.items() <= part.items() else part


def _known(value: dict) -> dict:
    """What can be used of it. A broken key takes nothing else with it, nor half an emoji, which nothing can store."""
    value = json.loads(json.dumps(value, ensure_ascii=False).encode("utf-8", "replace"))
    facts: dict[str, Any] = {key: " ".join(value[key].split()) for key in ("doing", "did") if isinstance(value.get(key), str)}
    if "doing" in value and value["doing"] is None:
        facts["doing"] = ""  # Nothing in hand any more, as an empty one says.
    elif isinstance(value.get("doing"), dict):
        facts["matters"] = _own(value["doing"], "doing")
    if isinstance(plans := value.get("next") or {}, dict):
        plans = _own({" ".join(name.split()): plan for name, plan in plans.items() if name.strip()}, "next")
    else:
        plans = {"next": plans}  # Nothing can be made of it, and the Session is told so: it may sleep on it.
    if plans or value.get("next") == {}:
        facts["next"] = plans
    return facts


def joined(slips: Iterable[Mapping[str, Any]]) -> dict[str, Any]:
    """The slips of one Turn in their order: a later key counts over an earlier one, of ``next`` and of what is in hand each name
    for itself, however it is spelled (``storage.matters.named``)."""
    from storage.matters import NotKept, named

    def key(name: str) -> str:
        try:
            return named(name)[0]
        except NotKept:
            return name

    facts: dict[str, Any] = {}
    latest: dict[str, dict[str, tuple[str, Any]]] = {"next": {}, "matters": {}}
    for slip in slips:
        facts.update(slip)
        for part, of in latest.items():
            of.update({key(name): (name, value) for name, value in slip.get(part, {}).items()})
    return {**facts, **{part: dict(of.values()) for part, of in latest.items() if of}}


def _strictly(value: dict) -> bool:
    """A slip has our keys alone, each in its own shape, and says something of the Session. Whatever else opens with one of
    them is somebody's answer, ``{"next": null}`` too."""

    def words(of: Mapping[str, Any], *keys: str) -> bool:
        return all(isinstance(of.get(key), (str, type(None))) for key in keys)

    plans, doing = {} if value.get("next") is None else value["next"], value.get("doing")
    return (set(value) <= set(KEYS) and words(value, "did") and isinstance(plans, dict)
            and (isinstance(doing, (str, type(None))) or isinstance(doing, dict) and all(map(_matter, doing.values())))
            and all(plan is None or isinstance(plan, dict) and set(plan) <= {"at", "after", "message"} and words(plan, *plan) for plan in plans.values())
            and ("doing" in value or "did" in value or any(plans.values())))


def _matter(value: Any) -> bool:
    return isinstance(value, (str, type(None))) or isinstance(value, dict) and len(value) == 1 and set(value) <= {"done", "dropped"} and all(
        isinstance(words, (str, type(None))) for words in value.values())


def in_words(facts: Mapping[str, Any]) -> str:
    """What a slip says is in hand, for a person: he reads it where it stands alone in a final message that is shown."""
    return facts.get("did") or facts.get("doing") or "\n".join(
        f"{name}: {line}" for name, value in facts.get("matters", {}).items()
        if (line := value if isinstance(value, str) else next(iter((value or {}).values()), None)))


def by_habit(said: str) -> tuple[str, str, dict[str, Any]] | None:
    """The words of a text that ends with a slip, its quick replies, and what the slip said. None when it ends with none.

    ``read`` is for a Turn that was asked for a slip, and nobody is shown its words. Here somebody reads them, so a doubt
    leaves the text whole: a slip shown is a blemish, an answer lost is a loss. Of 1,263 last texts that real models ended
    with a slip none had two, was broken or had another key. 26 had words before it, and these ended a sentence, or were
    buttons. One that the words before it point at is shown on purpose: the owner asked what a slip looks like (2026-12-28).
    """
    from core.reply_enhancer import button_block

    if not (signs := [sign.start() for sign in _HABIT.finditer(said)]):
        return None
    buttons = button_block(said)
    end = _back(said, len(said) - len(buttons))
    fence = said.endswith("```", 0, end)
    for start in reversed(signs[-9:]):  # A plan may be called like a key of ours, so the last sign need not be the slip.
        try:
            value, stop = _JSON.raw_decode(said, start)
        except (ValueError, RecursionError):
            continue
        if stop != (_back(said, end - 3) if fence else end) or not _strictly(value):
            continue
        lead = _back(said, start)
        if fence:
            if not (opening := _FENCE.search(said, max(0, lead - 40), lead)):
                return None
            lead = _back(said, opening.start())
        if lead and not _SENTENCE.search(said, max(0, lead - 12), lead) and not (said[lead - 1] in "]|｜" and button_block(said[:lead])):
            return None
        return said[:lead], buttons, _known(value)
    return None


def _back(text: str, end: int) -> int:
    """Where the text ends without the space at its end."""
    while end and text[end - 1].isspace():
        end -= 1
    return end


def for_people(engine: Engine, session_id: str, said: str, *, final: bool, silent: bool = False) -> str:
    """What a person sees of this text of a message in a Turn that was asked for no slip.

    A Session writes one there out of habit: the switch is off again, or a script's letter began the Turn and its final
    message is read (test machine, 2026-12-29). Only one that was ever asked for slips does; elsewhere such an object is
    the answer. Of a final message that is nothing else, what the slip says in words is left, if it did not choose silence.
    The record is asked only where a text ends with one, and before the writer's lock is taken: it goes through all the Session wrote.
    ``silent``: the message chose silence for a part of it.
    """
    if (found := by_habit(said)) is None:
        return said
    try:
        with engine.connect() as conn:
            if not _writes_slips(conn, session_id):
                return said
    except Exception:  # One damaged row is no reason to lose the answer.
        logger.warning("Could not look for old slips of Session=%s", session_id, exc_info=True)
        return said
    words, buttons, facts = found
    if not words and final and not silent:
        words = in_words(facts)
    return words and words + buttons


def _writes_slips(conn: Connection, session_id: str) -> bool:
    """Whether a Turn of this Session was asked for a slip, or one is in its memory, its own or from before it was forked."""
    from storage.agent_transcript import _ancestry

    # Before 3.2.15rc47 the mark stood on the text. ``+``: by the Turn, not through all the Session ever wrote.
    return any(conn.execute(sql(
        # The newest first: every Turn of today was asked for one, and a long chat has 17,000 of them.
        f"SELECT 1 FROM (SELECT 1 FROM session_turns t WHERE t.session_id = :sid AND (json_type(t.terminal_evidence_json, '$.{TAKEN}') IS NOT NULL "
        "OR json_extract(t.terminal_evidence_json, '$.slip') = 1) AND (:until IS NULL OR "
        f" (SELECT max(m.context_seq) FROM messages m WHERE +m.session_id = :sid AND {MESSAGE_TURN_ID_SQL.replace('metadata_json', 'm.metadata_json')} = t.id) <= :until) ORDER BY t.created_at DESC LIMIT 1) UNION ALL "
        f"SELECT 1 FROM messages WHERE session_id = :sid AND json_extract(metadata_json, '$.{TAKEN}') IS NOT NULL "
        "AND (:until IS NULL OR context_seq <= :until) LIMIT 1"), {"sid": member, "until": until}).first()
        for member, until in _ancestry(conn, session_id))


def _slips(conn: Connection, session_id: str, turn_id: str) -> list[Slip]:
    """``+``: by the Turn. Else SQLite takes the index that saves it the sorting and reads all the Session ever wrote: 15 s at the
    end of each Turn of a long chat, twice, the first time while nothing can join it (owner's data, 2026-12-30)."""
    from core.agent_core.messages import message_from_dict
    from storage.agent_transcript import render_text

    raw = conn.execute(sql(
        f"SELECT content_json FROM messages WHERE {MESSAGE_TURN_ID_SQL} = :turn AND +session_id = :sid AND author = 'agent' "
        "AND context_seq IS NOT NULL AND (instr(content_json, 'doing') OR instr(content_json, 'did') OR instr(content_json, 'next') "
        " OR NOT instr(content_json, '\"tool_call\"')) "  # One that ends in the middle of its first key.
        "ORDER BY context_seq"), {"turn": turn_id, "sid": session_id}).scalars().all()
    return [read(render_text(message_from_dict(json.loads(row)["model"]["message"]))) for row in raw]


def of_turn(conn: Connection, session_id: str, turn_id: str, last: Slip = Slip()) -> tuple[dict[str, Any], bool]:
    """Everything the slips of this Turn said, also beside a command and from before a restart, and whether one was broken.
    Vibey's memory has every text; what another program said before its ``last`` one is kept with the Turn (``beside_a_step``)."""
    slips = [*_slips(conn, session_id, turn_id), *(Slip(**kept) for kept in _facts(conn, turn_id).get(BESIDE, ())), last]
    return joined(slip.facts for slip in slips), any(slip.broken for slip in slips)


def _facts(conn: Connection, turn_id: str) -> dict[str, Any]:
    from storage import turn_speech

    return turn_speech.facts(conn, turn_id)


#: By the page and the time alone: it runs while the writer's lock is held, and what others write on theirs costs nothing.
PAGE_ANSWER = (
    "SELECT 1 FROM json_each(:pages) page CROSS JOIN show_session_events e ON e.session_id = page.value AND e.created_at >= :begun "
    "WHERE +e.event_type = 'assistant.mark.created' AND json_valid(e.payload_json) AND json_extract(e.payload_json, '$.replyTo') IS NOT NULL LIMIT 1")


def last_words(said: str, *, slip: bool) -> str:
    """The words of a final message. Without the switch a slip in it is a habit (``by_habit``), and other JSON an answer."""
    said = strip_silent_blocks(said)
    if slip:
        return read(said).prose
    habit = by_habit(said)
    return (habit[0] if habit else "" if _SAYS_NOTHING.fullmatch(said) else said).strip()


def words_left(conn: Connection, session_id: str, said: str, *, slip: bool) -> str:
    """The same, asked of the record: of a Session that never wrote a slip what looks like one is an answer."""
    words = strip_silent_blocks(said).strip()
    return words if not slip and by_habit(words) and not _writes_slips(conn, session_id) else last_words(said, slip=slip)


def reached_nobody(conn: Connection, *turns: str, app_room: str | None = None, since: str | None = None) -> bool:
    """Whether a person who asked was told nothing in these Turns, the one he asked in last. A letter to another Session tells
    him nothing, and what was said before his last words came in (``since``) does not answer them.

    What was said in a room of a chat app is an answer to nobody but who asked there (``app_room``).
    """
    from core.speech import spoken

    if any(word.kind == "room" or (word.kind == "app" and word.ref.rpartition("/")[0] == app_room)
           for turn in turns for word in spoken(conn, turn, since)):
        return False
    # An answer on a Show Page stands where he asked; a note it put there itself (``vibe show mark``) answers nobody. It keeps
    # no Turn: it is one this Session has given since he asked, on its own page or on that of a topic.
    from storage import rooms

    session_id, begun = conn.execute(sql("SELECT session_id, created_at FROM session_turns WHERE id = :turn"), {"turn": turns[-1]}).one()
    pages = json.dumps([session_id, *rooms.topic_pages(conn, session_id)])
    return conn.execute(sql(PAGE_ANSWER), {"pages": pages, "begun": max(begun, since or "")}).first() is None


def came_back(conn: Connection, session_id: str, turn_id: str) -> int | None:
    """The place of the line in the memory of the Session, while it is the last thing that came in during this Turn.

    The work of the Turn was done by then, and its final is the answer before that place, also across a restart.
    Whatever comes in later is new work.
    """
    from storage.agent_transcript import INPUT_TYPES, _STOP_WAITING_INPUT
    from storage.messages_service import EXCLUDE_CONTEXT_FACTS_SQL

    types = ", ".join(f"'{kind}'" for kind in INPUT_TYPES)
    last = conn.execute(sql(
        f"SELECT context_seq, author, author_name, {MESSAGE_TURN_ID_SQL} FROM messages WHERE session_id = :sid AND context_seq IS NOT NULL "
        f"AND type IN ({types}) AND {EXCLUDE_CONTEXT_FACTS_SQL} ORDER BY context_seq DESC LIMIT 1"), {"sid": session_id}).first()
    if not last or tuple(last[1:]) != ("harness", NET, turn_id):
        return None
    # A steer already belongs to this Turn at acceptance, even before it has a
    # context position. Like Stop, don't treat the work as done in that gap.
    return None if conn.scalar(_STOP_WAITING_INPUT, {"tid": turn_id}) is not None else last[0]


#: An input of a Turn with what it says of who wrote it, and where.
_HEARD = (
    "d.*, m.delivered_at AS heard_at, m.platform AS heard_on, json_extract(m.metadata_json, '$.scheduled_provenance.platform_specific.im_origin.room') AS im_room, "
    "json_extract(m.metadata_json, '$.scheduled_provenance.platform_specific.im_origin.number') AS im_number, "
    "json_extract(m.metadata_json, '$.scheduled_provenance.platform_specific.im_origin.role') AS im_role, m.author_name AS written_as, "
    "json_extract(m.metadata_json, '$.reaction') IS 1 AS is_emoji "
    "FROM message_deliveries d JOIN messages m ON m.id = d.message_id")
#: What the user said in a Turn, in whatever room.
_HIS = (
    f"SELECT {_HEARD} WHERE d.turn_id = :turn AND +d.state = 'accepted' AND json_extract(m.metadata_json, '$.reaction') IS NOT 1 "
    "AND (m.author = 'user' OR json_extract(m.metadata_json, '$.scheduled_provenance.platform_specific.im_origin.role') = 'admin')")


def _heard_last(conn: Connection, turn_id: str) -> Mapping[str, Any] | None:
    """The last thing the user said in this Turn; an emoji on a message is no word and is owed none.

    A room of a chat app bound to a partner comes after everything he said on the page, whoever spoke last: his answer has no
    place where others read it. There only an administrator counts. Whoever else writes in it is owed nothing: a partner may
    leave him without an answer. Only Vibey counts its context: elsewhere the place in the Turn says who came last."""
    return conn.execute(sql(f"{_HIS} ORDER BY m.author = 'user' DESC, m.context_seq IS NULL DESC, m.context_seq DESC, d.turn_position DESC LIMIT 1"),
                        {"turn": turn_id}).mappings().first()


def _where(conn: Connection, session_id: str, heard: Mapping[str, Any] | None) -> tuple[str, int | None]:
    """The room in which the person spoke last, and the number of his message; else the Session's own main chat."""
    from core.agent_input import resolve_room_input
    from storage import rooms

    if heard and heard["im_room"]:
        return heard["im_room"], heard["im_number"]
    room = resolve_room_input(conn, session_id, dict(heard), {"platform": "avibe", "source": "user"}) if heard else None
    return (room.address, room.number) if room else (rooms.address_of(session_id, conn=conn), None)


def _line(conn: Connection, session_id: str, heard: Mapping[str, Any] | None) -> str:
    """With the command that reaches him there."""
    from core.speaking_texts import unheard_line

    address, number = _where(conn, session_id, heard)
    return unheard_line(f"{address}/{number}" if number else address, app_room=bool(heard and heard["im_room"]))


def _open_question(conn: Connection, turn_id: str) -> tuple[list[str], Mapping[str, Any] | None]:
    """The Turns since a person asked for what this one is about, that one last, and what he said last there. None of them
    where nobody asked.

    A Turn that goes on after a wait for the quota, a Retry or a failure has no words of his: they stand in the Turn it
    carries on, and so may the answer.
    """
    from storage.message_revisions import work_of
    from storage.session_delegations import turn_took_person_input

    turns = []
    for turn in work_of(conn, turn_id):
        turns.append(turn)
        heard = _heard_last(conn, turn)
        if heard or turn_took_person_input(conn, turn, own=True):
            return turns, heard
    return [], None


def lost(conn: Connection, turn_id: str, length: int | bool) -> tuple[bool, Mapping[str, Any] | None]:
    """Whether the last words of this Turn, so many characters, are lost on a person who waits for them; and what he said last.

    An emoji on what he said, or a mail on its card, is an answer where it says as much as they do (``_he_sees_it``). Without
    words (0) it is about him alone: he waits and sees nothing. In a group of a chat app the Agent may leave anybody without an
    answer, an administrator too."""
    turns, heard = _open_question(conn, turn_id)
    if not turns or not reached_nobody(conn, *turns, app_room=heard and heard["im_room"], since=heard and heard["heard_at"]):
        return False, heard
    if type(length) is int and length == 0:
        return not (heard and _in_a_group(heard["im_room"])) and not _he_sees_something(conn, turns[-1], heard), heard
    return not (heard and _he_sees_it(conn, turns[-1], heard, length)), heard


def to_be_asked(conn: Connection, turn_id: str, length: int | bool) -> tuple[bool, Mapping[str, Any] | None]:
    """The same, for the line that tells the Session so. Not behind a wait for the quota that ends without a word, as it was told to
    where the work is done, if he has written there meanwhile and was answered: that Turn had read what was cut, too. The line was
    not true then, and a model without a memory answered everything twice (IM lead and gate deputy, 2027-01-01)."""
    gone, heard = lost(conn, turn_id, length)
    if gone and heard and type(length) is int and length == 0 and _answered_meanwhile(conn, turn_id, heard):
        return False, heard
    return gone, heard


def _answered_meanwhile(conn: Connection, turn_id: str, heard: Mapping[str, Any]) -> bool:
    from core.speech import spoken
    from storage import rooms

    asked, session_id = heard["turn_id"], heard["session_id"]
    first = conn.execute(sql("SELECT initial_delivery_id FROM session_turns WHERE id = :turn"), {"turn": turn_id}).scalar() or ""
    if asked == turn_id or not first.startswith("~quota_") or any(row.never or row.away for row in _results(conn, session_id, turn_id)):
        return False  # The last: it did want to say something, and its command never ran (``_never_ran``).

    def room(his: Mapping[str, Any]) -> str:
        return his["im_room"] or rooms.topic_of(his) or his["session_id"]

    for later in conn.execute(sql(
            "SELECT id FROM session_turns WHERE session_id = :sid AND created_at > (SELECT created_at FROM session_turns WHERE id = :asked) "
            "AND +terminal_outcome = 'completed' ORDER BY created_at DESC"), {"sid": session_id, "asked": asked}).scalars().all():
        since = min((his["heard_at"] or "" for his in conn.execute(sql(_HIS), {"turn": later}).mappings() if room(his) == room(heard)), default=None)
        if since is not None and any((word.ref.rpartition("/")[0] if word.kind == "app" else word.destination) == room(heard)
                                     for word in spoken(conn, later, since) if word.kind != "session"):
            return True
    return False


def _in_a_group(im_room: str | None) -> bool:
    from core.scheduled_tasks_models import parse_session_key

    return bool(im_room) and not parse_session_key(im_room).is_dm


def _left_behind(conn: Connection, turn_id: str) -> Any:
    """The line of a process that died before the Session had read it: its row and its text."""
    return conn.execute(sql(
        f"SELECT id, content_text FROM messages WHERE {MESSAGE_TURN_ID_SQL} = :turn AND author_name = :net AND context_seq IS NULL LIMIT 1"),
        {"turn": turn_id, "net": NET}).first()


def bring_back(conn: Connection, session_id: str, turn_id: str, length: int | bool | None = True, *, refused: str | None = None) -> tuple[str, str] | None:
    """The line for an end that told a person who asked nothing, and what the Session would sleep on in vain (``refused``), kept as an
    input of this very Turn: its row and its text. None when there is neither. ``length``: 0 where there are no words, None where
    nobody is to be told.

    It stands in the memory of the Session alone: the mark of its id keeps it out of every chat.
    """
    gone, heard = to_be_asked(conn, turn_id, length) if length is not None else (False, None)
    if not (line := "\n".join(filter(None, (_line(conn, session_id, heard) if gone else None, refused)))):
        return None
    # A crash or an input arriving during the closing check can leave a private row behind.
    # Reuse its id, but the new end may concern a different question, room or wait.
    if left := _left_behind(conn, turn_id):
        if left[1] != line:
            conn.execute(sql("UPDATE messages SET content_text = :line WHERE id = :id AND context_seq IS NULL"),
                         {"line": line, "id": left[0]})
        return left[0], line
    return _keep_line(conn, session_id, turn_id, NET, line)


def _keep_line(conn: Connection, session_id: str, turn_id: str, name: str, line: str) -> tuple[str, str]:
    from storage import messages_service

    row = messages_service.append(
        conn, scope_id=None, session_id=session_id, platform="avibe", author="harness", author_name=name, source="harness",
        message_type="harness", text=line, metadata={"turn_id": turn_id}, private_topic=True, read_on_insert=True)
    return row["id"], line


def broken_off(conn: Connection, session_id: str, turn_id: str, *, shows_texts: bool = False) -> tuple[str, str] | None:
    """The line for an answer the provider of the model broke off for safety, kept as ``bring_back`` keeps its own. Once in a Turn,
    whatever became of it, also across a restart. None where a person wrote: he is told, and decides. None too where the Turn has
    said something, with ``shows_texts`` also in a text: then it is not true that nobody has seen anything."""
    from core.speaking_texts import BROKEN_OFF_LINE
    from core.speech import spoken
    from storage.message_revisions import a_person_wrote

    asked = conn.execute(sql(f"SELECT 1 FROM messages WHERE {MESSAGE_TURN_ID_SQL} = :turn AND author_name = :name LIMIT 1"),
                         {"turn": turn_id, "name": BROKEN_OFF}).first()
    text = shows_texts and conn.execute(sql(f"SELECT 1 FROM messages WHERE {MESSAGE_TURN_ID_SQL} = :turn AND author = 'agent' AND trim(content_text) <> '' LIMIT 1"),
                                        {"turn": turn_id}).first()
    if asked or text or spoken(conn, turn_id) or a_person_wrote(conn, turn_id) or _open_question(conn, turn_id)[0]:
        return None
    return _keep_line(conn, session_id, turn_id, BROKEN_OFF, BROKEN_OFF_LINE)


def waits_of(conn: Connection, session_id: str, turn_id: str, said: str) -> tuple[dict[str, Any], bool]:
    """What this Turn waits for, its last text (``said``) with it, and whether that text has a slip nobody can read, which may have
    said it too."""
    last = read(said)
    return joined(slip.facts for slip in (*_slips(conn, session_id, turn_id), last)).get("next", {}), last.broken and '"next"' in said


def refused(conn: Connection, session_id: str, turn_id: str, plans: Mapping[str, Any], unread: bool, now: datetime,
            *, authority: Mapping[str, Any] | None = None) -> str | None:
    """The line for the waits that would not be kept. It comes back in the same Turn: a Session that sleeps on one is woken by
    nobody, and may never have another input to be told with (Product, 2026-12-29). They are really written, and undone."""
    from storage import matters

    trial = conn.begin_nested()
    try:
        wrong = _wait(conn, session_id, turn_id, plans, now, authority)
    finally:
        trial.rollback()
    return _in_vain(unread, wrong)


def _in_vain(unread: bool, wrong: Iterable[tuple[str, Exception]]) -> str | None:
    from storage import matters

    why = [*([UNREAD] if unread else []), *(f'"{name}": {why}.' for name, why in wrong if not isinstance(why, matters.Heard))]
    return f"[Nothing would wake you for this in your next. {' '.join(why)} Write it again with what is there, or with null.]" if why else None


def _wait(conn: Connection, session_id: str, turn_id: str, plans: Mapping[str, Any], now: datetime,
          authority: Mapping[str, Any] | None) -> list[tuple[str, Exception]]:
    """Write what the Turn waits for; returns what was not kept, and why."""
    from storage import matters

    wrong, stranger = [], bool(plans) and matters.by_a_stranger(conn, turn_id)
    for name, plan in plans.items():
        try:
            matters.wait(conn, session_id, name, plan, now, authority=authority, stranger=stranger)
        except matters.NotKept as why:
            wrong.append((matters.plain(name)[:matters.LONGEST_NAME], why))
    return wrong


UNREAD = "Your last slip was not read: it is not valid JSON."
LEFT_OUT = "Your last slip was not kept: a fault in Avibe. What it said of your matters and waits, say it again."


#: Above the next input of a Session that was asked for a slip and ended with something else. What it remembers of a hundred
#: Turns outweighs its prompt: of 31 Sessions 11 wrote none in the first hour, and did not come to it (owner's data, 2026-12-30).
NEWS = "From now on your final message is your closing slip: one JSON object, nothing else."


#: Not read as JSON where it is none; who has such a record hears nothing, for nothing could keep that it did.
_NOT_HEARD = "id = :sid AND CASE WHEN json_valid(coalesce(metadata_json, '{}')) THEN json_extract(coalesce(metadata_json, '{}'), '$.slip_news') IS NULL ELSE 0 END"


def heard_the_news(conn: Connection, session_id: str) -> bool:
    return conn.execute(sql(f"SELECT 1 FROM agent_sessions WHERE {_NOT_HEARD}"), {"sid": session_id}).first() is None


def tell_news(conn: Connection, turn_id: str) -> None:
    """Once in the life of a Session, whatever it does then: it is news, and no reminder (the owner, 2026-12-25). It counts as
    told when an input has taken it (``told_with``): where the next Turn is read by a script, it comes after the one behind it."""
    _mark(conn, turn_id, {"told": [NEWS]})


def left_out(conn: Connection, turn_id: str) -> None:
    """For the next input, where a fault of ours has kept nothing of it."""
    _mark(conn, turn_id, {"told": [LEFT_OUT]})


#: In the evidence of an end: another program than Vibey has left words in its final message.
LAST_WORDS = "last_words"
#: There too: the line for what it would wait for in vain.
IN_VAIN = "in_vain"
#: In the metadata of the output that ends a Turn of Vibey: its last text, which that output does not carry. Without it nothing is
#: read: a refusal of the provider is no text of the Session.
SAID = "last_text"
#: Beside it, of a program that draws by itself: ``Drawn``.
DRAWN = "drawn"
#: And: the Session may have been told in this very Turn that the person sees nothing (Vibey, whose Turn goes on for that one step).
CAME_BACK = "came_back"
#: A last message of so many characters says no more than the emoji the Session has put on his, or the card with his mail. Tried on 2026-12-28 with Claude Code
#: (Opus 5.6, Sonnet 5.5) and Codex (GPT-6.3), 475 Turns: behind an emoji it had 71 at most, and the line, 27 times, brought no
#: word; the long answers that were lost had 350 and more.
EMOJI_SAYS_IT = 200


@dataclass(frozen=True)
class Drawn:
    """What a program has drawn in this Turn. ``said``: its last message without them, but for those whose place it has named."""

    said: str
    #: Links to the others.
    rest: str
    #: Links to all of them, with a line above.
    alone: str

    def below(self, said: str) -> str:
        """These words, and the pictures below them."""
        return add_reply_attachments(said, self.rest) if said.strip() else self.alone


def said_at_last(text: str | None, activities: Iterable[Any], *, slip: bool = False) -> dict[str, Any]:
    """For the empty end of a Turn that a program began by itself: in which Turn it had started what this one is about, and,
    where it wrote something about that, whose Runs it was. ``slip``: it was asked for one, and that is no word."""
    about = list(activities or ())
    runs = sorted({run for activity in about for run in (activity.run_id, *(activity.metadata.get("run_ids") or ())) if run})
    began = next((turn for activity in reversed(about) if (turn := activity.turn_id or activity.metadata.get("began_in"))), None)
    return {**({"origin_turn": began} if began else {}), **({LAST_WORDS: runs} if (last_words(text or "", slip=True) if slip else strip_silent_blocks(text or "").strip()) else {})}


def _asked(conn: Connection, turn: Mapping[str, Any]) -> tuple[Mapping[str, Any] | None, Mapping[str, Any] | None]:
    """The Turn in which a person asked for what this one is about, and what he said last there: this one, or that in which the
    work was started, over as many as went on from it. A Watch, a letter or an emoji asks for no word."""
    from storage import message_deliveries as store
    from storage.session_delegations import turn_took_person_input

    ending, seen = turn["id"], set()
    while turn and turn["session_id"] and turn["id"] not in seen and len(seen) < 500:
        seen.add(turn["id"])
        heard = _heard_last(conn, turn["id"])
        if heard or turn_took_person_input(conn, turn["id"]):
            return turn, heard
        line = str((store.get_delivery(conn, turn["initial_delivery_id"]) or {}).get("dedupe_key") or "")
        if line.startswith(f"{NET}:"):
            if turn["id"] == ending:  # Once: what this line alone began is not asked again.
                break
            origin = line.partition(":")[2]
        else:
            facts = json.loads(turn["terminal_evidence_json"] or "{}").get("output_provenance") or {}
            origin = facts.get("origin_turn") or facts.get("turn_id")
        session, turn = turn["session_id"], store.get_turn(conn, origin) if origin else None
        if turn and turn["session_id"] != session:
            break
    return None, None


#: A mail that waits for his [send], or has had it: receiver and whole text stand on its card in his chat, which a lane puts there a
#: moment later. One that goes out at once has no card, and of one that was taken back he has to be told. In another topic he does
#: not see it. A letter to an Avibe that is no friend has such a card too, for as long as it asks (``core.mail_asks``): once he has
#: let it go, nothing says any more that it ever had one.
MAIL_ON_A_CARD = (
    "SELECT 1 FROM mail_letters l JOIN mail_outbox o ON o.row_id = l.id LEFT JOIN mail_sending s ON s.row_id = l.id WHERE l.from_bot = :bot AND l.date > :since "
    "AND (s.topic IS :room AND (s.state = 'asks' AND o.state = 'waiting' OR s.approved_at IS NOT NULL AND o.reason IS NOT 'taken_back') "
    " OR o.state = 'asks' AND EXISTS (SELECT 1 FROM mail_friend_work w WHERE w.backend_origin = o.backend_origin AND w.local_instance_id = o.local_instance_id "
    "  AND w.kind = 'send_ask' AND w.slot = l.id AND json_extract(w.payload_json, '$.topic') IS :room)) LIMIT 1")


#: A card of the Vault that waits for him, or a to-do of his that the Session struck with a reason. No notice counts: nearly all
#: of them say that something failed.
WAITS_OR_STRUCK = (
    "SELECT 1 FROM vault_requests WHERE status = 'pending' AND created_at > :since AND json_valid(requester) AND json_extract(requester, '$.session_id') = :sid "
    "UNION ALL SELECT 1 FROM message_todos d JOIN json_each(:rooms) r ON r.value = d.session_id WHERE d.struck_at > :since AND d.struck_by = 'agent' AND d.why <> '' LIMIT 1")


def _he_sees_something(conn: Connection, turn_id: str, heard: Mapping[str, Any] | None) -> bool:
    """For an end without words: whether anything of the Session stands before his eyes since his last words (Product, 2026-12-30).
    An emoji on them, or one put since then on another message of this Turn; a card that waits for him; a struck to-do.
    ``heard`` is None for a comment on a Show Page: there it counts from the start of the Turn."""
    from storage import message_reactions, rooms

    session_id, begun = conn.execute(sql("SELECT session_id, created_at FROM session_turns WHERE id = :turn"), {"turn": turn_id}).one()
    since = heard and heard["heard_at"] or begun
    for message_id in conn.execute(sql("SELECT message_id FROM message_deliveries WHERE turn_id = :turn AND +state = 'accepted' AND message_id IS NOT NULL"), {"turn": turn_id}).scalars().all():
        mine = message_reactions.held(conn, rooms.shown_id(message_id), message_reactions.AGENT)
        if mine.get("emoji") and (heard and message_id == heard["message_id"] or (mine.get("at") or "") > since):
            return True
    return bool(heard and _mail_on_a_card(conn, heard)) or conn.execute(sql(WAITS_OR_STRUCK), {
        "since": since, "sid": session_id, "rooms": json.dumps([session_id, *rooms.topics_of(conn, session_id)])}).first() is not None


def _mail_on_a_card(conn: Connection, heard: Mapping[str, Any]) -> bool:
    from storage.agent_session_rows import bot_handle_for_session

    bot = bot_handle_for_session(conn, heard["session_id"])
    return bool(bot and heard["heard_at"] and heard["heard_on"] == "avibe" and not heard["im_room"]
                and conn.execute(sql(MAIL_ON_A_CARD), {"bot": bot, "since": heard["heard_at"], "room": heard["room_id"]}).first())


def _he_sees_it(conn: Connection, turn_id: str, heard: Mapping[str, Any], length: int | bool) -> bool:
    """Whether what he wrote, the one thing in this Turn, has its answer before his eyes, and nothing is lost: the emoji of the
    Session on it, or the card with the mail he asked for. Not for who wrote in a chat app: the card is not there.

    Where that is not certain it is asked: once too often costs a silent request, once too little an answer. So not where
    nobody knows how long the last message was, where more came in than this, and where he has asked a question.
    """
    from storage import message_reactions, rooms

    message_id = heard["message_id"]
    if type(length) is not int or length > EMOJI_SAYS_IT:
        return False
    came_in, words = conn.execute(sql(
        "SELECT (SELECT count(*) FROM message_deliveries WHERE turn_id = :turn AND +state = 'accepted'), content_text FROM messages WHERE id = :id"),
        {"turn": turn_id, "id": message_id}).one()
    if came_in != 1 or {"?", "？"} & set(words or ""):
        return False
    return bool(message_reactions.held(conn, rooms.shown_id(message_id), message_reactions.AGENT).get("emoji")) or _mail_on_a_card(conn, heard)


def ask_again(conn: Connection, turn: Mapping[str, Any], length: int | bool | None, *, in_vain: str | None = None) -> None:
    """The same for a program whose Turn ends with its last message: the line is the next input of its Session, read and not
    shown. Its last words are his where he has asked for them. ``length``: how long they were, 0 without any, True where nobody
    knows, None where nobody is to be told. ``in_vain``: the line for a wait nothing would end (``refused``), whoever began the Turn."""
    from storage import message_deliveries as store

    session_id = turn["session_id"]
    asked, heard = _asked(conn, turn) if length else (None, None)
    gone = asked is not None and reached_nobody(conn, turn["id"], app_room=heard and heard["im_room"], since=heard and heard["heard_at"]) and not (
        heard and asked["id"] == turn["id"] and _he_sees_it(conn, turn["id"], heard, length))
    if type(length) is int and length == 0:  # Of work that ran on in the background he was told when it began.
        (gone, heard), asked = to_be_asked(conn, turn["id"], 0), turn
    if not (gone or in_vain):
        return
    his = conn.execute(sql(
        "SELECT m.scope_id, m.platform, m.metadata_json FROM message_deliveries d JOIN messages m ON m.id = d.message_id "
        "JOIN agent_sessions s ON s.id = d.session_id AND s.status = 'active' WHERE d.id = :id"),
        {"id": heard["id"] if gone and heard else (asked if gone else turn)["initial_delivery_id"]}).mappings().first()
    if not his:
        return
    known = json.loads(his["metadata_json"] or "{}")
    # Before everything that waits: behind another Turn it would seem to speak of that one's last message.
    first = min(filter(None, (turn["started_at"], conn.execute(sql(
        "SELECT min(submitted_at) FROM message_deliveries WHERE session_id = :sid AND state = 'queued'"), {"sid": session_id}).scalar())))
    store.insert_delivery(
        conn, delivery_id=store.new_delivery_id(), session_id=session_id, priority="p1", state="queued", dedupe_key=f"{NET}:{turn['id']}",
        now=(datetime.fromisoformat(first.replace("Z", "+00:00")) - timedelta(seconds=1)).strftime("%Y-%m-%dT%H:%M:%SZ"),
        dispatch_text="\n".join(filter(None, (_line(conn, session_id, heard) if gone else None, in_vain))), snapshot=store.message_snapshot(
            scope_id=his["scope_id"], session_id=session_id, platform=his["platform"], author="harness", author_name=NET, source="harness",
            message_type="agent_initiated", metadata={key: known[key] for key in ("resource_user_context", "delegated_memory_owner") if key in known}))


#: In the facts of a Turn: that its slip was taken, and what of it was not kept.
TAKEN = "closing"
#: There too: the slips of a program other than Vibey beside its work, until the Turn ends.
BESIDE = "beside"


def _running(conn: Connection, turn_id: str) -> dict[str, Any]:
    """The facts of a Turn while it runs. Of one that is over nothing is taken any more: he may have stopped it."""
    row = conn.execute(sql("SELECT state, terminal_evidence_json FROM session_turns WHERE id = :turn"), {"turn": turn_id}).first()
    return json.loads(row[1] or "{}") if row and row[0] != "terminal" else {}


def _mark(conn: Connection, turn_id: str, facts: Mapping[str, Any], *, key: str = TAKEN) -> None:
    conn.execute(sql(f"UPDATE session_turns SET terminal_evidence_json = json_set(coalesce(terminal_evidence_json, '{{}}'), '$.{key}', json(:kept)) WHERE id = :turn"),
                 {"kept": json.dumps(facts, ensure_ascii=False), "turn": turn_id})


@dataclass(frozen=True)
class Ended:
    """``words``: what stood beside the slip. ``in_vain``: the line for a wait that nothing would end, where the Turn cannot go on."""

    words: str
    in_vain: str | None = None


def end_of_turn(engine: Engine, session_id: str, turn_id: str, said: str, *, authority: Mapping[str, Any] | None = None, goes_on: bool = False) -> Ended:
    """Take the slip of a Turn that has done its work, whatever program wrote it. Whatever is wrong with it, the Turn ends as it
    would have. ``goes_on``: this Turn has had its one step more, or could have (Vibey); what was not kept is told with the next input."""
    from storage.agent_session_rows import reserve_write_lock

    ended, as_ever = Ended(said), False
    try:
        last, ended = read(said), Ended(read(strip_silent_blocks(said)).prose)
        with engine.connect() as conn:
            now = _running(conn, turn_id)
            if now.get("slip") is not True:  # What looks like one is an answer, but for who writes them by habit.
                return Ended(words_left(conn, session_id, said, slip=False))
            if TAKEN in now:  # Before a restart. The line is the next input once, whoever ends the Turn.
                return Ended(ended.words, now[TAKEN].get(IN_VAIN))
            facts, broken = of_turn(conn, session_id, turn_id, last)
            as_ever = not (facts or broken) and bool(said.strip()) and not _SAYS_NOTHING.fullmatch(said)
            if not (facts or broken or as_ever and not heard_the_news(conn, session_id)):
                return ended
            goes_on = goes_on or _began_with_the_line(conn, turn_id)
            if as_ever and not goes_on and to_be_asked(conn, turn_id, len(ended.words))[0]:
                return ended  # The line that he saw nothing comes alone. With the news in one input the answer went into the slip (Claude Code, 2026-12-31).
        with engine.begin() as conn:
            reserve_write_lock(conn)
            if _running(conn, turn_id).get("slip") is not True:
                return ended  # He pressed Stop while this waited for the lock.
            if as_ever:
                tell_news(conn, turn_id)
                return ended
            return Ended(ended.words, take(conn, session_id, turn_id, facts, broken, datetime.now(timezone.utc), authority=authority,
                                           comes_back=not goes_on, sleeps=broken and '"next"' in said))
    except Exception:
        logger.warning("The closing slip of Turn=%s was left out", turn_id, exc_info=True)
        if not as_ever:  # Else there was none, and the news can come with another Turn.
            with suppress(Exception), engine.begin() as conn:
                reserve_write_lock(conn)
                left_out(conn, turn_id)
        return ended


def _began_with_the_line(conn: Connection, turn_id: str) -> bool:
    """Once: what the line of the system alone began is not asked again."""
    return conn.execute(sql("SELECT 1 FROM session_turns t JOIN message_deliveries d ON d.id = t.initial_delivery_id WHERE t.id = :turn AND d.dedupe_key LIKE :net"),
                        {"turn": turn_id, "net": f"{NET}:%"}).first() is not None


#: So long the end of a Turn waits for a chat app that carries them.
CARRY_SECONDS = 15


@dataclass(frozen=True)
class Unsaid:
    """Words that a person waits for, and that stand twice where nobody reads them."""

    words: str
    #: Where he asked: the address of the room, and the number of his message.
    address: str
    number: int | None
    #: The room is one of a chat app.
    app: bool
    #: The place of the response in which they stood; only Vibey counts its context.
    place: int | None


def unsaid(conn: Connection, session_id: str, turn_id: str, said: str) -> Unsaid | None:
    """THE WAY BACK for a model that does not learn to speak, whatever its name (Product, 2026-12-30). A person asked, the Session was
    told once that he sees nothing, and it ends with words again: he is shown them. ``said``: this last text.

    What he is shown is the text the line was about, the one he would always have read. The later one speaks to the line, as in "I have
    sent it". An end without words, or on a slip alone, is silence that was chosen, after the line AND BEFORE IT: what follows it then
    are its reasons (Product, 2026-12-31: Gemini 4 Neon behind a goodbye, 2 of 3). Who owed an answer there has always sent it when the
    line came, 24 of 24 of seven families; only a command to send that was written as text still counts. That was seen in Vibey: of
    another program, whose Turn is over with its last message, the later words count as before. An end that broke off chose nothing.
    """
    from storage import message_deliveries as store, turn_speech
    from storage.message_revisions import work_of

    now = _facts(conn, turn_id)
    if now.get("speaks_by_send") is not True:
        return None
    again, first, place, origin = _before_and_after_the_line(conn, session_id, turn_id, said, slip=now.get("slip") is True)
    if again == "" or not (first or again) or not first and origin == turn_id and not _SENDS.fullmatch(again):
        return _never_ran(conn, session_id, turn_id, place) if origin == turn_id else None
    if origin == turn_id:
        gone, heard = lost(conn, turn_id, len(first))
        about = [turn_id]
    elif first:  # What the line asked before it came (``ask_again``), and once more now.
        asked, heard = _asked(conn, store.get_turn(conn, origin) or {"id": None, "session_id": None})
        gone = asked is not None and reached_nobody(conn, origin, app_room=heard and heard["im_room"], since=heard and heard["heard_at"]) and not (heard and _he_sees_it(conn, asked["id"], heard, len(first)))
        about = [turn_id, origin, *([asked["id"]] if asked else [])]
    else:
        gone, heard = lost(conn, origin, 0)
        about = [turn_id, origin]
    if not gone or not reached_nobody(conn, turn_id, app_room=heard and heard["im_room"]):
        return None
    # One Turn can go on with the questions of several (a wait for the quota): of all of them the words may speak.
    turns = {turn: None for one in about for turn in work_of(conn, one)}
    address, number, app = _among_fewest(conn, session_id, turns, heard)
    words = _in_its_command(first, address) or _in_its_command(again or "", address)
    return Unsaid(words, address, number, app, place=place) if words else None


def _results(conn: Connection, session_id: str, turn_id: str) -> Sequence[Any]:
    """What became of each command of this Turn: whether it ``never`` ran, or Avibe was ``away`` when it wanted to say something."""
    from core.words_of_a_command import NOBODY_THERE

    return conn.execute(sql(
        "SELECT context_seq, json_extract(content_json, '$.message.tool_call_id') AS call, "
        "json_extract(content_json, '$.details.never_ran') AS never, instr(content_json, :away) > 0 AS away FROM agent_events "
        "WHERE turn_id = :turn AND +session_id = :sid AND +event_type = 'tool_result' AND context_seq IS NOT NULL ORDER BY context_seq"),
        {"turn": turn_id, "sid": session_id, "away": NOBODY_THERE}).all()


def _never_ran(conn: Connection, session_id: str, turn_id: str, place: int | None) -> Unsaid | None:
    """All of speaking hangs on one command. On a machine where none can start (a broken installation, a folder that is gone) a careful
    model writes nothing beside its slip, for nobody reads it: he was left without a word, 3 times of 3 (Opus 5.6, 2026-12-31). So he
    is shown what the last of its commands to this room would have said, once the line has come. The same where they ran and Avibe was not
    there, as in a restart: nothing was taken in, and the line hung on the model's saying it again. Not where one was heard: what
    Avibe has refused was, and its reason too. One of these that cannot be read (``core.words_of_a_command``) counts as well."""
    from core.agent_core.messages import message_from_dict
    from core.words_of_a_command import said_in
    from storage.message_revisions import work_of
    from storage.rooms import address_of

    if place is None:
        return None
    results = _results(conn, session_id, turn_id)
    if not any(row.never or row.away for row in results):  # As in most Turns: one short look.
        return None
    gone, heard = lost(conn, turn_id, 0)
    if not gone:
        return None
    address, number, app = _among_fewest(conn, session_id, {turn: None for turn in work_of(conn, turn_id)}, heard)
    # Its own name stands in every command's environment, and a partner writes it when it means the chat with its user.
    here = {address, session_id} if address == address_of(session_id, conn=conn) else {address}
    words = ""
    for row in conn.execute(sql(
            f"SELECT context_seq, content_json FROM messages WHERE {MESSAGE_TURN_ID_SQL} = :turn AND +session_id = :sid AND +author = 'agent' "
            "AND context_seq IS NOT NULL AND instr(content_json, 'vibe') ORDER BY context_seq"), {"turn": turn_id, "sid": session_id}).all():
        for call in message_from_dict(json.loads(row.content_json)["model"]["message"]).tool_calls:
            command = str(call.arguments.get("command") or "")
            said = said_in(command)
            to_him = [words for reader, words in said or () if reader and not here.isdisjoint((reader, reader.rpartition("/")[0])) and strip_silent_blocks(words).strip()]
            # Another response of the same Turn may give its call the same id: the first result behind this one is its own.
            # Where a command says several things, that line can be about one of them, and the next was heard and refused.
            if not next((result.never or result.away and len(said or ()) == 1 for result in results if result.call == call.id and result.context_seq > row.context_seq), None):
                if said is None or to_him:
                    return None
            elif to_him:
                words = to_him[-1]
    return Unsaid(words, address, number, app, place=place) if words else None


def _in_its_command(words: str, address: str) -> str:
    """Asked to answer without tools, a model wrote the command that says it as its text (Grok 4.6, 2026-12-30). The user is shown
    what it says, and nothing where that is nothing. Sent to anybody but this room the words were not for him, and beside anything
    else they may be an example: then the text stays whole. Nothing is run."""
    if not (sent := _SENDS.fullmatch(words)):
        return words
    to, _, ends_on, says = sent.groups()
    if address not in (to, to.rpartition("/")[0]) or ends_on in (line.rstrip() for line in says.split("\n")):
        return words
    return says.removesuffix("\n") if strip_silent_blocks(says).strip() else ""


def _among_fewest(conn: Connection, session_id: str, turns: Iterable[str], heard: Mapping[str, Any] | None, told: Iterable[Any] = ()) -> tuple[str, int | None, bool]:
    """The room for words that were written for nobody, the number of his message there, and whether it is one of a chat app.

    One text can answer all that its Turn has heard, and name in it what stood elsewhere. So they stand in the narrowest place that
    asked (Product, 2026-12-30): a direct chat, which one administrator reads, to whom the partner would say all of it; a topic outside
    a Project; one in a Project, which its Viewers read too; the main chat, which every Viewer reads. Of two alike the one he wrote in
    last. Never in a group: there strangers read what cannot be taken back. ``told``: words of this work; a topic in which one was
    said counts like one that asked."""
    from core.agent_input import UNSHOWN_HARNESS_SOURCES
    from core.im_input import sender_role
    from core.scheduled_tasks_models import parse_session_key
    from storage import rooms
    from storage.quota_continuations import KIND

    rows = [row for row in conn.execute(sql(
        f"SELECT {_HEARD} JOIN session_turns t ON t.id = d.turn_id WHERE d.turn_id IN (SELECT value FROM json_each(:turns)) AND +d.state = 'accepted' "
        "ORDER BY t.created_at DESC, m.context_seq IS NULL DESC, m.context_seq DESC, d.turn_position DESC"),
        {"turns": json.dumps(list(turns))}).mappings().all() if not row["is_emoji"]]  # An emoji asks nothing.
    topics = {topic: row for row in reversed(rows) if (topic := rooms.topic_of(row))}
    # What the system wrote itself, to go on or as this very line, asked nothing. Anything else counts as another place.
    ours = {NET, KIND, *UNSHOWN_HARNESS_SOURCES}
    alone = len({rooms.topic_of(row) or row["im_room"] for row in rows if row["written_as"] not in ours}) == 1
    for row in rows:
        if row["im_role"] == "admin" and row["im_room"] and not rooms.topic_of(row) and (chat := parse_session_key(row["im_room"])).is_dm:
            # He was one when he wrote. That can have been before a wait for the quota: the answer to others only if he still is.
            if alone or sender_role(conn, chat.platform, chat.scope_id) == "admin":
                return row["im_room"], row["im_number"], True
    spoke_in = [word.destination for word in reversed(list(told)) if word.kind == "room" and word.destination != session_id]
    if topics or spoke_in:
        outside = set(conn.execute(sql("SELECT id FROM agent_sessions WHERE id IN (SELECT value FROM json_each(:ids)) AND scope_id IS NULL"),
                                   {"ids": json.dumps([*topics, *spoke_in])}).scalars())
        if last := next((row for row in rows if (topic := rooms.topic_of(row)) and (topic in outside or not outside)), None):
            return *_where(conn, session_id, {**last, "im_room": None}), False
        return rooms.address_of(next(topic for topic in spoke_in if topic in outside or not outside), conn=conn), None, False
    return *(_where(conn, session_id, heard) if heard and not heard["im_room"] else (rooms.address_of(session_id, conn=conn), None)), False


def _written(conn: Connection, row_id: str) -> str:
    """The text of a response as the model wrote it: its row shows none where nobody is to read it."""
    from core.agent_core.messages import message_from_dict
    from storage.agent_transcript import render_text

    kept = json.loads(conn.execute(sql("SELECT content_json FROM messages WHERE id = :id"), {"id": row_id}).scalar() or "{}")
    return render_text(message_from_dict(kept["model"]["message"]))


def _began_behind(conn: Connection, session_id: str, turn_id: str) -> Mapping[str, Any] | None:
    """Of another program than Vibey: the Turn this one was asked about, where the line alone began it. What he has said since is
    asked about like anything he says."""
    from storage import message_deliveries as store
    from storage.session_delegations import turn_took_person_input

    began = conn.execute(sql("SELECT d.dedupe_key FROM session_turns t JOIN message_deliveries d ON d.id = t.initial_delivery_id WHERE t.id = :turn"),
                         {"turn": turn_id}).scalar() or ""
    origin = store.get_turn(conn, began.partition(":")[2]) if began.startswith(f"{NET}:") else None
    return origin if origin and origin["session_id"] == session_id and not _heard_last(conn, turn_id) and not turn_took_person_input(conn, turn_id) else None


def _before_and_after_the_line(conn: Connection, session_id: str, turn_id: str, said: str, *, slip: bool) -> tuple[str | None, str, int | None, str]:
    """The words behind the line, None where it broke off before its end; those before it, their place, and the Turn they ended.
    Without a line all is silence."""
    from storage.agent_transcript import committed_final, last_response

    line = came_back(conn, session_id, turn_id)
    if line or _left_behind(conn, turn_id):  # Vibey: the same Turn went on for one step, or was about to.
        if line:
            before, last = last_response(conn, session_id, before=line), last_response(conn, session_id)
        else:
            # A steer can win while the line is being prepared. Use the restart owner's
            # test for a final: it rules out both queued and already consumed later inputs.
            before = last = committed_final(conn, session_id, turn_id)
        if not before or before.turn_id != turn_id:
            return "", "", None, turn_id
        ended = line and last.context_seq > line and not last.has_tool_calls and last.stop_reason == "stop"
        return words_left(conn, session_id, _written(conn, last.row_id), slip=slip) if ended else None, words_left(
            conn, session_id, _written(conn, before.row_id), slip=slip), before.context_seq, turn_id
    if not (origin := _began_behind(conn, session_id, turn_id)):
        return "", "", None, turn_id
    # Its last message was the last step it kept before that Turn was over (``unheard`` in the dispatcher). Such a step names no Turn.
    first = conn.execute(sql(
        "SELECT content_text FROM messages WHERE session_id = :sid AND created_at >= :begun AND created_at <= :over AND +author = 'agent' AND +type = 'assistant' "
        "ORDER BY created_at DESC, id DESC LIMIT 1"),
        {"sid": session_id, "begun": origin["created_at"], "over": origin["terminal_at"] or ""}).scalar() if _facts(conn, origin["id"]).get(LAST_WORDS) else None
    return words_left(conn, session_id, said, slip=slip), words_left(conn, session_id, first or "", slip=slip), None, origin["id"]


#: A picture in the words of a message, as it was written and as a page has it.
_PICTURE = re.compile(r"!\[[^\]]*\]\((?:file://|/api/media/)")


def undrawn(conn: Connection, session_id: str, turn_id: str, said: str, drawn: Drawn) -> Unsaid | None:
    """PICTURES a program has drawn by itself hang on its last message, which nobody reads. Where a person waits and was told
    nothing, he has that message with them: they say to whom it speaks. Else they follow what the Session has said, unless a word
    of it shows a picture already. Nobody can tell which of several rooms they were drawn for, so they stand in the narrowest."""
    from core.im_input import sender_role
    from core.scheduled_tasks_models import parse_session_key
    from core.speech import spoken
    from storage import turn_speech
    from storage.message_revisions import work_of

    if origin := _began_behind(conn, session_id, turn_id):
        asked, heard = _asked(conn, origin)
        about = [turn_id, origin["id"], *([asked["id"]] if asked else [])]
    else:
        asked, heard = None, None
        about = [turn_id]
    turns = list(dict.fromkeys(turn for one in about for turn in work_of(conn, one)))
    told = [word for turn in reversed(turns) for word in spoken(conn, turn) if word.kind != "session"]
    words = conn.execute(sql("SELECT content_text FROM messages WHERE id IN (SELECT value FROM json_each(:ids))"),
                         {"ids": json.dumps([word.message_id for word in told])}).scalars().all()
    if any(_PICTURE.search(text or "") for text in words):
        return None
    if origin:
        waits = asked is not None and reached_nobody(conn, *turns, app_room=heard and heard["im_room"], since=heard and heard["heard_at"])
    else:
        waits, heard = lost(conn, turn_id, True)
    if not waits and not heard:  # Nobody asked. In a group, or before somebody who is no administrator, a word may be said, and no more.
        for word in reversed(told):
            if word.kind == "app" and (chat := parse_session_key(room := word.ref.rpartition("/")[0])).is_dm and sender_role(conn, chat.platform, chat.scope_id) == "admin":
                return Unsaid(drawn.alone, room, None, True, place=None)
        told = [word for word in told if word.kind == "room"]
    if not waits and not told:
        return None
    return Unsaid(drawn.below(said) if waits else drawn.alone, *_among_fewest(conn, session_id, turns, heard, told), place=None)


def bring_out(engine: Engine, session_id: str, turn_id: str, said: str, drawn: Drawn | None = None, *, came_from: str | None = None) -> Mapping[str, Any] | None:
    """He is shown what nobody has said to him, as an ordinary message where he asked, and once. Its row."""
    from core import speech
    from core.workbench_media import prepare_reply_media
    from storage.agent_session_rows import reserve_write_lock
    from storage.background_turn_runs import run_update_event_transaction

    def look(conn: Connection) -> Unsaid | None:
        return drawn and undrawn(conn, session_id, turn_id, said, drawn) or unsaid(conn, session_id, turn_id, said)

    with engine.connect() as conn:  # Nearly no Turn has any, and none takes the writer's lock for that.
        found = look(conn)
    if not found:
        return None
    prepared = prepare_reply_media(found.words)
    with run_update_event_transaction(engine) as conn:
        reserve_write_lock(conn)
        if look(conn) != found:
            return None
        row = speech.bring_out(conn, session_id, turn_id, found, prepared=prepared, came_from=came_from)
    logger.warning("The last words of Turn=%s were shown: the model did not send them", turn_id)
    return row


def beside_a_step(engine: Engine, session_id: str, turn_id: str, said: str, *, authority: Mapping[str, Any] | None = None) -> str:
    """The words of a text of another program than Vibey that does not end its Turn, for whoever is shown it. A slip in it counts:
    what it says of the matters in hand at once, the rest with the end of the Turn."""
    from storage.agent_session_rows import reserve_write_lock

    slip = read(said)
    if not (slip.facts or slip.broken):
        return slip.prose
    try:
        with engine.begin() as conn:
            reserve_write_lock(conn)
            kept = _running(conn, turn_id)
            if kept.get("slip") is not True:  # It came too late: that Turn was stopped, or is over. Nobody is shown it either.
                return slip.prose
            _mark(conn, turn_id, [*kept.get(BESIDE, ()), {"facts": slip.facts, "broken": slip.broken}], key=BESIDE)
            if "matters" in slip.facts:
                beside(conn, session_id, turn_id, slip.facts, datetime.now(timezone.utc), authority=authority)
    except Exception:
        logger.warning("A slip beside the work of Turn=%s was left out", turn_id, exc_info=True)
    return slip.prose


def beside(conn: Connection, session_id: str, turn_id: str, facts: Mapping[str, Any], now: datetime,
           *, authority: Mapping[str, Any] | None = None) -> None:
    """What a text says of the matters in hand beside a command counts at once: a Turn can go on for an hour, and somebody waits.
    The end of the Turn takes it once more with the rest, which changes nothing, and tells what was not kept."""
    from storage import matters

    matters.hold(conn, session_id, turn_id, facts["matters"], now, authority=authority)
    _who(conn, session_id, turn_id, facts, now)


def take(conn: Connection, session_id: str, turn_id: str, facts: Mapping[str, Any], broken: bool, now: datetime,
         *, authority: Mapping[str, Any] | None = None, comes_back: bool = False, sleeps: bool = False) -> str | None:
    """What the Session has in hand and what it waits for are kept by name, and whoever waited is told, all in one transaction.

    What was not kept is told with the next input of this Session and with no other. The mark is written with it, so a Turn that
    ends again after a restart finds it. ``comes_back``: a wait that nothing would end is no matter for the next input, which may
    never come. It is returned as a line that makes one, and so is a slip nobody could read that may have had one (``sleeps``).
    """
    from storage import matters

    told = matters.hold(conn, session_id, turn_id, facts.get("matters", {}), now, authority=authority)
    wrong = _wait(conn, session_id, turn_id, facts.get("next", {}), now, authority)
    line = _in_vain(sleeps, wrong) if comes_back else None
    told = [*([UNREAD] if broken and not (line and sleeps) else []), *told,
            *(f'Your next "{name}" was not kept: {why}.' for name, why in wrong if not line or isinstance(why, matters.Heard))]
    if facts.get("next"):
        matters.circles(conn, session_id, now)
    _mark(conn, turn_id, {**({"told": told} if told else {}), **({IN_VAIN: line} if line else {})})
    _who(conn, session_id, turn_id, facts, now)
    return line


def _writes_before(conn: Connection, session_id: str, turn_id: str) -> bool:
    # Under the writer's lock, so only its newest: through all of a long Session this took 3 to 15 s (owner's data, 2026-12-29).
    return conn.execute(sql(  # The news stands on a text that was no slip. Before 3.2.15rc47 the mark stood on the text.
        f"SELECT 1 FROM (SELECT id, terminal_evidence_json facts FROM session_turns WHERE session_id = :sid ORDER BY created_at DESC LIMIT 100) "
        f"WHERE id <> :turn AND json_type(facts, '$.{TAKEN}') IS NOT NULL AND coalesce(json_extract(facts, '$.{TAKEN}.told[0]'), '') <> :news UNION ALL "
        "SELECT 1 FROM (SELECT metadata_json FROM messages WHERE session_id = :sid AND author = 'agent' AND context_seq IS NOT NULL ORDER BY context_seq DESC LIMIT 400) "
        f"WHERE json_extract(metadata_json, '$.{TAKEN}') IS NOT NULL AND coalesce(json_extract(metadata_json, '$.{TAKEN}.told[0]'), '') <> :news LIMIT 1"),
        {"sid": session_id, "turn": turn_id, "news": NEWS}).first() is not None


def _who(conn: Connection, session_id: str, turn_id: str, facts: Mapping[str, Any], now: datetime) -> None:
    """The one line others see of this Session (``vibe who``, its card), out of what it has in hand."""
    from core.services import who
    from storage import matters

    if "matters" in facts:
        line = "; ".join(f'{row["name"]}: {row["line"]}' for row in matters.in_hand(conn, session_id))
    elif "doing" in facts:
        line = facts["doing"]
    elif not _writes_before(conn, session_id, turn_id):
        line = ""  # What ``vibe who set`` said before its first slip is older than all it says now (Product, 2026-12-29).
    else:
        return
    line = "".join(c for c in line if c.isprintable()).strip()
    with suppress(ValueError), conn.begin_nested():  # A line nobody may see takes nothing else with it.
        who.set_line(conn, session_id, (line if len(line) <= who.LINE_LIMIT else line[:who.LINE_LIMIT - 1] + "…") or None, now)


#: Where the newest slip of a Session is kept: with its Turn, over a few that had none; before 3.2.15rc47 with its text.
_NEWEST = {
    ("session_turns", "terminal_evidence_json"):
        "SELECT id FROM (SELECT id, created_at, terminal_evidence_json FROM session_turns WHERE session_id = :sid ORDER BY created_at DESC, id DESC LIMIT 20) "
        f"WHERE json_type(terminal_evidence_json, '$.{TAKEN}') IS NOT NULL ORDER BY created_at DESC, id DESC LIMIT 1",
    ("messages", "metadata_json"):
        "SELECT id FROM messages WHERE session_id = :sid AND author = 'agent' AND context_seq IS NOT NULL ORDER BY context_seq DESC LIMIT 1",
}


def _newest(conn: Connection, session_id: str) -> tuple[Mapping[str, Any], tuple[str, str] | None]:
    for (table, facts), which in _NEWEST.items():
        slip = json.loads(conn.execute(sql(f"SELECT {facts} FROM {table} WHERE id = ({which})"), {"sid": session_id}).scalar() or "{}").get(TAKEN)
        if slip is not None:
            return slip, (table, facts)
    return {}, None


def untold(conn: Connection, session_id: str, message_id: str | None) -> list[str]:
    """Those lines, for the next input. Once a Turn has accepted one as a message they are its own, also when it is read again."""
    slip, _ = _newest(conn, session_id)
    return slip.get("told", []) if slip.get("told_with") == message_id else []


def told_with(conn: Connection, session_id: str, message_id: str) -> None:
    """In the transaction that accepts the input as this message."""
    slip, where = _newest(conn, session_id)
    if not (told := slip.get("told")) or slip.get("told_with"):
        return
    if told == [NEWS]:
        conn.execute(sql(f"UPDATE agent_sessions SET metadata_json = json_set(coalesce(metadata_json, '{{}}'), '$.slip_news', json('true')) WHERE {_NOT_HEARD}"),
                     {"sid": session_id})
    table, facts = where
    conn.execute(sql(f"UPDATE {table} SET {facts} = json_set({facts}, '$.{TAKEN}.told_with', :input) WHERE id = ({_NEWEST[where]})"),
                 {"input": message_id, "sid": session_id})
