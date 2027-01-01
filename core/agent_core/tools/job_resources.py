"""Resource samples for the session-leading pipe wrapper. No subprocesses or site imports.

Only a live member contributes to the lower bound used to stop a group. An
incomplete sample is never evidence that the last background member has left.
"""

from __future__ import annotations

import os
import sys
import time
from typing import NamedTuple


class Usage(NamedTuple):
    processes: int
    memory: int
    complete: bool


def _read(path: str) -> bytes:
    with open(path, 'rb', buffering=0) as stream:
        return stream.read(16384)


def _linux_memory() -> tuple[int, str | None]:
    total = os.sysconf('SC_PHYS_PAGES') * os.sysconf('SC_PAGE_SIZE')
    current = None
    # Like resource_governance, but take the tightest ancestor, even in a
    # private cgroup namespace. Never follow a relative path outside the mount.
    root = '/sys/fs/cgroup'
    for line in _read('/proc/self/cgroup').splitlines():
        if not line.startswith(b'0::/'):
            continue
        path = root
        for part in [b'', *line[4:].split(b'/')]:
            if part in (b'.', b'..'):
                break
            if part:
                path = os.path.join(path, os.fsdecode(part))
            try:
                value = _read(path + '/memory.max').strip()
            except FileNotFoundError:
                continue
            if value.isdigit() and 0 < int(value) <= total:
                total = int(value)
                current = path + '/memory.current'
        if current is None and path != root:
            current = path + '/memory.current'
    return total, current


def _growth_hint(current: str | None) -> tuple[str, int] | None:
    # Only compare changes from the same counter. Neither cgroup usage nor
    # falling host availability attributes any pages to this command.
    if current:
        try:
            return current, int(_read(current))
        except (OSError, ValueError):
            pass
    try:
        for line in _read('/proc/meminfo').splitlines():
            if line.startswith(b'MemAvailable:'):
                return 'available', -int(line.split()[1]) * 1024
    except (OSError, ValueError, IndexError):
        pass
    return None


def _linux_identity(pid: int, group: int) -> bytes | None:
    # /proc/PID/stat fields 3, 5, 6 and 22; comm can contain ')' and newlines.
    fields = _read(f'/proc/{pid}/stat').rsplit(b') ', 1)[1].split()
    if fields[0] in (b'Z', b'X') or int(fields[2]) != group or int(fields[3]) != group:
        return None
    return fields[19]


def _kilobytes(data: bytes, keys: tuple[bytes, ...]) -> int:
    return sum(int(line.split()[1]) for line in data.splitlines() if line.startswith(keys)) * 1024


def _confirmed(reader, group, members, *, largest_only=False) -> Usage:
    # All candidate lifetimes must overlap: take every initial identity before
    # re-reading any of them. Do not add a departing worker to its replacement.
    count = memory = 0
    for pid, birth, share in members:
        try:
            if reader.identity(pid, group) == birth:
                count += 1
                memory = max(memory, share) if largest_only else memory + share
        except (OSError, ValueError, IndexError):
            continue
    return Usage(count, memory, False)


