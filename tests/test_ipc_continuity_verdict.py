"""Pure verdict tests. No product process, SDK, network, installer or Desktop."""

import sqlite3
import subprocess
from unittest.mock import Mock

import pytest

from scripts.ipc_row import probe
from scripts.ipc_row.witness import Failure, Row, inspect_turn, readback


OLD = [50, "3.2.15rc22"]
NEW = [51, "3.2.15rc23"]


def timeline():
    return [
        [1, "terminal", 31, None, None, OLD[1], OLD, OLD, "ok", 200],
        [2, "agent", 32, "sid", 50, OLD[1], OLD, OLD, "ok", 200],
        [3, "terminal", 31, None, None, OLD[1], None, None, "gap", None],
        [4, "terminal", 31, None, None, OLD[1], None, NEW, "ok", 200],
        [5, "agent", 33, "sid", 51, OLD[1], NEW, NEW, "ok", 200],
        [6, "terminal", 31, None, None, OLD[1], NEW, NEW, "ok", 200],
        [7, "agent", 34, "sid", 51, OLD[1], NEW, NEW, "ok", 200],
    ]


def test_counts_only_fresh_reads_from_the_expected_process_and_turn():
    rows = timeline()
    assert readback(rows[:2], 31, "sid", OLD, OLD, 0) == {"agent": 1, "terminal": 1, "gaps": 0}
    assert readback(rows, 31, "sid", OLD, NEW, 6) == {"agent": 1, "terminal": 1, "gaps": 1}


@pytest.mark.parametrize("row,column,value,reason", [
    (2, 8, "refused", "refused"),
    (3, 9, 401, "refused"),
    (1, 8, "error", "probe_failed"),
    (2, 6, NEW, "unexpected_gap"),
    (4, 5, NEW[1], "client_changed"),
    (5, 2, 40, "terminal_changed"),
    (6, 2, 32, "agent_changed"),
    (6, 3, "another", "agent_changed"),
    (6, 4, 50, "orphan"),
    (6, 7, [99, NEW[1]], "unexpected_service"),
])
def test_refusals_and_false_positives_are_fatal_even_if_later_calls_pass(row, column, value, reason):
    rows = timeline()
    rows[row][column] = value
    with pytest.raises(Failure, match=reason):
        readback(rows, 31, "sid", OLD, NEW, 6)


def test_turn_readback_cannot_accept_two_turns_in_one_session(tmp_path):
    path = tmp_path / "state.db"
    with sqlite3.connect(path) as db:
        db.executescript("""
            CREATE TABLE agent_runs(id, session_id, agent_name, status);
            CREATE TABLE session_turns(id, session_id, state, terminal_outcome);
            INSERT INTO agent_runs VALUES('run','sid','ipc-row','running');
            INSERT INTO session_turns VALUES('turn','sid','active',NULL);
        """)
        assert inspect_turn(path, "sid", "run") == ("turn", "active", None, "running")
        db.executescript("INSERT INTO session_turns VALUES('other','sid','active',NULL);")
        with pytest.raises(Failure, match="identity"):
            inspect_turn(path, "sid", "run")
    db.close()


@pytest.mark.parametrize("reply,error", [(None, RuntimeError), ((401, b""), probe.Refused)])
def test_an_attempted_dispatch_cannot_become_a_gap_or_fallback(reply, error, monkeypatch):
    fast, record = Mock(), Mock()
    fast._post_unix_json.return_value = reply
    fast._try_fast_dispatch.side_effect = lambda argv: fast._post_unix_json("socket", "path", {})
    monkeypatch.setattr(probe.runpy, "run_path", lambda *a, **k: fast._try_fast_dispatch([]))
    with pytest.raises(error):
        probe.dispatch("unused", fast, record)
    if reply:
        record.assert_called_once_with("refused", 401)
    else:
        record.assert_not_called()


def test_retiring_service_zero_byte_disconnect_requires_independent_stop():
    rows = timeline()
    rows[2][6] = OLD
    assert readback(rows, 31, "sid", OLD, NEW, 6)["gaps"] == 1
    rows[2][7] = OLD
    with pytest.raises(Failure, match="unexpected_gap"):
        readback(rows, 31, "sid", OLD, NEW, 6)


@pytest.mark.parametrize("chunk,error", [(b"", probe.Disconnected), (b"HTTP/1.1 401", RuntimeError)])
def test_only_zero_bytes_can_be_a_disconnect(monkeypatch, chunk, error):
    class Transport:
        def connect(self, address):
            pass

        def recv(self, size):
            return chunk

    def post(*args):
        sock = probe.socket.socket()
        sock.connect("unused")
        sock.recv(100)
        return None

    fast = Mock()
    fast._post_unix_json = post
    fast._try_fast_dispatch.side_effect = lambda argv: fast._post_unix_json()
    monkeypatch.setattr(probe.socket, "socket", Transport)
    monkeypatch.setattr(probe.runpy, "run_path", lambda *a, **k: fast._try_fast_dispatch([]))
    with pytest.raises(error):
        probe.dispatch("unused", fast, Mock())
    assert probe.socket.socket is Transport


def test_teardown_reaps_even_an_unresponsive_terminal(tmp_path):
    row = Row(tmp_path, {"HOME": str(tmp_path), "AVIBE_HOME": str(tmp_path / ".avibe"), "PATH": ""}, OLD[1])
    row.terminal = Mock()
    row.terminal.poll.return_value = None
    row.terminal.wait.side_effect = [subprocess.TimeoutExpired("probe", 5), -9]
    row.close()
    row.terminal.terminate.assert_called_once()
    row.terminal.kill.assert_called_once()
    assert row.terminal.wait.call_count == 2
