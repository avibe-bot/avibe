"""Mechanically prove a deliberately small subset of additive migrations.

The author's label is necessary, not sufficient. Only straight-line Alembic
operations with literal arguments and a few SQLAlchemy constructors are
interpreted. SQL, helpers, conditions, data rewrites and unknown constructs are
breaking by default. Historical MIGRATION_SAFETY is not a compatibility proof.
"""

from __future__ import annotations

import ast
from dataclasses import dataclass
import hashlib
from pathlib import Path
import re
from typing import Literal

from alembic.operations import ops
import sqlalchemy as sa

from storage.job_watch_index import (
    JOB_WATCH_OWNER_INDEX,
    JOB_WATCH_OWNER_KEY,
    JOB_WATCH_OWNER_PREDICATE,
    UNRELEASED_JOB_WATCH_INDEX,
    UNRELEASED_JOB_WATCH_PREDICATE,
)
from storage.redundant_background_indexes import REDUNDANT_BACKGROUND_INDEXES

CompatibilityClass = Literal["additive", "breaking"]
_CLASS_FIELD = "MIGRATION_COMPATIBILITY"
_MISSING = object()
_TYPES = {
    name: getattr(sa, name)
    for name in (
        "String",
        "Text",
        "Unicode",
        "UnicodeText",
        "Integer",
        "BigInteger",
        "SmallInteger",
        "Float",
        "Numeric",
        "Boolean",
        "DateTime",
        "Date",
        "LargeBinary",
    )
}
_TYPE_PARAMETERS = {
    **{name: ("length",) for name in ("String", "Text", "Unicode", "UnicodeText", "LargeBinary")},
    "Float": ("precision",),
    "Numeric": ("precision", "scale"),
    "DateTime": ("timezone",),
}
_CONSTRUCTORS = {**_TYPES, "Column": sa.Column, "text": sa.text}
_METADATA_FIELDS = {
    "revision",
    "down_revision",
    "branch_labels",
    "depends_on",
    "MIGRATION_COMPATIBILITY",
    "MIGRATION_SAFETY",
    "COMPATIBILITY_EPOCH",
}
# Frozen 0135 shapes. Only NULL checks and an equality on existing text.
_ENVELOPE_INDEXES = {
    'ix_session_envelopes_unanswered': (['expects', 'created_at', 'message_id'],
                                        'closed_at IS NULL AND answered_at IS NULL'),
    'ix_session_envelopes_answered': (['closed_at', 'created_at', 'message_id'],
                                      'closed_at IS NULL AND answered_at IS NOT NULL'),
    'ix_session_envelopes_asks': (['session_id', 'created_at', 'message_id'],
                                 "closed_at IS NULL AND answered_at IS NULL AND expects='reply'"),
}
# Frozen 0127 pair. ix_messages_scope_created still serves history and FK cascades.
REDUNDANT_MESSAGE_INDEXES = frozenset({("messages", "ix_messages_scope_unread")})
_ADDITIVE_INDEX_DROPS = REDUNDANT_BACKGROUND_INDEXES | REDUNDANT_MESSAGE_INDEXES
# Unbounded history with wide text/JSON or FTS payloads. Even a small
# partial index can read overflow pages for every row before readiness.
# Narrow session_turns and smaller session/config tables still need timing
# on a cold, large copy before merge; see sqlite-compatibility.md.
# Cover both the actual FTS5 name and the reserved messages_fts family.
_STARTUP_FTS_TABLES = frozenset({"message_search_fts", "messages_fts"})
_STARTUP_FTS_PREFIXES = tuple(name + "_" for name in _STARTUP_FTS_TABLES)
STARTUP_MIGRATION_HEAVY_TABLES = frozenset({
    "message_revisions", "messages", "agent_events", "message_deliveries", "agent_runs", "message_search_documents", "message_search_words", "payload_blobs",
    *_STARTUP_FTS_TABLES,
})
# Shallow shards see only selected old tags. Freeze the exact gh-v3.2.15rc7
# bodies from the bridge onward that predate this rule and would trip it:
# epoch transitions, history indexes and the empty payload_blobs table.
# A renamed revision or even a comment edit loses the match. Never extend
# this list for new migrations. The full-history gate still checks all edits.
_PRE_GUARD_BODIES = frozenset({
    "34a96ffc97679570fb575f0699818cf3be138f37720299f5e03381af3d7ea835",  # 0076
    "21de9f6d7fb2b8b612fe0cfecf2773e0b6760354e8c2f8a1556bd43d1083dc37",  # 0079
    "60a2e4e56c7fa8a069cc37f388384e714ea408444f4cff0d51b8c324e82b8dae",  # 0081
    "bf7ffc77d28e25ea602e32825b4179122f9c5e1560bcdec323e6fa0b49e445c1",  # 0082
    "b1b92b914f83797a72e8c10a0768459d4e84931e0f47a0850ecd278bf2d5e129",  # 0083
    "7b7a02878081d4eb067c7b857ef1d1d2d630c55ab181654c69996660c6c860c1",  # 0084
    "cad4775653d605fbbd372d62faff8ea1659c9f42c5d134dc31c4b917b5b7224e",  # 0086
    "e5bd9599e03cf8b774bc9202ca9bf3cd34c6db7f6ad2e50c6786a57b7e4faa2c",  # 0089
    "ac52341af415bd2c0611ef4ae684b7620a0f0e0e88c69b96f71734d1cc03a8b1",  # 0099
    "263d3cd359b7c88edf336d7874351770e8819f01cd54265857c300fa955b5d3b",  # 0104
    "2d0efe3bb4d5484aa12ac2017df175a9f38b692558447bef5b074550479aee7c",  # 0105
    "7dcb95b315a84ccc273028bbd525e97de5a8466cfec1404d65bc1c9a6dd6a158",  # 0107
    "1db4c6f3c4707152845bb633e636ce1bfaefe1624dc135435dd1dadb4b715215",  # 0108
    "234502b2e8accb85f69033ec44045acc66973cc0bc2b2f6240eb7f9099738aa3",  # 0110
    "aa7d18f187e13e6dd08a76bc57fa5cf23aea665fb0dbe874fe9b29aa44041c4e",  # 0115
    "fdcb0e988a9e305a0f2ffd3cc8f6367546e87a3698e71a755968e722a138dde4",  # 0120
})
_OPERATION_KWARGS = {
    "create_index": {"schema", "unique", "if_not_exists", "sqlite_where"},
    "drop_index": {"table_name", "schema", "if_exists"},
    "create_table": {"schema", "if_not_exists", "sqlite_autoincrement"},
    "add_column": {"schema"},
    "execute": set(),
}
_LITERAL_SQL = re.compile(r"(?:[-+]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][-+]?\d+)?|'(?:[^']|'')*'|NULL)\Z", re.I | re.S)


