"""Run Desktop's actual bundled-Python origin check, without a Desktop build or service."""
from __future__ import annotations

import ast
from collections import namedtuple
from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
import socket
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock

import psutil
import pytest

from vibe import runtime


@pytest.fixture
def verify(monkeypatch, tmp_path):
    launcher = Path(__file__).parents[1] / "desktop/runtime-host/src/launcher.rs"
    raw = launcher.read_text().split("const VERIFY_ORIGIN_OWNER_SCRIPT: &str = concat!(", 1)[1].split("\n);", 1)[0]
    script = compile("".join(ast.literal_eval(f"({raw})")), str(launcher), "exec")
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    monkeypatch.setattr(runtime, "pid_alive", lambda pid: True)
    monkeypatch.setattr(runtime, "service_instance_lock_available", lambda: (False, os.getpid()))
    monkeypatch.setattr(runtime, "service_instance_running", lambda pid: True)
    monkeypatch.setattr(runtime, "_process_home_matches_current", lambda proc, **kwargs: True)

    def run(host="127.0.0.1", port=5123, platform="darwin"):
        monkeypatch.setenv("AVIBE_VERIFY_HOST", host)
        monkeypatch.setenv("AVIBE_VERIFY_PORT", str(port))
        with monkeypatch.context() as patch, pytest.raises(SystemExit) as exit_status:
            patch.setattr(sys, "platform", platform)
            exec(script, {})
        return exit_status.value.code

    return run


Addr = namedtuple("Addr", "ip port")


@pytest.fixture
def origin(monkeypatch):
    holder = Mock(pid=os.getpid())
    ui = Mock(pid=holder.pid + 1)
    unrelated = Mock(pid=holder.pid + 2)
    for proc in (holder, ui):
        proc.net_connections.return_value = []
        proc.is_running.return_value = True
        proc.uids.return_value = SimpleNamespace(effective=1000)
    ui.cmdline.return_value = ["python", "-c", "from vibe.ui_server import run_ui_server; run_ui_server()"]
    unrelated.net_connections.side_effect = psutil.AccessDenied()
    monkeypatch.setattr(os, "geteuid", lambda: 1000, raising=False)
    monkeypatch.setattr(os, "getpgid", lambda pid: pid, raising=False)
    monkeypatch.setattr(psutil, "net_connections", Mock(side_effect=psutil.AccessDenied()))
    monkeypatch.setattr(psutil, "process_iter", Mock(return_value=[holder, ui, unrelated]))
    monkeypatch.setattr(psutil, "Process", {p.pid: p for p in (holder, ui, unrelated)}.__getitem__)
    monkeypatch.setattr(runtime, "_read_pid_file", lambda path: ui.pid)
    record = SimpleNamespace(pid=ui.pid, start_token="original")
    monkeypatch.setattr(runtime._RuntimePidRecord, "read", Mock(return_value=record))
    monkeypatch.setattr(runtime, "process_start_token", lambda pid: "original")
    listener = SimpleNamespace(status="LISTEN", laddr=Addr("0.0.0.0", 5123))
    accepted = SimpleNamespace(status="ESTABLISHED", laddr=Addr("127.0.0.1", 5123), raddr=Addr("127.0.0.1", 60000))
    ui.net_connections.return_value = [listener, accepted]
    client = MagicMock()
    client.__enter__.return_value = client
    client.getsockname.return_value = tuple(accepted.raddr)
    client.getpeername.return_value = tuple(accepted.laddr)
    monkeypatch.setattr(socket, "create_connection", Mock(return_value=client))
    table = SimpleNamespace(stdout="Active Internet connections (including servers)\nProto Recv-Q Send-Q  Local Address  Foreign Address  (state)\ntcp4 0 0 *.5123 *.* LISTEN\n", stderr="")
    monkeypatch.setattr(subprocess, "run", Mock(return_value=table))
    monkeypatch.setattr(runtime.time, "sleep", Mock())
    return SimpleNamespace(holder=holder, ui=ui, unrelated=unrelated, listener=listener, accepted=accepted,
                           client=client, table=table, record=record)


def test_wildcard_accepted_by_our_ui_despite_access_denied_elsewhere(verify, origin):
    assert verify() == 0
    origin.unrelated.net_connections.assert_called_once()  # the scan was incomplete
    assert socket.create_connection.call_args.args[0] == ("127.0.0.1", 5123)
    assert 0 < socket.create_connection.call_args.kwargs["timeout"] <= 1
    origin.client.__exit__.assert_called_once()


