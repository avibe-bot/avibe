"""Closed display vocabulary for local failures, including Runs with only a stored diagnostic."""

import re
from typing import NamedTuple

from vibe.i18n import t


def known_refusal(diagnostic: str, language: str) -> str | None:
    """Render only catalog text, never replay a stored provider or speaker name."""
    for key in ('vibeyAgent.error.refusal', 'vibeyAgent.error.safetyForSender', 'error.antigravityTurnRefused'):
        sentence = t(key, language)
        if diagnostic == sentence:
            return sentence
    for variant in ('own', 'mixed', 'other'):
        template = t(f'vibeyAgent.refusalNotice.{variant}', language, provider='{provider}', who='{who}')
        # The full templates can carry private names. Recognize the fixed parts
        # but use the unqualified refusal for a cross-Session report.
        parts = template.removeprefix('{provider}').split('{who}')
        if diagnostic.endswith(parts[-1]) and (len(parts) == 1 or parts[0] in diagnostic):
            return t('vibeyAgent.error.refusal', language)
    return None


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
