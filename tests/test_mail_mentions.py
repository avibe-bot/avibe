"""Tests for `@<mail:<address>>` Contacts mentions across resolution, privacy, input facts, and prompt."""
from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
from types import SimpleNamespace

from sqlalchemy import create_engine, insert

from core import mail_box, mail_own, mail_people
from core.agent_input import AgentInputMetadata, MentionedEntry, title_in_sight
from core.managed_skills import ManagedSkill
from core.mention_resolution import (
    enrich_message_rows_in_conn,
    extract_mail_mention_addresses,
    extract_mention_candidates,
    render_plain_mentions_in_conn,
    resolve_input_mentions,
)
from core.system_prompt_injection import BotPromptInfo, build_system_prompt_blocks
from modules.im.base import MessageContext
from storage import message_quotes, messages_service, topic_summary
from storage.models import mail_friend_work, mail_friends, metadata
from vibe.authorization import AuthorizationContext, instance_owner_context


def _memory_conn():
    engine = create_engine("sqlite:///:memory:")
    metadata.create_all(engine)
    return engine


def _seed_contacts(conn, origin: str, local: str):
    now = datetime(2026, 12, 29, 12, 0, tzinfo=timezone.utc).isoformat()
    scope = dict(backend_origin=origin, local_instance_id=local)
    # 1. Active Avibe friend named by owner ("max")
    conn.execute(
        insert(mail_friends).values(
            **scope,
            instance_id="inst_littlemax",
            label="littlemax",
            seal_key="sk1",
            sign_key="vk1",
            key_id="kid1",
            nickname="max",
            display_name="Max Original",
            request="req1",
            state="friend",
            name="pm",
            since=now,
            entry_id="fr_max",
        )
    )
    # 2. Active Avibe friend with same display name as an ordinary email friend (address is identity!)
    conn.execute(
        insert(mail_friends).values(
            **scope,
            instance_id="inst_other",
            label="harbor",
            seal_key="sk2",
            sign_key="vk2",
            key_id="kid2",
            nickname=None,
            display_name="Harbor Ops",
            request="req2",
            state="friend",
            name="ops",
            since=now,
            entry_id="fr_harbor",
        )
    )
    # 3. Blocked Avibe friend (must return None)
    conn.execute(
        insert(mail_friends).values(
            **scope,
            instance_id="inst_blocked",
            label="noisy",
            seal_key="sk3",
            sign_key="vk3",
            key_id="kid3",
            nickname="Blocked Person",
            display_name="Noisy",
            blocked_at=now,
            request="req3",
            state="friend",
            name="spam",
            since=now,
            entry_id="fr_blocked",
        )
    )
    # 4. Pending sent request (state='asked', not a friend yet -> must return None)
    conn.execute(
        insert(mail_friends).values(
            **scope,
            instance_id="inst_asked",
            label="pending",
            seal_key="sk4",
            sign_key="vk4",
            key_id="kid4",
            nickname="Pending",
            display_name="Pending",
            request="req4",
            state="asked",
            name="hi",
            since=now,
            entry_id="fr_asked",
        )
    )
    # 5. Own other Avibe ("test") with partner "wai" ("歪比")
    conn.execute(
        insert(mail_friends).values(
            **scope,
            instance_id="inst_test",
            label="test",
            seal_key="sk5",
            sign_key="vk5",
            key_id="kid5",
            request="req5",
            state="friend",
            added_by=mail_own.OWN,
            since=now,
            entry_id="own_test",
        )
    )
    conn.execute(
        insert(mail_friend_work).values(
            **scope,
            kind=mail_own.NAMES,
            slot="inst_test",
            id="work_own_names",
            created_at=now,
            payload_json=json.dumps(
                {"names": [{"name": "wai", "display": "歪比"}, {"name": "unnamed", "display": None}]}
            ),
        )
    )
    # 6. Ordinary email friend ("alice@example.com") with nickname "max" (same name as pm@littlemax!)
    conn.execute(
        insert(mail_friend_work).values(
            **scope,
            kind=mail_people.KIND,
            slot="alice@example.com",
            id="work_alice",
            created_at=now,
            payload_json=json.dumps({"address": "Alice@Example.com", "name": "Alice S.", "nickname": "max"}),
        )
    )
    # 7. Blocked ordinary email friend (must return None)
    conn.execute(
        insert(mail_friend_work).values(
            **scope,
            kind=mail_people.KIND,
            slot="mute@example.com",
            id="work_mute",
            created_at=now,
            payload_json=json.dumps({"address": "mute@example.com", "name": "Muted", "nickname": "Muted"}),
        )
    )
    conn.execute(
        insert(mail_friend_work).values(
            **scope,
            kind="blocked",
            slot="mute@example.com",
            id="work_mute_block",
            created_at=now,
            payload_json=json.dumps({"label": "example.com", "address": "mute", "name": "Muted"}),
        )
    )


