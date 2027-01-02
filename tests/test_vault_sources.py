"""External references exercise actual SQL, HTTP and CLI against a fake resident wire."""
import json
import logging
from types import SimpleNamespace
from unittest.mock import Mock

from alembic import command
import pytest
from sqlalchemy import func, inspect, select

from core.handlers.vault_requests import _fetch
from storage import migrations, vault_generation, vault_service as vs, vault_sources as store
from storage.db import create_sqlite_engine
from storage.models import (
    metadata, state_meta, vault_grants, vault_operation_challenges, vault_source_requests, vault_source_vaults, vault_secrets, vault_sources,
)
from storage.vault_crypto import Sealed
from vibe import api, cli, vault_sources as op
from vibe.avault_agent import AvaultAgentClient, AvaultAgentError
from vibe.authorization import AuthorizationContext, instance_owner_context

SID, SECOND = "1" * 32, "2" * 32
A, B, LOGIN, OTHER = (c * 26 for c in "abcd")
BOX = {"scheme": "fake", "enc": "opaque", "ct": "fixture-box-not-for-storage"}
OWNER = instance_owner_context()
LOCAL = Sealed("fixture", "nonce", "wrap")


def _entry(iid=LOGIN, title="Work", updated="2026-12-31", category="Login"):
    return dict(id=iid, title=title, updated=updated, category=category, hosts=["example.test"])


def _field(fid, title="Example", kind="Concealed"):
    return dict(id=fid, title=title, type=kind, empty=False)


class Agent:
    def __init__(self):
        self.calls = []
        self.entries = {A: [_entry()], B: []}
        self.titles = {A: "Group", B: "Other group"}
        self.versions = {A: 2, B: 3}
        self.commands_started = 0
        self.fields = [_field("password"), _field("TOTP_" + A, kind="Totp"), _field(OTHER, "Custom Key")]
        self.failure = None
        self.retry_after_secs = 11
        self.delivery_failure = None
        self.busy = 0

    def direct_client(self, *, timeout):
        client = AvaultAgentClient(timeout=timeout)
        client._round_trip = lambda body: self.exchange(json.loads(body))
        return client

    def ensure_current_binary(self, **kwargs):
        pass

    def exchange(self, p):
        self.calls.append(p)
        verb = p["type"]
        vid = p.get("vault_id")
        if self.busy:
            self.busy -= 1
            return dict(ok=False, code="busy", error="busy", requests=0, requests_by_source={})
        if self.delivery_failure and verb == "deliver.run":
            return dict(ok=False, requests_by_source={SID: 9}, requests=9, **self.delivery_failure)
        if self.failure and self.failure[0] == verb:
            return dict(ok=False, error="discard-this-diagnostic", statuses=[403, "discard-this-status"],
                        code=self.failure[1], retry_after_secs=self.retry_after_secs, requests=7)
        if verb == "source.connect":
            sid = p["source_id"]
            result = dict(source_id=sid, may_write=None,
                          envelope=dict(v=1, domain="external-source", provider="onepassword", scheme="machine-aesgcm-v1",
                                        source=sid, vaults=sorted(self.entries), ciphertext="fixture-cipher", nonce="n", wrap_meta="m"),
                          vaults=[dict(id=k, title=self.titles[k], content_version=self.versions[k], active_items=len(v))
                                  for k, v in self.entries.items()])
        elif verb == "source.list":
            result = dict(content_version=self.versions[vid], title=self.titles[vid], entries=self.entries[vid])
        elif verb == "source.status":
            assert p["probe"] is True
            result = dict(last_code=None, vaults=[dict(id=k, content_version=self.versions.get(k), gone=k not in self.versions)
                                                  for k in p["envelope"]["vaults"]])
        elif verb == "source.item":
            result = dict(fields=self.fields)
        elif verb == "source.forget":
            result = dict(forgotten=True)
        elif verb == "deliver.run":
            self.commands_started += 1
            result = dict(exit_code=0)
        elif verb == "deliver.fetch":
            result = dict(status=200, headers={}, body="response")
        elif verb == "deliver.inject":
            pytest.fail("source delivery must never target a file")
        elif verb == "totp":
            result = dict(code="123456", period=30, remaining_seconds=15, expires_at_unix=1800000030)
        else:
            pytest.fail(verb)
        if verb == "deliver.run" and len(p["secrets"]) == 2:
            return dict(ok=True, requests=5, requests_by_source={SID: 2, SECOND: 3}, result=result)
        return dict(ok=True, requests=1, result=result)

    @property
    def verbs(self):
        return [p["type"] for p in self.calls]


@pytest.fixture
def home(tmp_path, monkeypatch):
    engine = create_sqlite_engine(tmp_path / "sources.sqlite")
    metadata.create_all(engine)
    agent = Agent()
    monkeypatch.setattr(api, "_avault_agent_manager", lambda: agent)
    monkeypatch.setattr(api, "_vault_engine", lambda: engine)
    monkeypatch.setattr(cli, "_open_vault_engine", lambda **_: engine)
    monkeypatch.setattr(api, "avault_supports_onepassword", lambda: True)
    monkeypatch.setattr(api, "avault_supports_totp", lambda: True)
    monkeypatch.setattr(api, "avault_agent_pubkey", lambda: {"public_key": "test", "fingerprint": "fixture"})
    monkeypatch.setattr("vibe.internal_client.publish_event_sync", lambda *a, **kw: None)
    monkeypatch.setattr("vibe.inbox_bridge.remember_local_event", lambda event_id: None)
    monkeypatch.setattr(cli, "_publish_cli_vaults_updated", lambda **_: None)
    monkeypatch.setattr(cli, "_publish_cli_vault_request_notification", lambda *a, **kw: None)
    monkeypatch.setattr(api, "_run_avault", lambda *a, **kw: pytest.fail("standalone fallback"))
    monkeypatch.setenv("AVIBE_SESSION_ID", "ses_requester")
    yield engine, agent
    engine.dispose()


def _connect(engine, sid=SID, replaces=None, *, owner=OWNER):
    data = dict(source_id=sid, replace_source_id=replaces)
    key = op.challenge(engine, data, user_context=owner, binding="browser")
    data.update(blind_box=BOX, approval={k: key[k] for k in ("nonce", "expires_at_unix")})
    return op.connect(engine, data, user_context=owner, binding="browser")["source"]


def _parse(*args):
    return cli.build_parser().parse_args(["vault", *args])


def _spent(engine, sid=SID):
    with engine.connect() as conn:
        return conn.scalar(select(func.sum(vault_source_requests.c.requests)).where(vault_source_requests.c.source_id == sid))


@pytest.fixture
def windows_home(home, monkeypatch, tmp_path):
    """Real SQL, session owner and OS lifetime pipes; stand in only for Windows binaries and IPC."""
    import os
    import time
    from core import windows_source_service as service
    from vibe import internal_client, windows_source as wire

    engine, agent = home
    sessions = service.SourceSessions()
    pair = wire.Pair(SimpleNamespace(sha256="d" * 64), tmp_path / "avault-op-0123456789ab.exe")
    state = SimpleNamespace(sessions=sessions, agent=agent, starts=[], calls=[], frames=[], failure=None, private=False,
                            pair=pair, scheme="machine-dpapi-aesgcm-v1", short=False, closed=[])
    readers = {}

    class Process:
        def __init__(self, pid, image):
            assert image == pair.image
            self.pid = pid
            self.ended = False

        def exited(self, timeout_ms=0):
            if timeout_ms:
                # A close, not a message or PID signal, ends the helper.
                assert os.read(readers[self.pid], 1) == b""
                self.ended = True
            return self.ended

        def close(self):
            state.closed.append(self.pid)
            os.close(readers.pop(self.pid))

    def exchange(current, payload, *, lifetime=None, once=None):
        assert current == pair
        verb = payload["type"]
        state.calls.append((verb, once))
        assert (lifetime is not None) == (verb in {"source.connect", "source.ensure"})
        if verb == "source.challenge":
            return dict(ok=True, result=dict(public_key="fixture", fingerprint="public", protected_receiver="opaque-half"))
        if verb == "source.ensure" and state.failure:
            return dict(ok=False, code=state.failure, requests_by_source={SID: 3}, error="do not forward")
        if verb == "source.ensure" and readers and not state.private:
            return dict(ok=True, result=dict(started=False), requests=0)
        if lifetime is not None:
            pid = len(state.starts) + 1
            state.starts.append(pid)
            readers[pid] = os.dup(lifetime.fileno())
            if verb == "source.ensure":
                suffix = f"{pid:032x}" if state.private else None
                return dict(ok=True, requests_by_source={SID: 8}, one_shot_sources=[SID] if suffix else [],
                            result=dict(pid=pid, started=True, once=suffix))
            assert payload["protected_receiver"] == "opaque-half"
            frame = agent.exchange(payload)
            frame["result"]["envelope"]["scheme"] = state.scheme
            frame["result"]["pid"] = pid
            return frame
        if verb == "totp" and state.short:
            if not payload.get("after_wait"):
                return dict(ok=True, result=dict(next_period=60), requests=2)
            return dict(ok=True, result=dict(code="123456", remaining_seconds=59, period=60, expires_at_unix=120), requests=2)
        return agent.exchange(payload)

    def ipc(payload):
        assert payload["type"].startswith("source.") and "envelope" not in payload
        frame = sessions.handle(engine, payload)
        state.frames.append((payload, frame))
        assert "opaque-half" not in json.dumps(state.frames)
        return frame

    monkeypatch.setattr(op, "os", SimpleNamespace(name="nt"))
    monkeypatch.setattr(op, "time", SimpleNamespace(time=time.time, sleep=lambda delay: pytest.fail("unexpected retry")))
    monkeypatch.setattr(wire, "verified_pair", lambda: pair)
    monkeypatch.setattr(wire, "exchange", exchange)
    monkeypatch.setattr(service, "HelperProcess", Process)
    monkeypatch.setattr(internal_client, "windows_source_session_sync", ipc)
    monkeypatch.setattr(api, "avault_agent_pubkey", lambda: pytest.fail("resident key used"))
    yield engine, state
    sessions.retire(stop=True)
    assert not readers


