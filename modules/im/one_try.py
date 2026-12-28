"""A word that may be said only once: a clear refusal may go on to its next form, silence ends it.

After a timeout the app may have taken the message, and every further form of it would be one more copy in the room.
"""
from __future__ import annotations

from contextvars import ContextVar
from dataclasses import dataclass, field
import functools
import inspect
from typing import Any

from .base import SendRejected


@dataclass
class OneTry:
    """What became of it."""

    #: Nothing more of it is sent: the app may have taken it, or a part of it is there already.
    silent: bool = False
    #: A part of it, or one form, is there.
    taken: bool = False
    #: The app has refused a form of it, in its own words.
    refused: str | None = None
    #: Files of it that did not get there, by name.
    lost_files: list[str] = field(default_factory=list)


#: Set while such a word is carried. Any other reply is sent as before.
ONE_TRY: ContextVar[OneTry | None] = ContextVar("one_try", default=None)


class NotConfirmed(RuntimeError):
    """Something of this word may be there already, so nothing more of it is sent."""


def refusal(exc: BaseException) -> str | None:
    """The reason of a definite refusal, None where the app may have taken it. Never a text with an address or a header in it."""
    response = getattr(exc, "response", None)
    status = getattr(exc, "status", None) or getattr(response, "status_code", None)
    if isinstance(exc, SendRejected):
        reason = str(exc)
    elif isinstance(status, int) and 400 <= status < 500:
        detail = response.get("error") if hasattr(response, "get") else None
        reason = detail or getattr(exc, "text", None) or getattr(exc, "message", None) or f"HTTP {status}"
    elif status == 200 and hasattr(response, "get") and response.get("error"):
        reason = response.get("error")  # Slack API rejection in a successful HTTP envelope.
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
                raise NotConfirmed("the app named no message")
            self._word.taken = True
            return sent

        return once
