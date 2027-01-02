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
from storage.models import metadata, vault_source_requests, vault_secrets, vault_sources
from storage.vault_crypto import Sealed
from vibe import api, cli, vault_sources as op
from vibe.avault_agent import AvaultAgentClient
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
        self.versions = {A: 2, B: 3}
        self.fields = [_field("password"), _field("TOTP_" + A, kind="Totp"), _field(OTHER, "Custom Key")]
        self.failure = None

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
        if self.failure and self.failure[0] == verb:
            return dict(ok=False, error="discard-this-diagnostic", statuses=[403, "discard-this-status"],
                        code=self.failure[1], retry_after_secs=11, requests=7)
        if verb == "source.connect":
            sid = p["source_id"]
            result = dict(source_id=sid, may_write=None,
                          envelope=dict(v=1, domain="external-source", provider="onepassword", scheme="machine-aesgcm-v1",
                                        source=sid, vaults=sorted(self.entries), ciphertext="fixture-cipher", nonce="n", wrap_meta="m"),
                          vaults=[dict(id=k, title="Group", content_version=self.versions[k], active_items=len(v))
                                  for k, v in self.entries.items()])
        elif verb == "source.list":
            result = dict(content_version=self.versions[vid], title="Group", entries=self.entries[vid])
        elif verb == "source.status":
            assert p["probe"] is True
            result = dict(last_code=None, vaults=[dict(id=k, content_version=self.versions.get(k), gone=k not in self.versions)
                                                  for k in p["envelope"]["vaults"]])
        elif verb == "source.item":
            result = dict(fields=self.fields)
        elif verb == "source.forget":
            result = dict(forgotten=True)
        elif verb == "deliver.run":
            result = dict(exit_code=0)
        elif verb == "deliver.fetch":
            result = dict(status=200, headers={}, body="response")
        elif verb == "deliver.inject":
            result = dict(ok=True)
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
    monkeypatch.setattr(api, "_publish_vaults_updated", lambda **_: None)
    monkeypatch.setattr(cli, "_publish_cli_vaults_updated", lambda **_: None)
    monkeypatch.setattr(cli, "_publish_cli_vault_request_notification", lambda *a, **kw: None)
    monkeypatch.setattr(api, "_run_avault", lambda *a, **kw: pytest.fail("standalone fallback"))
    monkeypatch.setenv("AVIBE_SESSION_ID", "ses_requester")
    yield engine, agent
    engine.dispose()


def _connect(engine, sid=SID, replaces=None):
    data = dict(source_id=sid, replace_source_id=replaces)
    key = op.challenge(engine, data, user_context=OWNER, binding="browser")
    data.update(blind_box=BOX, approval={k: key[k] for k in ("nonce", "expires_at_unix")})
    return op.connect(engine, data, user_context=OWNER, binding="browser")["source"]


def _parse(*args):
    return cli.build_parser().parse_args(["vault", *args])


def _spent(engine, sid=SID):
    with engine.connect() as conn:
        return conn.scalar(select(func.sum(vault_source_requests.c.requests)).where(vault_source_requests.c.source_id == sid))


def test_source_schema_roundtrip_keeps_local_records(tmp_path):
    path = tmp_path / "upgrade.sqlite"
    migrations.run_migrations(path, revision="20270102_0169")
    cfg = migrations.alembic_config(path)
    engine = create_sqlite_engine(path)
    with engine.begin() as conn:
        vs.create_secret(conn, name="LOCAL", sealed=LOCAL)
    for target in ("20270102_0171", "20270102_0169", "20270102_0171"):
        down = target.endswith("0169")
        (command.downgrade if down else command.upgrade)(cfg, target)
        assert inspect(engine).has_table("vault_sources") is not down
        with engine.connect() as conn:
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
    assert listed["capabilities"]["onepassword"] and listed["secrets"][0]["fields"] == []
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
    with pytest.raises(vs.SourceError, match="revoked"):
        _connect(engine, SECOND, SID)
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