def test_windows_connect_binds_and_consumes_the_protected_receiver_only_in_service(windows_home):
    engine, peer = windows_home
    challenge = op.challenge(engine, dict(source_id=SID), user_context=OWNER, binding="browser")
    assert challenge["public_key"] == "fixture" and "protected_receiver" not in challenge
    with engine.connect() as conn:
        assert "opaque-half" not in str(list(conn.scalars(select(state_meta.c.value_json))))
    request = dict(peer.frames[0][0], type="source.connect", blind_box=BOX)
    for wrong in ({"binding": "other"}, {"replaces": SECOND}, {"generation": "e" * 64}):
        assert not peer.sessions.handle(engine, {**request, **wrong})["ok"]
    assert not peer.sessions.handle(engine, request)["ok"] and not peer.starts
    _connect(engine)
    assert len(peer.starts) == 1 and _spent(engine) == 3
    assert [verb for verb, _ in peer.calls][-3:] == ["source.connect", "source.list", "source.list"]
    connect = peer.frames[-1][0]
    assert not peer.sessions.handle(engine, connect)["ok"]
    with engine.connect() as conn:
        assert store.envelope(conn, SID)["scheme"] == "machine-dpapi-aesgcm-v1"
        assert "opaque-half" not in str(list(conn.scalars(select(state_meta.c.value_json))))
    assert not peer.sessions.handle(engine, dict(type="deliver.run", source_id=SID))["ok"]
    assert not peer.sessions.handle(engine, dict(type="source.ensure", source_id=SID, generation="d" * 64, envelope={}))['ok']
    op.disconnect(engine, SID, user_context=OWNER)
    assert peer.closed == [1]
    assert not peer.sessions.handle(engine, connect)["ok"] and peer.starts == [1]


@pytest.mark.parametrize("code", ["pipe_untrusted", "session_unavailable", "cannot_open"])
def test_windows_refusal_keeps_enrollment_and_recovers_without_a_new_token(windows_home, code):
    engine, peer = windows_home
    _connect(engine)
    with engine.connect() as conn:
        sealed = store.envelope(conn, SID)
    peer.sessions.retire()
    peer.failure = code
    assert op.sync(engine, reason="manual", user_context=OWNER)["sources"][0]["last_code"] == code
    assert peer.starts == [1] and _spent(engine) == 6
    with engine.connect() as conn:
        assert store.envelope(conn, SID) == sealed
    peer.failure = None
    assert not op.sync(engine, reason="manual", user_context=OWNER)["sources"][0]["last_code"]
    assert peer.starts == [1, 2] and _spent(engine) == 15


@pytest.mark.parametrize("private,cancel", [(True, False), (False, False), (True, True)])
def test_windows_totp_wait_holds_no_lease_and_never_replays_after_cancel(windows_home, private, cancel):
    engine, peer = windows_home
    _connect(engine)
    with engine.connect() as conn:
        payload = dict(type="totp", min_ttl_secs=40, **store.SourceInput(store.envelope(conn, SID), A, LOGIN, "TOTP_" + A).wire("WORK"))
    peer.private, peer.short = private, True
    op.time.time = lambda: 25
    waits = []

    def wait(delay):
        waits.append(delay)
        assert peer.closed == ([2] if private else [])
        if cancel:
            raise KeyboardInterrupt

    op.time.sleep = wait
    if cancel:
        with pytest.raises(KeyboardInterrupt):
            op.deliver(payload)
    else:
        result = op.deliver(payload)
        assert result["remaining_seconds"] >= 40 and result.get("one_shot_sources", []) == ([SID, SID] if private else [])
    assert waits == [35.025]
    count = 1 if cancel else 2
    assert _spent(engine) == 3 + count * (10 if private else 2)
    assert len(peer.starts) == 1 + (count if private else 0)
    assert len([1 for op_name, _ in peer.calls if op_name == "source.ensure"]) == count
    assert [once for verb, once in peer.calls if verb == "totp"] == (
        [{SID: f"{pid:032x}"} for pid in peer.starts[1:]] if private else [{}] * count)


@pytest.mark.parametrize("retirement", ["disconnect", "update", "stop"])
def test_windows_retirement_fences_start_after_enrollment_read(windows_home, monkeypatch, retirement):
    # Deterministic interleaving: the controller has read the old sealed row but
    # has not registered a pipe writer when retirement returns.
    engine, peer = windows_home
    _connect(engine)
    peer.sessions.retire()
    original = store.envelope

    def retiring_read(conn, sid):
        sealed = original(conn, sid)
        peer.sessions.retire(sid if retirement == "disconnect" else None, stop=retirement == "stop")
        return sealed

    monkeypatch.setattr(store, "envelope", retiring_read)
    request = dict(type="source.ensure", source_id=SID, generation=peer.pair.launch.sha256)
    result = peer.sessions.handle(engine, request)
    assert not result["ok"] and peer.starts == [1]
    monkeypatch.setattr(store, "envelope", original)
    assert peer.sessions.handle(engine, request)["ok"] is (retirement != "stop")


def test_windows_run_keeps_command_in_caller_and_retries_only_before_handoff(windows_home, monkeypatch, capsys):
    engine, peer = windows_home
    _connect(engine)
    op.prepare(engine, ["WORK"], opening=True)
    monkeypatch.setattr(cli, "_AgentRunOutputBridge", lambda *a, **kw: pytest.fail("Unix FIFOs on Windows"))
    monkeypatch.setattr(cli, "os", SimpleNamespace(**{**vars(cli.os), "name": "nt"}))
    delays = []
    op.time.sleep = delays.append
    peer.agent.busy = 2
    args = _parse("run", "--env", "WORK", "--", cli.sys.executable, "one argument")
    assert cli.cmd_vault_run(args) == 0, capsys.readouterr().err
    assert delays == [2, 4] and peer.agent.commands_started == 1
    assert peer.agent.calls[-1]["command"] == [cli.sys.executable, "one argument"]
    assert not any("command" in request for request, _ in peer.frames)
    with engine.connect() as conn:
        assert vs.get_secret_meta(conn, "WORK")["use_count"] == 1
    before = _spent(engine)
    peer.agent.failure = ("deliver.run", "failed")
    peer.private = True
    assert cli.cmd_vault_run(args) == 1
    refusal = capsys.readouterr().err
    assert json.loads(refusal)["code"] == "failed" and "discard-this" not in refusal
    assert delays == [2, 4] and _spent(engine) - before == 8 + 7 and peer.closed == [2]


def test_windows_totp_rechecks_enrollment_before_the_final_start(windows_home):
    engine, peer = windows_home
    _connect(engine)
    with engine.connect() as conn:
        payload = dict(type="totp", **store.SourceInput(store.envelope(conn, SID), A, LOGIN, "TOTP_x").wire("WORK"))
    peer.short = True
    op.time.time = lambda: 25
    op.time.sleep = lambda _: op.disconnect(engine, SID, user_context=OWNER)
    with pytest.raises(vs.SourceError):
        op.deliver(payload)
    assert [verb for verb, _ in peer.calls].count("totp") == 1
    assert [verb for verb, _ in peer.calls].count("source.ensure") == 1
    assert peer.closed == [1]


def test_windows_reset_marker_fences_new_launches_until_reset_finishes(windows_home, monkeypatch):
    from vibe import binding_admission

    engine, peer = windows_home
    _connect(engine)
    peer.sessions.retire()
    monkeypatch.setattr(binding_admission, "reset_in_progress", lambda: True)
    result = peer.sessions.handle(engine, dict(type="source.ensure", source_id=SID, generation=peer.pair.launch.sha256))
    assert not result["ok"] and peer.starts == [1]


def test_windows_shutdown_signals_a_pending_launcher_then_confirms_the_process_exited(windows_home, monkeypatch):
    # Retirement can race the interval after the launcher receives the lifetime
    # reader but before it returns the PID. A snapshot of known PIDs misses it.
    import threading
    from concurrent.futures import ThreadPoolExecutor
    from vibe import windows_source as wire

    engine, peer = windows_home
    _connect(engine)
    peer.sessions.retire()
    entered, closed = threading.Event(), threading.Event()
    original, make_pipe = wire.exchange, wire.pipe

    def observed_pipe():
        reader, writer = make_pipe()
        close = writer.close

        def signal():
            close()
            closed.set()

        writer.close = signal
        return reader, writer

    def pause(*args, **kwargs):
        frame = original(*args, **kwargs)
        entered.set()
        assert closed.wait(5)
        return frame

    monkeypatch.setattr(wire, "pipe", observed_pipe)
    monkeypatch.setattr(wire, "exchange", pause)
    request = dict(type="source.ensure", source_id=SID, generation=peer.pair.launch.sha256)
    with ThreadPoolExecutor(1) as worker:
        pending = worker.submit(peer.sessions.handle, engine, request)
        assert entered.wait(5)
        peer.sessions.retire(stop=True)
        assert peer.closed == [1, 2] and not pending.result(timeout=5)["ok"]
    assert not peer.sessions.handle(engine, request)["ok"]


def test_windows_late_forget_cannot_stop_a_reconnected_source(windows_home):
    engine, peer = windows_home
    _connect(engine)
    result = peer.sessions.handle(engine, dict(type="source.forget", source_id=SID))
    assert not result["ok"] and not peer.closed
    assert not any(name == "source.forget" for name, _ in peer.calls)
    _connect(engine, SECOND, replaces=SID)
    assert peer.closed == [1]
    op.disconnect(engine, SECOND, user_context=OWNER)
    assert peer.closed == [1, 2]


