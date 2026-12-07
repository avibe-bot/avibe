"""Temporary Vault lifecycle: no handoff or legacy envelope past the boundary."""
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from core import scheduled_tasks
from core.handlers.vault_requests import _fetch
from storage import vault_service as vs
from storage.db import create_sqlite_engine
from storage.models import metadata, vault_audit, vault_secrets
from storage.vault_crypto import Sealed
from vibe import api, cli


@pytest.fixture
def vault(tmp_path, monkeypatch):
    path = tmp_path / "temporary-vault.sqlite"
    engine = create_sqlite_engine(path)
    metadata.create_all(engine)
    monkeypatch.setattr(cli, "_open_vault_engine", lambda **_: engine)
    monkeypatch.setattr(api, "_vault_engine", lambda: engine)
    monkeypatch.setattr(cli, "_publish_cli_vaults_updated", lambda **_: None)
    monkeypatch.setattr(api, "_publish_vaults_updated", lambda **_: None)
    monkeypatch.setattr(scheduled_tasks, "get_cached_sqlite_engine", lambda *_: engine)
    monkeypatch.setattr(scheduled_tasks.paths, "get_sqlite_state_path", lambda: path)
    monkeypatch.setenv("AVIBE_SESSION_ID", "ses_requester")
    yield engine
    engine.dispose()


def _sealed(name):
    # Sentinel ciphertext only. This fixture never uses the real keychain/avault.
    return Sealed(f"test-ciphertext:{name}", "test-nonce", "test-wrapped-dek")


def _request_and_save(vault, *, name="TEMP_TEST", minutes=5, session="ses_requester"):
    with vault.begin() as conn:
        req = vs.create_provision_request(conn, name, temporary_minutes=minutes, requester={"session_id": session})
        return vs.fulfill_provision(conn, req["id"], _sealed(name))


def _clock(monkeypatch, at):
    monkeypatch.setattr(vs, "_now", lambda: at.isoformat())


def _parse(*args):
    return cli.build_parser().parse_args(["vault", *args])


@pytest.mark.parametrize(("args", "expected"), [([], None), (["--temp"], 15), (["--temp", "5"], 5), (["--temp", "1440"], 1440)])
def test_cli_temporary_bounds_and_default(args, expected):
    assert _parse("request", "TEMP_TEST", *args).temp == expected


@pytest.mark.parametrize("invalid", ["4", "1441", "-1", "5.0", "fifteen"])
def test_cli_invalid_temporary_minutes_are_argument_errors(invalid):
    with pytest.raises(SystemExit) as caught:
        _parse("request", "TEMP_TEST", "--temp", invalid)
    assert caught.value.code == 2


def test_request_then_browser_save_forces_static_standard_and_strips_tags(vault, monkeypatch, capsys):
    request_spec = '{"kind":"keypair","protection":"protected","tags":["remove-me"]}'
    assert cli.cmd_vault_request(_parse("request", "TEMP_TEST", "--temp", "--spec-json", request_spec)) == 0
    request_id = json.loads(capsys.readouterr().out)["request_id"]
    public = api.get_vault_requests(status="pending")["requests"][0]
    assert public["temporary"] is True and public["temporary_minutes"] == 15
    assert api.get_vault_provision_request(request_id)["request"]["temporary_minutes"] == 15
    assert api.get_vault_provision_request_by_name("TEMP_TEST")["request"]["temporary"] is True
    assert public["delivery"]["spec"] == {"kind": "static", "protection": "standard"}

    seal = Mock(side_effect=lambda record, box: _sealed(record))
    monkeypatch.setattr(api, "avault_seal_blind_box", seal)
    box = {"scheme": "hpke-x25519-hkdfsha256-aes256gcm-v1", "enc": "fixture", "ct": "fixture"}
    secret = api.create_vault_secret({
        "name": "TEMP_TEST", "provision_request_id": request_id, "kind": "keypair",
        "protection": "protected", "signer_kind": "hd-seed", "establishing_vmk": True,
        "blind_box": box, "default_field": "password",
        "fields": [{"name": "token", "record": "TEMP_TEST.token", "blind_box": box}],
        "tags": ["remove-me"], "links": {"skills": ["not-a-link"]}, "temporary_minutes": 999,
    })["secret"]
    assert [call.args[0] for call in seal.call_args_list] == ["TEMP_TEST", "TEMP_TEST.token"]
    assert secret["kind"] == "static" and secret["protection"] == "standard"
    assert secret["temporary"] is True and secret["tags"] == []
    assert secret["fields"] == ["password", "token"]
    assert datetime.fromisoformat(secret["expires_at"]) - datetime.fromisoformat(secret["created_at"]) == timedelta(minutes=15)
    assert secret["expires_at"] != public["expires_at"]
    assert api.get_vault_secrets()["secrets"][0]["temporary"] is True
    assert cli._vault_secret_row(secret)["expires_at"] == secret["expires_at"]
    with vault.connect() as conn:
        stored = conn.execute(select(vault_secrets)).mappings().one()
        assert all(stored[col] is None for col in ("ciphertext", "nonce", "wrap_meta", "fields", "tags"))
        assert stored["temporary_envelopes"]


