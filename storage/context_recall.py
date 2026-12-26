"""Project guarded SQL recall through the same cut as Web history.

The SQL text is untrusted, including CTE names: a public view name is not
an authority for SQLITE_READ. The one statement is already supplied before
we choose connection-private names. No name survives the connection. No
caller identity (including a missing CLI environment) grants a bypass.
"""
from __future__ import annotations

from functools import cache
from pathlib import Path
import re
import secrets
import sqlite3

from storage.context_visibility import Membership, has_returns


# A Turn's input is not a Message column, and metadata.turn_id is not proof
# that its input belongs to this branch. Use the initial accepted Delivery.
_FILTERS = {
    'messages': 'visible_context(r.session_id,r.id,r.context_seq)',
    'message_deliveries': '''NOT returned(r.session_id) OR intact_turn(r.session_id,r.turn_id) AND EXISTS (
        SELECT 1 FROM temp.messages m WHERE m.id=r.message_id AND m.session_id=r.session_id)''',
    'session_turns': '''NOT returned(r.session_id) OR EXISTS (
        SELECT 1 FROM temp.message_deliveries d WHERE d.id=r.initial_delivery_id
        AND d.session_id=r.session_id AND d.turn_id=r.id AND d.state='accepted')''',
    'session_turn_replies': 'EXISTS (SELECT 1 FROM temp.session_turns t WHERE t.id=r.turn_id)',
    # A Show event can store another copy of the exact transcript text.
    # Non-conversation events have no dispatch or Message and remain live.
    'show_session_events': '''NOT returned(r.session_id) OR
        (r.message_id IS NULL AND r.delivery_id IS NULL AND r.transcript_text IS NULL) OR EXISTS (
        SELECT 1 FROM temp.messages m WHERE m.id=r.message_id AND m.session_id=r.session_id)''',
    'message_answer_operations': '''NOT returned(r.session_id) OR EXISTS (
        SELECT 1 FROM temp.message_deliveries d WHERE d.id=r.delivery_id AND d.session_id=r.session_id)''',
    'agent_runs': '''NOT returned(r.session_id) OR EXISTS (
        SELECT 1 FROM temp.message_deliveries d WHERE d.id=r.delivery_id AND d.session_id=r.session_id)''',
    # Raw pre-switch event bodies are not the restored tool results (edits,
    # slimming); never expose them as such. Unsequenced traces lack proof.
    'agent_events': 'visible_suffix(r.session_id,r.context_seq)',
}


class Reader:
    """A Turn that runs for somebody else than the Owner.

    Every table is closed to it, also one that comes tomorrow, except what a chat is made of. A row of these is
    shown when the page shows that chat to that person, and holds what the page would tell him: no draft, no memory
    of a partner, no text of a letter or a Task in a partner's chat, no authority or key kept beside the words.
    """

    #: What SQL may name, besides its own CTEs.
    PUBLIC = frozenset({'messages', 'agent_sessions', 'session_turns', 'session_digests', 'sessions', 'transcript', 'turns', 'digests'})
    #: For who manages the instance also cache use, Skill statistics and the steps of ordinary chats, of those he may read.
    #: Their views read whole rows, which SQL itself never sees.
    FIGURES = frozenset({'_cache_rows', 'cache_requests', 'request_uploads', 'skill_events', 'tool_calls'})
    FIGURE_TABLES = frozenset({'skill_catalogs', 'skill_usage_daily'})
    #: Table: its columns that are shown as they are, those that are shown otherwise, and which rows.
    TABLES = {
        'messages': (
            'id scope_id session_id platform author type author_name source content_text context_seq '
            'created_at updated_at delivered_at',
            {'metadata_json': "json_object('turn_id', CASE WHEN json_valid(r.metadata_json) THEN json_extract(r.metadata_json, '$.turn_id') END)"},
            None),
        'agent_sessions': (
            'id scope_id agent_id agent_name agent_backend model reasoning_effort title status visibility pinned agent_status '
            'created_at updated_at last_active_at', {}, 'reader_may(r.id)'),
        'session_turns': (
            'id session_id state backend terminal_outcome started_at terminal_at created_at updated_at',
            {'dispatch_text': """(SELECT m.content_text FROM main.message_deliveries d JOIN temp.{words} m ON m.id = d.message_id
                                  WHERE d.id = r.initial_delivery_id)"""},
            'reader_may(r.session_id)'),
        # The checkpoint of a partner is its memory of every room it speaks in.
        'session_digests': ('*', {}, r"reader_may(r.session_id) AND r.session_id NOT LIKE 'ses\_%' ESCAPE '\'"),
    }

    def __init__(self, db_path: Path, context):
        from storage.db import create_sqlite_engine
        from storage.messages_service import TRANSCRIPT_TYPES

        self.context = context
        self.engine = create_sqlite_engine(db_path, read_only=True)
        self.conn = self.engine.connect()
        self.may = cache(self._may)
        types = ','.join(f"'{name}'" for name in sorted(TRANSCRIPT_TYPES))
        # As ``messages_service.project_triggers``: what woke a partner that speaks by sending is its Owner's.
        self.words = f"""reader_may(r.session_id) AND r.type IN ({types}) AND r.id NOT LIKE 'topic:%' AND NOT (
            r.type IN ('harness','annotation') AND EXISTS (SELECT 1 FROM main.message_deliveries d
            JOIN main.session_turns t ON t.id = d.turn_id WHERE d.message_id = r.id
            AND json_extract(t.terminal_evidence_json, '$.speaks_by_send') = 1))"""

    def _may(self, session_id) -> bool:
        from storage.workbench_sessions_service import can_read_session

        return bool(session_id) and can_read_session(self.conn, self.context, str(session_id), bot_conversation=True)

    def close(self):
        self.conn.close()
        self.engine.dispose()