def test_windows_refuses_unix_envelope_and_consumes_challenge_across_reset(windows_home):
    engine, peer = windows_home
    peer.scheme = "machine-aesgcm-v1"
    with pytest.raises(vs.SourceError):
        _connect(engine)
    assert peer.closed == [1]
    with engine.connect() as conn:
        assert not store.summaries(conn, user_context=OWNER)
    record = op.challenge(engine, dict(source_id=SID), user_context=OWNER, binding="browser")
    assert peer.sessions.handle(engine, dict(type="source.reset"))["ok"]
    with pytest.raises(vs.SourceError):
        op.connect(engine, dict(source_id=SID, blind_box=BOX, approval={k: record[k] for k in ("nonce", "expires_at_unix")}),
                   user_context=OWNER, binding="browser")
    assert peer.starts == [1]


def test_source_schema_roundtrip_keeps_local_records(tmp_path):
    path = tmp_path / "upgrade.sqlite"
    parent, revision = "20270102_0170", "20270102_0171"
    migrations.run_migrations(path, revision=parent)
    cfg = migrations.alembic_config(path)
    engine = create_sqlite_engine(path)
    previous = set(inspect(engine).get_table_names())
    added = {"vault_sources", "vault_source_vaults", "vault_source_requests"}
    assert added.isdisjoint(previous)
    with engine.begin() as conn:
        vs.create_secret(conn, name="LOCAL", sealed=LOCAL)
    for target in (revision, parent, revision):
        down = target == parent
        (command.downgrade if down else command.upgrade)(cfg, target)
        assert set(inspect(engine).get_table_names()) == (previous if down else previous | added)
        with engine.connect() as conn:
            assert conn.exec_driver_sql("SELECT version_num FROM alembic_version").scalars().all() == [target]
            assert vs.get_envelope(conn, "LOCAL") == LOCAL
    with engine.begin() as conn:
        conn.execute(vault_sources.insert().values(source_id=SID, connected_by="", connected_at=1, last_look=1))
    with pytest.raises(RuntimeError, match="Disconnect"):
        command.downgrade(cfg, parent)
    with engine.connect() as conn:
        assert conn.exec_driver_sql("SELECT version_num FROM alembic_version").scalars().all() == [revision]
        assert conn.scalar(select(vault_sources.c.source_id)) == SID
        assert vs.get_envelope(conn, "LOCAL") == LOCAL
    engine.dispose()


def test_owner_clock_single_use_binding_and_http_projection(home, monkeypatch):
    from vibe import ui_server
    from tests.ui_server_test_helpers import csrf_headers
    engine, agent = home
    client = ui_server.app.test_client()
    headers = csrf_headers(client)
    prefix = "/api/vault/sources/"
    body = dict(source_id=SID)
    guest = AuthorizationContext(instance_role="member")
    with pytest.raises(vs.VaultSecretAccessError):
        op.challenge(engine, body, user_context=guest, binding="member")
    local = client.post(prefix + "challenge", json=body, headers=headers)
    assert local.status_code == 200  # Direct loopback, no remote identity or account binding.
    monkeypatch.setattr(ui_server, "_vault_owner_session_binding", lambda: (OWNER, None))
    assert client.post(prefix + "challenge", json=body, headers=headers).status_code == 403
    assert client.get("/api/vault/secrets").get_json()["capabilities"]["onepassword_manage"] is False
    monkeypatch.setattr(ui_server, "_vault_owner_session_binding", lambda: (OWNER, "browser"))
    key = client.post(prefix + "challenge", json=body, headers=headers).get_json()
    assert key["public_key"] == "test"
    approval = {k: key[k] for k in ("nonce", "expires_at_unix")}
    body.update(approval=approval, blind_box=BOX)
    with pytest.raises(vs.SourceError):
        op.connect(engine, body, user_context=OWNER, binding="other")
    wrong = {**body, "approval": {**approval, "expires_at_unix": approval["expires_at_unix"] + 3600}}
    assert client.post(prefix + "connect", headers=headers, json=wrong).status_code == 409
    assert agent.calls == []
    result = client.post(prefix + "connect", headers=headers, json=body)
    assert result.status_code == 200 and result.headers["Cache-Control"] == "no-store"
    assert [v["active_items"] for v in result.get_json()["source"]["vaults"]] == [1, 0]
    assert client.post(prefix + "connect", headers=headers, json=body).status_code == 409
    listed = client.get("/api/vault/secrets").get_json()
    assert listed["capabilities"]["onepassword"] and listed["capabilities"]["onepassword_manage"]
    assert listed["secrets"][0]["fields"] == []
    assert agent.verbs == ["source.connect", "source.list", "source.list"]
    item = client.post(prefix + "item", headers=headers, json={"name": "WORK"}).get_json()["secret"]
    assert item["default_field"] == "password" and item["fields"] == ["password", "totp", "custom_key"]
    assert "fixture-cipher" not in str((item, listed, result.get_json()))
    with engine.connect() as conn:
        row = conn.execute(select(vault_secrets)).mappings().one()
        assert all(row[k] is None for k in ("ciphertext", "nonce", "wrap_meta", "fields"))
        assert BOX["ct"] not in str(list(conn.connection.driver_connection.iterdump()))
    assert client.delete(prefix + SID, headers=headers).status_code == 200
    assert agent.verbs[-1] == "source.forget" and api.get_vault_secrets()["secrets"] == []


@pytest.mark.asyncio
async def test_source_commits_invalidate_an_open_vault_reader_once(home, monkeypatch):
    import asyncio
    from tests.ui_server_test_helpers import csrf_headers
    from vibe import sse_broker, ui_server

    engine, agent = home
    writer, reader = ui_server.app.test_client(), ui_server.app.test_client()
    headers = csrf_headers(writer)
    prefix = "/api/vault/sources/"
    broker = sse_broker.SSEBroker()
    monkeypatch.setattr(sse_broker, "broker", broker)
    subscription, events = broker.subscribe()
    snapshots = []

    def inventory(rows):
        return sorted((r["onepassword"]["source_id"], r["onepassword"]["title"]) for r in rows)

    def errors(sources):
        return [(s["last_code"], s.get("retry_after_secs")) for s in sources if s["last_code"]]

    def relay(kind, data, **kwargs):
        # Synchronous relay: a second connection must already see the commit,
        # not just see it later when the notification reaches the reader.
        with engine.connect() as conn:
            snapshots.append((kind, set(data), inventory(vs.list_secrets(conn)), errors(store.summaries(conn))))

    monkeypatch.setattr("vibe.internal_client.publish_event_sync", relay)

    async def check(expected=None, *failures):
        await asyncio.sleep(0)  # Drain the broker's call_soon_threadsafe callbacks.
        if expected is not None:
            assert snapshots == [("vaults.updated", {"scope", "_event_id"}, expected, list(failures))]
            snapshots.clear()
            kind, frame = events.get_nowait()
            assert kind == "vaults.updated" and json.loads(frame) == {"type": kind, "data": {"scope": "secret"}}
            listed = reader.get("/api/vault/secrets").get_json()
            assert inventory(listed["secrets"]) == expected
            assert errors(listed["sources"]) == list(failures)
        assert not snapshots and events.empty()

    def look():
        response = writer.post(prefix + "sync", headers=headers, json={"force": True})
        assert response.status_code == 200
        return response.get_json()["sources"][0]

    def connect(sid, replaces=None):
        body = dict(source_id=sid, replace_source_id=replaces)
        key = writer.post(prefix + "challenge", json=body, headers=headers).get_json()
        body.update(approval={k: key[k] for k in ("nonce", "expires_at_unix")}, blind_box=BOX)
        return writer.post(prefix + "connect", json=body, headers=headers)

    assert reader.get("/api/vault/secrets").get_json()["secrets"] == []
    agent.failure = ("source.connect", "token_refused")
    assert connect(SID).status_code == 409
    await check()
    agent.failure = None
    assert connect(SID).status_code == 200
    await check([(SID, "Work")])
    agent.entries[A] = [_entry(title="Renamed")]
    agent.failure = ("source.list", "revoked")
    assert connect(SECOND, SID).status_code == 409
    await check()
    agent.failure = None
    assert connect(SECOND, SID).status_code == 200
    await check([(SECOND, "Renamed")])
    assert writer.post(prefix + "sync", headers=headers, json={}).status_code == 200  # throttled
    await check()
    assert look()["last_code"] is None
    await check()  # Healthy and unchanged.

    now = int(op.time.time())
    clock = SimpleNamespace(time=lambda: now)
    monkeypatch.setattr(op, "time", clock)
    monkeypatch.setattr(store, "time", clock)
    agent.failure = ("source.status", "revoked")
    agent.retry_after_secs = None
    assert look()["last_code"] == "revoked"
    await check([(SECOND, "Renamed")], ("revoked", None))
    now += 1
    assert look()["last_code"] == "revoked"
    await check()  # Same failure, different last_look.
    agent.failure = None
    assert look()["last_code"] is None
    await check([(SECOND, "Renamed")])  # Recovery without any inventory change.
    agent.versions[A] += 1
    agent.entries[A] = [_entry(title="Updated")]
    agent.failure = ("source.list", "unreachable")
    agent.retry_after_secs = 11
    assert look()["last_code"] == "unreachable"
    await check([(SECOND, "Renamed")], ("unreachable", 11))
    now += 1
    agent.retry_after_secs = 10
    look()
    await check()  # Countdown alone does not move the deadline.
    agent.retry_after_secs = 30
    look()
    await check([(SECOND, "Renamed")], ("unreachable", 30))
    agent.failure = None
    look()
    await check([(SECOND, "Updated")])
    assert writer.delete(prefix + SID, headers=headers).status_code == 404
    await check()
    assert connect(SID).status_code == 200
    await check([(SID, "Updated"), (SECOND, "Updated")])
    agent.versions[A] += 1
    agent.entries[A] = [_entry(title="Both")]
    look()
    await check([(SID, "Both"), (SECOND, "Both")])
    del agent.versions[B]
    assert look()["vaults"][1]["state"] == "gone"
    await check([(SID, "Both"), (SECOND, "Both")])
    look()
    await check()  # Already gone for both accounts.
    assert writer.delete(prefix + SID, headers=headers).status_code == 200
    await check([(SECOND, "Both")])
    agent.failure = ("source.forget", "agent_required")  # The disconnect still committed.
    assert writer.delete(prefix + SECOND, headers=headers).status_code == 200
    await check([])
    broker.unsubscribe(subscription)


