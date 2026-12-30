"""Run by the installed service's own Python, the service stopped: the one real Turn of a chat, cloned until the chat has so many entries, and a condensed point behind every thousand entries, as a long chat has them.

    python grow.py SESSION ENTRIES CHARACTERS      (AVIBE_HOME names the home)
"""
import asyncio
from datetime import datetime, timedelta, timezone
import json
import random
import sqlite3
import sys

from config import paths
from storage.agent_transcript import SQLiteTranscriptStore
from storage.db import create_sqlite_engine

SID, ENTRIES, CHARS = sys.argv[1], int(sys.argv[2]), int(sys.argv[3])
db = paths.get_sqlite_state_path()
c = sqlite3.connect(db, isolation_level=None)
c.execute("PRAGMA foreign_keys=OFF")
c.execute("PRAGMA synchronous=OFF")
c.row_factory = sqlite3.Row
print("triggers", [r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='trigger'")])
turn = c.execute("SELECT * FROM session_turns WHERE session_id=? ORDER BY created_at LIMIT 1", (SID,)).fetchone()
rows = sorted([("messages", dict(r)) for r in c.execute("SELECT * FROM messages WHERE session_id=? AND context_seq IS NOT NULL", (SID,))]
              + [("agent_events", dict(r)) for r in c.execute("SELECT * FROM agent_events WHERE session_id=? AND context_seq IS NOT NULL", (SID,))], key=lambda x: x[1]["context_seq"])
print("the real Turn", [(t[:8], r.get("author") or r.get("event_type"), len(r["content_json"])) for t, r in rows])
assert rows[0][0] == "messages" and rows[0][1]["author"] == "user" and turn["id"] in json.dumps([r for _, r in rows])
rng = random.Random(7)
words = [f"{rng.randrange(16 ** 7):07x}" for _ in range(4000)]
filler = lambda n: " ".join(rng.choices(words, k=n // 8 + 1))[:n]  # noqa: E731
seq, k, start = rows[-1][1]["context_seq"], 0, datetime.now(timezone.utc)
turns = (ENTRIES - len(rows)) // len(rows) + 1


def put(table, row):
    c.execute(f"INSERT INTO {table} ({','.join(row)}) VALUES ({','.join('?' * len(row))})", tuple(row.values()))


store, first, points = SQLiteTranscriptStore(create_sqlite_engine(db)), 0, 0


def point():
    """The store writes it itself; it has the next number."""
    said = "The shop has sold awnings all year. Nothing is open."
    asyncio.run(store.append_payload(SID, "compaction", dict(
        version=1, mode="normal", reason="threshold", summary=said, checkpoint=said, state=[], first_kept_seq=first, summarized_to_seq=first - 1, files_read=[], files_read_omitted=False,
        files_modified=[], files_modified_omitted=False, skills=[], skills_omitted=False, tokens_before=300000, tokens_after_estimate=3000, threshold=900000, kept_inputs=[], mind=said, mind_truncated=False, memo=[], skills_carried=[])))


c.execute("BEGIN")
for n in range(turns):
    if n and n % max(1, 1000 // len(rows)) == 0:
        c.execute("COMMIT")
        point()
        seq, points = seq + 1, points + 1
        c.execute("BEGIN")
    tid, first = f"turn_old{n:06d}", seq + 1
    at = (start - timedelta(seconds=30 * (turns - n))).isoformat(timespec="microseconds")
    put("session_turns", {**dict(turn), "id": tid, **{key: at for key in turn.keys() if key.endswith("_at") and turn[key]}, **{key: f"{turn[key]}-{n}" for key in ("initial_delivery_id", "start_attempt_id", "runtime_turn_id", "native_turn_id", "control_attempt_id") if turn[key]}})
    for table, row in rows:
        seq += 1
        k += 1
        new = json.loads(json.dumps(row).replace(turn["id"], tid))
        new.update(id=f"old{k:08d}", context_seq=seq, created_at=at)
        if "native_message_id" in new:
            new["native_message_id"] = None
        if table == "messages" and new["author"] == "agent" and '"tool_call"' in new["content_json"] and (more := CHARS - len(new["content_json"])) > 0:
            body = json.loads(new["content_json"])
            for block in body["model"]["message"]["content"]:
                if "arguments" in block:
                    said = block["arguments"]
                    block["arguments"] = {**said, "command": said["command"] + " # " + filler(more)} if isinstance(said, dict) else json.dumps({**json.loads(said), "note": filler(more)})
            new["content_json"] = json.dumps(body, ensure_ascii=False)
        put(table, new)
c.execute("COMMIT")
if "scatter" in sys.argv[4:]:
    # As in a file that many chats write to: no two neighbours of this chat lie side by side. The rows stay what they are, only their place changes.
    c.execute("PRAGMA temp_store=MEMORY")
    c.execute("BEGIN")
    c.execute("CREATE TEMP TABLE away AS SELECT * FROM messages WHERE id LIKE 'old%' ORDER BY random()")
    c.execute("DELETE FROM messages WHERE id LIKE 'old%'")
    c.execute("INSERT INTO messages SELECT * FROM away")
    c.execute("COMMIT")
    c.execute("DROP TABLE away")
    c.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    print("the rows of this chat are scattered through the file")
size = c.execute("SELECT count(*), sum(length(content_json)), avg(length(content_json)) FROM messages WHERE session_id=? AND author='agent' AND context_seq IS NOT NULL", (SID,)).fetchone()
c.close()
point()
seq, points = seq + 1, points + 1
kept = asyncio.run(store.load_for_run(SID))
print(f"GROWN: {turns + 1} Turns, {seq} entries, {points} condensed points; {size[0]} texts of the Agent, {size[2]:.0f} characters each, {size[1] / 1e6:.0f} MB; the database {db.stat().st_size / 1e6:.0f} MB; the model reads the last {len(kept.entries)} entries")
