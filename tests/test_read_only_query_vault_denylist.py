"""Raw queries deny Vault envelopes, state_meta, and normalized ACL evidence, not audit events."""

from __future__ import annotations

import sqlite3

import pytest

from storage.read_only_query import ReadOnlyQueryError, run_read_only_query
from vibe.authorization import instance_owner_context


def _make_db(tmp_path):
    db = tmp_path / "vault_test.sqlite"
    conn = sqlite3.connect(db)
    conn.execute("create table vault_auth_factors (id text, probe_fp text)")
    conn.execute("create table vault_secrets (id text, name text, ciphertext text)")
    conn.execute("insert into vault_secrets values ('1', 'OPENAI_API_KEY', 'ciphered')")
    conn.execute("create table state_meta (key text primary key, value_json text, updated_at text)")
    conn.execute(
        "insert into state_meta values ('vault.setup.v1', '{\"copies\":[]}', '2026-12-26T00:00:00Z')"
    )
    conn.execute(
        "insert into state_meta values ('vault.daemon_agent_binding_key.v1', '\"secret-jwk\"', '2026-12-26T00:00:00Z')"
    )
    conn.execute(
        "insert into state_meta values ('compatibility_epoch', '4', '2026-12-26T00:00:00Z')"
    )
    conn.execute("create view state_meta_view as select key, value_json from state_meta")
    conn.execute("create table auth_codes (code text primary key)")
    conn.execute("create table session_envelopes (message_id text, subject text)")
    conn.execute("create table configured_assistants (id text, command text)")
    conn.execute("insert into configured_assistants values ('fixture', 'local-test --private-arg')")
    conn.execute("create table vault_audit (id text, event text)")
    conn.execute("insert into vault_audit values ('a', 'created')")
    conn.execute("create table vault_audit_access_snapshots (id integer primary key, snapshot text)")
    conn.execute("insert into vault_audit_access_snapshots values (1, 'private ACL evidence')")
    conn.execute("create view audit_snapshot_view as select * from vault_audit_access_snapshots")
    conn.commit()
    conn.close()
    return db


@pytest.mark.parametrize("query", [
    "select * from session_envelopes",
    "select * from auth_codes",
    "select id, command from configured_assistants",
    "select * from vault_secrets",
    "select probe_fp from vault_auth_factors",
    "select * from state_meta",
    "select key, value_json from main.state_meta where key = 'vault.setup.v1'",
    "select key from STATE_META",
    "select count(*) from state_meta",
    "select 1 from state_meta",
    "select a.event, s.value_json from vault_audit a join state_meta s on s.key = 'vault.setup.v1'",
    "select (select value_json from state_meta limit 1)",
    "select * from state_meta_view",
    "with state_meta as (select * from main.state_meta) select * from state_meta",
    "select * from vault_audit_access_snapshots",
    "select snapshot from vault_audit_access_snapshots where id = 1",
    "select a.event, s.snapshot from vault_audit a join vault_audit_access_snapshots s on s.id = 1",
    "select (select snapshot from vault_audit_access_snapshots limit 1)",
    "select * from audit_snapshot_view",
])
def test_private_table_reads_are_denied(tmp_path, query):
    db = _make_db(tmp_path)
    with pytest.raises(ReadOnlyQueryError):
        run_read_only_query(query, page_request=None, db_path=db)


def test_state_meta_is_denied_for_owner_and_omitted_from_hints(tmp_path):
    db = _make_db(tmp_path)
    with pytest.raises(ReadOnlyQueryError) as exc_info:
        run_read_only_query(
            "with state_meta as (select * from main.state_meta) select * from state_meta",
            page_request=None,
            db_path=db,
            user_context=instance_owner_context(),
        )
    assert exc_info.value.hint == "Rows of 'state_meta' are not readable through vibe data query."

    with pytest.raises(ReadOnlyQueryError) as hint_exc:
        run_read_only_query("select * from state_met", page_request=None, db_path=db)
    assert "state_meta" not in (hint_exc.value.hint or "")


def test_select_vault_secrets_column_is_denied(tmp_path):
    db = _make_db(tmp_path)
    with pytest.raises(ReadOnlyQueryError):
        run_read_only_query("select name from vault_secrets", page_request=None, db_path=db)


def test_sibling_vault_table_is_queryable(tmp_path):
    db = _make_db(tmp_path)
    result = run_read_only_query("select * from vault_audit", page_request=None, db_path=db)
    assert [row["event"] for row in result.rows] == ["created"]
