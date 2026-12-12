"""Shared SQLAlchemy schema introspection helpers for Alembic migrations."""

from __future__ import annotations

from typing import Union

import sqlalchemy as sa
from sqlalchemy.engine import Connection, Engine

__all__ = ["column_names", "index_names", "table_exists"]

Bind = Union[Connection, Engine]


def table_exists(bind: Bind, table_name: str) -> bool:
    """Return True if *table_name* exists on *bind*."""
    return sa.inspect(bind).has_table(table_name)


def column_names(bind: Bind, table_name: str) -> set[str]:
    """Return the set of column names for *table_name*, or empty if missing."""
    inspector = sa.inspect(bind)
    if not inspector.has_table(table_name):
        return set()
    return {str(column["name"]) for column in inspector.get_columns(table_name)}


def index_names(bind: Bind, table_name: str) -> set[str]:
    """Return the set of named indexes on *table_name*, or empty if missing.

    On SQLite, queries ``sqlite_master`` directly (``sql IS NOT NULL``) so
    expression-based and partial indexes are included without SQLAlchemy
    reflection warnings while internal ``sqlite_autoindex_*`` entries are
    excluded.
    """
    inspector = sa.inspect(bind)
    if not inspector.has_table(table_name):
        return set()
    if bind.dialect.name == "sqlite":
        query = sa.text(
            "SELECT name FROM sqlite_master "
            "WHERE type = 'index' AND tbl_name = :table_name AND sql IS NOT NULL"
        )
        if isinstance(bind, Connection):
            rows = bind.execute(query, {"table_name": table_name}).scalars()
            return {str(name) for name in rows if name}
        with bind.connect() as conn:
            rows = conn.execute(query, {"table_name": table_name}).scalars()
            return {str(name) for name in rows if name}
    return {
        str(index["name"])
        for index in inspector.get_indexes(table_name)
        if index.get("name")
    }
