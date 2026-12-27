"""Human text only, after parsing. Never walk argv, opaque payloads or command tails."""
from contextvars import ContextVar
import sys

from core.agent_core.ai.wire_json import utf8


notes: ContextVar[list[str] | None] = ContextVar("cli_text_notes", default=None)


def text(value: str | bytes, argument: str) -> str:
    if isinstance(value, bytes):
        value = value.decode("utf-8", "surrogateescape")
    if value.isascii():
        return value
    repaired = utf8(value).decode()
    if value == repaired:
        return value
    pending = notes.get()
    if pending is not None:
        note = (f"Some characters in {argument} were not valid text and were replaced with �. "
                "The shell often does this to a character right after $NAME; write ${NAME} or use stdin. "
                "Send it again if it matters.")
        if note not in pending:
            pending.append(note)
    return repaired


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
    finally:
        notes.reset(token)
        # JSON consumes its notes at serialization. Keep binary/child stdout untouched.
        stream = sys.stdout if sys.argv[1:2] in (["send"], ["topic"], ["who"]) else sys.stderr
        for note in pending:
            try:
                print(note, file=stream)
            except UnicodeEncodeError:
                print(note.encode("ascii", "backslashreplace").decode(), file=stream)
