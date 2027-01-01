"""One observation at shell exit, shared by foreground, recovery and job Watches.

Never use this command-writable evidence to choose a process to inspect or stop.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import stat
import sys
import time

from core.agent_core.tools.output import _OUTPUT_IO
from core.agent_core.tools.paths import run_joined

_MAX_BYTES = 1024 * 1024


def _read(directory: str) -> dict[str, list[int]] | None:
    """None only while a positive first observation awaits confirmation."""
    try:
        fd = os.open(os.path.join(directory, 'remaining'), os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
        with os.fdopen(fd, 'rb') as handle:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_size > _MAX_BYTES:
                return {}
            data = handle.read(_MAX_BYTES + 1)
        if data == b'pending':
            return None
        rows = json.loads(data)
        if not isinstance(rows, list) or len(rows) > 4096:
            return {}
        groups: dict[str, list[int]] = {}
        seen = set()
        for row in rows:
            if not isinstance(row, list) or len(row) != 2:
                return {}
            pid, raw = row
            if type(pid) is not int or not 1 < pid < 2**31 or pid in seen or not isinstance(raw, str):
                return {}
            seen.add(pid)
            # Even the OS short name is mutable. No paths, delimiters, control
            # characters, or extra lines in either the result or diagnostics.
            name = re.sub(r'[^\w.+ -]', '_', raw.rsplit('/', 1)[-1][:32]).strip() or '?'
            groups.setdefault(name, []).append(pid)
        return groups
    except (OSError, ValueError, RecursionError):
        return {}


def _line(groups: dict[str, list[int]]) -> str:
    if not groups:
        return ''
    parts = []
    for name, pids in list(groups.items())[:5]:
        count = f' ×{len(pids)}' if len(pids) > 1 else ''
        numbers = ', '.join(map(str, pids[:8]))
        if len(pids) > 8:
            numbers += ', …'
        parts.append(f'{name}{count} (pid {numbers})')
    if len(groups) > 5:
        parts.append(f'and {len(groups) - 5} more')
    return 'Still running after this command: ' + ', '.join(parts) + '.'


async def exit_observation(directory: str) -> tuple[str, dict]:
    if sys.platform not in ('linux', 'darwin'):
        return '', {}
    until = time.monotonic() + 1.3  # bound a failed wrapper or an unreadable final snapshot
    # Like the output log, this read must never queue behind busy file tools.
    while (groups := await run_joined(_OUTPUT_IO, _read, directory)) is None:
        if time.monotonic() >= until:
            return '', {}
        await asyncio.sleep(0.05)
    # One entry per committed result or job Watch, not per read/poll. [] is
    # a measured quiet result; no new log of users' programs or arguments.
    return _line(groups), {'remaining_programs': list(groups)[:32]}