def test_new_challenge_reaps_only_expired_source_challenges(home, monkeypatch):
    engine, _ = home
    now = int(op.time.time())
    monkeypatch.setattr(op.time, "time", lambda: now)
    old = op.challenge(engine, {"source_id": SID}, user_context=OWNER, binding="first")
    now += 10
    op.challenge(engine, {"source_id": SECOND}, user_context=OWNER, binding="second")
    now = old["expires_at_unix"]
    third = "3" * 32
    op.challenge(engine, {"source_id": third}, user_context=OWNER, binding="third")
    with engine.connect() as conn:
        pending = set(conn.scalars(select(state_meta.c.key).where(state_meta.c.key.startswith("vault.source-challenge."))))
        assert pending == {"vault.source-challenge." + sid for sid in (SECOND, third)}


def test_copy_visible_before_move_finishes_already_requires_approval(home):
    engine, agent = home
    _connect(engine)
    with engine.begin() as conn:
        vs.update_secret_metadata(conn, "WORK", always_ask=True)
    agent.entries[B] = [_entry(OTHER)]
    agent.versions[B] += 1
    op.sync(engine, reason="manual")
    with engine.connect() as conn:
        assert vs.get_secret_meta(conn, "WORK_2")["policy"].get("always_ask") is True
    agent.entries[A] = []
    agent.versions[A] += 1
    op.sync(engine, reason="manual")
    with engine.connect() as conn:
        assert vs.get_secret_meta(conn, "WORK_2")["policy"].get("always_ask") is True


def test_identity_tombstone_ask_and_replacement_are_atomic(home):
    engine, agent = home
    with engine.begin() as conn:
        vs.create_secret(conn, name="work", sealed=LOCAL)
    _connect(engine)
    with engine.begin() as conn:
        vs.update_secret_metadata(conn, "WORK_2", tags=["ops"], always_ask=True, policy={"allowed_hosts": ["other.test"]})
    agent.entries[A] = []
    agent.entries[B] = [_entry(OTHER)]
    agent.versions.update({A: 3, B: 4})
    op.sync(engine, reason="manual")
    with engine.connect() as conn:
        with pytest.raises(vs.SecretNotFoundError):
            vs.get_secret_meta(conn, "WORK_2")
        moved = vs.get_secret_meta(conn, "WORK_3")
        assert moved["policy"]["always_ask"] and not moved["tags"]
        assert moved["policy"]["allowed_hosts"] == ["example.test"]
    agent.entries[A] = [_entry(title="Renamed")]
    agent.entries[B] = []
    agent.failure = ("source.list", "revoked")
    with pytest.raises(vs.SourceError) as refusal:
        _connect(engine, SECOND, SID)
    assert refusal.value.code == "revoked"
    assert agent.calls[-1] == {"type": "source.forget", "source_id": SECOND}
    assert api.get_vault_secrets()["sources"][0]["source_id"] == SID
    agent.failure = None
    _connect(engine, SECOND, SID)
    assert agent.calls[-1] == {"type": "source.forget", "source_id": SID}
    with engine.connect() as conn:
        restored = vs.get_secret_meta(conn, "WORK_2")
        assert restored["onepassword"]["title"] == "Renamed" and restored["tags"] == ["ops"]
        assert restored["policy"]["allowed_hosts"] == ["other.test"] and restored["policy"]["always_ask"]
        assert len(vs.list_secrets(conn)) == 2


def test_gone_retires_authority_and_exact_find_rediscovers_without_regrant(home, capsys):
    engine, agent = home
    _connect(engine)
    op.prepare(engine, ["WORK"])
    with engine.begin() as conn:
        vs.update_secret_metadata(conn, "WORK", always_ask=True, policy={"allowed_hosts": []})
        rid = vs.require_secret_access(conn, "WORK")["id"]
        first = vs.create_access_request(conn, "WORK", purpose="run", requester={"session_id": "first"})
        option = first["card"]["grant_options"][0]
        vs.create_grant(conn, member_names=option["member_snapshot"], source_selector=option["source_selector"],
                        purpose="run", request_id=first["id"], session_id="first")
        pending = vs.create_access_request(conn, "WORK", purpose="fetch", requester={"session_id": "second"})
        conn.execute(vault_operation_challenges.insert().values(
            id="old", operation="reveal", secret_name="WORK", secret_id=rid, challenge_hash="fixture", rp_id="test",
            origin="https://test", expires_at="2099-01-01T00:00:00Z", created_at=vs._now()))
        assert vs.active_grant_rows_for_secret(conn, "WORK") and pending["status"] == "pending"
    del agent.versions[A]
    op.sync(engine, reason="manual")
    with engine.begin() as conn:
        assert vs.get_request(conn, pending["id"])["status"] == "expired"
        assert not vs.active_grant_rows_for_secret(conn, "WORK")
        assert not conn.scalar(select(vault_operation_challenges.c.id))
        conn.execute(vault_sources.update().values(last_look=0))
    agent.versions[A] = 2
    agent.calls.clear()
    assert cli.cmd_vault_find(_parse("find", "WORK")) == 0, capsys.readouterr().err
    assert agent.verbs == ["source.status", "source.list", "source.item"]
    assert json.loads(capsys.readouterr().out)["secrets"][0]["fields"][0] == "password"
    with engine.connect() as conn:
        assert vs.require_secret_access(conn, "WORK")["id"] == rid
        assert not vs.get_secret_meta(conn, "WORK")["policy"].get("allowed_hosts")
        assert not vs.active_grant_rows_for_secret(conn, "WORK")
        assert vs.get_request(conn, pending["id"])["status"] == "expired"


def test_look_cadence_incremental_versions_gone_and_cost_even_on_error(home, caplog):
    engine, agent = home
    _connect(engine)
    agent.calls.clear()
    op.sync(engine, reason="page")
    op.prepare(engine, ["UNKNOWN"])
    assert not agent.calls
    with engine.begin() as conn:
        conn.execute(vault_sources.update().values(last_look=0))
    agent.versions[B] = 1
    op.prepare(engine, ["UNKNOWN"])
    assert agent.verbs == ["source.status", "source.list"] and agent.calls[-1]["vault_id"] == B
    del agent.versions[B]
    assert op.sync(engine, reason="manual")["sources"][0]["vaults"][1]["state"] == "gone"
    agent.failure = ("source.status", "limit")
    with caplog.at_level(logging.INFO):
        summary = op.sync(engine, reason="manual")["sources"][0]
    assert "403" in caplog.text and "discard-this" not in caplog.text
    assert summary["last_code"] == "limit" and summary["retry_after_secs"] <= 11
    assert _spent(engine) == 13 and len(api.get_vault_secrets()["secrets"]) == 1
    with engine.begin() as conn:
        conn.execute(vault_sources.update().values(last_look=0))
        store.record_cost(conn, SID, 787)
    op.sync(engine, reason="page")
    op.prepare(engine, ["UNKNOWN"])
    assert _spent(engine) == 800
    op.sync(engine, reason="manual")
    assert _spent(engine) == 807


def test_shared_titles_are_one_line_before_storage_search_and_approval(home, capsys):
    engine, agent = home
    agent.titles[A] = "Team\u202e\n批准"
    agent.entries[A] = [_entry(title="Pay\u202e\nRoll")]
    agent.fields = [_field("password"), _field(OTHER, "Extra\u202e\nKey")]
    connected = _connect(engine)
    assert connected["vaults"][0]["title"] == "Team 批准"
    expected = {"title": "Pay Roll", "vault_title": "Team 批准"}
    with engine.begin() as conn:
        assert conn.scalar(select(vault_source_vaults.c.title).where(vault_source_vaults.c.vault_id == A)) == "Team 批准"
        meta = json.loads(conn.scalar(select(vault_secrets.c.public_meta)))
        assert expected.items() <= meta.items()
        vs.update_secret_metadata(conn, "PAY_ROLL", always_ask=True)
    for action, args in ((cli.cmd_vault_list, ("list",)), (cli.cmd_vault_find, ("find", "Pay Roll"))):
        assert action(_parse(*args)) == 0
        row, = json.loads(capsys.readouterr().out)["secrets"]
        assert row["name"] == "PAY_ROLL" and expected.items() <= row["onepassword"].items()
    op.prepare(engine, ["PAY_ROLL"])
    with engine.begin() as conn:
        assert vs.get_secret_meta(conn, "PAY_ROLL")["fields"] == ["password", "extra_key"]
        req = vs.create_access_request(conn, "PAY_ROLL", purpose="run")
        member, = vs.get_request(conn, req["id"])["card"]["grant_options"][0]["member_fields"]
        assert member["name"] == "PAY_ROLL" and expected.items() <= member["onepassword"].items()


def test_unicode_names_and_titles_are_separate_from_approval_identity(home, capsys):
    engine, agent = home
    agent.entries[A] = [dict(_entry(LOGIN, "淘宝"), hosts=["www.taobao.com"]),
                        dict(_entry(OTHER, "招商银行", category="CreditCard"), hosts=[]),
                        _entry("e" * 26, "ＡＷＳ"), _entry("f" * 26, "Café"),
                        dict(_entry("g" * 26, "公司卡", category="CreditCard"), hosts=[]),
                        _entry("h" * 26, "淘宝商城")]
    _connect(engine)
    rows = api.get_vault_secrets()["secrets"]
    assert {s["onepassword"]["title"]: s["name"] for s in rows} == {
        "淘宝": "TAOBAO_COM", "招商银行": "CREDIT_CARD", "ＡＷＳ": "AWS", "Café": "CAFE",
        "公司卡": "CREDIT_CARD_2", "淘宝商城": "EXAMPLE_TEST"}
    assert next(r for r in rows if r["name"] == "TAOBAO_COM")["policy"]["allowed_hosts"] == ["www.taobao.com"]
    assert cli.cmd_vault_find(_parse("find", "淘宝")) == 0
    assert [r["name"] for r in json.loads(capsys.readouterr().out)["secrets"]] == ["TAOBAO_COM"]
    with engine.begin() as conn:
        for name in ("CREDIT_CARD", "CREDIT_CARD_2"):
            vs.update_secret_metadata(conn, name, always_ask=True, tags=["cards"])
    op.prepare_selection(engine, {"tags": ["cards"]})
    with engine.begin() as conn:
        req = vs.create_access_request(conn, None, source_selector={"tags": ["cards"]}, purpose="run")
        fields = vs.get_request(conn, req["id"])["card"]["grant_options"][0]["member_fields"]
        assert [(m["name"], m["onepassword"]["title"], m["onepassword"]["vault_title"]) for m in fields] == [
            ("CREDIT_CARD", "招商银行", "Group"), ("CREDIT_CARD_2", "公司卡", "Group")]