@pytest.mark.parametrize("failure", [FileNotFoundError(), subprocess.TimeoutExpired("netstat", 2), subprocess.CalledProcessError(1, "netstat")])
def test_kernel_table_failure_closes_probe_and_refuses(verify, origin, failure):
    subprocess.run.side_effect = failure
    assert verify() == 4
    assert subprocess.run.call_args.args[0] == ["/usr/sbin/netstat", "-anWl", "-p", "tcp"]  # keep long IPv6 literals intact
    assert 0 < subprocess.run.call_args.kwargs["timeout"] <= 2 and subprocess.run.call_args.kwargs["check"]
    origin.client.__exit__.assert_called_once()


@pytest.mark.parametrize("bad_row", [
    "Some tcp sockets may have been created.", "tcp4 0 0 *.5123 *.* UNKNOWN", "truncated",
    "tcp6 0 0 *.9123 *.* UNKNOWN", "tcp4 0 0 *.* *.* LISTEN", "tcp4 0 0 *.* 127.0.0.1.99 CLOSED",
    "invalid 0 0 *.* *.* CLOSED", "tcp6 0 bad *.* *.* CLOSED", "tcp4 0 0 *.+123 *.* LISTEN",
    "tcp4 0 0 *.１２３ *.* LISTEN", "tcp4 0 0 malformed.234 *.* LISTEN", "tcp4 0 0 *.234 127.0.0.1.99 LISTEN",
])
def test_unrecognized_table_never_hides_a_competitor(verify, origin, bad_row):
    origin.table.stdout += bad_row + "\n"
    assert verify() == 4
    origin.client.__exit__.assert_called_once()


@pytest.mark.parametrize("case, code", [("exact", 0), ("exact-foreign", 4), ("complete-wildcard", 0),
                                      ("unattributed", 4), ("multiple", 4), ("no-listener", 4)])
def test_macos_other_scan_decisions_never_probe(verify, origin, case, code):
    if case == "exact":
        origin.listener.laddr = Addr("127.0.0.1", 5123)
    elif case == "exact-foreign":
        origin.unrelated.net_connections.side_effect = None
        origin.unrelated.net_connections.return_value = [SimpleNamespace(status="LISTEN", laddr=Addr("127.0.0.1", 5123))]
        origin.unrelated.ppid.return_value = 1
        origin.holder.ppid.return_value = 1
    elif case == "complete-wildcard":
        psutil.process_iter.return_value = [origin.holder, origin.ui]
    elif case == "unattributed":
        psutil.net_connections.side_effect = None
        psutil.net_connections.return_value = [origin.listener]
    elif case == "multiple":
        origin.holder.net_connections.return_value = [origin.listener]
    else:
        origin.ui.net_connections.return_value = []
    assert verify() == code
    socket.create_connection.assert_not_called()
    subprocess.run.assert_not_called()


def test_other_ports_and_unbound_sockets_cannot_compete(verify, origin):
    origin.table.stdout += "tcp4 0 0 *.* *.* CLOSED\ntcp6 0 0 *.* *.* CLOSED\ntcp6 0 0 *.9123 *.* LISTEN\n"
    assert verify() == 0


@pytest.mark.parametrize("platform", ["win32", "linux"])
def test_other_platforms_still_refuse_incomplete_wildcard_scan(verify, origin, platform):
    assert verify(platform=platform) == 4
    socket.create_connection.assert_not_called()


@pytest.mark.parametrize("extra", ["*.5123", "127.0.0.1.5123", "::ffff:127.0.0.1.5123", "unknown.5123"])
def test_even_an_own_accept_does_not_excuse_a_second_listener(verify, origin, extra):
    origin.table.stdout += f"tcp4 0 0 {extra} *.* LISTEN\n"
    assert verify() != 0


@pytest.mark.parametrize("field, wrong", [
    ("laddr", Addr("127.0.0.2", 5123)), ("laddr", Addr("127.0.0.1", 5124)),
    ("raddr", Addr("127.0.0.2", 60000)), ("raddr", Addr("127.0.0.1", 60001)),
    ("status", "CLOSE_WAIT"),
])
def test_proxy_or_foreign_accept_is_not_the_probed_socket(verify, origin, field, wrong):
    setattr(origin.accepted, field, wrong)
    assert verify() != 0