@dataclass(frozen=True)
class MigrationCompatibility:
    declared: str | None
    permitted: CompatibilityClass
    reason: str | None = None


class UnprovenMigration(ValueError):
    pass


def _literal_value(tree: ast.Module, field: str) -> object | None:
    values = []
    for statement in tree.body:
        if isinstance(statement, ast.Assign) and any(
            isinstance(target, ast.Name) and target.id == field for target in statement.targets
        ):
            values.append(statement.value)
        elif (
            isinstance(statement, ast.AnnAssign)
            and isinstance(statement.target, ast.Name)
            and statement.target.id == field
        ):
            values.append(statement.value)
    # A literal followed by +=, del, a conditional assignment or a rebinding
    # function/import is not the runtime declaration the guard claims to read.
    bindings = 0
    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and node.id == field and isinstance(node.ctx, (ast.Store, ast.Del)):
            bindings += 1
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and node.name == field:
            bindings += 1
        elif isinstance(node, ast.alias) and (node.asname or node.name.split(".")[0]) == field:
            bindings += 1
        elif isinstance(node, (ast.ExceptHandler, ast.MatchAs, ast.MatchStar)) and node.name == field:
            bindings += 1
        elif isinstance(node, ast.MatchMapping) and node.rest == field:
            bindings += 1
    if not values and not bindings:
        return _MISSING
    if len(values) == bindings == 1 and isinstance(values[0], ast.Constant):
        return values[0].value
    raise UnprovenMigration(f"{field} requires one unmodified literal declaration")


def declared_migration_epoch(source: str, *, strict: bool = False) -> int | None:
    """Read the source contract, never a mutable imported module attribute.

    Missing means no epoch boundary. CI treats malformed values as unproved;
    runtime callers use strict mode so malformed boundaries cannot be inherited.
    """
    try:
        value = _literal_value(ast.parse(source), "COMPATIBILITY_EPOCH")
        if value is _MISSING:
            return None
        if type(value) is not int or value <= 0:
            raise UnprovenMigration("COMPATIBILITY_EPOCH must be a positive literal integer")
        return value
    except (SyntaxError, UnprovenMigration):
        if strict:
            raise
        return None


def _type_value(name: str, args: list, keywords: dict):
    parameters = _TYPE_PARAMETERS.get(name, ())
    if (
        len(args) > len(parameters)
        or keywords.keys() - set(parameters)
        or set(parameters[: len(args)]) & keywords.keys()
    ):
        raise UnprovenMigration("unclassified type constructor arguments")
    values = dict(zip(parameters, args)) | keywords
    for parameter, value in values.items():
        if parameter == "timezone":
            valid = type(value) is bool
        else:
            valid = value is None or (type(value) is int and value >= (0 if parameter == "scale" else 1))
        if not valid:
            # SQLAlchemy interpolates sizes into DDL; a successful String or
            # Numeric constructor is NOT proof that a string size is safe SQL.
            raise UnprovenMigration("type sizes must be integers; timezone must be boolean")
    return _TYPES[name](*args, **keywords)