@pytest.mark.parametrize("command", ["find", "list"])
def test_title_miss_looks_once_and_returns_both_groups_without_using_either(home, capsys, command):
    engine, agent = home
    _connect(engine)
    with engine.begin() as conn:
        conn.execute(vault_sources.update().values(last_look=0))
    agent.entries[A] = [_entry(), _entry(OTHER, "淘宝")]
    agent.entries[B] = [_entry("e" * 26, "淘宝")]
    agent.versions.update({A: 3, B: 4})
    agent.calls.clear()
    action = cli.cmd_vault_find if command == "find" else cli.cmd_vault_list
    assert action(_parse(command, "--q", "淘宝")) == 0
    rows = json.loads(capsys.readouterr().out)["secrets"]
    assert {(s["onepassword"]["vault_id"], s["onepassword"]["vault_title"], s["onepassword"]["title"]) for s in rows} == {
        (A, "Group", "淘宝"), (B, "Other group", "淘宝")}
    assert len({s["name"] for s in rows}) == 2
    assert action(_parse(command, "--q", "别的")) == 0
    assert agent.verbs == ["source.status", "source.list", "source.list"]
    with engine.connect() as conn:
        with pytest.raises(vs.InvalidSecretNameError):
            vs.capture_deliveries(conn, ["淘宝"])


def test_exact_shared_title_never_hides_or_outranks_own_matches(home, capsys):
    engine, agent = home
    with engine.begin() as conn:
        for name in ("GITHUB_TOKEN", "GITHUB_DEPLOY_KEY"):
            vs.create_secret(conn, name=name, sealed=LOCAL)
    agent.entries[A] = [_entry(title="github"), _entry(OTHER, "Github other")]
    agent.entries[B] = [_entry("e" * 26, "GitHub")]
    _connect(engine)
    agent.calls.clear()
    own = ["GITHUB_DEPLOY_KEY", "GITHUB_TOKEN"]
    assert cli.cmd_vault_find(_parse("find", "github")) == 0
    assert [s["name"] for s in json.loads(capsys.readouterr().out)["secrets"]] == own + ["GITHUB", "GITHUB_2"]
    assert cli.cmd_vault_list(_parse("list", "--q", "git")) == 0
    assert [s["name"] for s in json.loads(capsys.readouterr().out)["secrets"]] == own + ["GITHUB", "GITHUB_2", "GITHUB_OTHER"]
    assert not agent.calls


@pytest.mark.parametrize("query", ["github", "git token", "github_token"])
def test_local_search_hit_never_waits_for_a_silent_account(home, capsys, query):
    engine, agent = home
    _connect(engine)
    with engine.begin() as conn:
        vs.create_secret(conn, name="GITHUB_TOKEN", sealed=LOCAL)
        conn.execute(vault_sources.update().values(last_look=0))
    agent.calls.clear()
    agent.failure = ("source.status", "unreachable")
    assert cli.cmd_vault_find(_parse("find", query)) == 0
    assert [s["name"] for s in json.loads(capsys.readouterr().out)["secrets"]] == ["GITHUB_TOKEN"]
    assert not agent.calls


def test_lazy_fields_do_not_rebind_after_rename_or_backward_time(home, capsys):
    engine, agent = home
    _connect(engine)
    assert cli.cmd_vault_list(_parse("list")) == 0
    assert json.loads(capsys.readouterr().out)["secrets"][0]["fields"] == []
    assert "source.item" not in agent.verbs
    assert cli.cmd_vault_find(_parse("find", "WORK")) == 0
    first = json.loads(capsys.readouterr().out)["secrets"][0]
    assert first["onepassword"]["title"] == "Work" and first["fields"][-1] == "custom_key"
    op.prepare(engine, ["WORK"])
    assert agent.verbs.count("source.item") == 1
    agent.entries[A][0]["updated"] = "2025-01-01"
    agent.versions[A] += 1
    agent.fields = [_field("x" * 26, "Custom Key")]
    op.sync(engine, reason="manual")
    op.prepare(engine, ["WORK"])
    with engine.connect() as conn:
        row = vs.get_secret_meta(conn, "WORK")
        assert row["fields"] == ["custom_key_2"] and row["default_field"] is None
        for ref in ("WORK", "WORK.custom_key"):
            with pytest.raises(vs.FieldNotFoundError):
                vs.capture_deliveries(conn, [ref])


def test_legacy_value_survives_recovery_and_is_never_replaced_or_disconnected(home):
    engine, agent = home
    _connect(engine)
    with engine.begin() as conn:
        original = conn.scalar(select(vault_secrets.c.id))
        conn.execute(vault_secrets.update().values(ciphertext="predecessor", nonce="n", wrap_meta="wrapped"))
    op.recover(engine)
    op.recover(engine)
    with engine.connect() as conn:
        assert vs.get_envelope(conn, "WORK").ciphertext == "predecessor"
        assert vs.require_secret_access(conn, "WORK")["id"] == original
        assert vs.get_secret_meta(conn, "WORK_2")["source"] == "op-reference"
    agent.failure = ("source.forget", "failed")
    op.disconnect(engine, SID, user_context=OWNER)
    assert [s["name"] for s in api.get_vault_secrets()["secrets"]] == ["WORK"]
    agent.failure = None
    op.recover(engine)
    op.recover(engine)
    assert agent.verbs.count("source.forget") == 2


def test_only_explicit_env_names_and_known_bare_fields_escape_source_namespace(home):
    engine, agent = home
    bare = ("username", "password", "credential", "hostname", "port", "database", "url")
    extras = ("git_ssh", "git_external_diff", "perl5lib", "https_proxy", "prompt_command", "npm_config_script_shell", "ssh")
    agent.fields = [_field(name) for name in (*bare, *extras)]
    agent.entries[A] = [_entry(title="GIT"), _entry(OTHER, "GITHUB_TOKEN")]
    _connect(engine)
    with engine.begin() as conn:
        vs.update_secret_metadata(conn, "GIT", tags=["team", vs.skill_tag("demo")])

    def mapping(*args):
        return cli._resolve_vault_run_selectors(engine, _parse("run", *args, "--", "true"))[0]

    assert mapping("--env", "GITHUB_TOKEN") == {"GITHUB_TOKEN": "GITHUB_TOKEN"}
    assert mapping("--env", "GIT.ssh") == {"GIT_SSH": "GIT.ssh"}
    assert mapping("--env", "LOCAL=GIT.ssh") == {"LOCAL": "GIT.ssh"}
    assert set(mapping("--env-from", "GIT")) == {k.upper() for k in bare} | {"ONEPW_GIT_" + k.upper() for k in extras}
    for option, label in (("--tag", "team"), ("--skill", "demo")):
        assert set(mapping(option, label)) == {"GIT"} | {"ONEPW_GIT_" + k.upper() for k in (*bare, *extras) if k != "password"}


def test_program_names_are_prefixed_and_explicit_local_create_wins_over_gone(home):
    engine, agent = home
    steering = ["PATH", "LD_PRELOAD", "GIT_SSH", "GIT_EXTERNAL_DIFF", "GIT_ASKPASS", "GIT_SSH_COMMAND",
                "GIT_PAGER", "NPM_CONFIG_SCRIPT_SHELL", "OP_SERVICE_ACCOUNT_TOKEN"]
    agent.entries[A] = [_entry(c * 26, name) for c, name in zip("cdefghijk", steering, strict=True)]
    _connect(engine)
    assert {r["name"] for r in api.get_vault_secrets()["secrets"]} == {"ONEPW_" + name for name in steering}
    agent.entries[A] = []
    agent.versions[A] += 1
    op.sync(engine, reason="manual")
    with engine.begin() as conn:
        vs.create_secret(conn, name="ONEPW_PATH", sealed=LOCAL)
        pending = vs.create_provision_request(conn, "ONEPW_LD_PRELOAD")
        assert pending["status"] == "pending"
        vs.fulfill_provision(conn, pending["id"], LOCAL)
    agent.entries[A] = [_entry(LOGIN, "Renamed"), _entry(OTHER, "Changed")]
    agent.versions[A] += 1
    op.sync(engine, reason="manual")
    with engine.connect() as conn:
        assert vs.get_envelope(conn, "ONEPW_PATH") == LOCAL
        assert vs.get_secret_meta(conn, "ONEPW_PATH_2")["onepassword"]["item_id"] == LOGIN
        assert vs.get_secret_meta(conn, "ONEPW_LD_PRELOAD_2")["onepassword"]["item_id"] == OTHER


