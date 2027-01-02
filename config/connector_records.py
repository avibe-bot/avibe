"""The on-disk connector identities. Absence is not a failed inspection.

Keep this independent of the service: install retirement and resource accounting
also read these records. An incomplete inventory may identify a connector, but
cannot establish absence, authorize a local caller or release the lifecycle lane.
"""
from __future__ import annotations

import json
import math
import os
from pathlib import Path
from typing import NamedTuple

from config import paths
from config.atomic_io import open_snapshot


class Unknown(NamedTuple):
    error: Exception
    binary: str | None = None  # Still useful for denying local origin, never for signalling.


def _unique(items):
    obj = dict(items)
    if len(obj) != len(items):
        raise ValueError('duplicate connector field')
    return obj


def _check(record):
    if not isinstance(record, dict) or type(pid := record.get('pid')) is not int or not 0 < pid <= 0xffffffff:
        raise ValueError('invalid connector PID')


def read(path: Path, kind: str) -> dict | Unknown | None:
    """None only on missing file; plain PID files are normalized to records."""
    binary = None
    try:
        try:
            stream = open_snapshot(path)
        except FileNotFoundError:
            if path.is_symlink():
                raise ValueError('dangling connector record') from None
            return None
        with stream:
            raw = stream.read().decode('utf-8')
            if kind == 'pid':
                text = raw.strip()
                if not text.isascii() or not text.isdecimal():
                    raise ValueError('invalid PID marker')
                record = {'pid': int(text), 'stamp': os.fstat(stream.fileno()).st_mtime_ns}
                _check(record)
                return record
        data = json.loads(raw, object_pairs_hook=_unique)
        if kind == 'leaving':
            _check(data)
            birth = data.get('started_at')
            if (data.get('speed_drain') is not True or type(birth) not in (int, float)
                    or not math.isfinite(birth) or birth <= 0):
                raise ValueError('invalid leaving connector')
        else:
            if kind != 'state' or not isinstance(data, dict):
                raise ValueError('invalid connector state')
            binary = data.get('binary_path') if isinstance(data.get('binary_path'), str) else None
            records = list(slots(data))
            if not records:
                raise ValueError('missing connector identity')
            for record in records:
                _check(record)
        return data
    except Exception as exc:
        return Unknown(exc, binary)


def slots(state):
    if 'pid' in state:  # Includes the legacy single-PID record.
        yield state
    for name in ('active', 'candidate', 'draining'):
        if state.get(name) is not None:
            yield state[name]


class Inventory:
    def __init__(self):
        active = paths.get_runtime_remote_access_pid_path()
        self.errors = []
        self.binary = None

        def checked(path, kind):
            value = read(path, kind)
            if isinstance(value, Unknown):
                self.errors.append(value.error)
                if kind == 'state':
                    self.binary = value.binary
                return None
            return value

        self.state = checked(active.with_suffix('.json'), 'state') or {}
        self.binary = self.state.get('binary_path', self.binary)
        self.active = checked(active, 'pid')
        self.candidate = checked(active.with_name('remote-access-cloudflared-candidate.pid'), 'pid')
        self.leaving = checked(active.with_name('remote-access-speed-drain.json'), 'leaving')
        self.records = [r for r in (self.active, self.candidate, *slots(self.state), self.leaving) if r is not None]
        self.pids = {r['pid'] for r in self.records}
