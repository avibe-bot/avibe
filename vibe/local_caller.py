"""Whether a call over this computer's own loopback comes from an Agent.

A page and a program look alike there: neither has signed in. An Agent has a shell, so it could call what only its user may do. This
looks at the process at the other end of the connection. It is a fence and no lock: a program that the system itself was asked to
start carries none of these marks and is taken for a person, and so is whoever drives the user's own browser.
"""
from __future__ import annotations

import ctypes
from functools import partial
import os
from pathlib import Path
import sys
import threading
from typing import NamedTuple

import psutil

from config import paths
from core.caller_context import AVIBE_SESSION_ID_ENV
from core.daemon_pool import DaemonPool


class Caller(NamedTuple):
    """``agent``: how it was recognised as one, or None. ``session``: which one, where it says so. ``name``: what the program is called."""

    name: str
    agent: str | None = None
    session: str | None = None


#: Our own user's program, and it does not let us look. Not the same as seen to be an Agent's.
HIDES = "hides from us"
#: The system shows the connection, but not whose it is. Our Agents run as we do.
ANOTHER_USER = "another user's program"


class CallerGone(Exception):
    """Nobody is at the other end any more. A page waits for its answer."""


def local_caller(client: tuple, server: tuple, *, require_identity: bool = False) -> Caller:
    """The two ends (address, port) of a direct loopback connection, ``server`` ours. Reads processes, so never on an event loop."""
    try:
        pid = _at_the_other_end(client, server)
        if pid is None:
            if require_identity:
                raise CallerGone
            if _hides(client, server):
                return Caller("a program that hides", HIDES)
            return Caller(ANOTHER_USER)
    except psutil.Error as exc:
        raise CallerGone from exc
    return caller_for_pid(pid)


class Crowded(Exception):
    """Too many ask at once. Nobody was looked at, so this says nothing of who it is."""


class Looks:
    """``local_caller`` for requests: few at a time, and given up after ``seconds``, which raises TimeoutError.

    Waiting for a place is no look, or a crowd would hide everybody in it. A look that is given up keeps its place until it has really
    ended. Once all of them hang, nobody can be looked at, and that is said at once.
    """

    def __init__(self, *, places: int = 2, seconds: float = 2.0, line: float = 10.0) -> None:
        self.seconds, self.line, self._places = seconds, line, places
        self._free = threading.BoundedSemaphore(places)
        self._pool = DaemonPool(places, thread_name_prefix="local-caller")
        self._overdue: set = set()

    def at(self, client: tuple, server: tuple) -> Caller:
        if self._all_hang():
            raise TimeoutError
        if not self._free.acquire(timeout=self.line):
            raise TimeoutError if self._all_hang() else Crowded
        try:
            look = self._pool.submit(partial(local_caller, client, server))
        except BaseException:
            self._free.release()
            raise
        look.add_done_callback(lambda _: self._free.release())
        try:
            return look.result(self.seconds)
        finally:
            if not look.done():
                self._overdue.add(look)
                look.add_done_callback(self._overdue.discard)

    def _all_hang(self) -> bool:
        return len(self._overdue) >= self._places


#: Shared by everything in this process that asks for a request.
looks = Looks()


def caller_for_pid(pid: int) -> Caller:
    """Classify a kernel-resolved peer through the same process ancestry policy."""
    if not isinstance(pid, int) or pid <= 0:
        raise CallerGone
    try:
        process = psutil.Process(pid)
        name, line = process.name(), [process, *process.parents()]
    except psutil.Error as exc:
        raise CallerGone from exc
    session = next(filter(None, map(_session, line)), None)
    roots = _roots()
    if any(each.pid in roots for each in line):
        return Caller(name, "started by Avibe", session)
    if _is_connector(line):
        return Caller(name, "Avibe's connector", session)
    if session:
        return Caller(name, "carries a Session", session)
    if _leader_is_ours(pid, roots):
        return Caller(name, "in the shell of one")
    if _kept_with_ours(process, roots):
        return Caller(name, "kept with Avibe by the system")
    return Caller(name)


def _is_connector(line: list[psutil.Process]) -> bool:
    """Whether one of these is the connector of remote access. Avibe starts it, and it outlives a restart of Avibe.

    After that restart it has no parent among the roots and carries no mark, and it is no person: what comes through it comes from
    elsewhere. The listener knows it already (``vibe/local_origin.py``), and this asks what that asks, from the same records: the
    number with the start written beside it in the record; and the program file, Avibe's own copy, the one the record names or the
    one the settings name. A number whose recorded start is another program's by now is none. What the record says comes first: it
    costs no look at a file or at the settings.
    """
    from vibe import local_origin

    local_origin._prepare()
    unread: list = []
    hints, _ = local_origin._generation(unread, settings=False)
    for process in line:
        starts, _ = hints.get(process.pid, ((), None))
        try:
            if any(abs(process.create_time() - started) <= local_origin._START_SLACK for started in starts):
                return True
        except (psutil.Error, OSError, ValueError):
            continue
    programs = local_origin._Binaries(local_origin._generation(unread)[1], unread.append)
    for process in line:
        try:
            if programs.matches(os.path.normcase(process.exe())):
                return True
        except (psutil.Error, OSError, ValueError):
            continue  # It does not let us look: what cannot be seen is not taken for the connector.
    return False


