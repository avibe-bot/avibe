"""Before a red scene's service is stopped, its state goes into the job's log. Everything in these homes is made up."""

import contextlib
import subprocess
import sys
import time
import traceback

_STATE = """
import sqlite3, sys
db = sqlite3.connect("file:" + sys.argv[1] + "?mode=ro", uri=True)
for table, columns, order in (
    ("session_turns", "id, state, start_receipt_outcome, terminal_outcome, settled_by, created_at, started_at, terminal_at", "created_at"),
    ("message_deliveries", "id, state, turn_id, current_attempt_kind, current_receipt_outcome, submitted_at, retired_at, dispatch_text", "submitted_at"),
    ("messages", "id, type, created_at, substr(content_text, 1, 300)", "created_at"),
):
    for row in db.execute(f"select {columns} from {table} order by {order} desc limit 40"):
        print("EVIDENCE", table, row)
"""


@contextlib.contextmanager
def kept(app, name):
    """Use inside the ``with`` of the app, so that its processes still run when a line fails."""
    try:
        yield
    except BaseException:
        print(f"EVIDENCE {name} red at", time.strftime("%H:%M:%S", time.gmtime()), "UTC", flush=True)
        traceback.print_exc()
        try:
            state = subprocess.run([sys.executable, "-c", _STATE, str(app.avibe_home / "state" / "vibe.sqlite")],
                                   capture_output=True, text=True, timeout=60)
            print(state.stdout, state.stderr[-600:], app.diagnostics(), sep="\n", flush=True)
        except Exception as error:  # A gap is told, and the scene's own failure stays the failure.
            print("EVIDENCE missing:", repr(error), flush=True)
        raise