class Recall:
    def __init__(self, db: sqlite3.Connection, *, conversation: bool, reader: Reader | None = None):
        self.db = db
        self.mask = Membership(db) if conversation and has_returns(db) else None
        self.reader = reader
        self.sources = {}
        if self.mask:
            db.create_function('visible_context', 3, self.mask.context)
            db.create_function('visible_suffix', 2, self.mask.suffix)
            db.create_function('returned', 1, self.mask.returned)
            db.create_function('intact_turn', 2, self.mask.intact_turn)
            db.create_function('context_position', 3, self.mask.position)
        if reader:
            db.create_function('reader_may', 1, reader.may)
            # The words this person may read, with the index of their Turn. Only the views below can name it.
            words = reader.words + (f" AND ({_FILTERS['messages']})" if self.mask else '')
            self.sources[None] = 'recall_' + secrets.token_hex(16)
            db.execute(f'CREATE TEMP VIEW {self.sources[None]} AS SELECT r.* FROM main.messages r WHERE {words}')
            for table in ('messages', 'session_turns'):
                columns = self._columns(table) if self.mask else 'r.*'
                cut = f' AND ({_FILTERS[table]})' if self.mask else ''
                self.sources[f'whole {table}'] = whole = 'recall_' + secrets.token_hex(16)
                db.execute(f'CREATE TEMP VIEW {whole} AS SELECT {columns} FROM main.{table} r WHERE reader_may(r.session_id){cut}')
            for table, (shown, other, rows) in Reader.TABLES.items():
                shown, columns = set(shown.split()), []
                for _, name, *_ in db.execute(f'PRAGMA main.table_info({table})'):
                    value = f'r."{name}"' if name in shown or '*' in shown else other.get(name, 'NULL').replace('{words}', self.sources[None])
                    if self.mask and (table, name) == ('messages', 'context_seq'):
                        value = 'context_position(r.session_id,r.id,r.context_seq)'
                    columns.append(f'{value} AS "{name}"')
                rows = words if table == 'messages' else rows + (f' AND ({_FILTERS[table]})' if self.mask and table in _FILTERS else '')
                if columns:
                    self._view(table, f"SELECT {','.join(columns)} FROM main.{table} r WHERE {rows}")
        if self.mask:
            for table, predicate in _FILTERS.items():
                if table in self.sources:
                    continue
                self._view(table, f'SELECT {self._columns(table)} FROM main.{table} r WHERE {predicate}')

    def _columns(self, table):
        if table != 'messages':
            return 'r.*'
        return ','.join(
            'context_position(r.session_id,r.id,r.context_seq) AS context_seq' if name == 'context_seq'
            else 'r."' + name.replace('"', '""') + '"'
            for _, name, *_ in self.db.execute('PRAGMA main.table_info(messages)')
        )

    def _view(self, name, select):
        private = 'recall_' + secrets.token_hex(16)
        self.sources[name] = private
        self.db.execute(f'CREATE TEMP VIEW {private} AS {select}')
        self.db.execute(f'CREATE TEMP VIEW {name} AS SELECT * FROM temp.{private}')

    def view(self, name, select):
        if self.reader:
            if name == 'sessions':
                select = (f'SELECT session_id,title,agent_name,backend,model,status,workdir,created_at,last_active_at,'
                          f'CASE WHEN reader_may(parent_session_id) THEN parent_session_id END AS parent_session_id FROM ({select})')
            elif name == 'turns':
                select = select.replace('FROM messages WHERE', f'FROM temp.{self.sources[None]} WHERE')
            elif name in Reader.FIGURES:
                select = re.sub(r'\b(from|join)\s+(messages|session_turns)\b',
                                lambda ref: f"{ref[1]} temp.{self.sources[f'whole {ref[2]}']}", select, flags=re.IGNORECASE)
                # As ``agent_activity_service.private_steps``: a partner that speaks by sending keeps its steps for its Owner.
                steps = r""" AND NOT (session_id LIKE 'ses\_%' ESCAPE '\' AND EXISTS (SELECT 1 FROM main.session_turns t
                    WHERE t.id = turn_id AND json_extract(t.terminal_evidence_json, '$.speaks_by_send') = 1))""" if name == 'tool_calls' else ''
                select = f'SELECT * FROM ({select}) WHERE reader_may(session_id){steps}'
            self._view(name, select)
        elif name == 'transcript':
            self._view(name, select)
        elif self.mask and name == 'sessions':
            # Parentage belongs to the Session. A creation Run may have no
            # Delivery. Expose its parent ID, never the raw Run or its text.
            self._view(name, select)
        elif self.mask and name in ('tool_calls', 'tool_results'):
            # Blobs have no Session identity. Only the join from an admitted
            # tool result may hydrate them; never expose the entire blob store.
            self._view(name, select)
        else:
            self.db.execute(f'CREATE TEMP VIEW {name} AS {select}')

    def lookup(self, table, database, source):
        if table == 'agent_messages' and database == 'main':
            # The public name could also be an untrusted CTE. Only the private
            # projection created after the statement was supplied may read it.
            return bool(source and source == self.sources.get('transcript'))
        return (self.mask and self.mask.lookup and not source and database == 'main'
                and table in {'agent_events', 'context_versions', 'context_message_epochs'})

    def denies_function(self, name, source):
        if self.reader and name == 'reader_may' and source not in self.sources.values():
            return True
        return (self.mask and name in ('visible_context', 'visible_suffix', 'returned', 'intact_turn', 'context_position')
                and source not in self.sources.values())

    def closed(self, table, database, source, manages):
        """For a Reader: whether SQL reaches past what is open to him. Only a view made above reads a real table."""
        if not self.reader or table in self.sources.values() or source in self.sources.values():
            return False
        if table in ('sqlite_master', 'sqlite_schema', 'json_each', 'json_tree') or table.startswith('pragma_table_'):
            return False
        if database != 'temp':
            return not (manages and table in Reader.FIGURE_TABLES)
        return table not in Reader.PUBLIC and not (manages and table in Reader.FIGURES)

    def denies(self, table, column, database, source):
        if not self.mask or database == 'temp' or (self.reader and source in self.sources.values()):
            return False
        if table == 'agent_runs' and source == self.sources['sessions']:
            return column not in {'id', 'session_id', 'source_actor', 'source_kind', 'session_policy', 'created_at'}
        if table in _FILTERS:
            return source != self.sources[table]
        if table == 'payload_blobs':
            return source not in (self.sources['tool_calls'], self.sources['tool_results'])
        return table.startswith(('message_search_', 'sqlite_stat')) or table in {
            'sqlite_dbpage', 'sqlite_dbdata', 'sqlite_dbptr', 'sqlite_offset',
        }