def test_temporary_form_cannot_be_bypassed_or_recreated_before_deletion(vault):
    with vault.begin() as conn:
        req = vs.create_provision_request(conn, "TEMP_TEST", temporary_minutes=5)
    with vault.begin() as conn:
        with pytest.raises(vs.InvalidRequestError):
            vs.create_provision_request(conn, "TEMP_TEST")
    with vault.begin() as conn:
        # An older client that sees only the released columns still fails closed.
        with pytest.raises(IntegrityError, match="temporary vault request requires temporary fulfillment"):
            conn.exec_driver_sql("INSERT INTO vault_secrets(id, name, created_at, updated_at) VALUES ('old', 'TEMP_TEST', 't', 't')")
    with vault.begin() as conn:
        vs.fulfill_provision(conn, req["id"], _sealed("TEMP_TEST"))
        with pytest.raises(vs.SecretExistsError):
            vs.create_provision_request(conn, "TEMP_TEST", temporary_minutes=5)
        with pytest.raises(IntegrityError, match="temporary vault secret is immutable"):
            conn.exec_driver_sql("UPDATE vault_secrets SET ciphertext = 'legacy' WHERE name = 'TEMP_TEST'")


@pytest.mark.parametrize("mode", ["run", "fetch"])
def test_expiry_at_use_deletes_before_any_second_handoff(vault, mode, monkeypatch, capsys):
    secret = _request_and_save(vault)
    expiry = datetime.fromisoformat(secret["expires_at"])
    _clock(monkeypatch, expiry - timedelta(microseconds=1))
    if mode == "run":
        handoff = Mock(return_value={"exit_code": 0})
        monkeypatch.setattr(api, "avault_deliver_run", handoff)

        def use():
            outcome = cli.cmd_vault_run(_parse("run", "--env", "TEMP_TEST", "--", "true"))
            streams = capsys.readouterr()
            return outcome, streams.out + streams.err
    else:
        handoff = Mock(return_value={"status": 200, "body": "fixture"})
        monkeypatch.setattr(api, "avault_deliver_fetch", handoff)
        with vault.begin() as conn:
            # Set fetch policy at creation through a separate temporary form.
            req = vs.create_provision_request(conn, "TEMP_FETCH", temporary_minutes=5)
            secret = vs.create_secret(conn, name="TEMP_FETCH", sealed=_sealed("TEMP_FETCH"),
                                      provision_request_id=req["id"], policy={"allowed_hosts": ["example.test"], "auth": {"type": "bearer"}})
        expiry = datetime.fromisoformat(secret["expires_at"])
        _clock(monkeypatch, expiry - timedelta(microseconds=1))

        def use():
            outcome = _fetch(SimpleNamespace(auth="TEMP_FETCH", url="https://example.test", input_error=None, caller_pid=1,
                                             session_id=None, method="GET", header=[], body=None,
                                             no_approval_wait=True, approval_wait=None), vault)
            return (0 if outcome.get("execution") == "completed" else 1), str(outcome)

    assert use()[0] == 0
    _clock(monkeypatch, expiry)
    status, error = use()
    assert status == 1 and "secret_expired" in error
    handoff.assert_called_once()
    with vault.begin() as conn:
        assert conn.execute(select(vault_secrets).where(vault_secrets.c.name == secret["name"])).first() is None
        history = next(row for row in vs.list_audit(conn, secret_name=secret["name"]) if row["event"] == "deleted")
        assert f"test-ciphertext:{secret['name']}" not in str(history) and "test-wrapped-dek" not in str(history)
        assert '"reason": "expired"' in history["delivery"] and '"use_count": 1' in history["delivery"]
        assert secret["created_at"] in history["delivery"]
        assert vs.create_provision_request(conn, secret["name"], temporary_minutes=5)["status"] == "pending"