def _value(node: ast.AST):
    """Decode literals/constructors, never execute author-provided Python."""
    if (
        isinstance(node, ast.Attribute)
        and isinstance(node.value, ast.Name)
        and node.value.id == "sa"
        and node.attr in _TYPES
    ):
        return _TYPES[node.attr]
    if isinstance(node, ast.Call):
        fn = node.func
        if not (
            isinstance(fn, ast.Attribute)
            and isinstance(fn.value, ast.Name)
            and fn.value.id == "sa"
            and fn.attr in _CONSTRUCTORS
        ):
            raise UnprovenMigration("opaque SQLAlchemy constructor/helper")
        if any(keyword.arg is None for keyword in node.keywords) or len(
            {keyword.arg for keyword in node.keywords}
        ) != len(node.keywords):
            raise UnprovenMigration("expanded or duplicate keyword arguments")
        args = [_value(arg) for arg in node.args]
        keywords = {keyword.arg: _value(keyword.value) for keyword in node.keywords}
        if fn.attr in _TYPES:
            return _type_value(fn.attr, args, keywords)
        if fn.attr == "text":
            if len(args) != 1 or type(args[0]) is not str or keywords:
                raise UnprovenMigration("text requires one literal string")
            return sa.text(args[0])
        if len(args) != 2 or type(args[0]) is not str:
            raise UnprovenMigration("Column requires a literal name and an allowlisted type")
        if keywords.keys() - {"nullable", "server_default", "primary_key", "unique", "index", "autoincrement"}:
            raise UnprovenMigration("unclassified constructor option")
        if any(
            name in keywords and type(keywords[name]) is not bool
            for name in ("nullable", "primary_key", "unique", "index")
        ):
            raise UnprovenMigration("column flags must be literal booleans")
        if "autoincrement" in keywords and not (
            type(keywords["autoincrement"]) is bool or keywords["autoincrement"] in ("auto", "ignore_fk")
        ):
            raise UnprovenMigration("unclassified autoincrement option")
        return sa.Column(*args, **keywords)
    try:
        return ast.literal_eval(node)
    except (ValueError, TypeError) as exc:
        raise UnprovenMigration("non-literal operation argument") from exc


