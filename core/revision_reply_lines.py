"""The owner-reply lines of revise-latest PR 2, as data: one string table, three selectable sets.

A line is trusted system text. ``AgentInputMetadata.render`` (core/agent_input.py) builds it
from stored facts and puts it after the Harness source/hints and BEFORE ``[Now: ...]``; the
owner's words are never touched and the sender's text never reaches a slot except through
``first_line`` (set C), which is cut and neutralised here. One line per owner message that
carries a fact, in member order, ahead of the merged bodies. This module is pure: no I/O, no
clock, no imports; ``{T}`` arrives already formatted by ``format_harness_time`` (e.g.
``2026-12-22 23:10:41 UTC+08:00``).

Sets (``render(..., set=...)``):
    A  the "held" strings of lines-pr2.md (LN2).
    B  Product's strings (lines-pr2-product.md).
    C  B plus the first words of the held version after the id: ``{id} ("{first_line}")``. THE DEFAULT since 2026-12-27:
       a message named by its number always brings its first words (``first_words``).

Slots: ``{id}`` the message's number in its room, its stored id where it has none; ``{r}`` the verified held revision, already resolved through
``frozen_from`` (a revision a freeze created is never named; it renders as the version it
restores); ``{k}`` the newer revision (the Bot's own, from the split record); ``{T}``
admission time of the reply; ``{i}``/``{n}`` position and count of owner messages merged in
the input (all of them, also those without a line); ``{first_line}`` first line of the held
version's display (set C only; ignored by A and B). Optional ``split`` (bool, default True):
whether THIS reply split the message, so that revision k is shown right below it. Only ``tap``
and ``withdrawn`` read it, and only where a set has a tail (A both; B and C: tap).

The input is rendered just before the reply is accepted, and k's row is written at acceptance.
A Bot reads the line after that, so the tail needs no check that the row exists yet.

Cases, and where each applies (the caller picks the key from stored facts; ``render`` returns
``None`` where no line is owed, so a caller may call it for every owner message):
    current    the verified held revision is the message's newest, by a reply or a tap. None:
               what the user saw is what the Bot said last, so there is nothing to tell.
    split      typed reply; held r < the message's newest k, and this reply split the message.
    tap        a tap on a button of the held revision r, r < k, on a split or an older message.
               ``split`` False drops the tail.
    withdrawn  k is a withdrawal of the message (the Bot withdrew after the version held).
    unknown    NO verified held version came with the reply (none sent, unknown, foreign,
               malformed) on a message that WAS revised: None. Only an older version is told.
               Slot ``revised`` (bool) is required.
    stale_older  typed reply; verified held r < k, but this reply did not split the message:
               an older message, or one an earlier reply already split.

Rules:
    BATCH label: ``Reply`` when ``n`` is absent or 1, else ``Reply {i} of {n}``.
    ``include_time_info`` False (the user's time switch): ` sent {T}` is dropped from every
    line that has it, and ``T`` is then not needed. Nothing else is hidden by display switches.
    Never named in any line: the freeze's own revision, "read"/"saw", an offer to edit, the
    word freeze. The unquoted slots are ids and integers made by the system.
"""
import re
import unicodedata

SETS = ("A", "B", "C")
DEFAULT_SET = "C"
CASES = ("current", "split", "tap", "withdrawn", "unknown", "stale_older")

# Every template begins "[{label}{sent}: ..." so one label rule and one time rule cover all.
# ``{sent}`` is " sent {T}" or "". ``{quote}`` is "" (A, B) or ' ("...")' (C, after {id}).
_A = {
    "current": None,
    "split": "[{label}{sent}: the device held {id}@{r}. Its revision {k} is newer; it was shown after this message.]",
    "tap": "[{label}{sent}: a tap on a button of {id}@{r}, which the device held. Its revision {k} is newer{tail}.]",
    "withdrawn": "[{label}{sent}: the device held {id}@{r}. Your withdrawal of it, revision {k}, is newer{tail}. Revision {r} stays displayed.]",
    "unknown": None,
    "stale_older": "[{label}{sent}: the device held {id}@{r}. Its revision {k} is newer.]",
}
_B = {
    "current": None,
    "split": "[{label}{sent}: the sending device had revision {r} of your message {id}. Revision {k} is newer and is shown below the user's reply.]",
    "tap": "[{label}{sent}: a tap on a button of revision {r} of your message {id}. Revision {k} is newer{tail}.]",
    "withdrawn": "[{label}{sent}: the sending device had revision {r} of your message {id}. Your withdrawal of it (revision {k}) is newer; revision {r} stays displayed.]",
    "unknown": None,
    "stale_older": "[{label}{sent}: the sending device had revision {r} of your message {id}. Revision {k} is newer.]",
}
# C is B with the held version's first line quoted after the id.
_C = {case: text and text.replace("{id}", "{id}{quote}") for case, text in _B.items()}
TABLE = {"A": _A, "B": _B, "C": _C}