def test_inject_reveal_and_edits_are_refused(vault, monkeypatch, tmp_path, capsys):
    _request_and_save(vault)
    deliver = Mock(side_effect=AssertionError("must never hand off"))
    monkeypatch.setattr(api, "avault_deliver_inject", deliver)
    path = tmp_path / "forbidden.env"
    assert cli.cmd_vault_inject(_parse("inject", "--env", "TEMP_TEST", "--out", str(path))) == 1
    captured = capsys.readouterr()
    assert "temporary_secret_delivery_forbidden" in captured.out + captured.err
    assert not path.exists() and deliver.call_count == 0
    with pytest.raises(api.VaultApiError) as reveal:
        api.create_vault_reveal_context("TEMP_TEST")
    assert reveal.value.code == "temporary_secret_delivery_forbidden"
    with pytest.raises(api.VaultApiError) as edit:
        api.update_vault_secret("TEMP_TEST", {"description": "Edited"})
    assert edit.value.code == "temporary_secret_immutable"
    with pytest.raises(api.VaultApiError):
        api.update_vault_secret("TEMP_TEST", {"name": "RENAMED"})
    for change in (
        lambda conn: vs.update_secret_classification(conn, "TEMP_TEST", protection="protected"),
        lambda conn: vs.update_secret_field(conn, "TEMP_TEST", "value", _sealed("replacement"), record="TEMP_TEST"),
        lambda conn: vs.update_secret_field(conn, "TEMP_TEST", "extra", _sealed("added"), record="TEMP_TEST.extra"),
    ):
        with vault.begin() as conn, pytest.raises(vs.TemporarySecretImmutableError):
            change(conn)


def test_release_only_for_requesting_session_and_owner_delete_is_unchanged(vault, monkeypatch, capsys):
    _request_and_save(vault)
    _request_and_save(vault, name="OWNER_DELETE")
    with vault.begin() as conn:
        vs.create_secret(conn, name="ORDINARY", sealed=_sealed("ORDINARY"))
    assert cli.cmd_vault_release(_parse("release", "ORDINARY")) == 1
    monkeypatch.setenv("AVIBE_SESSION_ID", "ses_other")
    assert cli.cmd_vault_release(_parse("release", "TEMP_TEST")) == 1
    assert cli._vault_secret_row(api.get_vault_secrets()["secrets"][-1])["temporary"] is True
    monkeypatch.setenv("AVIBE_SESSION_ID", "ses_requester")
    assert cli.cmd_vault_release(_parse("release", "TEMP_TEST")) == 0
    assert api.delete_vault_secret("OWNER_DELETE")["ok"] is True
    errors = capsys.readouterr()
    assert (errors.out + errors.err).count("temporary_secret_release_forbidden") == 2
    with vault.begin() as conn:
        assert vs.create_provision_request(conn, "TEMP_TEST", temporary_minutes=5)["status"] == "pending"
        reasons = [row["delivery"] for row in conn.execute(select(vault_audit).where(vault_audit.c.event == "deleted")).mappings()]
        assert any('"reason": "released"' in row for row in reasons)
        assert any('"reason": "owner_deleted"' in row for row in reasons)


def _startup_scan():
    # The supervisor calls this first scan asynchronously on startup and at
    # reconciliation. No second scheduler or stored service-owned state.
    scanner = object.__new__(scheduled_tasks.ScheduledTaskService)
    scanner._schedule_runtime_work_wake = Mock()
    return scanner._scan_vault_callback_work(limit=32, occupied=frozenset(), cursor=None)


def test_restart_sweeps_only_overdue_rows_and_sweep_failure_does_not_block_callbacks(vault, monkeypatch):
    secret = _request_and_save(vault)
    expiry = datetime.fromisoformat(secret["expires_at"])
    restarted = create_sqlite_engine(Path(vault.url.database))
    monkeypatch.setattr(scheduled_tasks, "get_cached_sqlite_engine", lambda *_: restarted)
    try:
        _clock(monkeypatch, expiry - timedelta(seconds=1))
        _startup_scan()
        with restarted.connect() as conn:
            assert vs.get_secret_meta(conn, "TEMP_TEST")["temporary"] is True

        _clock(monkeypatch, expiry)
        with monkeypatch.context() as fail:
            fail.setattr(vs, "sweep_temporary_secrets", Mock(side_effect=RuntimeError("simulated sweep failure")))
            items, _ = _startup_scan()
            assert any(item.observation["status"] == "fulfilled" for item in items)
        _startup_scan()
        with restarted.connect() as conn:
            assert vs.list_secrets(conn) == []
            with pytest.raises(vs.SecretExpiredError):
                vs.get_secret_record_meta(conn, "TEMP_TEST", delivery_mode="run")
            plan = conn.exec_driver_sql(
                "EXPLAIN QUERY PLAN SELECT id FROM vault_secrets WHERE temporary_expires_at <= ? ORDER BY temporary_expires_at LIMIT 32",
                (expiry.isoformat(),),
            ).all()
            assert any("SEARCH" in row[3] and "ix_vault_secrets_temporary_expiry" in row[3] for row in plan)
    finally:
        restarted.dispose()
