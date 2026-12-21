"""Message projections rely on observing every key that leaves the ledger.

An old SQLite client need not enable recursive triggers. Guard the conflict
policy at its source, including SQL passed to helpers, not just at execute().
"""

import ast
from contextlib import closing
from pathlib import Path
import re
import sqlite3

import pytest

_ROOT = Path(__file__).resolve().parents[1]
_COMMENTS = re.compile(r"/\*.*?\*/|--[^\n]*", re.DOTALL)
_REPLACE = re.compile(r"\b(?:replace\s+into|update\s+or\s+replace)\b", re.I)
# Also fail closed for an interpolated conflict policy, not just an
# interpolated table name (f-strings, str.format or %-formatting).
_POLICY = r'(?:\{[^}]*\}|%s)'
_DYNAMIC_POLICY = re.compile(
    rf'\b(?:insert\s+(?:or\s+)?{_POLICY}\s+into|update\s+(?:or\s+)?{_POLICY})\s+[^\s]*messages\b', re.I
)
# A dynamically selected table could be messages. Only a complete, literal
# identifier (optionally qualified) can prove that it is a different table.
_IDENT = r'''(?:[a-z_]\w*|"[^"]+"|`[^`]+`|\[[^\]]+\]|'[^']+')'''
_TARGET = re.compile(rf"\s*(?:{_IDENT}\s*\.\s*)?({_IDENT})(?!\s*\.)(?=\s|\(|;|\Z)", re.I)


def _sql_fragment(node: ast.AST) -> str:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr):
        return ''.join(_sql_fragment(part) for part in node.values)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        return _sql_fragment(node.left) + _sql_fragment(node.right)
    return '{}'


def _unsafe_lines(source: str) -> set[int]:
    """Inspect literal SQL/templates and require a known SQLAlchemy prefix."""
    tree = ast.parse(source)
    bad = set()
    parts = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == 'prefix_with':
            # This is the only reviewed replacement prefix in production. Do
            # not assume an alias, intermediate statement or helper is safe.
            if ast.unparse(node) == "state_meta.insert().prefix_with('OR REPLACE')":
                parts.update(node.args)
                continue
            for arg in node.args:
                if not (isinstance(arg, ast.Constant) and isinstance(arg.value, str)) or re.search(
                    r'\breplace\b', arg.value, re.I
                ):
                    bad.add(node.lineno)
        if node in parts or not isinstance(node, (ast.Constant, ast.JoinedStr, ast.BinOp)):
            continue
        if isinstance(node, ast.BinOp) and not isinstance(node.op, ast.Add):
            continue
        # Scan the combined expression, not also a truncated first literal.
        parts.update(ast.iter_child_nodes(node))
        sql = _COMMENTS.sub(' ', _sql_fragment(node)).strip()
        if _DYNAMIC_POLICY.search(sql) or re.fullmatch(r'(?:insert\s+|update\s+)?or\s+replace', sql, re.I):
            bad.add(node.lineno)
        for match in _REPLACE.finditer(sql):
            target = _TARGET.match(sql, match.end())
            if not target or target[1].strip('"`[]\'').lower() == 'messages' or any(
                marker in target[1] for marker in ('{', '%', '?')
            ):
                bad.add(node.lineno)
    return bad


def test_no_message_writer_uses_replace():
    violations = []
    for package in ('storage', 'core', 'vibe', 'modules'):
        for path in sorted((_ROOT / package).rglob('*.py')):
            source = path.read_text(encoding='utf-8')
            violations.extend(f'{path.relative_to(_ROOT)}:{line}' for line in sorted(_unsafe_lines(source)))
    assert not violations, f'Use an explicit UPDATE or an audited UPSERT instead of REPLACE: {violations}'


@pytest.mark.parametrize('source', [
    'db.execute("INSERT OR REPLACE INTO messages(id) VALUES (?)")',
    '''sql = 'replace /* comment */ INTO main."Messages" VALUES (?)' ''',
    'db.execute("UPDATE OR " "REPLACE \\n [messages] SET id=?")',
    'db.execute("REPLACE INTO " + target + " VALUES (?)")',
    'db.execute("REPL" "ACE INTO `messages` VALUES (?)")',
    'db.execute(f"REPLACE INTO main . {table} VALUES (?)")',
    'db.execute(f"INSERT OR {policy} INTO messages VALUES (?)")',
    'db.execute("UPDATE {} messages SET id=?".format(policy))',
    'sql = "INSERT OR REPLACE"',
    'db.execute(f"INSERT OR REPLACE INTO [{table}] VALUES (?)")',
    'db.execute("UPDATE OR REPLACE %s SET id=?" % name)',
    'messages.insert().prefix_with("OR REPLACE")',
    'sa.update(models.messages).prefix_with("or replace")',
    'statement.prefix_with(policy)',
])
def test_guard_rejects_message_and_unresolved_targets(source):
    assert _unsafe_lines(source) == {1}


def test_guard_allows_unrelated_tables_and_explicit_updates():
    assert not _unsafe_lines('''
sql = "REPLACE INTO main.topic_messages VALUES (?)"
state_meta.insert().prefix_with("OR REPLACE")
messages.insert().prefix_with("OR IGNORE")
db.execute("INSERT INTO messages VALUES (?) ON CONFLICT(id) DO UPDATE SET type=?")
''')


@pytest.mark.parametrize('recursive', [False, True])
def test_unique_key_displacement_can_hide_a_message_delete(recursive):
    with closing(sqlite3.connect(':memory:')) as db:
        db.execute(f'PRAGMA recursive_triggers={int(recursive)}')
        db.executescript('''
            CREATE TABLE messages(id TEXT PRIMARY KEY, platform TEXT, native_message_id TEXT,
                                  UNIQUE(platform, native_message_id));
            CREATE TABLE projection(id TEXT PRIMARY KEY);
            CREATE TRIGGER added AFTER INSERT ON messages BEGIN
                INSERT INTO projection VALUES (new.id);
            END;
            CREATE TRIGGER removed AFTER DELETE ON messages BEGIN
                DELETE FROM projection WHERE id=old.id;
            END;
            INSERT INTO messages VALUES ('old','test','same');
            INSERT OR REPLACE INTO messages VALUES ('new','test','same');
        ''')
        assert db.execute('SELECT id FROM messages').fetchall() == [('new',)]
        assert db.execute('SELECT id FROM projection ORDER BY id').fetchall() == (
            [('new',)] if recursive else [('new',), ('old',)]
        )