def _patch_mail_env(monkeypatch, *, letters_on: bool = True, outside_on: bool = True, origin="https://avibe.bot", local="inst_local"):
    cloud = SimpleNamespace(
        instance_kind="personal",
        instance_id=local,
        runtime_credentials=lambda: (origin, local, "tok"),
    )
    cfg = SimpleNamespace(remote_access=SimpleNamespace(vibe_cloud=cloud), language="zh")
    monkeypatch.setattr(mail_box.mail_names, "letters_released", lambda _conn: letters_on)
    monkeypatch.setattr(mail_box.mail_names, "outside_released", lambda _conn: outside_on)
    monkeypatch.setattr(mail_box.V2Config, "read_network", classmethod(lambda cls, **kw: cfg))
    monkeypatch.setattr(mail_box.V2Config, "load", classmethod(lambda cls, **kw: cfg))


def test_shown_names_resolves_all_contact_kinds_by_address_and_fails_closed(monkeypatch):
    engine = _memory_conn()
    _patch_mail_env(monkeypatch, letters_on=True, outside_on=True)
    with engine.begin() as conn:
        _seed_contacts(conn, "https://avibe.bot", "inst_local")
        names = mail_box.shown_names(
            conn,
            [
                "pm@littlemax",
                "ops@harbor",
                "wai@test",
                "unnamed@test",
                "Alice@Example.com",
                "spam@noisy",
                "hi@pending",
                "mute@example.com",
                "stranger@nowhere",
            ],
        )
        assert names == {
            "pm@littlemax": "max",
            "ops@harbor": "Harbor Ops",
            "wai@test": "歪比 · test",
            "unnamed@test": None,
            "Alice@Example.com": "max",
            "spam@noisy": None,
            "hi@pending": None,
            "mute@example.com": None,
            "stranger@nowhere": None,
        }

        # When outside ordinary mail is off, ordinary email addresses resolve to None.
        _patch_mail_env(monkeypatch, letters_on=True, outside_on=False)
        assert mail_box.shown_names(conn, ["pm@littlemax", "alice@example.com"]) == {
            "pm@littlemax": "max",
            "alice@example.com": None,
        }

        # When letters are off, everything fails closed to None.
        _patch_mail_env(monkeypatch, letters_on=False, outside_on=True)
        assert mail_box.shown_names(conn, ["pm@littlemax", "wai@test", "alice@example.com"]) == {
            "pm@littlemax": None,
            "wai@test": None,
            "alice@example.com": None,
        }


def test_shown_names_queries_stay_indexed_and_bounded_to_requested_addresses(monkeypatch):
    from sqlalchemy import event

    engine = _memory_conn()
    _patch_mail_env(monkeypatch, letters_on=True, outside_on=True)
    with engine.begin() as conn:
        _seed_contacts(conn, "https://avibe.bot", "inst_local")
        plans: list[str] = []

        def _explain(conn_ev, cursor, statement, parameters, context, many):
            if statement.lstrip().startswith("SELECT") and "mail_" in statement:
                plans.extend(
                    row[3]
                    for row in cursor.connection.execute(
                        "EXPLAIN QUERY PLAN " + statement, parameters
                    )
                )

        event.listen(engine, "before_cursor_execute", _explain)
        try:
            assert mail_box.shown_names(conn, ["pm@littlemax", "wai@test", "alice@example.com"]) == {
                "pm@littlemax": "max",
                "wai@test": "歪比 · test",
                "alice@example.com": "max",
            }
        finally:
            event.remove(engine, "before_cursor_execute", _explain)

        assert plans
        assert all("SCAN " not in detail for detail in plans), plans


def test_extract_mail_mention_addresses_respects_markdown_fences_and_keeps_candidates_tuple():
    text = (
        "Write to @<mail:pm@littlemax>, `@<mail:wai@test>`, [Alice](@<mail:alice+tag@example.com>), "
        "@<bot:main>, @<mail:invalid-no-at>, @<mail:bad space@x>, "
        "`code @<mail:inside@code>` and\n```\n@<mail:fenced@code>\n```\n"
    )
    assert extract_mail_mention_addresses(text) == [
        "pm@littlemax",
        "wai@test",
        "alice+tag@example.com",
    ]
    # Existing 3-tuple contract for extract_mention_candidates stays intact.
    sids, bots, agents = extract_mention_candidates(text)
    assert (sids, bots, agents) == ([], ["main"], [])


