"""A word that may be said only once: a clear refusal may go on to its next form, silence ends it.

After a timeout the app may have taken the message, and every further form of it would be one more copy in the room.
"""
from __future__ import annotations

from collections.abc import Awaitable, Callable
from contextvars import ContextVar
from dataclasses import dataclass, field
import errno
import functools
import inspect
import os
from typing import Any

from core.folder_health import FolderTimeout

from .base import SendRejected


#: What became of a file, where it is no reason of the app: it may be there, or it was not sent any more.
NOT_CONFIRMED, NOT_SENT = object(), object()


@dataclass(eq=False)
class LostFile:
    name: str
    why: Any = NOT_SENT


@dataclass
class OneTry:
    """What became of it."""

    #: Nothing more of it is sent: the app may have taken it, or a part of it is there already.
    silent: bool = False
    #: What is there of it, a part or one form, by the app's own ids.
    sent: list[str] = field(default_factory=list)
    #: The app has refused a form of it, in its own words.
    refused: str | None = None
    #: Whether somebody hears what became of it. Else a file's name stays in the words: nobody would know of one that is lost.
    heard: bool = True
    #: Files of it that did not get there.
    lost_files: list[LostFile] = field(default_factory=list)
    #: Asked before every part: raises where it may not go there any more.
    may_go: Callable[[], Awaitable[None]] | None = None
    #: What that said. Nothing more of it is sent then either.
    stopped: Exception | None = None

    @property
    def over(self) -> bool:
        return self.silent or self.stopped is not None

    def files_lost(self) -> dict[str, list[str]]:
        """By what is so for them. Only an app's own refusal has a reason."""
        said = {"lost_files": [f"{f.name} ({f.why})" for f in self.lost_files if isinstance(f.why, str)],
                "unconfirmed": [f.name for f in self.lost_files if f.why is NOT_CONFIRMED],
                "unsent": [f.name for f in self.lost_files if f.why is NOT_SENT]}
        return {kind: names for kind, names in said.items() if names}


#: Set while such a word is carried. Any other reply is sent as before.
ONE_TRY: ContextVar[OneTry | None] = ContextVar("one_try", default=None)


class NotConfirmed(RuntimeError):
    """Something of this word may be there already, so nothing more of it is sent."""


class NoId(NotConfirmed):
    """The app has taken it without an error, and only named no message."""


#: A file is read whole before any app hears of it. The first one: larger than the app takes (``attachment_io``).
_NEVER_LEFT = (errno.EFBIG, errno.ENOENT, errno.EACCES, errno.EPERM, errno.EISDIR)
#: Slack: "some aspect of the operation succeeded" is possible behind either.
_SLACK_DOES_NOT_KNOW = ("internal_error", "fatal_error")


def refusal(exc: BaseException) -> str | None:
    """The reason of a definite refusal, None where the app may have taken it. Never a text with an address or a header in it."""
    response = getattr(exc, "response", None)
    status = getattr(exc, "status", None) or getattr(response, "status_code", None)
    if isinstance(exc, SendRejected):
        reason = getattr(exc, "reason", None) or str(exc)
    elif isinstance(status, int) and 400 <= status < 500:
        detail = response.get("error") if hasattr(response, "get") else None
        reason = detail or getattr(exc, "text", None) or getattr(exc, "message", None) or f"HTTP {status}"
    elif status == 200 and hasattr(response, "get") and response.get("error") not in (None, "", *_SLACK_DOES_NOT_KNOW):
        reason = response.get("error")  # Slack API rejection in a successful HTTP envelope.
    elif isinstance(exc, FolderTimeout):
        reason = "its folder does not answer"
    elif isinstance(exc, OSError) and exc.errno in _NEVER_LEFT:
        reason = os.strerror(exc.errno)
    else:
        return None
    return str(reason)[:300]


def may_try_again(exc: BaseException) -> bool:
    """For an adapter that has a second form of its own."""
    return ONE_TRY.get() is None or refusal(exc) is not None


class Once:
    """An adapter for the time of one such word."""

    def __init__(self, client: Any, word: OneTry) -> None:
        self._client, self._word = client, word

    def __getattr__(self, name: str) -> Any:
        value = getattr(self._client, name)
        if not name.startswith(("send_", "upload_")) or not inspect.iscoroutinefunction(value):
            return value

        @functools.wraps(value)
        async def once(*args: Any, **kwargs: Any) -> Any:
            if self._word.silent:
                raise NotConfirmed("an earlier part of this message was not confirmed")
            if self._word.may_go:
                try:
                    await self._word.may_go()
                except Exception as exc:
                    self._word.stopped = exc
                    raise
            try:
                sent = await value(*args, **kwargs)
            except NotImplementedError:
                raise
            except Exception as exc:
                reason = refusal(exc)
                self._word.silent, self._word.refused = reason is None, reason or self._word.refused
                raise
            if not sent:  # Without an id it has said nothing.
                self._word.silent = True
                raise NoId("the app named no message")
            self._word.sent.append(str(sent))
            return sent

        return once


def beside(client: Any) -> Any:
    """The adapter for a line about such a word. It goes only where the word may go, but what became of the line is not the word's."""
    return Once(client._client, OneTry(may_go=client._word.may_go)) if isinstance(client, Once) else client