def _emitted_operations(tree: ast.Module, *, startup: bool = False) -> list[ops.MigrateOperation]:
    # Reject top-level code that could replace the op/sa bindings or execute
    # hidden work. Helpers in downgrade are irrelevant; calls from upgrade are
    # not on this allowlist even when the helper happens to look safe today.
    imports: set[str] = set()
    bindings: set[str] = set()
    for statement in tree.body:
        if isinstance(statement, ast.Import):
            if [(alias.name, alias.asname) for alias in statement.names] != [("sqlalchemy", "sa")]:
                raise UnprovenMigration("unclassified module import")
            imports.add("sa")
        elif isinstance(statement, ast.ImportFrom):
            names = [(alias.name, alias.asname) for alias in statement.names]
            if statement.level or not (
                (statement.module == "alembic" and names == [("op", None)])
                or (statement.module == "__future__" and names == [("annotations", None)])
            ):
                raise UnprovenMigration("unclassified module import")
            if statement.module == "alembic":
                imports.add("op")
        elif isinstance(statement, (ast.Assign, ast.AnnAssign)):
            value = statement.value
            try:
                ast.literal_eval(value)
            except (ValueError, TypeError) as exc:
                raise UnprovenMigration("computed module-level state") from exc
            targets = statement.targets if isinstance(statement, ast.Assign) else [statement.target]
            if (
                len(targets) != 1
                or not isinstance(targets[0], ast.Name)
                or targets[0].id not in _METADATA_FIELDS
                or targets[0].id in bindings
            ):
                raise UnprovenMigration("unclassified/rebound module name")
            bindings.add(targets[0].id)
            if isinstance(statement, ast.AnnAssign) and not (
                isinstance(statement.annotation, ast.Name) and statement.annotation.id in {"str", "int"}
            ):
                raise UnprovenMigration("unclassified metadata annotation")
        elif isinstance(statement, ast.FunctionDef):
            if statement.name not in {"upgrade", "downgrade"} or statement.name in bindings:
                raise UnprovenMigration("unclassified/rebound function name")
            bindings.add(statement.name)
            args = statement.args
            if (
                statement.decorator_list
                or args.args
                or args.posonlyargs
                or args.kwonlyargs
                or args.vararg
                or args.kwarg
            ):
                raise UnprovenMigration("migration functions must be undecorated and take no arguments")
            if statement.returns is not None and not (
                isinstance(statement.returns, ast.Constant) and statement.returns.value in (None, "None")
            ):
                raise UnprovenMigration("unclassified function annotation")
        elif not (
            isinstance(statement, ast.Expr)
            and isinstance(statement.value, ast.Constant)
            and isinstance(statement.value.value, str)
        ):
            raise UnprovenMigration("unclassified module-level work")
    if not startup and "COMPATIBILITY_EPOCH" in bindings:
        raise UnprovenMigration("an epoch boundary must be classified breaking")
    missing = {"op", "sa"} - imports
    if any(isinstance(node, ast.Name) and node.id in missing for node in ast.walk(tree)):
        raise UnprovenMigration("operation namespace was not imported")
    upgrades = [node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == "upgrade"]
    if len(upgrades) != 1:
        raise UnprovenMigration("expected one upgrade function")
    upgrade = upgrades[0]
    if len(upgrade.body) == 1 and isinstance(upgrade.body[0], ast.Pass):
        return []  # Explicit no-op, after all module and function checks.
    emitted = []
    for statement in upgrade.body:
        if (
            isinstance(statement, ast.Expr)
            and isinstance(statement.value, ast.Constant)
            and isinstance(statement.value.value, str)
        ):
            continue
        guard = None
        if isinstance(statement, ast.If) and len(statement.body) == 1 and not statement.orelse:
            guard = statement.test
            statement = statement.body[0]
        if not isinstance(statement, ast.Expr) or not isinstance(statement.value, ast.Call):
            raise UnprovenMigration("upgrade contains SQL, helpers, branching or unclassified work")
        call = statement.value
        fn = call.func
        if not (
            isinstance(fn, ast.Attribute)
            and isinstance(fn.value, ast.Name)
            and fn.value.id == "op"
            and fn.attr in _OPERATION_KWARGS
        ):
            raise UnprovenMigration("operation is not on the additive allowlist")
        if guard is not None and fn.attr != "add_column":
            raise UnprovenMigration("only add_column may inspect for its own existing column")
        if any(keyword.arg not in _OPERATION_KWARGS[fn.attr] for keyword in call.keywords) or len(
            {keyword.arg for keyword in call.keywords}
        ) != len(call.keywords):
            raise UnprovenMigration("unclassified operation option/expression")
        if fn.attr == "drop_index" and (
            any(not isinstance(arg, ast.Constant) for arg in call.args)
            or any(not isinstance(keyword.value, ast.Constant) for keyword in call.keywords)
        ):
            raise UnprovenMigration("drop_index requires literal arguments")
        # Only 0123 may embed a constructor in the index key list.
        # Decode its three keys; _operation_safe checks the entire operation.
        if (
            fn.attr == "create_index" and len(call.args) == 3
            and isinstance(call.args[0], ast.Constant) and call.args[0].value == JOB_WATCH_OWNER_INDEX
            and isinstance(call.args[2], ast.List) and len(call.args[2].elts) == 3
        ):
            keys = [_value(key) for key in call.args[2].elts]
            args = [JOB_WATCH_OWNER_INDEX, _value(call.args[1]), keys]
        else:
            args = [_value(arg) for arg in call.args]
        kwargs = {keyword.arg: _value(keyword.value) for keyword in call.keywords}
        if (
            "if_not_exists" in kwargs
            and kwargs["if_not_exists"] is not None
            and type(kwargs["if_not_exists"]) is not bool
        ):
            raise UnprovenMigration("if_not_exists must be a literal boolean")
        if fn.attr == "execute":
            if len(args) != 1 or type(args[0]) is not str:
                raise UnprovenMigration("journal DDL requires one literal SQL string")
            operation = ops.ExecuteSQLOp(args[0])
        elif fn.attr == "create_index":
            operation = ops.CreateIndexOp(*args, **kwargs)
        elif fn.attr == "drop_index":
            if type(kwargs.get("if_exists")) is not bool:
                raise UnprovenMigration("if_exists must be a literal boolean")
            operation = ops.DropIndexOp(*args, **kwargs)
        elif fn.attr == "add_column":
            operation = ops.AddColumnOp(*args, **kwargs)
            if guard is not None:
                # The exact existence check lets a head-shaped unversioned
                # database replay this operation without adding the column twice.
                expected = ast.parse(
                    f"{operation.column.name!r} not in {{column['name'] for column in "
                    f"sa.inspect(op.get_bind()).get_columns({operation.table_name!r})}}",
                    mode="eval",
                ).body
                if ast.dump(guard) != ast.dump(expected):
                    raise UnprovenMigration("add_column guard must inspect the exact target column")
        else:
            if "sqlite_autoincrement" in kwargs and not (
                (args[0], getattr(args[1], "name", None)) in (("agent_messages", "number"), ("sync_changes", "seq"))
                and kwargs["sqlite_autoincrement"] is True and isinstance(args[1], sa.Column)
                and args[1].primary_key and type(args[1].type) is sa.Integer
            ):
                raise UnprovenMigration("unclassified SQLite autoincrement table")
            operation = ops.CreateTableOp(args[0], args[1:], **kwargs)
        emitted.append(operation)
    if not emitted:
        raise UnprovenMigration("no proven additive operations")
    if any(isinstance(item, ops.CreateTableOp) and item.table_name in ("sync_state", "sync_changes") for item in emitted):
        _validate_room_journal(emitted)
    elif any(isinstance(item, ops.CreateTableOp) and item.table_name == "message_search_words" for item in emitted):
        _validate_words_copy_operations(emitted)
    elif any(isinstance(item, ops.CreateTableOp) and item.table_name == "definition_revisions" for item in emitted):
        _validate_definition_revisions_operations(emitted)
    else:
        _validate_search_journal_operations(emitted)
    return emitted