def test_shared_project_member_and_viewer_see_address_alone_never_private_name(monkeypatch):
    engine = _memory_conn()
    _patch_mail_env(monkeypatch, letters_on=True, outside_on=True)
    owner_ctx = instance_owner_context()
    member_ctx = AuthorizationContext(
        instance_role="member", is_remote=True, instance_kind="personal", instance_id="inst_local"
    )
    viewer_ctx = AuthorizationContext(
        instance_role="viewer", is_remote=True, instance_kind="personal", instance_id="inst_local"
    )
    org_owner_ctx = AuthorizationContext(
        instance_role="owner", is_remote=True, instance_kind="organization", instance_id="inst_local"
    )

    with engine.begin() as conn:
        _seed_contacts(conn, "https://avibe.bot", "inst_local")
        stored_user_row = lambda: {
            "author": "user",
            "text": "Ask @<mail:pm@littlemax> and @<mail:wai@test>",
            "content": {
                "references": [
                    {"kind": "mail", "address": "pm@littlemax", "display_name": "Stale Private Name"},
                    {"kind": "mail", "address": "wai@test", "display_name": "Stale Own Name"},
                ]
            },
        }
        stored_agent_row = lambda: {
            "author": "agent",
            "text": "I wrote to @<mail:pm@littlemax> and @<mail:alice@example.com>.",
            "content": {},
        }

        # Owner sees live names from Contacts (overriding stale client sidecar).
        owner_rows = [stored_user_row(), stored_agent_row()]
        enrich_message_rows_in_conn(conn, owner_rows, authorization_context=owner_ctx)
        assert owner_rows[0]["content"]["references"] == [
            {"kind": "mail", "address": "pm@littlemax", "display_name": "max"},
            {"kind": "mail", "address": "wai@test", "display_name": "歪比 · test"},
        ]
        assert owner_rows[1]["content"]["references"] == [
            {"kind": "mail", "address": "pm@littlemax", "display_name": "max"},
            {"kind": "mail", "address": "alice@example.com", "display_name": "max"},
        ]

        # Member, Viewer, and Organization owner NEVER receive display_name (stored sidecar is stripped!).
        for ctx in (member_ctx, viewer_ctx, org_owner_ctx):
            rows = [stored_user_row(), stored_agent_row()]
            enrich_message_rows_in_conn(conn, rows, authorization_context=ctx)
            assert rows[0]["content"]["references"] == [
                {"kind": "mail", "address": "pm@littlemax"},
                {"kind": "mail", "address": "wai@test"},
            ]
            assert rows[1]["content"]["references"] == [
                {"kind": "mail", "address": "pm@littlemax"},
                {"kind": "mail", "address": "alice@example.com"},
            ]

        # Plain previews and inbox summaries follow the exact same owner vs non-owner boundary.
        sample = "Ping @<mail:pm@littlemax> and @<mail:wai@test>"
        assert render_plain_mentions_in_conn(conn, sample, authorization_context=owner_ctx) == "Ping @max and @歪比 · test"
        assert render_plain_mentions_in_conn(conn, sample, authorization_context=member_ctx) == "Ping @pm@littlemax and @wai@test"
        assert render_plain_mentions_in_conn(conn, sample, authorization_context=None) == "Ping @pm@littlemax and @wai@test"

        owner_known = topic_summary.resolve_names(conn, [[("text", sample)]], owner_ctx)
        member_known = topic_summary.resolve_names(conn, [[("text", sample)]], member_ctx)
        assert topic_summary.for_reader([("text", sample)], owner_known) == {"text": "Ping @max and @歪比 · test"}
        assert topic_summary.for_reader([("text", sample)], member_known) == {"text": "Ping @pm@littlemax and @wai@test"}


def test_input_mentions_and_facts_line_resolve_contact_names_for_owner_only(monkeypatch):
    engine = _memory_conn()
    _patch_mail_env(monkeypatch, letters_on=True, outside_on=True)
    owner_ctx = instance_owner_context()
    member_ctx = AuthorizationContext(
        instance_role="member", is_remote=True, instance_kind="personal", instance_id="inst_local"
    )
    text = "Tell @<mail:pm@littlemax>, @<mail:wai@test>, and @<mail:unnamed@test> about Friday."

    with engine.begin() as conn:
        _seed_contacts(conn, "https://avibe.bot", "inst_local")
        # Works for owner even when topic list switch is OFF (no topic_list_setting enabled).
        owner_entries = resolve_input_mentions(
            conn, text, authorization_context=owner_ctx, receiver_session_id="ses_main"
        )
        assert owner_entries == (
            MentionedEntry(address="pm@littlemax", title="max"),
            MentionedEntry(address="wai@test", title="歪比 · test"),
        )
        # Non-owner cannot extract owner's private friend nicknames into the facts header.
        assert resolve_input_mentions(
            conn, text, authorization_context=member_ctx, receiver_session_id="ses_main"
        ) == ()

        composed = AgentInputMetadata(
            topic="ses_main",
            topic_number=42,
            mentions=owner_entries,
        ).compose(text)
        first_line = composed.splitlines()[0]
        assert first_line == '[Topic ses_main/42, mentions pm@littlemax "max", wai@test "歪比 · test"]'
        # Widened _MENTION_ITEM_RE lets title_in_sight recognize mail addresses for cross-turn dedupe.
        assert title_in_sight([composed], "pm@littlemax", "max") is True
        assert title_in_sight([composed], "wai@test", "歪比 · test") is True
        assert title_in_sight([composed], "pm@littlemax", "renamed") is False


