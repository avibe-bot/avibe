"""Physical names of released Health tables after the device cut. No SQL aliases.

The channel already uses MobileStore's transaction API, with SQL written in
terms of its logical table names. Only the explicit sealed connection binds
these names to the new schema. This compiles application-owned SQL, not data:
values are always separate bindings. The ordinary connection is unchanged.
"""
from __future__ import annotations

from functools import lru_cache
import re
import sqlite3

BASE = frozenset({'devices', 'pairings', 'requests', 'health_days', 'metric_sync', 'accesses', 'push_attempts'})
HISTORY = frozenset({'history_owner', 'health_history', 'health_history_gaps'})
TABLES = {name: 'device_private_' + name for name in BASE | HISTORY}
VERSION = 3
# Consume whole SQL tokens; never replace substrings in another identifier,
# a parameter, comment, or string literal (including quoted JSON paths).
_TOKENS = re.compile(r"'(?:[^']|'')*'|\"(?:[^\"]|\"\")*\"|`[^`]*`|\[[^\]]*\]|--[^\n]*|/\*.*?\*/|[:@$]\w+|[\w]+", re.S)


@lru_cache(maxsize=512)
def _bind(sql: str) -> str:
    return _TOKENS.sub(lambda match: TABLES.get(match[0], match[0]), sql)


class SealedConnection(sqlite3.Connection):
    private_tables = TABLES

    def execute(self, sql, parameters=(), /):
        return super().execute(_bind(sql), parameters)

    def executemany(self, sql, parameters, /):
        return super().executemany(_bind(sql), parameters)
