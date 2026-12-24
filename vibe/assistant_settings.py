"""Start command grammar and short-lived evidence for a Settings-initiated trial."""

from __future__ import annotations

import json
import os
import secrets
import shlex
import threading
import time
from collections import OrderedDict
from contextlib import contextmanager
from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from modules.agents.acp.trial import TrialResult


def _windows_argv(command: str) -> list[str]:
    import ctypes
    from ctypes import wintypes

    split = ctypes.windll.shell32.CommandLineToArgvW
    split.argtypes = [wintypes.LPCWSTR, ctypes.POINTER(ctypes.c_int)]
    split.restype = ctypes.POINTER(wintypes.LPWSTR)
    free = ctypes.windll.kernel32.LocalFree
    free.argtypes = [wintypes.HLOCAL]
    free.restype = wintypes.HLOCAL
    count = ctypes.c_int()
    ptr = split(command, ctypes.byref(count))
    if not ptr:
        raise ValueError("invalid_command")
    try:
        return list(ptr[:count.value])
    finally:
        free(ctypes.cast(ptr, wintypes.HLOCAL))


def command_arguments(command: object) -> tuple[str, ...]:
    if not isinstance(command, str) or not command.strip() or len(command) > 8192 or any(
        c in command for c in "\r\n\x00"
    ):
        raise ValueError("invalid_command")
    try:
        args = _windows_argv(command.strip()) if os.name == "nt" else shlex.split(command)
    except ValueError:
        raise ValueError("invalid_command") from None
    if not args or not args[0].strip() or len(args) > 256:
        raise ValueError("invalid_command")
    return tuple(args)


@dataclass(frozen=True)
class VerifiedTrial:
    actor: tuple[str | None, ...]
    argv: tuple[str, ...]
    can_resume: bool
    models_json: str
    expires: float


class TrialReceipts:
    """Settings UI process only; a restart requires rechecking, not trusting client flags."""

    def __init__(self) -> None:
        self._rows: OrderedDict[str, VerifiedTrial] = OrderedDict()
        self._lock = threading.Lock()

    def issue(self, actor: tuple[str | None, ...], argv: tuple[str, ...], result: TrialResult, menu: list[dict]) -> str | None:
        if not result.can_converse or result.can_resume is None or result.offers_models is not bool(menu):
            return None
        models_json = json.dumps(menu, separators=(",", ":"))
        if len(models_json) > 65536 or len(menu) > 512:
            return None
        token = secrets.token_urlsafe(24)
        with self._lock:
            self._rows[token] = VerifiedTrial(actor, argv, result.can_resume, models_json, time.monotonic() + 900)
            if len(self._rows) > 128:
                self._rows.popitem(last=False)
        return token

    @contextmanager
    def claim(self, token: str, actor: tuple[str | None, ...], argv: tuple[str, ...]):
        # Remove before yielding so two concurrent saves cannot pass the same trial.
        with self._lock:
            row = self._rows.get(token)
            if row and row.expires > time.monotonic() and row.actor == actor and row.argv == argv:
                self._rows.pop(token)
            else:
                row = None
        try:
            yield row
        except ValueError as exc:
            # Restore only a definite caller-side refusal after rollback. Never
            # reissue authority after uncertain storage or runtime outcomes.
            with self._lock:
                if row and getattr(exc, "status", 500) < 500 and row.expires > time.monotonic() and len(self._rows) < 128:
                    self._rows[token] = row
            raise