class _Linux:
    identity = staticmethod(_linux_identity)

    def __init__(self) -> None:
        self._last_pid = 0
        self._refresh = 0.0
        self._current: str | None = None
        self._mark: tuple[str, int] | None = None
        self._last_walk = self._walk_duration = 0.0
        self._headroom = 0
        self._members: set[int] = set()

    def session_pids(self):
        return (int(name) for name in os.listdir('/proc') if name.isdecimal())

    def session_member(self, pid: int, session: int) -> tuple[bytes, str] | None:
        # A command may use job control: include a different pgrp in this
        # session for reporting only. Never widen the group used for Stop.
        record = _read(f'/proc/{pid}/stat')
        comm, rest = record.rsplit(b') ', 1)
        fields = rest.split()
        if fields[0] in (b'Z', b'X') or int(fields[3]) != session:
            return None
        return fields[19], comm.split(b'(', 1)[1].decode(errors='replace')

    def _candidates(self) -> tuple[set[int], bool]:
        # Avoid a host-wide sweep for each quiet group, even next to a build.
        # nr_last_pid is a hint only: a namespace wrap, churn or a periodic
        # refresh takes the full path. A hint can never declare a group empty.
        try:
            last = int(_read('/proc/loadavg').split()[-1])
        except (OSError, ValueError, IndexError):
            last = 0
        previous, self._last_pid = self._last_pid, last
        now = time.monotonic()
        if previous and self._members and now < self._refresh and 0 <= last - previous <= 32:
            return self._members.union(range(previous + 1, last + 1)), False
        self._refresh = now + 1.5
        return {int(name) for name in os.listdir('/proc') if name.isdecimal()}, True

    def limits(self) -> tuple[int, int]:
        total, self._current = _linux_memory()
        return max(768, (os.cpu_count() or 1) * 8), total * 3 // 4

    def _walk_due(self, now: float, hint: tuple[str, int] | None) -> bool:
        # COW writes need not change the RSS sum. Advance one scan when
        # growth since its start consumes half the last measured headroom.
        if hint and self._mark and hint[0] == self._mark[0]:
            growth = hint[1] - self._mark[1]
            if growth > 0 and growth * 2 >= self._headroom:
                return True
            pause = 10
        else:
            pause = 3
        return now >= self._last_walk + pause * self._walk_duration

    def sample(self, group: int, memory_limit: int, process_limit: int = 768) -> Usage:
        members = []
        candidates, complete = self._candidates()
        memory = 0
        for pid in candidates:
            if pid == group:
                continue
            try:
                if os.getpgid(pid) != group:
                    continue
                birth = self.identity(pid, group)
                if birth is None:
                    continue
                # Numeric paths, unlike a /proc directory listing, also open
                # individual threads. They share their leader's entire heap.
                status = _read(f'/proc/{pid}/status')
                if int(status.split(b'\nTgid:', 1)[1].split(None, 1)[0]) != pid:
                    continue
                members.append((pid, birth, 0))
                memory += _kilobytes(status, (b'RssAnon:', b'VmSwap:'))
            except (ProcessLookupError, FileNotFoundError):
                continue
            except (OSError, IndexError, ValueError):
                complete = False
        self._members = {pid for pid, _, _ in members}
        if len(members) > process_limit:
            return _confirmed(self, group, members)
        if memory > memory_limit:
            # A shared parent can keep the cheap sum over budget indefinitely.
            # Pace only the page-table walk, never process checks. A skipped
            # measurement is not evidence: never act on the cheap sum alone.
            started = time.monotonic()
            hint = _growth_hint(self._current)
            if not self._walk_due(started, hint):
                return Usage(len(members), 0, complete)
            # Anonymous RSS includes every copy-on-write mapping. Only charge
            # each process its share, not a whole parent heap per worker.
            for index, (pid, birth, _) in enumerate(members):
                try:
                    rollup = _read(f'/proc/{pid}/smaps_rollup')
                    members[index] = pid, birth, _kilobytes(rollup, (b'Pss_Anon:', b'SwapPss:'))
                except (OSError, IndexError, ValueError):
                    continue
            confirmed = _confirmed(self, group, members)
            if confirmed.memory <= memory_limit:
                self._last_walk = time.monotonic()
                self._walk_duration = self._last_walk - started
                self._headroom = memory_limit - confirmed.memory
                self._mark = hint
            return confirmed
        return Usage(len(members), memory, complete)


