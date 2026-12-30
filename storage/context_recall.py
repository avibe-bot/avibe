"""Project guarded SQL recall through the same cut as Web history.

The SQL text is untrusted, including CTE names: a public view name is not
an authority for SQLITE_READ. The one statement is already supplied before
we choose connection-private names. No name survives the connection. No
caller identity (including a missing CLI environment) grants a bypass.
"""
from __future__ import annotations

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


class Recall:
    def __init__(self, db: sqlite3.Connection, *, conversation: bool):
        self.db = db
        self.mask = Membership(db) if conversation and has_returns(db) else None
        self.sources = {}
        if self.mask:
            db.create_function('visible_context', 3, self.mask.context)
            db.create_function('visible_suffix', 2, self.mask.suffix)
            db.create_function('returned', 1, self.mask.returned)
            db.create_function('intact_turn', 2, self.mask.intact_turn)
            db.create_function('context_position', 3, self.mask.position)
            for table, predicate in _FILTERS.items():
                columns = 'r.*'
                if table == 'messages':
                    columns = ','.join(
                        'context_position(r.session_id,r.id,r.context_seq) AS context_seq' if name == 'context_seq'
                        else 'r."' + name.replace('"', '""') + '"'
                        for _, name, *_ in db.execute('PRAGMA main.table_info(messages)')
                    )
                self._view(table, f'SELECT {columns} FROM main.{table} r WHERE {predicate}')

    def private(self, name):
        """A name nobody can guess, for a source of our own that may read more than the statement."""
        self.sources[name] = 'recall_' + secrets.token_hex(16)
        return self.sources[name]

    def _view(self, name, select):
        private = self.private(name)
        self.db.execute(f'CREATE TEMP VIEW {private} AS {select}')
        self.db.execute(f'CREATE TEMP VIEW {name} AS SELECT * FROM temp.{private}')

    def view(self, name, select):
        if name == 'transcript':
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
        if (self.mask and self.mask.lookup and not source and database == 'main'
                and table in {'agent_events', 'context_versions', 'context_message_epochs', 'agent_messages', 'messages'}):
            return True
        # The public name could also be an untrusted CTE. Only the private projection created after the statement was supplied may read it.
        return table in {'agent_messages', 'message_search_words'} and database == 'main' and bool(source and source == self.sources.get('transcript'))

    def denies_function(self, name, source):
        return (self.mask and name in ('visible_context', 'visible_suffix', 'returned', 'intact_turn', 'context_position')
                and source not in self.sources.values())

    def denies(self, table, column, database, source):
        if not self.mask or database == 'temp':
            return False
        if table == 'agent_runs' and source == self.sources['sessions']:
            return column not in {'id', 'session_id', 'source_actor', 'source_kind', 'session_policy', 'created_at'}
        if source and (table, column) == ('messages', 'session_id') and source == self.sources.get('sessions_there_are'):
            return False  # For the transcript's step from one Session to the next. What they said it reads through the mask.
        if table in _FILTERS:
            return source != self.sources[table]
        if table == 'payload_blobs':
            return source not in (self.sources['tool_calls'], self.sources['tool_results'])
        return table.startswith(('message_search_', 'sqlite_stat')) or table in {
            'sqlite_dbpage', 'sqlite_dbdata', 'sqlite_dbptr', 'sqlite_offset',
        }