def _validate_room_journal(operations: list[ops.MigrateOperation]) -> None:
    """Only two new independent tables, their lookup indexes, seed and frozen triggers."""
    from storage.sync_schema import SEED, TRIGGERS

    tables = (
        ("sync_state", ("id", "incarnation", "floor_seq")),
        ("sync_changes", ("seq", "kind", "session_id", "entity_id", "message_type", "changed_at")),
    )
    indexes = (("ix_sync_session_seq", ["session_id", "seq"]),
               ("ix_sync_latest", ["session_id", "entity_id", "kind", "message_type"]))
    if len(operations) != 5 + len(TRIGGERS):
        raise UnprovenMigration("expected the complete room journal")
    for op, (name, names) in zip(operations[:2], tables):
        if not (isinstance(op, ops.CreateTableOp) and op.table_name == name
                and op.kw == ({"sqlite_autoincrement": True} if name == "sync_changes" else {})
                and len(op.columns) == len(names)):
            raise UnprovenMigration("unclassified room journal table")
        for col, key in zip(op.columns, names):
            integer = key in ("seq", "id", "floor_seq", "changed_at")
            if not (_column_safe(col, independent=True) and col.name == key
                    and type(col.type) is (sa.Integer if integer else sa.Text)
                    and col.primary_key is (key in ("seq", "id")) and not col.unique
                    and col.nullable is (key in ("session_id", "entity_id", "message_type"))
                    and col.server_default is None):
                raise UnprovenMigration("unclassified room journal column")
    for op, (name, keys) in zip(operations[2:4], indexes):
        if not (isinstance(op, ops.CreateIndexOp) and op.table_name == "sync_changes" and op.index_name == name
                and op.columns == keys and op.unique is False and not op.kw):
            raise UnprovenMigration("unclassified room journal index")
    for op, sql in zip(operations[4:], (SEED, *TRIGGERS)):
        if not isinstance(op, ops.ExecuteSQLOp) or " ".join(op.sqltext.split()) != sql:
            raise UnprovenMigration("unclassified room journal trigger or seed")


def _validate_search_journal_operations(operations: list[ops.MigrateOperation]) -> None:
    """Prove the only permitted trigger effects target a new independent journal.

    This is deliberately not a raw-SQL or general trigger exemption. Names,
    source columns, timing, conflict policy and complete bodies are fixed. No
    FTS module or user-defined function participates in an old binary's writes.
    """
    journal_sql = [item for item in operations if isinstance(item, ops.ExecuteSQLOp)]
    if not journal_sql:
        return
    bodies = {
        "insert": ("INSERT", ("new",)),
        "update": ("UPDATE OF id, content_text", ("old", "new")),
        "delete": ("DELETE", ("old",)),
    }
    expected = {
        " ".join((
            f"CREATE TRIGGER IF NOT EXISTS message_search_{name} AFTER {event} ON messages "
            "WHEN EXISTS (SELECT 1 FROM message_search_state WHERE id = 1) BEGIN "
            + " ".join(
                f"INSERT OR IGNORE INTO message_search_dirty (message_id) VALUES ({row}.id);"
                for row in rows
            )
            + " END"
        ).split())
        for name, (event, rows) in bodies.items()
    }
    actual = [" ".join(item.sqltext.split()) for item in journal_sql]
    if len(actual) != len(expected) or set(actual) != expected:
        raise UnprovenMigration("only the complete message-search journal trigger bundle is additive")
    states = [
        item for item in operations
        if isinstance(item, ops.CreateTableOp) and item.table_name == "message_search_state"
    ]
    if len(states) != 1 or not any(
        isinstance(column, sa.Column) and column.name == "id"
        and type(column.type) is sa.Integer and column.primary_key and not column.nullable
        for column in states[0].columns
    ):
        raise UnprovenMigration("journal activation requires its new integer-keyed state table")
    targets = [
        item for item in operations
        if isinstance(item, ops.CreateTableOp) and item.table_name == "message_search_dirty"
    ]
    if len(targets) != 1 or len(targets[0].columns) != 1:
        raise UnprovenMigration("journal requires its new independent single-column target")
    column = targets[0].columns[0]
    if not (
        isinstance(column, sa.Column) and column.name == "message_id"
        and type(column.type) is sa.Text and column.primary_key
        and not column.nullable and column.server_default is None
        and _column_safe(column, independent=True)
    ):
        raise UnprovenMigration("journal target must accept every non-null Message id")
    # A later operation must not constrain the journal or replace its key shape.
    if any(
        getattr(item, "table_name", None) == "message_search_dirty" and item is not targets[0]
        for item in operations
    ):
        raise UnprovenMigration("journal target cannot have additional operations")


_WORDS_TRIGGERS = {
    "CREATE TRIGGER IF NOT EXISTS message_search_words_insert AFTER INSERT ON messages BEGIN "
    "DELETE FROM message_search_words WHERE message_id = new.id; "
    "INSERT INTO message_search_words (message_id, text) SELECT new.id, new.content_text WHERE new.content_text != ''; END",
    "CREATE TRIGGER IF NOT EXISTS message_search_words_update AFTER UPDATE OF id, content_text ON messages "
    "WHEN old.id IS NOT new.id OR old.content_text IS NOT new.content_text BEGIN "
    "DELETE FROM message_search_words WHERE message_id IN (old.id, new.id); "
    "INSERT INTO message_search_words (message_id, text) SELECT new.id, new.content_text WHERE new.content_text != ''; END",
    "CREATE TRIGGER IF NOT EXISTS message_search_words_delete AFTER DELETE ON messages BEGIN "
    "DELETE FROM message_search_words WHERE message_id = old.id; END",
}


