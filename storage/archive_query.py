"""Private, connection-local cold inputs for guarded SQL recall."""
from __future__ import annotations

import re

from storage import session_archive as archive
from storage.archive_rows import KINDS, REFERENCES, Rows, affected, registry
from storage.context_visibility import has_returns
from storage.message_search_words import can_filter, matching_frames
from storage.rooms import TOPICS_SQL


# Parse a deliberately small *entire* statement, not occurrences of WHERE
# inside arbitrary SQL. Anything else (incl. comments, OR, collations, joins,
# subqueries and compound SELECTs) keeps all frames and lets SQLite decide.
_COLUMN = r'(?:\w+\.)?(?:\w+|\*)'
_FIELD = rf'(?:{_COLUMN}|count\(\*\))(?:\s+AS\s+\w+)?'
_ORDER = rf'{_COLUMN}(?:\s+(?:ASC|DESC))?'
_SIMPLE = re.compile(rf'''\s*SELECT\s+(?:DISTINCT\s+)?{_FIELD}(?:\s*,\s*{_FIELD})*\s+FROM\s+
    (messages|transcript|agent_events|session_turns|agent_runs|message_deliveries)
    (?:\s+(?:AS\s+)?\w+)?\s+WHERE\s+(.+?)
    (?:\s+ORDER\s+BY\s+{_ORDER}(?:\s*,\s*{_ORDER})*)?
    (?:\s+LIMIT\s+\d+(?:\s+OFFSET\s+\d+)?)?\s*;?\s*''', re.I | re.X | re.S | re.ASCII)
_TERM = re.compile(r"(?:\w+\.)?(\w+)\s*(>=|<=|==|=|>|<|\bLIKE\b)\s*'((?:[^']|'')*)'(?:\s+AND\s+|\Z)", re.I | re.ASCII)


def _constraints(sql):
    match = _SIMPLE.fullmatch(sql)
    if not match:
        return None, []
    table, clause = match.groups()
    terms = []
    pos = 0
    while pos < len(clause):
        term = _TERM.match(clause, pos)
        if not term:
            return None, []
        column, op, literal = term.groups()
        terms.append((column.lower(), op.lower(), literal.replace("''", "'")))
        pos = term.end()
    return table.lower(), terms


def _overlaps(low, high, op, stamp):
    if op in ('=', '=='):
        return low <= stamp <= high
    if op == '>=':
        return high >= stamp
    if op == '>':
        return high > stamp
    if op == '<=':
        return low <= stamp
    if op == '<':
        return low < stamp
    return True


class QueryRows(Rows):
    """Only the fixed views know these unpredictable names. Never attach on startup."""
    def __init__(self, db, live, sql):
        super().__init__(db)
        self.live = live
        self.table_name, self.terms = _constraints(sql)
        self.needed = set()
        by_words = self.table_name == 'messages' and not has_returns(db) and any(
            column == 'content_text' and op == 'like' and can_filter(db, value) for column, op, value in self.terms)
        for kind in sorted((KINDS | REFERENCES) - {'message_revisions'}):
            self.union(kind, by_words=by_words and kind == 'messages')

    def denies(self, table, database, source):
        if database == 'archive' or table.startswith('archived_'):
            return True
        if database == 'temp' and table in ('sqlite_temp_master', 'sqlite_master'):
            return True
        if database == 'main' and table in self.views:
            if source != self.views[table]:
                return True
            self.needed.add(table)
        if database == 'temp' and table.startswith(self.prefix):
            return not source
        return False

    def populate(self, *, returned):
        if not self.needed:
            return
        db = self.db
        live = self.live
        transcript = self.table_name == 'transcript'
        kind = 'messages' if transcript else self.table_name
        time = 'at' if transcript else archive._TIMES.get(kind)
        text = 'text' if transcript else 'content_text'
        bounds = [(op, value) for column, op, value in self.terms if column == time]
        pattern = next((value for column, op, value in self.terms if column == text and op == 'like' and kind == 'messages'), None)
        requested = next((value for column, op, value in self.terms if column == 'session_id' and op in ('=', '==')), None)
        # A second read of messages can prove ownership of a topic copy or
        # visibility across a return, even when it doesn't match the search.
        related = set()
        if transcript:
            for topic, person in db.execute(TOPICS_SQL):
                if requested is None or requested in (topic, person):
                    related.update((topic, person))
        if requested is not None:
            live = {sid: pointer for sid, pointer in live.items() if sid == requested or sid in related}
        if not live:
            return
        if returned:
            self.needed.update(('agent_events', 'messages'))
        with affected(live):
            path = archive.archive_path(registry(db))
            archive._require(archive.present(path))
            db.execute('ATTACH DATABASE ? AS archive', (path.as_uri() + '?mode=ro',))
            archive.check_schema(db, attached=True)
            frames = None
            if pattern is not None and not returned:
                frames = matching_frames(db, db, pattern)

            def include(sid, table, idx, low, high):
                if table not in self.needed and not (table == 'agent_events' and self.needed & REFERENCES):
                    return False
                if table != kind or sid in related or returned:
                    return True
                return (frames is None or (sid, idx) in frames) and all(_overlaps(low, high, *bound) for bound in bounds)

            self.load(db, live, select=include, attached=True)


def prepare(db, sql):
    live = archive.pointers(db)
    return QueryRows(db, live, sql) if live else None
