"""Status and doctor expose only aggregate Vault checkpoint debt, and only when pending."""

import json
from types import SimpleNamespace

from storage import vault_service
from storage.models import state_meta
from vibe import api, cli


def test_status_and_doctor_wal_cleanup_diagnostics(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    monkeypatch.setattr(cli, "_render_status", lambda: '{}')
    monkeypatch.setattr("vibe.upgrade.blocked_upgrade_for_cli", lambda version: None)
    monkeypatch.setattr(cli, "_doctor", lambda **kwargs: {"ok": True, "groups": []})
    key = "vault_wal_cleanup_owed"
    assert cli.cmd_status() == 0
    assert key not in json.loads(capsys.readouterr().out)
    assert not cli.paths.get_sqlite_state_path().exists()

    engine = api._vault_engine()
    with engine.begin() as conn:
        state = vault_service.mark_wal_cleanup_owed(conn, "PRIVATE_MARKER")
        vault_service.record_wal_cleanup_attempt(conn, busy=True)
    for command in (cli.cmd_status, lambda: cli.cmd_doctor(SimpleNamespace(json=True)), cli.cmd_doctor):
        assert command() == 0
        output = capsys.readouterr().out
        assert "PRIVATE_MARKER" not in output and output.count(key) == 1
        if command is cli.cmd_doctor:
            assert "secret_count" in output and "attempt_count" in output
            continue
        diag = json.loads(output)[key]
        assert diag == {
            "pending": True,
            "secret_count": 1,
            "owed_since": state["owed_since"],
            "age_seconds": diag["age_seconds"],
            "attempt_count": 1,
            "last_attempt_at": diag["last_attempt_at"],
            "last_busy": True,
        }
        assert diag["age_seconds"] >= 0 and diag["last_attempt_at"] >= state["owed_since"]

    for raw in ("{", "[]", json.dumps({**state, "last_attempt_at": "PRIVATE_VALUE"})):
        with engine.begin() as conn:
            conn.execute(state_meta.update().where(state_meta.c.key == "vault.wal_cleanup_owed.v1").values(value_json=raw))
            assert vault_service.read_wal_cleanup_owed(conn) is None
        assert cli.cmd_doctor(SimpleNamespace(json=True)) == 0
        output = capsys.readouterr().out
        assert key not in json.loads(output) and "PRIVATE_VALUE" not in output
