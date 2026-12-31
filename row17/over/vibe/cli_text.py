"""Human text only, after parsing. Never walk argv, opaque payloads or command tails."""
import codecs
from contextvars import ContextVar
import os
import re
import sys

from core.agent_core.ai.wire_json import utf8

SURROGATE = re.compile("[\ud800-\udfff]")
notes: ContextVar[list[str] | None] = ContextVar("cli_text_notes", default=None)


def _notice(argument: str) -> str:
    return (f"Some characters in {argument} were not valid text; � stands in their place. "
            "The shell often does this when text follows $NAME directly, and then the value is missing too: "
            "write ${NAME}. What you sent or made stands as it arrived: correct that one.")


def file_text(data: str | bytes, argument: str | None = None) -> str:
    if isinstance(data, str) and not SURROGATE.search(data):
        return data
    raw = data if isinstance(data, bytes) else data.encode("utf-8", "surrogateescape")
    # A non-final decode sets aside a truncated UTF-8 tail. Elsewhere allow only 1–3 orphan continuations.
    prefix, end = codecs.utf_8_decode(raw, "surrogateescape", False)
    if "\0" in prefix or re.search("[\udcc0-\udcff]|[\udc80-\udcbf]{4}", prefix):
        return raw.decode()  # Preserve the caller's strict UTF-8 error.
    value = prefix + raw[end:].decode("utf-8", "surrogateescape")
    return text(value, argument) if argument else value  # Structured input waits for field validation.


def text(value: str, argument: str) -> str:
    if not SURROGATE.search(value):
        return value
    pending = notes.get()
    note = _notice(argument)
    if pending is not None and note not in pending:
        pending.append(note)
    return utf8(value).decode()


def lost_on_the_way(data: str | bytes) -> str | None:
    """Why a text on standard input cannot be taken: Windows PowerShell 5.1 pipes ASCII to a program, and a Chinese answer comes as
    "?????" (Codex and OpenCode on a real Windows, 2026-12-31)."""
    if os.name != "nt" or not isinstance(data, bytes) or not data.isascii() or b"?" not in data:
        return None
    if b"???" not in data and 5 * data.count(b"?") < 2 * len(b"".join(data.split())):
        return None
    return ("PowerShell turned your words into question marks on the way. Send them again with "
            "`$OutputEncoding = [Text.UTF8Encoding]::new();` in front, in the same command. "
            "If you did write question marks, give the text in a file.")


#: What ends a text on standard input in every example an Agent reads.
_END = "MSG_END"
#: The word with a piece of a command or of a program behind it, however long: ``MSG_END' 2>/dev/null``, ``MSG_END'.replace(``.
#: "MSG_END's place" and "(we use\nMSG_END) must stand alone" are sentences: a letter behind the quote, a word behind the bracket.
_BROKEN = re.compile(_END + r"""(?:\s*(?:['"`](?!\w)|[|;&\\]|\d?[<>])|\s*[)\]}](?!\s*[^\W\d])|\.\w+\()""")


def closed(value: str) -> tuple[str, str | None]:
    """A text given with ``<<'MSG_END'``, or why it cannot be taken.

    A model can write that word with something behind it (GPT-6.3 Astra did in 6 of 57 commands on 2026-12-28). The shell then
    reads on to the end, and bash on macOS says nothing of it: the word stands in the message, and so does every command behind
    it, with what that one was to tell somebody else. Where the word also stands alone, the text ends with another one. A longer
    line is a sentence about the word, unless a piece of a command stands in it or behind it.
    """
    lines = [line.rstrip("\r") for line in value.split("\n")]
    last = max((i for i, line in enumerate(lines) if "<<" in line or _BROKEN.match(line.lstrip())), default=-1)
    at = next((i for i, line in enumerate(lines) if line.lstrip().startswith(_END) and (len(line.strip()) <= len(_END) + 12 or i <= last)), None)
    if at is None or _END in lines:
        return value, None
    line = lines[at].strip()[:40]
    if "<<" in lines[at] or "".join(lines[at + 1:]).strip():
        return "", (f'the text goes on behind the line "{line}". {_END} ends it only alone on its line, '
                    "and what came after would have been sent with it.")
    if (pending := notes.get()) is not None:
        pending.append(f'Left out the last line "{line}": {_END} ends the text only alone on its line.')
    return "\n".join(value.split("\n")[:at]) + "\n", None


def prepare(args) -> None:
    # Select authorship, not lookups: a damaged identifier must never resolve to a different object.
    fields = {"description", "title", "message", "role", "reason", "say", "anchor_text", "system_prompt",
              "prompt", "device_name"}
    if args.command == "who":
        fields.update(("line", "when", "label", "unlabel"))
    if args.command in {"task", "watch", "bot"}:
        fields.add("name")
    if args.command in {"agent", "project"} and getattr(args, args.command + "_command", None) == "create":
        args.name = text(args.name, "name")
    if getattr(args, "new_name", None):
        args.new_name = text(args.new_name, "--name")
    for key, value in vars(args).items():
        if key not in fields:
            continue
        if isinstance(value, list):  # topic title ADDRESS WORD ...
            setattr(args, key, [text(word, key) for word in value])
        elif isinstance(value, str):
            setattr(args, key, text(value, key if key == "line" else "--" + key.replace("_", "-")))


def run(main):
    pending: list[str] = []
    token = notes.set(pending)
    try:
        return main()
    except SystemExit as exit:
        # JSON consumes its notes at serialization. Keep failed and binary/child stdout untouched.
        stream = sys.stdout if sys.argv[1:2] in (["send"], ["topic"], ["who"]) else sys.stderr
        if not exit.code:
            for note in pending:
                try:
                    print(note, file=stream)
                except UnicodeEncodeError:
                    print(note.encode("ascii", "backslashreplace").decode(), file=stream)
        raise
    finally:
        notes.reset(token)
