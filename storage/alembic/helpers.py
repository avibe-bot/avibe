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
    """Return the set of named indexes on *table_name*, or empty if missing."""
    inspector = sa.inspect(bind)
    if not inspector.has_table(table_name):
        return set()
    return {
        str(index["name"])
        for index in inspector.get_indexes(table_name)
        if index.get("name")
    }
