"""What a command that never began was to say with ``vibe send``, and to whom.

It is read from its beginning, statement by statement, and only as a whole. In front of words may stand nothing but ``cd``, a comment, a
plain assignment and other words (a PowerShell can do work by ``[Type]::Method()`` too): behind any work they can be a claim about it, and "Deployed, it is live." was shown for a chain of
which nothing had run (2026-12-31). Everything else is not read at all, and its writer is asked for the words once more.
"""
from __future__ import annotations

import re
import shlex

#: What ``vibe send`` says to an Agent when nobody was there to take it in. By the time that is read the service is back.
NOBODY_THERE = "Not sent: Avibe was not there at that moment, it may have been restarting. Send it again."
#: A text as it stands, whatever the shell: in single quotes, or in double ones without a sign that a shell replaces.
_PLAIN = r"""'[^'\n]*'|"[^"$`\\\n]*\""""
_STATEMENT = re.compile(rf"""\s*(?:
      (?:vibe\ send\ (?P<to>[^\n|;&<>]*?)<<'(?P<end>\w+)'[ \t]*\r?\n(?P<words>.*?)\n(?P=end)(?=[ \t]*(?:\r?\n|$))
        | vibe\ send\ (?P<before>[^\n|;&<>()]*?)@'[ \t]*\r?\n(?P<behind>(?:(?!\r?\n'@).)*)\r?\n'@(?=[ \t]*(?:;|&&|\r?\n|$))
        | vibe\ send\ (?P<named>(?:--[\w-]+[ \t]+)*[^\s'"|;&<>()$`-][^\s'"|;&<>()$`]*)[ \t]+'(?P<argued>(?:[^']|'')*)'(?=[ \t]*(?:;|&&|\r?\n|$))
        | (?:@'[ \t]*\r?\n(?P<piped>(?:(?!\r?\n'@).)*)\r?\n'@
            | (?:(?:echo|Write-Output)[ \t]+)?(?:'(?P<single>(?:[^']|'')*)'|"(?P<double>[^"$`\\]*)"))
          [ \t]*\|[ \t]*vibe\ send\ (?P<heard>[^\n|;&<>]*)(?:\d?>(?:&\d|[ \t]*[^\s|;&<>]+)[ \t]*)*(?=[\r\n|;&]|$))
      (?:[ \t]*(?:;|&&|\r?\n|$))?
    | (?:\#[^\n]*
        | (?:cd|Set-Location)[ \t]+(?:{_PLAIN}|[^\s;&|<>'"()`$]+)
        | (?:export[ \t]+)?\w+=(?:{_PLAIN}|[^\s;&|<>'"()`$]*)
        | (?:(?:\$[\w:]+|\[[\w.]+\]::\w+)[ \t]*=[ \t]*)+(?:{_PLAIN}|\d+|\$\w+|\[[\w.]*Encoding\]::new\(\$?\w*\)|\[[\w.]+\]::\w+))
      [ \t]*(?:;|&&|\r?\n|$)
    )""", re.DOTALL | re.VERBOSE)
#: Told that Avibe may be restarting, a model waits first: 5 of 9 did (2026-12-31).
_WAIT = re.compile(r"(?:\s*sleep[ \t]+\d+(?:\.\d+)?[ \t]*(?:;|&&|\r?\n))?")
#: However it is written, by its path or over two lines. What looks like one and was not read above vetoes the whole command.
_SENDS = re.compile(r"vibe\S{0,12}[\s\\`^]{1,40}send\b")
#: With these nothing new is said here and now, or it does not stand in the command.
_NOT_NEW = ("--react", "--edit", "--withdraw", "--done", "--when", "--text-file")
_WITH_A_VALUE = ("--todo", "--file", "--subject", "--from")


def sends(command: str) -> bool:
    return bool(_SENDS.search(command))


def said_in(command: str, *, ran: bool = False) -> list[tuple[str | None, str]] | None:
    """Each address with the words for it, in their order. None: something in it is not read, so nothing of it is.
    ``ran``: it did begin, so a wait in front of it is over. Of one that never began the words can be about that: "Time is up"."""
    at, said = _WAIT.match(command).end() if ran else 0, []
    while (found := _STATEMENT.match(command, at)) and found.end() > at:
        at = found.end()
        arguments = next((found[each] for each in ("to", "before", "named", "heard") if found[each] is not None), None)
        if arguments is not None:
            words = found["words"] or found["behind"] or found["piped"] or found["double"] or (found["argued"] or found["single"] or "").replace("''", "'")
            said.append((_reader(arguments), words.replace("\r\n", "\n").removesuffix("\r")))
    return None if _SENDS.search(command, at) else said


def _reader(arguments: str) -> str | None:
    """The address that would have read something new now. None: a change, an emoji, or something for later."""
    try:
        given = iter(shlex.split(arguments))
    except ValueError:
        return None
    address = None
    for one in given:
        name, _, value = one.partition("=")
        if name in _NOT_NEW:
            return None
        if name in _WITH_A_VALUE:
            value or next(given, None)
        elif not one.startswith("-") and address is None:
            address = one
    return address