class _Darwin:
    def __init__(self) -> None:
        import ctypes

        self.lib = ctypes.CDLL('/usr/lib/libproc.dylib')
        self.pids = (ctypes.c_int * 1024)()
        self.bsd = (ctypes.c_uint32 * 34)()
        self.usage = (ctypes.c_uint64 * 12)()
        self._sysctl = ctypes.CDLL('/usr/lib/libSystem.B.dylib').sysctlbyname

    def _number(self, name: bytes) -> int:
        import ctypes

        value, size = ctypes.c_uint64(), ctypes.c_size_t(8)
        if self._sysctl(name, ctypes.byref(value), ctypes.byref(size), None, 0) or not value.value:
            raise OSError('sysctlbyname failed')
        return value.value

    def limits(self) -> tuple[int, int]:
        count = min(max(768, 8 * self._number(b'hw.logicalcpu')), self._number(b'kern.maxprocperuid') // 2)
        return count, self._number(b'hw.memsize') * 3 // 4

    def identity(self, pid: int, group: int) -> tuple[int, int, int, int] | None:
        # sys/proc_info.h: PROC_PIDTBSDINFO, proc_bsdinfo (136 bytes).
        bsd = self.bsd
        if self.lib.proc_pidinfo(pid, 3, 0, bsd, 136) != 136:
            raise OSError('proc_pidinfo failed')
        if bsd[3] != pid or bsd[25] != group or bsd[1] == 5:  # SZOMB
            return None
        return bsd[30], bsd[31], bsd[32], bsd[33]

    def session_pids(self):
        return self._list_pids(1, 0)[0]  # PROC_ALL_PIDS, only for the exit report

    def session_member(self, pid: int, session: int) -> tuple[tuple[int, ...], str] | None:
        import ctypes

        birth = self.identity(pid, os.getpgid(pid))
        if birth is None or os.getsid(pid) != session:
            return None
        name = ctypes.create_string_buffer(64)
        if self.lib.proc_name(pid, name, len(name)) <= 0:
            return None
        return birth, name.value.decode(errors='replace')

    def _list_pids(self, kind: int, ident: int) -> tuple[list[int], bool]:
        import ctypes

        while True:
            size = ctypes.sizeof(self.pids)
            n = self.lib.proc_listpids(kind, ident, self.pids, size)
            if n <= 0:
                raise OSError('proc_listpids failed')
            if n < size or size >= 1024 * 1024:
                break
            self.pids = (ctypes.c_int * (2 * len(self.pids)))()
        return self.pids[:n // 4], n < size

    def sample(self, group: int, memory_limit: int, process_limit: int = 768) -> Usage:
        pids, complete = self._list_pids(2, group)  # PROC_PGRP_ONLY on the sampling path
        members = []
        largest = 0
        complete = complete and group in pids
        for pid in set(pids):
            if pid <= 0 or pid == group:
                continue
            try:
                birth = self.identity(pid, group)
                if birth is None:
                    continue
                # RUSAGE_INFO_V0 ri_phys_footprint charges shared pages to
                # every fork. A single member can exceed the limit, not a sum.
                footprint = self.usage[9] if self.lib.proc_pid_rusage(pid, 0, self.usage) == 0 else 0
                members.append((pid, birth, footprint))
                largest = max(largest, footprint)
            except OSError:
                complete = False
        if len(members) > process_limit or largest > memory_limit:
            return _confirmed(self, group, members, largest_only=True)
        return Usage(len(members), largest, complete)


class GroupGuard:
    def __init__(self) -> None:
        self.reader = _Darwin() if sys.platform == 'darwin' else _Linux()
        self.pid = os.getpid()
        self.birth = self.reader.identity(self.pid, self.pid)
        self.process_limit, self.memory_limit = self.reader.limits()
        self.next_check = 0.0
        self._previous = 0

    def owns_group(self) -> bool:
        # A session leader cannot change session or group. Never signal a
        # number read from disk or one observed after the leader disappeared.
        try:
            return (self.birth is not None and os.getpid() == os.getpgrp() == os.getsid(0) == self.pid
                    and self.reader.identity(self.pid, self.pid) == self.birth)
        except (OSError, ValueError, IndexError):
            return False

    def session_members(self, *, first_only: bool = False) -> dict[int, str]:
        """Report-only snapshot while the wrapper still pins the session ID."""
        if not self.owns_group():
            return {}
        members = {}
        for pid in self.reader.session_pids():
            if pid <= 0 or pid == self.pid:
                continue
            try:
                if os.getsid(pid) != self.pid:
                    continue
                member = self.reader.session_member(pid, self.pid)
                if member:
                    if first_only:
                        return {pid: member[1]}
                    members[pid] = member
            except (OSError, ValueError, IndexError):
                continue
        live = {}
        for pid, (birth, _) in members.items():
            try:
                current = self.reader.session_member(pid, self.pid)
                if current and current[0] == birth:
                    live[pid] = current[1]
            except (OSError, ValueError, IndexError):
                continue
        return live

    def check(self, *, force: bool = False) -> tuple[bool, str | None]:
        """Whether to keep watch, and the first limit exceeded in this sample."""
        now = time.monotonic()
        if not force and now < self.next_check:
            return True, None
        self.next_check = now + 0.1
        try:
            sample = self.reader.sample(self.pid, self.memory_limit, self.process_limit)
        except (OSError, ValueError, IndexError):
            return True, None
        growing = sample.processes > self._previous
        self._previous = sample.processes
        if growing or sample.processes >= 32 or sample.memory > self.memory_limit // 2:
            self.next_check = now + 0.02
        elif sample.processes:
            self.next_check = now + 0.25
        if sample.processes > self.process_limit:
            return True, f'processes:{sample.processes}:{self.process_limit}'
        if sample.memory > self.memory_limit > 0:
            return True, f'memory:{sample.memory}:{self.memory_limit}'
        return bool(sample.processes) or not sample.complete, None