def _validate_words_copy_operations(operations: list[ops.MigrateOperation]) -> None:
    """Prove the second permitted trigger bundle: a new copy of the words that no write of an old binary can break.

    Each body first deletes the id it writes, so its insert meets no conflict, and the target takes every non-empty
    text. No user-defined function and no module takes part.
    """
    statements = [" ".join(item.sqltext.split()) for item in operations if isinstance(item, ops.ExecuteSQLOp)]
    if len(statements) != len(_WORDS_TRIGGERS) or set(statements) != _WORDS_TRIGGERS:
        raise UnprovenMigration("only the complete message-words trigger bundle is additive")
    touching = [item for item in operations if getattr(item, "table_name", None) == "message_search_words"]
    if len(touching) != 1 or not isinstance(touching[0], ops.CreateTableOp):
        raise UnprovenMigration("the copy requires its new independent table and nothing else on it")
    columns = {column.name: column for column in touching[0].columns if isinstance(column, sa.Column)}
    # The id numbers itself only as the one integer key.
    if len(touching[0].columns) != 3 or set(columns) != {"id", "message_id", "text"} or not (
        type(columns["id"].type) is sa.Integer and [name for name, column in columns.items() if column.primary_key] == ["id"]
        and all(type(columns[name].type) is sa.Text and columns[name].server_default is None for name in ("message_id", "text"))
        and columns["message_id"].unique and not columns["text"].unique
        and all(_column_safe(column, independent=True) for column in columns.values())
    ):
        raise UnprovenMigration("the copy must accept the id and the words of every message")
    tables = [item for item in operations if not isinstance(item, ops.ExecuteSQLOp)]
    if not all(isinstance(item, ops.CreateTableOp) for item in tables) or sorted(item.table_name for item in tables) != [
            "message_search_words", "message_search_words_state"]:
        raise UnprovenMigration("the copy comes with its own state table and nothing else")


_DEFINITION_REVISION_TRIGGERS = {
    "CREATE TRIGGER IF NOT EXISTS definition_revisions_replace BEFORE INSERT ON run_definitions BEGIN "
    "INSERT INTO definition_revisions (definition_type, revision) "
    "SELECT coalesce(old_row.definition_type, ''), 1 "
    "FROM run_definitions AS old_row "
    "WHERE old_row.id = new.id "
    "AND old_row.deleted_at IS NULL AND old_row.retired_at IS NULL "
    "AND ( new.deleted_at IS NOT NULL OR new.retired_at IS NOT NULL "
    "OR coalesce(old_row.definition_type, '') IS NOT coalesce(new.definition_type, '') ) "
    "ON CONFLICT(definition_type) DO UPDATE SET revision = revision + 1; END",
    "CREATE TRIGGER IF NOT EXISTS definition_revisions_replace_update BEFORE UPDATE OF id ON run_definitions "
    "WHEN new.id IS NOT old.id BEGIN "
    "INSERT INTO definition_revisions (definition_type, revision) "
    "SELECT coalesce(old_row.definition_type, ''), 1 "
    "FROM run_definitions AS old_row "
    "WHERE old_row.id = new.id "
    "AND old_row.deleted_at IS NULL AND old_row.retired_at IS NULL "
    "AND ( new.deleted_at IS NOT NULL OR new.retired_at IS NOT NULL "
    "OR coalesce(old_row.definition_type, '') IS NOT coalesce(new.definition_type, '') ) "
    "ON CONFLICT(definition_type) DO UPDATE SET revision = revision + 1; END",
    "CREATE TRIGGER IF NOT EXISTS definition_revisions_insert AFTER INSERT ON run_definitions "
    "WHEN new.deleted_at IS NULL AND new.retired_at IS NULL BEGIN "
    "INSERT INTO definition_revisions (definition_type, revision) VALUES (coalesce(new.definition_type, ''), 1) "
    "ON CONFLICT(definition_type) DO UPDATE SET revision = revision + 1; END",
    "CREATE TRIGGER IF NOT EXISTS definition_revisions_update AFTER UPDATE ON run_definitions "
    "WHEN (old.deleted_at IS NULL AND old.retired_at IS NULL) OR (new.deleted_at IS NULL AND new.retired_at IS NULL) BEGIN "
    "INSERT INTO definition_revisions (definition_type, revision) VALUES (coalesce(new.definition_type, ''), 1) "
    "ON CONFLICT(definition_type) DO UPDATE SET revision = revision + 1; "
    "INSERT INTO definition_revisions (definition_type, revision) "
    "SELECT coalesce(old.definition_type, ''), 1 WHERE coalesce(old.definition_type, '') IS NOT coalesce(new.definition_type, '') "
    "ON CONFLICT(definition_type) DO UPDATE SET revision = revision + 1; END",
    "CREATE TRIGGER IF NOT EXISTS definition_revisions_delete AFTER DELETE ON run_definitions "
    "WHEN old.deleted_at IS NULL AND old.retired_at IS NULL BEGIN "
    "INSERT INTO definition_revisions (definition_type, revision) VALUES (coalesce(old.definition_type, ''), 1) "
    "ON CONFLICT(definition_type) DO UPDATE SET revision = revision + 1; END",
}