@pytest.mark.no_sqlite_template  # Never seed a shared empty-home template with this paired home's ACL migration.
def test_remote_manager_can_save_source_metadata_but_not_manage_the_connection(home, tmp_path, monkeypatch):
    from tests.ui_server_test_helpers import _save_config, csrf_headers, remote_peer, remote_session_cookie
    from vibe import remote_access, ui_server

    engine, agent = home
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    monkeypatch.setattr(ui_server, "_ensure_remote_access_monitoring", lambda *args: None)
    config = _save_config(tmp_path, paired=True)
    agent.entries[A] = [_entry(), _entry(OTHER, "Office"), _entry("e" * 26, "Home")]
    owner = AuthorizationContext(instance_role="owner", subject="owner", organization_id="org",
                                 instance_access_source="owner", is_remote=True)
    _connect(engine, owner=owner)
    with engine.begin() as conn:
        conn.execute(vault_sources.update().values(last_look=0))
    agent.calls.clear()
    client = ui_server.app.test_client()
    cookie = remote_session_cookie(config, "member@example.test", "manager", role="member", access_source="organization_group",
                                   organization_id="org", organization_member_id="membership", organization_role="member", group_ids=[])
    client.set_cookie(remote_access.SESSION_COOKIE_NAME, cookie, domain="alex.avibe.bot")
    base = "https://alex.avibe.bot"
    options = dict(headers=csrf_headers(client, base_url=base), base_url=base, environ_base=remote_peer())
    listed = client.get("/api/vault/secrets", **options).get_json()
    assert listed["capabilities"]["onepassword_manage"] is False
    prefix = "/api/vault/sources/"
    page = client.post(prefix + "sync", json={"force": False}, **options)
    assert page.status_code == 200 and agent.verbs == ["source.status"]
    for name in ("WORK", "OFFICE", "HOME", "WORK"):
        opened = client.post(prefix + "item", json={"name": name}, **options)
        assert opened.status_code == 200 and opened.get_json()["secret"]["onepassword"]["fields_known"]
    save = {"policy": {"allowed_hosts": ["api.example.test"]}, "tags": ["ops"], "always_ask": True}
    result = client.patch("/api/vault/secrets/WORK", json=save, **options)
    assert result.status_code == 200, result.get_json()
    body = {"source_id": SECOND, "replace_source_id": SID}
    assert client.post(prefix + "challenge", json=body, **options).status_code == 403
    key = op.challenge(engine, body, user_context=owner, binding="browser")
    body.update(approval={k: key[k] for k in ("nonce", "expires_at_unix")}, blind_box=BOX)
    assert client.post(prefix + "connect", json=body, **options).status_code == 403
    assert client.delete(prefix + SID, **options).status_code == 403
    assert agent.verbs == ["source.status"] + ["source.item"] * 3
    with engine.connect() as conn:
        row = vs.get_secret_meta(conn, "WORK", user_context=owner)
        assert row["tags"] == ["ops"] and row["policy"] == {"allowed_hosts": ["api.example.test"], "always_ask": True}
        assert row["onepassword"]["source_id"] == SID


def test_member_budget_and_guest_visibility(home):
    engine, agent = home
    agent.entries[A].append(_entry(OTHER, "Other"))
    _connect(engine)
    guest = AuthorizationContext(instance_role="viewer", subject="outside", is_remote=True)
    member = AuthorizationContext(instance_role="member", subject="other", is_remote=True)
    assert api.get_vault_secrets(user_context=guest)["sources"] == []
    assert not api.get_vault_secrets(user_context=guest)["secrets"]
    op.sync(engine, reason="manual", user_context=member)
    assert "source.status" not in agent.verbs
    with engine.begin() as conn:
        conn.execute(vault_sources.update().values(last_look=0))
    op.prepare(engine, ["OTHER"], opening=True, user_context=member)
    assert agent.verbs[-1] == "source.item"
    with engine.begin() as conn:
        assert conn.scalar(select(vault_sources.c.last_look)) == 0
        store.record_cost(conn, SID, 800)
    agent.calls.clear()
    op.sync(engine, reason="manual", user_context=member)
    with pytest.raises(vs.SourceError) as refusal:
        op.prepare(engine, ["WORK"], opening=True, user_context=member)
    assert refusal.value.code == "member_limit"
    assert "source.status" not in agent.verbs and "source.item" not in agent.verbs
    op.prepare(engine, ["WORK"], opening=True, user_context=OWNER)
    op.prepare(engine, ["WORK"], opening=True, user_context=member)  # Already known costs nothing.
    assert agent.verbs.count("source.item") == 1
    op.sync(engine, reason="manual", user_context=OWNER)
    assert agent.verbs[-1] == "source.status"


def test_remote_owner_acl_survives_replacement_without_granting_an_unrelated_principal(home):
    from storage.resource_access_service import get_resource_policy
    engine, agent = home
    owner = AuthorizationContext(instance_role="owner", subject="owner", organization_id="org",
                                 instance_access_source="owner", is_remote=True)
    member = AuthorizationContext(instance_role="member", subject="other", organization_id="org", instance_access_source="email",
                                  organization_member_id="validated", organization_role="member", is_remote=True)
    viewer = AuthorizationContext(instance_role="viewer", subject="other", organization_id="org", is_remote=True)
    with engine.begin() as conn:
        vs.create_secret(conn, name="OTHER", sealed=LOCAL, user_context=member)
        vs.create_secret(conn, name="LOCAL", sealed=LOCAL, user_context=owner)
    _connect(engine, owner=owner)
    with engine.begin() as conn:
        rid = vs.require_secret_access(conn, "WORK", user_context=owner)["id"]
        policy = get_resource_policy("vault_secret", rid, connection=conn)
        assert policy["access_level"] == "private" and policy["owner_user_id"] == "owner"
        assert policy["organization_id"] == "org" and not policy["group_ids"]
        assert vs.require_secret_access(conn, "WORK", user_context=member)["id"] == rid
    # Members manage all Standard secrets by design. The same subject as a
    # Viewer retains no access, even with a private ACL on a different secret.
    listed = api.get_vault_secrets(user_context=member)
    assert {row["name"] for row in listed["secrets"]} == {"OTHER", "LOCAL", "WORK"}
    listed = api.get_vault_secrets(user_context=viewer)
    assert listed["secrets"] == listed["sources"] == []
    with pytest.raises(vs.VaultSecretAccessError):
        op.prepare(engine, ["WORK"], user_context=viewer)
    assert "source.item" not in agent.verbs
    _connect(engine, SECOND, SID, owner=owner)
    with engine.connect() as conn:
        assert vs.require_secret_access(conn, "WORK", user_context=owner)["id"] == rid
        assert get_resource_policy("vault_secret", rid, connection=conn) == policy


def test_busy_retries_are_bounded_before_handoff_on_page_and_use_but_no_other_failure(home, monkeypatch, capsys):
    engine, agent = home
    _connect(engine)
    delays = []
    monkeypatch.setattr(op.time, "sleep", delays.append)
    agent.calls.clear()
    agent.busy = 1
    op.prepare(engine, ["WORK"], opening=True)
    assert agent.verbs == ["source.item", "source.item"] and len(delays) == 1 and 1 < delays[0] <= 5
    from contextlib import nullcontext
    from vibe.i18n import t
    bridge = Mock(stdout_path="out", stderr_path="err", stdin_path="in", env_path="env", keep_env_path="keep")
    monkeypatch.setattr(cli, "_AgentRunOutputBridge", lambda *a, **kw: nullcontext(bridge))
    agent.busy = 2
    assert cli.cmd_vault_run(_parse("run", "--env", "WORK", "--", "true")) == 0
    assert agent.verbs.count("deliver.run") == 3 and agent.commands_started == 1
    assert delays[1:] == [2, 4]
    with engine.connect() as conn:
        assert vs.get_secret_meta(conn, "WORK")["use_count"] == 1
    agent.busy = 3
    assert cli.cmd_vault_totp(_parse("totp", "WORK")) == 1
    refusal = json.loads(capsys.readouterr().err)
    assert refusal["code"] == "busy" and refusal["error"] == t("vault.onepassword.busy", "en")
    assert agent.verbs.count("totp") == 3 and len(delays) == 5
    agent.failure = ("totp", "memory_limit")
    assert cli.cmd_vault_totp(_parse("totp", "WORK")) == 1
    error = json.loads(capsys.readouterr().err)
    assert error["code"] == "memory_limit" and "discard-this" not in str(error)
    assert agent.verbs.count("totp") == 4 and len(delays) == 5


def test_local_delivery_failure_is_not_a_source_error(home, monkeypatch, capsys):
    from contextlib import nullcontext
    engine, agent = home
    _connect(engine)
    bridge = Mock(stdout_path="out", stderr_path="err", stdin_path="in", env_path="env", keep_env_path="keep")
    monkeypatch.setattr(cli, "_AgentRunOutputBridge", lambda *a, **kw: nullcontext(bridge))
    agent.delivery_failure = {"code": "delivery_failed", "error": "local command unavailable"}
    assert cli.cmd_vault_run(_parse("run", "--env", "WORK", "--", "true")) == 1
    error = json.loads(capsys.readouterr().err)
    assert "local command unavailable" in error["error"] and "1Password" not in str(error)
    assert agent.verbs.count("deliver.run") == 1


def test_no_fallback_or_raw_agent_error_on_source_use(home, monkeypatch, capsys, caplog):
    from vibe.i18n import t

    engine, agent = home
    _connect(engine)
    op.prepare(engine, ["WORK"])
    agent.calls.clear()
    agent.failure = ("totp", "discard-this-diagnostic")
    assert cli.cmd_vault_totp(_parse("totp", "WORK")) == 1
    error = json.loads(capsys.readouterr().err)
    assert error["code"] == "avault_error" and "1Password" not in str(error)
    assert "discard-this" not in str((error, caplog.text)) and "fixture-cipher" not in str(error)
    agent.failure = ("totp", "limit")
    assert cli.cmd_vault_totp(_parse("totp", "WORK")) == 1
    error = json.loads(capsys.readouterr().err)
    assert error["code"] == "limit" and error["retry_after_secs"] == 11
    assert "1Password" in error["error"] and "{time}" not in error["error"]
    # Exercise the resident refusal decoder without ever sending a source inject.
    agent.failure = ("totp", "not_to_file")
    assert cli.cmd_vault_totp(_parse("totp", "WORK")) == 1
    error = json.loads(capsys.readouterr().err)
    assert error["code"] == "not_to_file" and error["error"] == t("vault.onepassword.not_to_file", "en")
    monkeypatch.setattr(api, "avault_supports_onepassword", lambda: False)
    assert cli.cmd_vault_totp(_parse("totp", "WORK")) == 1
    assert json.loads(capsys.readouterr().err)["code"] == "helper_unavailable"
    assert not api.get_vault_secrets()["capabilities"]["onepassword"]
    assert agent.verbs == ["totp", "totp", "totp"]