def test_find_and_quote_helpers_handle_mail_mentions():
    text = "Check @<mail:pm@littlemax> for status"
    owner_norm = messages_service.normalize_transcript_text(
        text, {"references": [{"kind": "mail", "address": "pm@littlemax", "display_name": "max"}]}
    )
    member_norm = messages_service.normalize_transcript_text(
        text, {"references": [{"kind": "mail", "address": "pm@littlemax"}]}
    )
    assert owner_norm == "Check @max for status"
    assert member_norm == "Check @pm@littlemax for status"

    # Quote standing treats @<mail:pm@littlemax> as one mention unit matching letters.ts.
    standing = message_quotes.standing("Ask @<mail:pm@littlemax> today")
    assert standing("@<mail:pm@littlemax>") == [(4, 24)]


def test_system_prompt_mentions_sentence_matches_product_spec_and_scopes_to_mail_bots(tmp_path: Path):
    roster = [
        {"name": "main", "backend": "vibey", "bot": {"handle": "main", "display_name": "Main", "role": "Main partner"}},
        {"name": "vibey", "backend": "vibey", "description": "Default Agent"},
    ]
    bot = BotPromptInfo(handle="main", display_name="Main", role="Main partner", session_id="ses_main")
    letters_skill = ManagedSkill(
        name="use-letters",
        description="Write letters",
        directory=tmp_path,
        priority=(1, 0, "use-letters"),
    )

    def _mentions_text(*, session_id: str, bot_info: BotPromptInfo | None, skills, names_topics: bool) -> str:
        ctx = MessageContext(
            platform="avibe",
            user_id="local",
            channel_id="ch",
            platform_specific={"agent_session_id": session_id},
        )
        blocks = {
            block.module_id: block.text
            for block in build_system_prompt_blocks(
                context=ctx,
                enabled_agents=roster,
                bot=bot_info,
                skill_candidates=skills,
                names_topics=names_topics,
            )
        }
        return blocks["harness-agents-prompt"]

    # 1. Partner that can write letters + topics on: exact Product sentence, keeping #<topk7m2x9qf4c>.
    with_topics = _mentions_text(session_id="ses_main", bot_info=bot, skills=[letters_skill], names_topics=True)
    expected_with_topics = (
        "`@<bot:main>`, `@<agent:vibey>`, `#<sesabc1234567>` and `#<topk7m2x9qf4c>` "
        "name a Bot, an Agent, a Session and a topic, "
        "`@<mail:pm@littlemax>` a contact outside, to whom you write with `vibe send pm@littlemax`; "
        "an untyped `@<name>` in older messages is an Agent."
    )
    assert expected_with_topics in with_topics

    # 2. Partner that can write letters + topics off: exact mail clause without topic example.
    no_topics = _mentions_text(session_id="ses_main", bot_info=bot, skills=[letters_skill], names_topics=False)
    expected_no_topics = (
        "`@<bot:main>`, `@<agent:vibey>` and `#<sesabc1234567>` "
        "name a Bot, an Agent and a Session, "
        "`@<mail:pm@littlemax>` a contact outside, to whom you write with `vibe send pm@littlemax`; "
        "an untyped `@<name>` in older messages is an Agent."
    )
    assert expected_no_topics in no_topics

    # 3. Ordinary Session: today's sentence unchanged, even if use-letters is somehow listed.
    ordinary = _mentions_text(session_id="sesabc1234567", bot_info=None, skills=[letters_skill], names_topics=True)
    ordinary_plain = _mentions_text(session_id="sesabc1234567", bot_info=None, skills=[], names_topics=True)
    assert ordinary == ordinary_plain
    assert "@<mail:" not in ordinary
    assert "`#<topk7m2x9qf4c>` name a Bot, an Agent, a Session and a topic;" in ordinary

    # 4. Fork of a Bot: cannot write letters -> today's sentence unchanged.
    fork = _mentions_text(session_id="sesfork999999", bot_info=bot, skills=[letters_skill], names_topics=True)
    assert "@<mail:" not in fork

    # 5. Partner without an open mailbox (use-letters absent): today's sentence unchanged.
    no_mailbox = _mentions_text(session_id="ses_main", bot_info=bot, skills=[], names_topics=True)
    assert "@<mail:" not in no_mailbox