def _validate_definition_revisions_operations(operations: list[ops.MigrateOperation]) -> None:
    """Prove the third permitted trigger bundle: a per-type revision counter on ``run_definitions``.

    Every body upserts a coalesced text key with an integer increment into its new
    independent table, using only core SQLite syntax so older binaries writing to
    ``run_definitions`` during rollback cannot fail.
    """
    statements = [" ".join(item.sqltext.split()) for item in operations if isinstance(item, ops.ExecuteSQLOp)]
    if len(statements) != len(_DEFINITION_REVISION_TRIGGERS) or set(statements) != _DEFINITION_REVISION_TRIGGERS:
        raise UnprovenMigration("only the complete definition-revisions trigger bundle is additive")
    tables = [item for item in operations if not isinstance(item, ops.ExecuteSQLOp)]
    if len(tables) != 1 or not isinstance(tables[0], ops.CreateTableOp) or tables[0].table_name != "definition_revisions":
        raise UnprovenMigration("definition_revisions requires its new independent table and nothing else")
    columns = {column.name: column for column in tables[0].columns if isinstance(column, sa.Column)}
    if len(tables[0].columns) != 2 or set(columns) != {"definition_type", "revision"} or not (
        type(columns["definition_type"].type) is sa.Text
        and [name for name, column in columns.items() if column.primary_key] == ["definition_type"]
        and not columns["definition_type"].nullable
        and columns["definition_type"].server_default is None
        and type(columns["revision"].type) is sa.Integer
        and not columns["revision"].nullable
        and all(_column_safe(column, independent=True) for column in columns.values())
    ):
        raise UnprovenMigration("definition_revisions must store (definition_type TEXT PK, revision INTEGER NOT NULL)")


def _column_safe(column: object, *, independent: bool) -> bool:
    if (
        not isinstance(column, sa.Column)
        or not isinstance(column.name, str)
        or not column.name
        or type(column.type) not in _TYPES.values()
        or column.foreign_keys
        or column.constraints
        or column.computed is not None
        or column.identity is not None
    ):
        return False
    if column.index or (not independent and (column.primary_key or column.unique)):
        return False
    default = column.server_default
    if default is not None:
        value = default.arg
        if isinstance(value, sa.sql.elements.TextClause):
            if not _LITERAL_SQL.fullmatch(value.text.strip()):
                return False
            non_null = value.text.strip().upper() != "NULL"
        elif isinstance(value, str):
            non_null = True  # SQLAlchemy quotes string server defaults.
        else:
            return False
    else:
        non_null = False
    return independent or bool(column.nullable) or non_null


def _operation_safe(operation: ops.MigrateOperation) -> bool:
    if isinstance(operation, ops.ExecuteSQLOp):
        # Whole-bundle validation (including the target table) ran above.
        return True
    if operation.schema is not None or type(operation.table_name) is not str or not operation.table_name:
        return False
    if isinstance(operation, ops.DropIndexOp):
        # SQLite drops by name alone. Require the exact frozen owner as well;
        # neither arbitrary non-unique drops nor other dialect options are safe.
        return (
            type(operation.index_name) is str
            and operation.if_exists is True
            and not operation.kw
            and (operation.table_name, operation.index_name) in _ADDITIVE_INDEX_DROPS
        )
    if isinstance(operation, ops.CreateIndexOp):
        # Predicates and expression keys run on old writers' INSERT/UPDATE.
        # Only the exact, literal predicates below are proven safe.
        # The predecessor cannot populate the new room id; its writes are outside
        # this exact partial constraint. No other unique index is admitted.
        if operation.unique is True:
            predicate = operation.kw.get('sqlite_where')
            return (operation.table_name == 'agent_messages' and operation.index_name == 'ix_agent_messages_room'
                    and isinstance(predicate, sa.sql.elements.TextClause) and predicate.text == 'room_message_id IS NOT NULL'
                    and all(type(key) is str for key in operation.columns)
                    and operation.columns == ['room_message_id', 'receiver_session_id'])
        if operation.unique is not False or type(operation.index_name) is not str:
            return False
        columns = operation.columns
        if not isinstance(columns, (list, tuple)) or not columns:
            return False
        if operation.index_name == JOB_WATCH_OWNER_INDEX:
            predicate = operation.kw.get("sqlite_where")
            return (
                operation.table_name == "run_definitions"
                and isinstance(predicate, sa.sql.elements.TextClause)
                and predicate.text == JOB_WATCH_OWNER_PREDICATE
                and isinstance(columns[0], sa.sql.elements.TextClause)
                and columns[0].text == JOB_WATCH_OWNER_KEY
                and all(type(column) is str for column in columns[1:])
                and columns[1:] == ["created_at", "id"]
            )
        if not all(type(column) is str and column for column in columns):
            return False
        if "sqlite_where" in operation.kw:
            predicate = operation.kw["sqlite_where"]
            if operation.table_name == 'message_todos':
                return isinstance(predicate, sa.sql.elements.TextClause) and {
                    'ix_todos_answered': (['answered_delivery_id'], 'answered_delivery_id IS NOT NULL'),
                    'ix_todos_endings': (['session_id', 'struck_at'], 'ends_topic = 1'),
                    'ix_todos_open': (['session_id'], 'struck_at IS NULL'),
                    'ix_todos_struck': (['struck_at'], 'struck_at IS NOT NULL'),
                }.get(operation.index_name) == (columns, predicate.text)
            if operation.table_name == 'agent_sessions':
                return (operation.index_name == 'ix_agent_sessions_marked' and isinstance(predicate, sa.sql.elements.TextClause)
                        and columns == ['marked_unread_at', 'id', 'scope_id', 'status', 'visibility']
                        and predicate.text == 'marked_unread_at IS NOT NULL')
            if operation.table_name == 'agent_messages':
                return isinstance(predicate, sa.sql.elements.TextClause) and {
                    'ix_agent_messages_turn': (['sender_turn_id', 'number'], 'sender_turn_id IS NOT NULL'),
                    'ix_agent_messages_operation': (['operation_key', 'sender_session_id'], 'operation_key IS NOT NULL'),
                    'ix_agent_messages_answer': (['answers'], 'answers IS NOT NULL'),
                    'ix_agent_messages_expire': (['body_until'], 'body_until IS NOT NULL'),
                }.get(operation.index_name) == (columns, predicate.text)
            if operation.table_name == 'session_envelopes':
                return (isinstance(predicate, sa.sql.elements.TextClause) and
                        _ENVELOPE_INDEXES.get(operation.index_name) == (columns, predicate.text))
            return (
                operation.table_name == "run_definitions"
                and operation.index_name == UNRELEASED_JOB_WATCH_INDEX
                and columns == ["created_at", "id"]
                and isinstance(predicate, sa.sql.elements.TextClause)
                and predicate.text == UNRELEASED_JOB_WATCH_PREDICATE
            )
        return bool(operation.index_name)
    if isinstance(operation, ops.AddColumnOp):
        return _column_safe(operation.column, independent=False) and operation.column.name.lower() not in {
            "rowid",
            "_rowid_",
            "oid",
        }
    if isinstance(operation, ops.CreateTableOp):
        return bool(operation.columns) and all(_column_safe(column, independent=True) for column in operation.columns)
    return False


