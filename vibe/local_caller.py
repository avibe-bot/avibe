"""Whether a call over this computer's own loopback comes from an Agent.

A page and a program look alike there: neither has signed in. An Agent has a shell, so it could call what only its user may do. This
looks at the process at the other end of the connection. It is a fence and no lock: a program that the system itself was asked to
start carries none of these marks and is taken for a person, and so is whoever drives the user's own browser.
"""
from __future__ import annotations

import ctypes
import os
from pathlib import Path
import sys
from typing import NamedTuple

import psutil

from config import paths
from core.caller_context import AVIBE_SESSION_ID_ENV


class Caller(NamedTuple):
    """``agent``: how it was recognised as one, or None. ``session``: which one, where it says so. ``name``: what the program is called."""

    name: str
    agent: str | None = None
    session: str | None = None


class CallerGone(Exception):
    """Nobody is at the other end any more. A page waits for its answer."""


def local_caller(port: int, own_port: int) -> Caller:
    """``port``: the other end of a direct loopback connection to ``own_port``. Reads processes, so never on an event loop."""
    try:
        pid = _at_the_other_end(port, own_port)
        if pid is None:
            return Caller("another user's program")  # Our Agents run as we do.
        process = psutil.Process(pid)
        name, line = process.name(), [process, *process.parents()]
    except psutil.Error as exc:
        raise CallerGone from exc
    session = next(filter(None, map(_session, line)), None)
    roots = _roots()
    if any(each.pid in roots for each in line):
        return Caller(name, "started by Avibe", session)
    if session:
        return Caller(name, "carries a Session", session)
    if _leader_is_ours(pid, roots):
        return Caller(name, "in the shell of one")
    if _kept_with_ours(process, roots):
        return Caller(name, "kept with Avibe by the system")
    return Caller(name)


def _at_the_other_end(port: int, own_port: int) -> int | None:
    """None: it belongs to another user of this computer, as far as the system says so."""
    def is_it(each) -> bool:
        return bool(each.laddr and each.raddr) and (each.laddr.port, each.raddr.port) == (port, own_port)

    if sys.platform != "darwin":
        for each in psutil.net_connections(kind="tcp"):
            if is_it(each):
                return each.pid
        raise CallerGone
    own = os.getuid()  # macOS shows connections only process by process, and only our own user's.
    for process in psutil.process_iter(["uids"]):
        try:
            if process.info["uids"] and process.info["uids"].real == own and any(map(is_it, process.net_connections(kind="tcp"))):
                return process.pid
        except psutil.Error:
            continue
    raise CallerGone


def _roots() -> set[int]:
    """Whatever Avibe starts descends from one of these: the service with its Agents, and the pages with their terminal."""
    found = {os.getpid()}
    try:
        found.add(int(paths.get_runtime_pid_path().read_text(encoding="utf-8").strip()))
    except (OSError, ValueError):
        pass
    return found


def _session(process: psutil.Process) -> str | None:
    try:
        return process.environ().get(AVIBE_SESSION_ID_ENV) or None
    except (psutil.Error, OSError, ValueError):
        return None  # macOS does not show it for its own programs.


def _leader_is_ours(pid: int, roots: set[int]) -> bool:
    """A program that was cut loose from its parents still belongs to the terminal session of the shell that started it."""
    if os.name != "posix":
        return False
    try:
        leader = psutil.Process(os.getsid(pid))
        return any(each.pid in roots for each in [leader, *leader.parents()])
    except (psutil.Error, OSError):
        return False


def _kept_with_ours(process: psutil.Process, roots: set[int]) -> bool:
    """No parent, no mark and no terminal session left. The system still knows with whom such a program belongs."""
    if sys.platform == "darwin":
        responsible = _responsible(process.pid)
        if responsible is None or responsible not in {_responsible(root) for root in roots}:
            return False
        return not _is_our_window(process, responsible)
    if sys.platform == "linux":
        unit = _unit(process.pid)
        return unit is not None and unit in {_unit(root) for root in roots}
    return False


def _responsible(pid: int) -> int | None:
    """Whom macOS holds responsible for a process, as when it asks for a permission."""
    try:
        ask = ctypes.CDLL(None).responsibility_get_pid_responsible_for_pid
    except (AttributeError, OSError):
        return None
    ask.argtypes, ask.restype = [ctypes.c_int], ctypes.c_int
    found = ask(pid)
    return found if found > 0 else None


_WEBKIT = tuple(root + "/System/Library/Frameworks/WebKit.framework/" for root in ("", "/System/Volumes/Preboot/Cryptexes/OS"))


def _is_our_window(process: psutil.Process, responsible: int) -> bool:
    """Our own App, whose window the user sits at: it asks for the page itself, and through the system's web program on its behalf."""
    try:
        if ".app/Contents/MacOS/" not in psutil.Process(responsible).exe():
            return False
        return process.pid == responsible or process.name() == "com.apple.WebKit.Networking" and process.exe().startswith(_WEBKIT)
    except (psutil.Error, OSError):
        return False


def _unit(pid: int) -> str | None:
    """The systemd service a process belongs to. Not a scope: a browser opened from the same terminal shares that one with us."""
    try:
        lines = Path(f"/proc/{pid}/cgroup").read_text(encoding="utf-8").splitlines()
    except OSError:
        return None
    path = next((line.split(":", 2)[2] for line in lines if line.startswith("0::")), "")
    last = path.rstrip("/").rpartition("/")[2]
    return path if last.endswith(".service") and not last.startswith("user@") else None