def agent_at_terminal() -> bool:
    """Whether this very program, run at a terminal, descends from an Agent, or from the terminal of the pages, which opens from afar too.

    Raises CallerGone when the terminal session leader (on Windows: the direct parent) is gone or cannot be read.
    Beyond the program's own ancestry a mark comes from: on macOS the responsible process (Avibe's App, or the recorded
    process itself; a shared terminal is not evidence; unverified for login autostart); on Linux a recorded process that
    systemd itself started in a service unit (Avibe's own launchers do not today); on Windows nothing.
    """
    return _terminal_descent(pages_are_local=False)


def _end(address) -> tuple[str, int]:
    return address[0].removeprefix("::ffff:"), address[1]


def _at_the_other_end(client: tuple, server: tuple) -> int | None:
    """None: the system shows the connection, but not whose it is. Only an open one counts: of one that was hung up it names nobody either."""
    ends = _end(client), _end(server)  # Whole addresses: the same port can be in use once more on ::1 or 127.0.0.2.

    def is_it(each) -> bool:
        return bool(each.laddr and each.raddr) and each.status == psutil.CONN_ESTABLISHED and (_end(each.laddr), _end(each.raddr)) == ends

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


def _hides(client: tuple, server: tuple) -> bool:
    """Linux: a program of our own user that does not let us look. So does sshd, and through it the user himself comes with ``ssh -L``."""
    if sys.platform != "linux":
        return False
    ports, ours = (f":{client[1]:04X}", f":{server[1]:04X}"), False
    for table in ("/proc/net/tcp", "/proc/net/tcp6"):
        try:
            rows = [line.split() for line in Path(table).read_text(encoding="utf-8").splitlines()[1:]]
        except OSError:
            continue
        ours = ours or any(row[1].endswith(ports[0]) and row[2].endswith(ports[1]) and int(row[7]) == os.getuid() for row in rows)
    return ours and not any(map(_is_his_ssh, psutil.process_iter()))


def _is_his_ssh(process: psutil.Process) -> bool:
    """Logged in from elsewhere: his own sshd, which root's has started."""
    if os.name != "posix":
        return False  # Windows has neither these numbers nor the two marks that would refuse him.
    try:
        parent = process.parent()
        return (process.name().startswith("sshd") and process.uids().real == os.getuid()
                and parent is not None and parent.name().startswith("sshd") and parent.uids().real == 0)
    except psutil.Error:
        return False


def an_agent_runs_this() -> bool:
    """Whether this very program descends from an Agent, also in a terminal that one opened for itself, with its marks taken off.

    The terminal of the pages is a person's: what comes first on the way up decides, the pages or the service with its Agents.
    What cannot be read is no Agent, nor is a number that a former service had: after a restart of the computer it may be his shell's.
    """
    try:
        return _terminal_descent(pages_are_local=True)
    except CallerGone:
        return False


def _pages_pane(value: str) -> bool:
    if not value:
        return False
    from core.terminal_service import _tmux_socket_name

    return Path(value.rsplit(',', 2)[0]).name == _tmux_socket_name()


def _pages_terminal(process: psutil.Process) -> bool:
    """The pane's shell and server can both outlive the pages that opened it."""
    try:
        if _pages_pane(process.environ().get('TMUX', '')):
            return True
    except (psutil.Error, OSError, ValueError):
        pass  # A parent need not publish its environment.
    try:
        if (os.name != 'posix' or process.name().partition(':')[0] != 'tmux'
                or process.uids().real != os.getuid()):
            return False
    except (psutil.Error, OSError):
        return False
    from core.terminal_service import _tmux_socket_name

    name = _tmux_socket_name()
    try:
        argv = process.cmdline()
        if '-L' + name in argv or ('-L', name) in zip(argv, argv[1:]):
            return True
    except (psutil.Error, OSError, ValueError):
        pass
    # Some builds replace their original argument list with a title.
    try:
        return any(c.laddr and Path(c.laddr).name == name for c in process.net_connections(kind='unix'))
    except (psutil.Error, OSError, ValueError, NotImplementedError):
        return False


