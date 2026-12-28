"""Human text only, after parsing. Never walk argv, opaque payloads or command tails."""
import codecs
from contextvars import ContextVar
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


def prepare(args) -> None:
    # Select authorship, not lookups: a damaged identifier must never resolve to a different object.
    fields = {"description", "title", "message", "role", "reason", "say", "anchor_text", "system_prompt",
              "prompt", "device_name"}
    if args.command == "who":
        fields.update(("line", "when"))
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
