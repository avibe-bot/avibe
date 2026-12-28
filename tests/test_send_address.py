"""Direct addresses must not choose a kind by spelling or alter Run authority."""

import pytest
from sqlalchemy import event

from core.send_address import AddressError, SendAddress, parse_address, send_arguments
from storage.db import create_sqlite_engine
from storage.models import agent_sessions


def test_unknown_address_lists_only_authorized_visible_handles(tmp_path, sqlite_schema_db_factory):
    from core.send_address import unknown_address
    from storage.agent_session_rows import create_agent_session_row
    from vibe.authorization import AuthorizationContext, invocation_authority

    db = create_sqlite_engine(sqlite_schema_db_factory(tmp_path / 'bots.sqlite'))
    try:
        with db.begin() as conn:
            for handle in ('zed', 'hidden', 'alice'):
                conn.exec_driver_sql('INSERT INTO agents(id,name,normalized_name,backend,enabled,source,metadata_json,created_at,updated_at) '
                                     "VALUES (?,?,?,'vibey',?,'user',json_object('bot',json_object('handle',?)),'now','now')",
                                     (handle, handle, handle, handle != 'hidden', handle))
                create_agent_session_row(conn, session_id='ses_'+handle, session_anchor=handle, agent_id=handle, scope_id=None,
                                         metadata={'kind':'bot'}, agent_backend='vibey', workdir=str(tmp_path))
            for role, bots in (('viewer', []), ('member', ['alice', 'zed'])):
                who = AuthorizationContext(instance_role=role, is_remote=True)
                assert unknown_address(conn, authorization_context=who) == dict(ok=False, code='unknown_address', bots=bots)
            assert unknown_address(conn, authorization_context=None)['bots'] == ['alice', 'zed']
            remote = AuthorizationContext(is_remote=True)
            assert unknown_address(conn, authorization_context=remote)['bots'] == []
            with invocation_authority(remote):
                assert unknown_address(conn, authorization_context=None)['bots'] == []
    finally:
        db.dispose()


@pytest.mark.parametrize("handle", ["sesame", "sesr3l8q5w2n7"])
def test_session_exact_match_wins_even_for_a_valid_bot_handle(tmp_path, sqlite_schema_db_factory, handle):
    db = create_sqlite_engine(sqlite_schema_db_factory(tmp_path / "addresses.sqlite"))
    try:
        with db.begin() as conn:
            address = parse_address(f"{handle}/50414")
            assert address == SendAddress(handle, 50414)
            assert address.target(conn) == {"bot": handle}
            conn.execute(agent_sessions.insert().values(
                id=handle, status="archived", agent_backend="vibey", agent_variant="vibey", session_anchor=handle,
                native_session_id=handle, metadata_json="{}", created_at="before", updated_at="before",
            ))
            seen = []

            @event.listens_for(conn, "before_cursor_execute")
            def capture(_conn, _cursor, sql, args, *_):
                seen.append((sql, args))

            assert address.target(conn) == {"session_id": handle}
            [(sql, params)] = seen
            plan = conn.exec_driver_sql("EXPLAIN QUERY PLAN " + sql, params).all()
            assert len(plan) == 1 and "SEARCH agent_sessions" in plan[0][3], plan
            assert parse_address(handle).target(conn) == {"session_id": handle}
    finally:
        db.dispose()


@pytest.mark.parametrize("value", [
    "", "50414", "top_01KD", "slack::channel::C0A1B2", "qa@harbor", "ann@example.com", "bad\nname",
    "product/", "product/-1", "product/0", "product/١", "product/1/2", "product/9223372036854775808",
    "product/" + "9" * 5000,
])
def test_invalid_addresses_never_become_new_messages(value):
    with pytest.raises(AddressError):
        parse_address(value)


@pytest.mark.parametrize('value', ['@product', '@<bot:product>', '#<sesabc1234567>', '产品伙伴', 'Display Name'])
def test_mentions_and_display_names_use_the_unknown_name_refusal(value):
    with pytest.raises(AddressError, match='unknown_address'):
        parse_address(value)


@pytest.mark.parametrize('kind,value', [('bot', '产品'), ('session_id', 'nonexistent/value'), ('bot', 'name/'),
                                         ('session_id', 'top_01KD'), ('session_id', 'name/-1')])
def test_ordinary_explicit_targets_reach_the_legacy_resolver_unchanged(kind, value):
    from argparse import Namespace
    from core.send_address import resolve_run_address

    args = Namespace(**{kind: value})
    assert resolve_run_address(args) is None
    assert vars(args) == {kind: value}


def test_only_the_four_wire_fields_are_allowed():
    body = dict(address="sesame/12", message="brief", queue=True, no_reply=False)
    assert send_arguments(body) == ("sesame/12", dict(message="brief", queue=True, no_reply=False))
    for key, value in [
        ("sender", "ses_admin"), ("session_id", "ses_admin"), ("bot", "another"), ("answers", 12),
        ("sync_run", True), ("close_after", True), ("agent", "worker"), ("message_file", "/dev/stdin"),
        ("message", None), ("queue", 1), ("address", []), ("no_reply", "true"),
    ]:
        with pytest.raises(ValueError):
            send_arguments({**body, key: value})