def _terminal_descent(*, pages_are_local: bool) -> bool:
    """Walk from the command outwards. An unknown live identity raises CallerGone.

    Environment visibility is optional: a parent such as a login shell may belong to a different OS account.
    """
    from vibe.runtime import recorded_pid_matches

    if not pages_are_local and _pages_pane(os.environ.get('TMUX', '')):
        return True

    service, pages = paths.get_runtime_pid_path(), paths.get_runtime_ui_pid_path()
    numbers = {path: _pid(path, require_readable=not pages_are_local) for path in (service, pages)}

    def recorded(path: Path, pid: int) -> bool:
        if pages_are_local:
            return recorded_pid_matches(path, pid)
        return recorded_pid_matches(path, pid, require_readable=True)

    def marked(line: list[psutil.Process]) -> bool | None:
        for each in line:
            for path in (pages, service):
                if each.pid == numbers[path] and recorded(path, each.pid):
                    return path == service or not pages_are_local
            if _session(each) or (not pages_are_local and _pages_terminal(each)):
                return True
        return None

    try:
        process = psutil.Process()
        if not pages_are_local and _session(process):
            return True
        line = process.parents()
        answer = marked(line)
        if answer is not None:
            return answer
        if not pages_are_local:
            if _kept_at_terminal(process.pid, numbers):
                return True
            # On Windows psutil checks the recorded parent PID against the child's start,
            # so an empty line with a known parent number also covers a reused number.
            if sys.platform == 'win32' and not line and process.ppid() > 0:
                raise CallerGone
        if os.name == 'posix':
            # A terminal's session can outlive the direct parent.
            sid = os.getsid(0)
            if sid != os.getpid() and all(p.pid != sid for p in line):
                leader = psutil.Process(sid)
                if marked([leader, *leader.parents()]):
                    return True
                if not pages_are_local and leader.status() == psutil.STATUS_ZOMBIE:
                    raise CallerGone
        return False
    except (psutil.Error, OSError) as exc:
        raise CallerGone from exc


def _kept_at_terminal(pid: int, numbers: dict[Path, int | None]) -> bool:
    """A keeper specific to Avibe, not just the same terminal, editor or SSH login. Never count the CLI itself as a root."""
    from vibe.runtime import recorded_pid_matches

    keeper = _responsible(pid) if sys.platform == 'darwin' else None
    unit = _unit(pid) if sys.platform == 'linux' else None
    if keeper is None and unit is None:
        return False
    for path, root in numbers.items():
        if not root:
            continue
        try:
            if keeper is not None:
                if _responsible(root) != keeper:
                    continue
                if keeper != root and not psutil.Process(keeper).exe().endswith('.app/Contents/MacOS/avibe-desktop'):
                    continue
            else:
                if _unit(root) != unit:
                    continue
                service = psutil.Process(root)
                manager = service.parent()
                # An orphan adopted by systemd can have the same parent. Only the process
                # the manager actually started has its own number in SYSTEMD_EXEC_PID.
                if not manager or manager.name() != 'systemd' or service.environ().get('SYSTEMD_EXEC_PID') != str(root):
                    continue
            # Only a keeper specific to Avibe warrants a look under the record lock.
            if recorded_pid_matches(path, root):
                return True
        except (psutil.Error, OSError, ValueError, OverflowError):
            continue  # A busy record or a root that went away tells us nothing about this login.
    return False


def _pid(path: Path, *, require_readable: bool = False) -> int | None:
    from config.atomic_io import read_snapshot

    try:
        pid = int(read_snapshot(path, encoding='utf-8').strip())
        if require_readable and pid <= 0:
            raise ValueError('Invalid process number')
        return pid
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as exc:
        if require_readable:
            raise CallerGone from exc
        return None


def _roots() -> set[int]:
    """Whatever Avibe starts descends from one of these: the service with its Agents, and the pages with their terminal.

    A number that is somebody else's by now is none of them: else he would be taken for an Agent at his own computer."""
    from vibe.runtime import recorded_pid_reused

    numbers = {path: _pid(path) for path in (paths.get_runtime_pid_path(), paths.get_runtime_ui_pid_path())}
    return {os.getpid(), *(pid for path, pid in numbers.items() if pid and not recorded_pid_reused(path, pid))}


def _session(process: psutil.Process) -> str | None:
    try:
        session = process.environ().get(AVIBE_SESSION_ID_ENV) or None
    except (psutil.Error, OSError, ValueError):
        return None  # macOS does not show it for its own programs.
    return None if session and _opened_for_the_user(process) else session


def _opened_for_the_user(process: psutil.Process) -> bool:
    """Our App, which an Agent had macOS open: at its window sits the user. It drops the mark at once, yet the system goes on showing it."""
    try:
        return (sys.platform == "darwin" and process.exe().endswith(".app/Contents/MacOS/avibe-desktop")
                and _responsible(process.pid) == process.pid)
    except (psutil.Error, OSError):
        return False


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
    if _is_his_ssh(process):
        return False  # He logged in, started Avibe there and opened its page through the same login.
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
    except (OSError, ValueError):
        return None
    path = next((line.split(":", 2)[2] for line in lines if line.startswith("0::")), "")
    last = path.rstrip("/").rpartition("/")[2]
    return path if last.endswith(".service") and not last.startswith("user@") else None
