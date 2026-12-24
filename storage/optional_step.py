"""Optional work under an existing SQLite writer, never a transaction opener."""

from contextlib import contextmanager
from uuid import uuid4

from sqlalchemy.engine import Connection

from storage.message_revisions import rollback_guard


class StepFailed(Exception):
    """Safe to log and continue: the step made no changes and the writer survived."""


@contextmanager
def optional_step(conn: Connection):
    # SQLAlchemy deactivates a nested transaction even when RELEASE fails.
    # Own the name so we can still undo by name, including in nested steps.
    if not conn.connection.driver_connection.in_transaction:
        raise RuntimeError("optional step requires an outer write")
    lost_write = rollback_guard(conn)
    name = f"optional_{uuid4().hex}"
    opened = False
    try:
        conn.exec_driver_sql(f"SAVEPOINT {name}")
        opened = True
        yield
        conn.exec_driver_sql(f"RELEASE SAVEPOINT {name}")
    except Exception as exc:
        if lost_write():
            raise
        if opened:
            # A failed cleanup (including ambiguous RELEASE) must escape.
            conn.exec_driver_sql(f"ROLLBACK TO SAVEPOINT {name}")
            conn.exec_driver_sql(f"RELEASE SAVEPOINT {name}")
        raise StepFailed from exc