@pytest.mark.parametrize("failure", ["other-user", "other-home", "reused-ui", "changed-lock", "reused-lock", "changed-ui", "listener-closed", "no-table", "table-warning", "denied", "timeout"])
def test_missing_or_stale_proof_refuses(verify, origin, monkeypatch, failure):
    if failure == "other-user":
        origin.ui.uids.return_value.effective = 1001
    elif failure == "other-home":
        monkeypatch.setattr(runtime, "_process_home_matches_current", lambda proc, **kw: proc != origin.ui)
    elif failure == "reused-ui":
        origin.record.start_token = "stale"
    elif failure == "changed-lock":
        monkeypatch.setattr(runtime, "service_instance_lock_available", Mock(side_effect=[(False, origin.holder.pid), (False, 42)]))
    elif failure == "reused-lock":
        origin.holder.is_running.return_value = False
    elif failure == "changed-ui":
        runtime._RuntimePidRecord.read.side_effect = [origin.record, None]
    elif failure == "listener-closed":
        origin.ui.net_connections.return_value = [origin.accepted]
    elif failure == "no-table":
        origin.table.stdout = ""
    elif failure == "table-warning":
        origin.table.stderr = "incomplete snapshot"
    elif failure == "denied":
        origin.ui.net_connections.side_effect = psutil.AccessDenied()
    elif failure == "timeout":
        socket.create_connection.side_effect = TimeoutError()
    assert verify() != 0


@pytest.mark.parametrize("failure", ["wrong-peer", "not-running", "changed-home"])
def test_reject_changed_peer_phase_or_home(verify, origin, monkeypatch, failure):
    if failure == "wrong-peer":
        origin.client.getpeername.return_value = ("127.0.0.1", 5124)
    elif failure == "not-running":
        monkeypatch.setattr(runtime, "service_instance_running", lambda pid: False)
    else:
        monkeypatch.setattr(runtime, "_process_home_matches_current", lambda proc, **kw: not subprocess.run.called)
    assert verify() == 4
    origin.client.__exit__.assert_called_once()
    if failure != "wrong-peer":
        subprocess.run.assert_called_once()


def test_only_a_consistent_kernel_snapshot_counts(verify, origin):
    origin.table.stdout = origin.table.stdout.replace("*.5123", "127.0.0.1.5123")
    assert verify() != 0  # The process had a wildcard, but the table now has only an exact bind.
    origin.table.stdout = origin.table.stdout.replace("127.0.0.1.5123", "*.5123")
    origin.table.stdout = origin.table.stdout.replace("Proto Recv-Q", "tcp4 0 0 127.0.0.1.5123 *.* LISTEN")
    assert verify() != 0  # A missing header must not hide a competing row.


@pytest.mark.parametrize("prefix, expected", [("::ffff:", 0), ("::", 4)])
def test_dual_stack_delayed_accept(verify, origin, prefix, expected):
    # macOS psutil can report IPv4-compatible ::127.0.0.1 rather than mapped IPv4. Refuse ambiguity.
    origin.listener.laddr = Addr("::", 5123)
    origin.table.stdout = origin.table.stdout.replace("tcp4", "tcp46")
    origin.accepted.laddr, origin.accepted.raddr = Addr(prefix + "127.0.0.1", 5123), Addr(prefix + "127.0.0.1", 60000)
    rows = [origin.listener, origin.accepted]
    origin.ui.net_connections.side_effect = [[origin.listener], [origin.listener]] + [rows] * 21
    assert verify() == expected


def test_recheck_detects_loss_of_our_connection(verify, origin):
    origin.ui.net_connections.side_effect = [[origin.listener], [origin.listener, origin.accepted], [origin.listener]]
    assert verify() != 0


def test_ipv6_requires_a_matching_family_and_accept(verify, origin):
    origin.client.getsockname.return_value = ("::1", 60000, 0, 0)
    origin.client.getpeername.return_value = ("::1", 5123, 0, 0)
    origin.accepted.laddr, origin.accepted.raddr = Addr("::1", 5123), Addr("::1", 60000)
    assert verify("::1") != 0
    origin.listener.laddr = Addr("::", 5123)
    origin.table.stdout = origin.table.stdout.replace("tcp4", "tcp6")
    assert verify("::1") == 0


@pytest.mark.skipif(sys.platform != "darwin", reason="Darwin socket table and psutil")
@pytest.mark.parametrize("family,bind,host", [(socket.AF_INET, "0.0.0.0", "127.0.0.1"), (socket.AF_INET6, "::", "::1")])
def test_macos_observes_real_wildcard_accept(verify, monkeypatch, family, bind, host):
    # Only enumerate this test process. Keep an unrelated socket unbound while the proof runs.
    monkeypatch.setattr(psutil, "net_connections", Mock(side_effect=psutil.AccessDenied()))
    monkeypatch.setattr(psutil, "process_iter", lambda: [])
    with socket.socket(family), socket.socket(family) as server, ThreadPoolExecutor(max_workers=1) as pool:
        server.bind((bind, 0))
        server.listen()
        server.settimeout(3)
        accepted = pool.submit(server.accept)
        assert verify(host, server.getsockname()[1]) == 0
        accepted.result()[0].close()