def _heavy_table(name: str) -> bool:
    if not isinstance(name, str) or not name:
        raise UnprovenMigration("expected a literal table name")
    # Check each component conservatively: a quoted FTS suffix can itself
    # contain dots, and a qualified target can also quote the schema.
    for part in name.lower().split("."):
        table = part.strip().strip("\"'`[]")
        if table in STARTUP_MIGRATION_HEAVY_TABLES or table.startswith(_STARTUP_FTS_PREFIXES):
            return True
    return False


def _pre_guard_body(source: str) -> bool:
    return hashlib.sha256(source.encode("utf-8")).hexdigest() in _PRE_GUARD_BODIES


def startup_migration_problem(source: str) -> str | None:
    """Prove bounded startup work even for a declared breaking migration.

    Use a positive grammar rather than trying to extract targets from
    arbitrary SQL. Connection calls, Index.create(), batch operations,
    helpers and SQL outside the exact journal trigger bundle fail closed.
    """
    if _pre_guard_body(source):
        return None
    try:
        operations = _emitted_operations(ast.parse(source), startup=True)
        for operation in operations:
            if isinstance(operation, ops.ExecuteSQLOp):
                continue  # Exact SQL and effects checked by _validate_search_journal_operations.
            # Independent literal columns can only create an empty table (or
            # leave it alone). Never assume it is empty for a subsequent index.
            if _heavy_table(operation.table_name) and not (
                isinstance(operation, (ops.CreateTableOp, ops.AddColumnOp, ops.DropIndexOp)) and _operation_safe(operation)
            ):
                return f"unproven operation on heavy table {operation.table_name!r}"
    except (SyntaxError, TypeError, ValueError, IndexError, AttributeError, sa.exc.ArgumentError) as exc:
        return str(exc)
    return None


def classify_migration_source(source: str) -> MigrationCompatibility:
    """Return the mechanically permitted class; uncertainty always means breaking."""
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return MigrationCompatibility(None, "breaking", "invalid Python source")
    try:
        value = _literal_value(tree, _CLASS_FIELD)
    except UnprovenMigration as exc:
        return MigrationCompatibility(None, "breaking", str(exc))
    declaration = value if type(value) is str else None
    if declaration != "additive":
        return MigrationCompatibility(
            declaration, "breaking", None if declaration == "breaking" else "missing/unknown literal classification"
        )
    try:
        operations = _emitted_operations(tree)
        # Preserve no-copy admission for shipped indexes without relaxing
        # the additive proof for any operation, including historical ones.
        if not _pre_guard_body(source) and any(
            isinstance(op, ops.CreateIndexOp) and _heavy_table(op.table_name) for op in operations
        ):
            raise UnprovenMigration("startup index build on a heavy table")
        if not all(_operation_safe(operation) for operation in operations):
            raise UnprovenMigration("emitted operation changes accepted writes or is not proven independent")
    except (UnprovenMigration, TypeError, ValueError, IndexError, AttributeError, sa.exc.ArgumentError) as exc:
        return MigrationCompatibility(declaration, "breaking", str(exc))
    return MigrationCompatibility(declaration, "additive")


def classify_migration(path: str | Path) -> MigrationCompatibility:
    return classify_migration_source(Path(path).read_text(encoding="utf-8"))