def test_program_names_are_prefixed_and_explicit_local_create_wins_over_gone(home):
    engine, agent = home
    agent.entries[A] = [_entry(LOGIN, "PATH"), _entry(OTHER, "LD_PRELOAD")]
    _connect(engine)
    assert {r["name"] for r in api.get_vault_secrets()["secrets"]} == {"OP_PATH", "OP_LD_PRELOAD"}
    agent.entries[A] = []
    agent.versions[A] += 1
    op.sync(engine, reason="manual")
    with engine.begin() as conn:
        vs.create_secret(conn, name="OP_PATH", sealed=LOCAL)
        pending = vs.create_provision_request(conn, "OP_LD_PRELOAD")
        assert pending["status"] == "pending"
        vs.fulfill_provision(conn, pending["id"], LOCAL)
    agent.entries[A] = [_entry(LOGIN, "Renamed"), _entry(OTHER, "Changed")]
    agent.versions[A] += 1
    op.sync(engine, reason="manual")
    with engine.connect() as conn:
        assert vs.get_envelope(conn, "OP_PATH") == LOCAL
        assert vs.get_secret_meta(conn, "OP_PATH_2")["onepassword"]["item_id"] == LOGIN
        assert vs.get_secret_meta(conn, "OP_LD_PRELOAD_2")["onepassword"]["item_id"] == OTHER


def test_member_budget_and_guest_visibility(home):
    engine, agent = home
    _connect(engine)
    guest = AuthorizationContext(instance_role="viewer", subject="outside", is_remote=True)
    member = AuthorizationContext(instance_role="member", subject="other", is_remote=True)
    assert api.get_vault_secrets(user_context=guest)["sources"] == []
    assert not api.get_vault_secrets(user_context=guest)["secrets"]
    op.sync(engine, reason="manual", user_context=member)
    with pytest.raises(vs.SourceError, match="limit"):
        op.prepare(engine, ["WORK"], opening=True, user_context=member)
    assert "source.status" not in agent.verbs and "source.item" not in agent.verbs
    with engine.begin() as conn:
        conn.execute(vault_sources.update().values(last_look=0))
        store.record_cost(conn, SID, 800)
    op.sync(engine, reason="manual", user_context=member)
    assert "source.status" not in agent.verbs
    op.sync(engine, reason="manual", user_context=OWNER)
    assert agent.verbs[-1] == "source.status"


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


def test_run_multiple_accounts_and_inject_use_source_wire_and_ordinary_audit(home, tmp_path, monkeypatch, capsys):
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
    with engine.begin() as conn:
        vs.update_secret_metadata(conn, "WORK", tags=["deploy"])
    assert cli.cmd_vault_inject(_parse("inject", "--tag", "deploy", "--out", str(tmp_path / "output"))) == 0
    assert [s["field_id"] for s in agent.calls[-1]["secrets"]] == ["password", OTHER]
    with engine.connect() as conn:
        assert vs.get_secret_meta(conn, "WORK")["use_count"] == 2
    op.disconnect(engine, SID, user_context=OWNER)
    with engine.connect() as conn:
        assert any(r["event"] == "delivered" for r in vs.list_audit(conn, secret_name="WORK"))


def test_totp_fetch_and_approval_enforce_standard_policy(home, capsys):
    engine, agent = home
    _connect(engine)
    assert cli.cmd_vault_totp(_parse("totp", "WORK")) == 0, capsys.readouterr().err
    assert agent.calls[-1]["field_id"] == "TOTP_" + A and agent.calls[-1]["type"] == "totp"
    capsys.readouterr()
    assert cli.cmd_vault_run(_parse("run", "--env", "WORK.totp", "--", "true")) == 1
    assert json.loads(capsys.readouterr().err)["code"] == "wrong_kind"
    assert api.generate_vault_totp_code("WORK", {})["code"] == "123456"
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
