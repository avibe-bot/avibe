"""Closed display vocabulary for local failures, including Runs with only a stored diagnostic."""

import re
from typing import NamedTuple

from vibe.i18n import t


class LocalFailure(NamedTuple):
    kind: str
    detail: str


def local_failure(diagnostic: str, language: str, *, kind: str | None = None, backend: str = 'Avibe') -> LocalFailure:
    # SQLite's own text survives the SQLAlchemy wrapper and the Agent loop's
    # conversion of exceptions to diagnostics. Never interpolate any part of it.
    if kind == 'database_busy' or re.search(
        r'\b(?:database(?: table| schema)? is (?:locked|busy)|SQLITE_(?:LOCKED|BUSY)(?:_\w+)?)\b', diagnostic, re.IGNORECASE,
    ):
        return LocalFailure('database_busy', t('turn.interrupted.databaseBusy', language))
    technical = kind if isinstance(kind, str) and re.fullmatch(r'[A-Za-z][A-Za-z0-9_]{0,63}', kind) else 'internal'
    return LocalFailure(technical, t('vibeyAgent.error.internal', language, backend=backend))