# Tails that depend on ``split`` (the case key does not carry it).
_TAIL = {
    "A": {True: "; it was shown after this message", False: ""},
    "B": {True: " and is shown below the user's reply", False: ""},
    "C": {True: " and is shown below the user's reply", False: ""},
}

_REQUIRED = {
    "current": ("id", "r"),
    "split": ("id", "r", "k"),
    "tap": ("id", "r", "k"),
    "withdrawn": ("id", "r", "k"),
    "unknown": ("id", "revised"),
    "stale_older": ("id", "r", "k"),
}
_NEEDS_TIME = {"split", "tap", "withdrawn", "stale_older"}


def batch_label(i=None, n=None):
    """``Reply`` for a single owner message, ``Reply {i} of {n}`` when n > 1."""
    if n is None or n <= 1:
        return "Reply"
    if not isinstance(i, int) or isinstance(i, bool) or not 1 <= i <= n:
        raise ValueError("batch label needs 1 <= i <= n")
    return f"Reply {i} of {n}"


def first_line_quote(text):
    """The first nonempty line of a display, cut and neutralised as ``answer_reference`` does it:
    control/format/line-separator characters removed, 80 characters at most (79 + the ellipsis),
    ``"`` -> ``'``, ``[`` -> ``(``, ``]`` -> ``)``, ``\\`` -> ``/``. Idempotent. '' if none."""
    for line in str(text or "").splitlines():
        cleaned = "".join(c for c in line if unicodedata.category(c) not in ("Cc", "Cf", "Zl", "Zp")).strip()
        if cleaned:
            if len(cleaned) > 80:
                cleaned = cleaned[:79].rstrip() + "\u2026"
            return cleaned.translate(str.maketrans({'"': "'", "[": "(", "]": ")", "\\": "/"}))
    return ""


def first_words(text):
    """What a message is known by beside its number: its first 15 characters, or up to 30 where the language has blanks,
    then cut at a word. No emoji or letter is cut in half. Owner, 2026-12-27."""
    line = first_line_quote(text)
    letters = _LETTERS.findall(line)
    if len(letters) <= 15:
        return line
    if not _WITHOUT_BLANKS.search("".join(letters[:15])):
        if len(letters) <= 30:
            return line
        head = "".join(letters[:31])
        return (head.rsplit(" ", 1)[0] if " " in head.strip() else "".join(letters[:30])).rstrip(" ,;:\u2026") + "\u2026"
    return "".join(letters[:15]).rstrip("\u2026") + "\u2026"


#: Chinese and Japanese, whose words no blank parts.
_WITHOUT_BLANKS = re.compile("[\u2e80-\u30ff\u3400-\u9fff\uf900-\ufaff\uff00-\uffef]")
#: One letter as a reader sees it: with its accents, skin tone, joined parts, or the two halves of a flag.
_MARK = r"[\u0300-\u036f\u1ab0-\u1aff\u20d0-\u20ff\ufe00-\ufe0f\u20e3\U0001f3fb-\U0001f3ff\U000e0020-\U000e007f]"
_LETTERS = re.compile(rf"(?:[\U0001f1e6-\U0001f1ff]{{2}}|[\s\S]){_MARK}*(?:\u200d[\s\S]{_MARK}*)*")


def _positive_int(slots, key):
    value = slots[key]
    if not isinstance(value, int) or isinstance(value, bool) or value < 1:
        raise ValueError(f"slot {key!r} must be a positive integer")
    return value


def render(case, slots, set="B", include_time_info=True):
    """The exact line for one owner message, or ``None`` when no line is owed."""
    if set not in TABLE:
        raise ValueError(f"unknown set {set!r}")
    if case not in CASES:
        raise ValueError(f"unknown case {case!r}")
    required = _REQUIRED[case] + (("T",) if case in _NEEDS_TIME and include_time_info else ())
    missing = [key for key in required if key not in slots]
    if missing:
        raise ValueError(f"case {case!r} needs slots {missing}")
    template = TABLE[set][case]
    if template is None:
        return None
    values = {"id": str(slots["id"]), "label": batch_label(slots.get("i"), slots.get("n"))}
    for key in ("r", "k"):
        if key in slots:
            values[key] = _positive_int(slots, key)
    values["sent"] = f" sent {slots['T']}" if case in _NEEDS_TIME and include_time_info else ""
    quote = first_words(slots.get("first_line")) if set == "C" else ""
    values["quote"] = f' ("{quote}")' if quote else ""
    values["tail"] = _TAIL[set][bool(slots.get("split", True))]
    return template.format(**values)
