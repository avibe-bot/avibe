"""The POSIX supervisor's marker. Run isolated (-I -S -B), with SIGTERM ignored.

Block on the supervisor's private pipe while it owns group drain. If it dies,
keep the marker in the same process until the last live group member leaves.
Never signal a peer. No dependency on the installed package surviving an upgrade.
"""

import os
import sys
import time


def _linux_group_drained(own_pid: int, group: int) -> bool:
    # Check membership before reading status: never hydrate unrelated processes.
    pids = os.listdir('/proc')
    if str(own_pid) not in pids:
        return False
    for name in pids:
        if not name.isdecimal() or int(name) == own_pid:
            continue
        try:
            if os.getpgid(int(name)) != group:
                continue
            with open(f'/proc/{name}/stat', 'rb') as stat:
                # comm can contain spaces, ')' and newlines. Zombies no longer
                # need recovery, even under a container init that never reaps.
                state = stat.read().rsplit(b') ', 1)[-1].split(maxsplit=1)
                if not state or state[0] not in (b'Z', b'X'):
                    return False
        except (ProcessLookupError, FileNotFoundError):
            continue
    return True


def _ps_group_drained(own_pid: int, group: int) -> bool:
    # Darwin has no procfs. The system ps needs neither the marker nor access
    # to anyone's environment. Keep it outside the group being measured.
    import subprocess

    result = subprocess.run(
        ['/bin/ps', '-A', '-o', 'pid=', '-o', 'pgid=', '-o', 'stat='],
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, env={}, start_new_session=True,
    )
    if result.returncode:
        return False
    saw_self = False
    for row in result.stdout.splitlines():
        pid, pgid, state = row.split()
        if int(pgid) == group:
            if int(pid) == own_pid:
                saw_self = True
            elif not state.startswith(b'Z'):
                return False
    return saw_self


def main() -> None:
    os.read(0, 1)  # Only the supervisor has a writer. A normal stop kills and reaps us.
    own_pid, group = os.getpid(), os.getpgrp()
    drained = _linux_group_drained if sys.platform == 'linux' else _ps_group_drained
    # A fork followed by its parent's exit can race one PID snapshot. Require
    # two separate observations of an empty group, never just elapsed time.
    empty = False
    while True:
        try:
            now_empty = drained(own_pid, group)
        except (OSError, ValueError):
            now_empty = False
        if empty and now_empty:
            return
        empty = now_empty
        time.sleep(0.2 if empty else 1.0)


if __name__ == '__main__':
    main()