def test_local_value_paths_refuse_before_any_custody_or_mutation(home):
    engine, agent = home
    _connect(engine)
    with engine.begin() as conn:
        row = vs.require_secret_access(conn, "WORK")
        for attempt in (
            lambda: vs.get_envelope(conn, "WORK"), lambda: vs.get_envelopes(conn, ["WORK"]),
            lambda: vs._require_standard_upgrade_entries(conn, row), lambda: vs._require_standard_reveal_entries(row),
            lambda: vs.update_secret_metadata(conn, "WORK", default_field="other"),
            lambda: vs.update_secret_classification(conn, "WORK", protection="protected"),
            lambda: vs.rotate_secret(conn, "WORK", LOCAL), lambda: vs.delete_secret(conn, "WORK"),
            lambda: vs.create_delete_request(conn, "WORK"),
            lambda: vs.remove_secret_field(conn, "WORK", "password"),
            lambda: vault_generation.capture_target(conn, "WORK", "extra"),
        ):
            with pytest.raises((vs.SourceError, vs.StandardRevealError, vs.StandardUpgradeError)) as exc:
                attempt()
            assert exc.value.code.endswith("wrong_kind")
        assert not conn.scalar(select(vault_secrets.c.ciphertext))
    assert "source.item" not in agent.verbs


@pytest.mark.parametrize("frame_code", ["delivery_failed", "revoked", "unrecognized"])
def test_mixed_missing_protected_grant_asks_again_without_replaying_source(home, monkeypatch, capsys, frame_code):
    from contextlib import nullcontext
    from tests.vault_record_helpers import create_fixture_secret

    engine, agent = home
    _connect(engine)
    with engine.begin() as conn:
        create_fixture_secret(conn, name="PROTECTED", protection="protected", sealed=LOCAL)
        request = vs.create_access_request(conn, "PROTECTED", purpose="run", requester={"session_id": "ses_requester"})
        option = request["card"]["grant_options"][0]
        grant = vs.create_grant(conn, member_names=option["member_snapshot"], source_selector=option["source_selector"],
                                purpose="run", session_id="ses_requester", request_id=request["id"])
    bridge = Mock(stdout_path="out", stderr_path="err", stdin_path="in", env_path="env", keep_env_path="keep")
    monkeypatch.setattr(cli, "_AgentRunOutputBridge", lambda *a, **kw: nullcontext(bridge))
    agent.delivery_failure = {"code": frame_code, "error": "grant is missing or expired"}
    args = _parse("run", "--env", "WORK,PROTECTED", "--no-approval-wait", "--", "true")
    assert cli.cmd_vault_run(args) == 1
    error = json.loads(capsys.readouterr().err)
    assert agent.verbs.count("deliver.run") == 1 and agent.calls[-1]["grant_id"] == grant["id"]
    assert {s["tier"] for s in agent.calls[-1]["secrets"]} == {"source", "protected"}
    assert _spent(engine) == 13  # connect + two lists + fields + nine requests in the failed delivery
    with engine.connect() as conn:
        if frame_code != "delivery_failed":
            assert error["code"] != "approval_required" and "grant is missing or expired" not in str(error)
            assert vs.active_grant_rows_for_secret(conn, "PROTECTED") and not vs.list_requests(conn, status="pending")
            return
        assert error["code"] == "approval_required" and "1Password" not in str(error)
        assert not vs.active_grant_rows_for_secret(conn, "PROTECTED")
        pending = vs.list_requests(conn, status="pending")
        assert len(pending) == 1 and pending[0]["card"]["grant_options"][0]["member_snapshot"] == ["PROTECTED"]


def test_run_multiple_accounts_use_source_wire_and_ordinary_audit(home, monkeypatch, capsys):
    engine, agent = home
    _connect(engine)
    agent.entries = {B: [_entry(OTHER, "Second")]}
    _connect(engine, SECOND)
    bridge = Mock(stdout_path="out", stderr_path="err", stdin_path="in", env_path="env", keep_env_path="keep")
    from contextlib import nullcontext
    monkeypatch.setattr(cli, "_AgentRunOutputBridge", lambda *a, **kw: nullcontext(bridge))
    assert cli.cmd_vault_run(_parse("run", "--env", "WORK,SECOND", "--", "true")) == 0, capsys.readouterr().err
    call = agent.calls[-1]
    assert call["type"] == "deliver.run" and "grant_id" not in call
    assert {s["source_envelope"]["source"] for s in call["secrets"]} == {SID, SECOND}
    assert all(s["tier"] == "source" and "envelope" not in s and s["field_id"] == "password" for s in call["secrets"])
    assert _spent(engine) == 6 and _spent(engine, SECOND) == 6
    with engine.connect() as conn:
        assert vs.get_secret_meta(conn, "WORK")["use_count"] == 1
    op.disconnect(engine, SID, user_context=OWNER)
    with engine.connect() as conn:
        assert any(r["event"] == "delivered" for r in vs.list_audit(conn, secret_name="WORK"))


def test_inject_rejects_whole_selection_before_file_probe_grant_or_agent(home, tmp_path, monkeypatch, capsys):
    from tests.vault_record_helpers import create_fixture_secret
    from vibe.i18n import t

    engine, agent = home
    _connect(engine)
    with engine.begin() as conn:
        vs.create_secret(conn, name="LOCAL", sealed=LOCAL, tags=["deploy"])
        create_fixture_secret(conn, name="PROTECTED", sealed=LOCAL, protection="protected", tags=["private"],
                              policy={"always_ask": True})
        req = vs.create_access_request(conn, "PROTECTED", purpose="inject", requester={"session_id": "ses_requester"})
        option = req["card"]["grant_options"][0]
        grant = vs.create_grant(conn, member_names=option["member_snapshot"], source_selector=option["source_selector"],
                                purpose="inject", request_id=req["id"], session_id="ses_requester")
        assert grant["one_shot"]
        vs.update_secret_metadata(conn, "WORK", tags=["deploy", "private", vs.skill_tag("demo")])
    agent.calls.clear()
    out = tmp_path / "output"
    probe = Mock(wraps=cli._preflight_cli_output_path)
    monkeypatch.setattr(cli, "_preflight_cli_output_path", probe)
    for selector in (("--keys", "WORK"), ("--env", "X=WORK.password"), ("--env-from", "WORK"),
                     ("--tag", "deploy"), ("--skill", "demo"), ("--tag", "private"),
                     ("--tag", "private", "--grant-id", grant["id"])):
        if selector[1] == "private":
            with engine.begin() as conn:
                vs.update_secret_metadata(conn, "WORK", always_ask=True)
        assert cli.cmd_vault_inject(_parse("inject", *selector, "--out", str(out))) == 1
        error = json.loads(capsys.readouterr().err)
        assert error["code"] == "not_to_file" and "WORK" in error["error"]
        assert t("vault.onepassword.not_to_file", "en") in error["error"]
    probe.assert_not_called()
    assert not out.exists() and not agent.calls
    with engine.begin() as conn:
        assert not vs.list_requests(conn, status="pending")
        assert conn.scalar(select(vault_grants.c.status).where(vault_grants.c.id == grant["id"])) == "active"
        assert vs.get_secret_meta(conn, "LOCAL")["use_count"] == 0
        vs.update_secret_metadata(conn, "WORK", tags=[])

    def fake_writer(argv, *, stdin, **kwargs):
        payload = json.loads(stdin)
        assert argv == ["deliver", "inject"] and payload["path"] == str(out)
        assert [s["name"] for s in payload["secrets"]] == ["LOCAL"]
        out.write_text("fixture")
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(api, "_run_avault", fake_writer)
    assert cli.cmd_vault_inject(_parse("inject", "--tag", "deploy", "--out", str(out))) == 0, capsys.readouterr().err
    assert out.read_text() == "fixture" and not agent.calls


def test_file_adapters_reject_even_a_previously_captured_source(home, tmp_path):
    # A caller holding a capture for run must not be able to reuse it for inject.
    engine, agent = home
    _connect(engine)
    op.prepare(engine, ["WORK"])
    with engine.connect() as conn:
        source = vs.capture_deliveries(conn, ["WORK"])[0].envelope
    out = str(tmp_path / "output")
    agent.calls.clear()
    inputs = [{"name": "WORK", "key": "WORK", "envelope": source}]
    with pytest.raises(vs.SourceError) as local:
        api.avault_deliver_inject(out, "dotenv", inputs)
    with pytest.raises(vs.SourceError) as resident:
        api.avault_agent_deliver_inject(grant_id="fixture", path=out, fmt="dotenv", secrets=inputs)
    assert local.value.code == resident.value.code == "not_to_file"
    with pytest.raises(AvaultAgentError, match="not_to_file"):
        agent.direct_client(timeout=1).deliver_inject(grant_id="fixture", path=out, fmt="dotenv",
                                                     secrets=[dict(source.wire("WORK"), key="WORK")])
    assert not agent.calls


def test_inject_access_route_rejects_name_and_mixed_selectors_without_card(home, monkeypatch):
    from core.services import settings
    from tests.ui_server_test_helpers import csrf_headers
    from vibe import ui_server
    from vibe.i18n import t

    engine, agent = home
    _connect(engine)
    with engine.begin() as conn:
        vs.update_secret_metadata(conn, "WORK", always_ask=True, tags=["deploy", vs.skill_tag("demo")])
        vs.create_secret(conn, name="LOCAL", sealed=LOCAL, tags=["deploy"], policy={"always_ask": True})
    client = ui_server.app.test_client()
    headers = csrf_headers(client)
    config = settings.load_config_or_default()
    monkeypatch.setattr(settings, "load_config_or_default", lambda: config)
    for language in ("en", "zh"):
        config.language = language
        if language == "zh":
            op.prepare(engine, ["WORK"])  # Cached fields must not open another route.
        agent.calls.clear()
        for payload in ({"name": "WORK"}, {"name": "WORK.password"}, {"source_selector": {"env": ["A=WORK.password"]}},
                        {"source_selector": {"env_from": ["WORK"]}}, {"source_selector": {"tags": ["deploy"]}},
                        {"source_selector": {"skills": ["demo"]}}):
            response = client.post("/api/vault/requests/access", headers=headers, json={"purpose": "inject", **payload})
            data = response.get_json()
            assert response.status_code == 409 and data["code"] == "not_to_file", data
            assert "WORK" in data["message"] and t("vault.onepassword.not_to_file", language) in data["message"]
        assert not agent.calls
        with engine.connect() as conn:
            assert not vs.list_requests(conn)
            with pytest.raises(vs.SourceError) as refused:
                vs.capture_deliveries(conn, ["WORK"], delivery_mode="inject")
            assert refused.value.code == "not_to_file"


