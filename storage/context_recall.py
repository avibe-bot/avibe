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
    'messages': 'visible_message(r.session_id,r.id,r.context_seq)',
    'message_deliveries': '''NOT returned(r.session_id) OR EXISTS (
        SELECT 1 FROM temp.messages m WHERE m.id=r.message_id AND m.session_id=r.session_id)''',
    'session_turns': '''NOT returned(r.session_id) OR EXISTS (
        SELECT 1 FROM temp.message_deliveries d WHERE d.id=r.initial_delivery_id
        AND d.session_id=r.session_id AND d.turn_id=r.id AND d.state='accepted')''',
    'session_turn_replies': 'EXISTS (SELECT 1 FROM temp.session_turns t WHERE t.id=r.turn_id)',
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
            db.create_function('visible_message', 3, self.mask.message)
            db.create_function('visible_suffix', 2, self.mask.suffix)
            db.create_function('returned', 1, self.mask.returned)
            for table, predicate in _FILTERS.items():
                self._view(table, f'SELECT r.* FROM main.{table} r WHERE {predicate}')

    def _view(self, name, select):
        private = 'recall_' + secrets.token_hex(16)
        self.sources[name] = private
        self.db.execute(f'CREATE TEMP VIEW {private} AS {select}')
        self.db.execute(f'CREATE TEMP VIEW {name} AS SELECT * FROM temp.{private}')

    def view(self, name, select):
        if self.mask and name == 'tool_calls':
            # Blobs have no Session identity. Only the join from an admitted
            # tool result may hydrate them; never expose the entire blob store.
            self._view(name, select)
        else:
            self.db.execute(f'CREATE TEMP VIEW {name} AS {select}')

    def lookup(self, table, database, source):
        return (self.mask and self.mask.lookup and not source and database == 'main'
                and table in {'agent_events', 'context_versions', 'context_message_epochs'})

    def denies_function(self, name, source):
        return (self.mask and name in ('visible_message', 'visible_suffix', 'returned')
                and source not in self.sources.values())

    def denies(self, table, database, source):
        if not self.mask or database == 'temp':
            return False
        if table in _FILTERS:
            return source != self.sources[table]
        if table == 'payload_blobs':
            return source != self.sources['tool_calls']
        return table.startswith(('message_search_', 'sqlite_stat')) or table in {
            'sqlite_dbpage', 'sqlite_dbdata', 'sqlite_dbptr', 'sqlite_offset',
        }
