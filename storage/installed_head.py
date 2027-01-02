"""Positive proof only for the installed post-cut head, never a migration planner."""
from __future__ import annotations

import ast
from functools import lru_cache
from hashlib import sha256
import os
from pathlib import Path
import re
import sqlite3
import sys

# Freeze the reviewed history (including its merge, bridge and one epoch-4
# device cut) by *content*, not a filename or highest revision number. Arbitrary
# Python in historical modules is not amenable to a sound metadata regex.
# A changed prefix or an unfamiliar successor just uses Alembic as usual.
_PREFIX = '20261221_0136'
_PREFIX_DIGEST = 'f28d9597d6b2a76667cc2fa60a79d60ad09ee758b008edc64a425584e57b71d6'
HEAD_EPOCH = 4


def _simple_successor(source: bytes, parent: str, revision: str) -> bool:
    """Only straight-line declarations, with no executable defaults or decorators."""
    fields = {}
    try:
        # Match the epoch reader, not Python's permissive source encoding detection.
        tree = ast.parse(source.decode('utf-8'))
        compile(tree, '<migration>', 'exec', dont_inherit=True)
    except (UnicodeDecodeError, SyntaxError):
        return False
    # The strict epoch reader rejects even a nested rebinding. Do not
    # silently inherit the prefix epoch when it would reject a declaration.
    if any((isinstance(n, ast.Name) and n.id == 'COMPATIBILITY_EPOCH')
           or getattr(n, 'name', None) == 'COMPATIBILITY_EPOCH'
           or isinstance(n, ast.alias) and (n.asname or n.name.split('.')[0]) == 'COMPATIBILITY_EPOCH'
           or isinstance(n, ast.MatchMapping) and n.rest == 'COMPATIBILITY_EPOCH'
           for n in ast.walk(tree)):
        return False
    for node in tree.body:
        if isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant):
            continue
        if isinstance(node, (ast.Import, ast.ImportFrom)) and ast.unparse(node) in (
            'from __future__ import annotations', 'from alembic import op', 'import sqlalchemy as sa',
        ):
            continue
        if isinstance(node, ast.FunctionDef) and node.name in ('upgrade', 'downgrade'):
            if (node.decorator_list or getattr(node, 'type_params', ()) or ast.unparse(node.args)
                    or (node.returns is not None and ast.unparse(node.returns) != 'None')):
                return False
            continue
        if not (isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name)
                and isinstance(node.value, ast.Constant)):
            return False
        key = node.targets[0].id
        if key in fields or key not in ('revision', 'down_revision', 'branch_labels', 'depends_on',
                                        'MIGRATION_SAFETY', 'MIGRATION_COMPATIBILITY'):
            return False
        fields[key] = node.value.value
    return (fields.get('revision') == revision and fields.get('down_revision') == parent
            and fields.get('branch_labels', False) is None and fields.get('depends_on', False) is None)


@lru_cache(maxsize=4)
def installed_head(versions: Path, fingerprint: tuple) -> str | None:
    """Prove one linear extension of the known graph; reject even a second root."""
    history = sha256()
    head = _PREFIX
    for name, *_ in fingerprint:
        if name == '__init__.py':  # Alembic ignores this file.
            continue
        if not re.fullmatch(r'[0-9]{8}_[0-9]{4}_\w+\.py', name):
            return None
        revision = name[:13]
        source = (versions / name).read_bytes()
        if revision <= _PREFIX:
            history.update(name.encode() + b'\0' + sha256(source.replace(b'\r\n', b'\n')).digest())
        elif revision > head and _simple_successor(source, head, revision):
            head = revision
        else:
            return None
    return head if history.hexdigest() == _PREFIX_DIGEST else None


def versions_fingerprint(versions_dir: Path) -> tuple[tuple[str, int, int, int, int, int], ...]:
    entries: list[tuple[str, int, int, int, int, int]] = []
    with os.scandir(versions_dir) as it:
        for entry in it:
            if entry.name.endswith(".py") and entry.is_file():
                st = entry.stat()
                entries.append(
                    (entry.name, st.st_mtime_ns, st.st_ctime_ns, st.st_size, st.st_dev, st.st_ino)
                )
    entries.sort()
    return tuple(entries)


def has_exact_stamp(db: sqlite3.Connection, head: str) -> bool:
    return bool(
        db.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name='alembic_version'").fetchone()
        and [row[0] for row in db.execute('SELECT version_num FROM alembic_version LIMIT 2')] == [head]
    )


def matches_unpatched_startup_head(db: sqlite3.Connection, path: Path) -> bool:
    """Fast-path physical post-cut head match without loading SQLAlchemy/Alembic.

    Only applies when neither ``alembic`` nor ``storage.migrations`` has been
    imported into this interpreter (so no test or caller could have patched the
    migration graph or config helpers).
    """
    from core import device_channel_release
    from storage.compatibility import read_compatibility_epoch
    from storage.registry_binding import RegistryBinding

    if not device_channel_release.SHIPS_V1 or 'alembic' in sys.modules or 'storage.migrations' in sys.modules:
        return False
    versions = Path(__file__).resolve().parent / 'alembic' / 'versions'
    try:
        head = installed_head(versions, versions_fingerprint(versions))
    except (OSError, SyntaxError, ValueError, RecursionError):
        return False
    if not head:
        return False
    RegistryBinding(path).check()
    return has_exact_stamp(db, head) and read_compatibility_epoch(db) == HEAD_EPOCH


def unpatched_sealing_epochs() -> tuple[int, int] | None:
    """Return ``(parent_epoch, sealed_epoch)`` for the proven unpatched graph without Alembic."""
    from core import device_channel_release

    if not device_channel_release.SHIPS_V1 or 'alembic' in sys.modules or 'storage.migrations' in sys.modules:
        return None
    versions = Path(__file__).resolve().parent / 'alembic' / 'versions'
    try:
        head = installed_head(versions, versions_fingerprint(versions))
    except (OSError, SyntaxError, ValueError, RecursionError):
        return None
    if not head:
        return None
    return (3, HEAD_EPOCH)