@pytest.mark.parametrize("ask, language", [(True, "zh"), (False, "en")])
def test_web_totp_cannot_issue_a_source_code_even_with_known_fields(home, monkeypatch, ask, language):
    from core.services import settings
    from tests.ui_server_test_helpers import csrf_headers
    from vibe import ui_server
    from vibe.i18n import t
    engine, agent = home
    _connect(engine)
    if ask:
        op.prepare(engine, ["WORK"])
        with engine.begin() as conn:
            vs.update_secret_metadata(conn, "WORK", always_ask=True)
    client = ui_server.app.test_client()
    headers = csrf_headers(client)
    config = settings.load_config_or_default()
    config.language = language
    monkeypatch.setattr(settings, "load_config_or_default", lambda: config)
    agent.calls.clear()
    for body in ({}, {"field": "totp"}):
        response = client.post("/api/vault/secrets/WORK/totp", headers=headers, json=body)
        assert response.status_code == 409 and agent.calls == []
        assert response.get_json() == {"ok": False, "code": "wrong_kind", "message": t("vault.onepassword.wrong_kind", language)}


@pytest.mark.parametrize("purpose", sorted(vs.GRANT_PURPOSES))
@pytest.mark.parametrize("with_local", [False, True])
def test_source_approval_at_each_delivery(home, tmp_path, capsys, monkeypatch, purpose, with_local):
    """Only run and inject take multiple inputs. A neighbour must not affect fetch or totp."""
    from contextlib import nullcontext

    engine, agent = home
    _connect(engine)
    with engine.begin() as conn:
        vs.update_secret_metadata(conn, "WORK", always_ask=True)
        if with_local:
            vs.create_secret(conn, name="LOCAL", sealed=LOCAL)
    agent.calls.clear()
    names = "WORK,LOCAL" if with_local else "WORK"
    out = tmp_path / "output"
    if purpose == "fetch":
        args = SimpleNamespace(auth="WORK", url="https://example.test/api", input_error=None, caller_pid=1,
                               session_id="ses_requester", method="GET", header=[], body=None,
                               no_approval_wait=True, approval_wait=None)
    elif purpose == "run":
        bridge = Mock(stdout_path="out", stderr_path="err", stdin_path="in", env_path="env", keep_env_path="keep")
        monkeypatch.setattr(cli, "_AgentRunOutputBridge", lambda *a, **kw: nullcontext(bridge))
        args = _parse("run", "--env", names, "--no-approval-wait", "--", "true")
    elif purpose == "totp":
        args = _parse("totp", "WORK", "--no-approval-wait")
    elif purpose == "inject":
        args = _parse("inject", "--env", names, "--out", str(out))
    else:
        pytest.fail(f"missing source approval contract for {purpose}")

    def invoke(expected_exit):
        if purpose == "fetch":
            response = _fetch(args, engine)
            assert response["execution"] == ("not_executed" if expected_exit else "completed"), response
            assert response["exit_code"] == expected_exit
            return response["payload"]
        action = {"run": cli.cmd_vault_run, "totp": cli.cmd_vault_totp, "inject": cli.cmd_vault_inject}[purpose]
        assert action(args) == expected_exit, capsys.readouterr().err
        captured = capsys.readouterr()
        return json.loads(captured.err if expected_exit else captured.out or "{}")

    error = invoke(1)
    if purpose == "inject":
        assert error["code"] == "not_to_file" and "WORK" in error["error"]
        assert not agent.calls and not out.exists()
        with engine.connect() as conn:
            assert not vs.list_requests(conn) and not conn.scalar(select(vault_grants.c.id))
        return
    verb = "totp" if purpose == "totp" else "deliver." + purpose
    assert error["code"] == "approval_required" and verb not in agent.verbs
    with engine.begin() as conn:
        request = vs.get_request(conn, error["details"]["request_id"])
        option = request["card"]["grant_options"][0]
        assert option["member_snapshot"] == ["WORK"] and option["purpose"] == purpose
        label = option["member_fields"][0]["onepassword"]
        assert (label["title"], label["vault_title"]) == ("Work", "Group")
        grant = vs.create_grant(conn, member_names=option["member_snapshot"], source_selector=option["source_selector"],
                                purpose=purpose, request_id=request["id"], session_id="ses_requester")
    assert grant["one_shot"]
    args.grant_id = grant["id"]
    status = select(vault_grants.c.status).where(vault_grants.c.id == args.grant_id)
    if purpose == "fetch":
        args.url = "https://elsewhere.test/api"
        assert invoke(1)["code"] == "host_not_allowed" and verb not in agent.verbs
        with engine.connect() as conn:
            assert conn.scalar(status) == "active"
        args.url = "https://example.test/api"
    result = invoke(0)
    call = agent.calls[-1]
    assert call["type"] == verb and "grant_id" not in call  # Standard approval is local, not a Protected DEK.
    if purpose == "run":
        assert agent.commands_started == 1
        assert [s["tier"] for s in call["secrets"]] == (["source", "standard"] if with_local else ["source"])
        source = call["secrets"][0]
    elif purpose == "fetch":
        assert result["status"] == 200 and result["body"] == "response"
        assert call["request"]["url"] == args.url and call["request"]["allowed_hosts"] == ["example.test"]
        source = call["auth"]
    else:
        assert result["code"] == "123456"
        source = call
    assert source["tier"] == "source" and source["item_id"] == LOGIN
    assert source["field_id"] == ("TOTP_" + A if purpose == "totp" else "password")
    assert invoke(1)["code"] == "grant_unavailable"
    assert agent.verbs.count(verb) == 1
    with engine.connect() as conn:
        assert conn.scalar(status) == "expired" and not vs.list_requests(conn, status="pending")
        if purpose == "totp":
            assert any(r["event"] == "totp_code_issued" for r in vs.list_audit(conn, secret_name="WORK"))
        else:
            assert vs.get_secret_meta(conn, "WORK")["use_count"] == 1
        if with_local:
            assert vs.get_secret_meta(conn, "LOCAL")["use_count"] == int(purpose == "run")
    args.grant_id = None
    assert invoke(1)["code"] == "approval_required" and agent.verbs.count(verb) == 1


def test_source_endpoint_uses_catalog_and_drops_agent_diagnostics(home, monkeypatch, caplog):
    from core.services import settings
    from tests.ui_server_test_helpers import csrf_headers
    from vibe import ui_server
    from vibe.i18n import t
    engine, agent = home
    client = ui_server.app.test_client()
    headers = csrf_headers(client)
    config = settings.load_config_or_default()
    monkeypatch.setattr(settings, "load_config_or_default", lambda: config)
    messages = []
    for language in ("en", "zh"):
        config.language = language
        key = op.challenge(engine, {"source_id": SID}, user_context=OWNER, binding="local:owner")
        body = dict(source_id=SID, approval={k: key[k] for k in ("nonce", "expires_at_unix")}, blind_box=BOX)
        agent.failure = ("source.connect", "token_refused")
        response = client.post("/api/vault/sources/connect", json=body, headers=headers)
        assert response.status_code == 409
        payload = response.get_json()
        assert payload["code"] == "token_refused" and payload["retry_after_secs"] == 11
        assert payload["message"] == t("vault.onepassword.token_refused", language) and "1Password" in payload["message"]
        messages.append(payload["message"])
    assert messages[0] != messages[1]
    with engine.connect() as conn:
        observed = str((messages, caplog.text, list(conn.connection.driver_connection.iterdump())))
        assert all(marker not in observed for marker in ("discard-this", BOX["ct"], "fixture-cipher"))


def test_totp_fetch_and_approval_enforce_standard_policy(home, capsys):
    engine, agent = home
    _connect(engine)
    assert cli.cmd_vault_totp(_parse("totp", "WORK")) == 0, capsys.readouterr().err
    assert agent.calls[-1]["field_id"] == "TOTP_" + A and agent.calls[-1]["type"] == "totp"
    capsys.readouterr()
    assert cli.cmd_vault_run(_parse("run", "--env", "WORK.totp", "--", "true")) == 1
    assert json.loads(capsys.readouterr().err)["code"] == "wrong_kind"
    assert cli.cmd_vault_totp(_parse("totp", "WORK.password")) == 1
    assert json.loads(capsys.readouterr().err)["code"] == "wrong_kind"
    args = SimpleNamespace(auth="WORK", url="https://elsewhere.test", input_error=None, caller_pid=1,
                           session_id=None, method="GET", header=[], body=None, no_approval_wait=True, approval_wait=None)
    assert _fetch(args, engine)["execution"] == "not_executed" and "deliver.fetch" not in agent.verbs
    args.url = "https://example.test"
    assert _fetch(args, engine)["execution"] == "completed"
    assert agent.calls[-1]["auth"]["field_id"] == "password" and "grant_id" not in agent.calls[-1]
    with engine.begin() as conn:
        vs.update_secret_metadata(conn, "WORK", always_ask=True)
    assert cli.cmd_vault_run(_parse("run", "--env", "WORK", "--no-approval-wait", "--", "true")) == 1
    assert json.loads(capsys.readouterr().err)["code"] == "approval_required"
    assert "deliver.run" not in agent.verbs
