"""Tests for `@<mail:<address>>` Contacts mentions across resolution, privacy, input facts, speech, and prompt."""
from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlparse

from sqlalchemy import create_engine, insert

from core import mail_box, mail_own, mail_people
from core.agent_input import AgentInputMetadata, MentionedEntry, RoomInputEntry, title_in_sight
from core.handlers.surface_text import spoken_text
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
    # 1. Active Avibe friend named by owner ("Sam")
    conn.execute(
        insert(mail_friends).values(
            **scope,
            instance_id="inst_example",
            label="example",
            seal_key="sk1",
            sign_key="vk1",
            key_id="kid1",
            nickname="Sam",
            display_name="Sam Original",
            request="req1",
            state="friend",
            name="pm",
            since=now,
            entry_id="fr_sam",
        )
    )
    # 2. Active Avibe friend using its own display name
    conn.execute(
        insert(mail_friends).values(
            **scope,
            instance_id="inst_sandbox",
            label="sandbox",
            seal_key="sk2",
            sign_key="vk2",
            key_id="kid2",
            nickname=None,
            display_name="Sandbox Ops",
            request="req2",
            state="friend",
            name="ops",
            since=now,
            entry_id="fr_sandbox",
        )
    )
    # 3. Blocked Avibe friend (must return None)
    conn.execute(
        insert(mail_friends).values(
            **scope,
            instance_id="inst_staging",
            label="staging",
            seal_key="sk3",
            sign_key="vk3",
            key_id="kid3",
            nickname="Blocked Person",
            display_name="Staging",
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
            instance_id="inst_preview",
            label="preview",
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
    # 5. Own other Avibe ("sample") with partners "wai" ("歪比"), "nick" (owner-called "老歪"), and "unnamed"
    conn.execute(
        insert(mail_friends).values(
            **scope,
            instance_id="inst_sample",
            label="sample",
            seal_key="sk5",
            sign_key="vk5",
            key_id="kid5",
            request="req5",
            state="friend",
            added_by=mail_own.OWN,
            since=now,
            entry_id="own_sample",
        )
    )
    conn.execute(
        insert(mail_friend_work).values(
            **scope,
            kind=mail_own.NAMES,
            slot="inst_sample",
            id="work_own_names",
            created_at=now,
            payload_json=json.dumps(
                {
                    "names": [
                        {"name": "wai", "display": "歪比"},
                        {"name": "nick", "display": "小助手"},
                        {"name": "unnamed", "display": None},
                    ]
                }
            ),
        )
    )
    own_row = conn.execute(
        mail_friends.select().filter_by(**scope, instance_id="inst_sample")
    ).one()
    mail_own.call(conn, scope, own_row, "nick", {"name": "老歪", "remark": None})
    # 6. Ordinary email friend ("alice@example.com") with nickname "Sam" (same name as pm@example!)
    conn.execute(
        insert(mail_friend_work).values(
            **scope,
            kind=mail_people.KIND,
            slot="alice@example.com",
            id="work_alice",
            created_at=now,
            payload_json=json.dumps({"address": "Alice@Example.com", "name": "Alice S.", "nickname": "Sam"}),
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


def _patch_mail_env(
    monkeypatch,
    *,
    letters_on: bool = True,
    outside_on: bool = True,
    paired: bool = True,
    origin: str = "https://avibe.bot",
    local: str = "inst_local",
):
    def _forbid_custody():
        raise AssertionError("shown_names must not open sealed runtime_credentials on passive reads")

    cloud = SimpleNamespace(
        instance_kind="personal",
        backend_url=origin,
        instance_id=local,
        is_runtime_paired=lambda: paired,
        runtime_credentials=_forbid_custody,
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
                "pm@example",
                "ops@sandbox",
                "wai@sample",
                "nick@sample",
                "unnamed@sample",
                "Alice@Example.com",
                "spam@staging",
                "hi@preview",
                "mute@example.com",
                "stranger@dev",
            ],
        )
        assert names == {
            "pm@example": "Sam",
            "ops@sandbox": "Sandbox Ops",
            "wai@sample": "歪比 · sample",
            "nick@sample": "老歪",
            "unnamed@sample": None,
            "Alice@Example.com": "Sam",
            "spam@staging": None,
            "hi@preview": None,
            "mute@example.com": None,
            "stranger@dev": None,
        }

        # When outside ordinary mail is off, ordinary email addresses resolve to None.
        _patch_mail_env(monkeypatch, letters_on=True, outside_on=False)
        assert mail_box.shown_names(conn, ["pm@example", "alice@example.com"]) == {
            "pm@example": "Sam",
            "alice@example.com": None,
        }

        # When letters are off, everything fails closed to None.
        _patch_mail_env(monkeypatch, letters_on=False, outside_on=True)
        assert mail_box.shown_names(conn, ["pm@example", "wai@sample", "alice@example.com"]) == {
            "pm@example": None,
            "wai@sample": None,
            "alice@example.com": None,
        }

        # When unpaired, shown_names fails closed without touching sealed credentials.
        _patch_mail_env(monkeypatch, letters_on=True, outside_on=True, paired=False)
        assert mail_box.shown_names(conn, ["pm@example", "wai@sample"]) == {
            "pm@example": None,
            "wai@sample": None,
        }


def test_shown_names_resolves_second_address_of_same_avibe_and_excludes_single_address_block(monkeypatch):
    from core import mail_friends as grants

    engine = _memory_conn()
    _patch_mail_env(monkeypatch, letters_on=True, outside_on=True)
    scope = dict(backend_origin="https://avibe.bot", local_instance_id="inst_local")
    now = datetime(2026, 12, 30, 0, 10, tzinfo=timezone.utc)
    with engine.begin() as conn:
        _seed_contacts(conn, "https://avibe.bot", "inst_local")
        friend_row = conn.execute(
            mail_friends.select().filter_by(**scope, instance_id="inst_example")
        ).one()
        # Add a second address on the same friend Avibe ("example") with its own nickname.
        grants.also(conn, scope, friend_row, "ops", now, nickname="Example Ops")
        assert mail_box.shown_names(
            conn, ["pm@example", "ops@example", "other@example"]
        ) == {
            "pm@example": "Sam",
            "ops@example": "Example Ops",
            "other@example": None,
        }

        # Blocking ops@example alone removes it from Contacts and records a per-address block;
        # ops@example must not be offered while pm@example on the same Avibe stays resolved.
        all_contacts = grants.contacts(conn, scope, "inst_example")
        ops_contact = all_contacts["ops@inst_example"]
        grants.take_out(conn, scope, ops_contact, reason="blocked")
        grants._put(
            conn,
            scope,
            "blocked",
            "ops@inst_example",
            dict(label="example", address="ops", name="Example Ops", was=dict(nickname="Example Ops", remark=None)),
            now,
        )
        assert mail_box.shown_names(conn, ["pm@example", "ops@example"]) == {
            "pm@example": "Sam",
            "ops@example": None,
        }

        # Defense in depth: even if a per-address blocked row sits alongside a primary/ALSO row,
        # the blocked address alone is never offered.
        grants._put(
            conn,
            scope,
            "blocked",
            "pm@inst_example",
            dict(label="example", address="pm", name="Sam"),
            now,
        )
        assert mail_box.shown_names(conn, ["pm@example", "ops@sandbox"]) == {
            "pm@example": None,
            "ops@sandbox": "Sandbox Ops",
        }


def test_shown_names_queries_stay_indexed_and_bounded_to_requested_addresses(monkeypatch):
    from sqlalchemy import event
    from core import mail_friends as grants

    engine = _memory_conn()
    _patch_mail_env(monkeypatch, letters_on=True, outside_on=True)
    scope = dict(backend_origin="https://avibe.bot", local_instance_id="inst_local")
    now = datetime(2026, 12, 30, 0, 10, tzinfo=timezone.utc)
    with engine.begin() as conn:
        _seed_contacts(conn, "https://avibe.bot", "inst_local")
        friend_row = conn.execute(
            mail_friends.select().filter_by(**scope, instance_id="inst_example")
        ).one()
        grants.also(conn, scope, friend_row, "ops", now, nickname="Example Ops")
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
            assert mail_box.shown_names(
                conn, ["pm@example", "ops@example", "wai@sample", "nick@sample", "alice@example.com"]
            ) == {
                "pm@example": "Sam",
                "ops@example": "Example Ops",
                "wai@sample": "歪比 · sample",
                "nick@sample": "老歪",
                "alice@example.com": "Sam",
            }
        finally:
            event.remove(engine, "before_cursor_execute", _explain)

        assert plans
        assert all("SCAN " not in detail for detail in plans), plans


def test_extract_mail_mention_addresses_respects_markdown_fences_and_keeps_candidates_tuple():
    text = (
        "Write to @<mail:pm@example>, `@<mail:wai@sample>`, [Alice](@<mail:alice+tag@example.com>), "
        "@<bot:main>, @<mail:invalid-no-at>, @<mail:bad space@x>, "
        "`code @<mail:inside@code>` and\n```\n@<mail:fenced@code>\n```\n"
    )
    assert extract_mail_mention_addresses(text) == [
        "pm@example",
        "wai@sample",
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
    delegated_email_owner_ctx = AuthorizationContext(
        instance_role="owner",
        is_remote=True,
        instance_access_source="email",
        instance_kind="personal",
        instance_id="inst_local",
    )
    org_owner_ctx = AuthorizationContext(
        instance_role="owner", is_remote=True, instance_kind="organization", instance_id="inst_local"
    )

    with engine.begin() as conn:
        _seed_contacts(conn, "https://avibe.bot", "inst_local")
        stored_user_row = lambda: {
            "author": "user",
            "text": "Ask @<mail:pm@example> and @<mail:wai@sample>",
            "content": {
                "references": [
                    {"kind": "mail", "address": "pm@example", "display_name": "Stale Private Name"},
                    {"kind": "mail", "address": "wai@sample", "display_name": "Stale Own Name"},
                ]
            },
        }
        stored_agent_row = lambda: {
            "author": "agent",
            "text": "I wrote to @<mail:pm@example> and @<mail:alice@example.com>.",
            "content": {},
        }

        # Owner sees live names from Contacts (overriding stale client sidecar).
        owner_rows = [stored_user_row(), stored_agent_row()]
        enrich_message_rows_in_conn(conn, owner_rows, authorization_context=owner_ctx)
        assert owner_rows[0]["content"]["references"] == [
            {"kind": "mail", "address": "pm@example", "display_name": "Sam"},
            {"kind": "mail", "address": "wai@sample", "display_name": "歪比 · sample"},
        ]
        assert owner_rows[1]["content"]["references"] == [
            {"kind": "mail", "address": "pm@example", "display_name": "Sam"},
            {"kind": "mail", "address": "alice@example.com", "display_name": "Sam"},
        ]

        # Member, Viewer, delegated email admin, and Organization owner NEVER receive display_name.
        for ctx in (member_ctx, viewer_ctx, delegated_email_owner_ctx, org_owner_ctx):
            rows = [stored_user_row(), stored_agent_row()]
            enrich_message_rows_in_conn(conn, rows, authorization_context=ctx)
            assert rows[0]["content"]["references"] == [
                {"kind": "mail", "address": "pm@example"},
                {"kind": "mail", "address": "wai@sample"},
            ]
            assert rows[1]["content"]["references"] == [
                {"kind": "mail", "address": "pm@example"},
                {"kind": "mail", "address": "alice@example.com"},
            ]

        # Plain previews and inbox summaries follow the exact same owner vs non-owner boundary.
        sample = "Ping @<mail:pm@example> and @<mail:wai@sample>"
        assert render_plain_mentions_in_conn(conn, sample, authorization_context=owner_ctx) == "Ping @Sam and @歪比 · sample"
        assert render_plain_mentions_in_conn(conn, sample, authorization_context=member_ctx) == "Ping @pm@example and @wai@sample"
        assert render_plain_mentions_in_conn(conn, sample, authorization_context=delegated_email_owner_ctx) == "Ping @pm@example and @wai@sample"
        assert render_plain_mentions_in_conn(conn, sample, authorization_context=None) == "Ping @pm@example and @wai@sample"

        owner_known = topic_summary.resolve_names(conn, [[("text", sample)]], owner_ctx)
        member_known = topic_summary.resolve_names(conn, [[("text", sample)]], member_ctx)
        assert topic_summary.for_reader([("text", sample)], owner_known) == {"text": "Ping @Sam and @歪比 · sample"}
        assert topic_summary.for_reader([("text", sample)], member_known) == {"text": "Ping @pm@example and @wai@sample"}


def test_input_mentions_and_facts_line_resolve_contact_names_for_owner_only(monkeypatch):
    engine = _memory_conn()
    _patch_mail_env(monkeypatch, letters_on=True, outside_on=True)
    owner_ctx = instance_owner_context()
    member_ctx = AuthorizationContext(
        instance_role="member", is_remote=True, instance_kind="personal", instance_id="inst_local"
    )
    text = "Tell @<mail:pm@example>, @<mail:wai@sample>, and @<mail:unnamed@sample> about Friday."

    with engine.begin() as conn:
        _seed_contacts(conn, "https://avibe.bot", "inst_local")
        # Works for owner even when topic list switch is OFF (no topic_list_setting enabled).
        owner_entries = resolve_input_mentions(
            conn, text, authorization_context=owner_ctx, receiver_session_id="ses_main"
        )
        assert owner_entries == (
            MentionedEntry(address="pm@example", title="Sam"),
            MentionedEntry(address="wai@sample", title="歪比 · sample"),
        )
        # Non-owner (and delegated email admin) cannot extract private friend nicknames into the facts header.
        assert resolve_input_mentions(
            conn, text, authorization_context=member_ctx, receiver_session_id="ses_main"
        ) == ()
        delegated_ctx = AuthorizationContext(
            instance_role="owner",
            is_remote=True,
            instance_access_source="email",
            instance_kind="personal",
            instance_id="inst_local",
        )
        assert resolve_input_mentions(
            conn, text, authorization_context=delegated_ctx, receiver_session_id="ses_main"
        ) == ()

        rendered = AgentInputMetadata(
            room=RoomInputEntry(address="ses_main", number=42),
            mentions=owner_entries,
        ).render(text, SimpleNamespace(include_time_info=False, include_user_info=False))
        first_line = rendered.splitlines()[0]
        assert first_line == '[Topic ses_main/42, mentions pm@example "Sam", wai@sample "歪比 · sample"]'
        # Widened _MENTION_ITEM_RE lets title_in_sight recognize mail addresses for cross-turn dedupe.
        assert title_in_sight([first_line], "pm@example", "Sam") is True
        assert title_in_sight([first_line], "wai@sample", "歪比 · sample") is True
        assert title_in_sight([first_line], "pm@example", "renamed") is False


def test_find_quote_and_spoken_helpers_handle_mail_mentions():
    text = "Check @<mail:pm@example> for status"
    owner_norm = messages_service.normalize_transcript_text(
        text, {"references": [{"kind": "mail", "address": "pm@example", "display_name": "Sam"}]}
    )
    member_norm = messages_service.normalize_transcript_text(
        text, {"references": [{"kind": "mail", "address": "pm@example"}]}
    )
    assert owner_norm == "Check @Sam for status"
    assert member_norm == "Check @pm@example for status"

    # Quote standing treats @<mail:pm@example> as one mention unit matching letters.ts.
    standing = message_quotes.places("Ask @<mail:pm@example> today")
    assert standing("@<mail:pm@example>") == [(4, 22)]

    # Spoken text reads the owner's given name, never the address; unnamed falls back to local part before @.
    assert spoken_text(
        "Wrote to @<mail:pm@example> and @<mail:unnamed@sample>.",
        "Partner",
        mail_names={"pm@example": "Sam", "unnamed@sample": None},
    ) == "Wrote to Sam and unnamed."
    assert spoken_text("Ping @<mail:ops@sandbox>.", "Partner") == "Ping ops."


def test_surface_text_conversation_resolves_mail_names_and_falls_back_on_error(monkeypatch):
    import asyncio
    from core.handlers.surface_text import TextConversation
    from storage import surface_text as surface_store

    link = SimpleNamespace(bot="main", surface_id="sf_1")
    conv = TextConversation(SimpleNamespace(link=link), dispatch=None, display_name="Partner")
    monkeypatch.setattr(surface_store, "presentation", lambda _link: "Partner")
    monkeypatch.setattr(
        surface_store,
        "mail_names",
        lambda _link, outputs: {"pm@example": "Sam", "ops@sandbox": None},
    )
    page = {
        "outputs": [
            {"output_id": "m1", "request_id": "r1", "text": "Sent to @<mail:pm@example> and @<mail:ops@sandbox>."}
        ]
    }
    outputs = asyncio.run(conv._outputs({"turn_id": "t1"}, page))
    assert outputs[0]["text"] == "Sent to Sam and ops."

    # Optional contact-name lookup failure never blocks speech; falls back to local part before @.
    def _boom(_link, _outputs):
        raise RuntimeError("db busy")

    monkeypatch.setattr(surface_store, "mail_names", _boom)
    fallback = asyncio.run(conv._outputs({"turn_id": "t1"}, page))
    assert fallback[0]["text"] == "Sent to pm and ops."


def test_device_session_speaks_contact_name_and_unnamed_local_part(tmp_path, monkeypatch):
    import asyncio
    from contextlib import contextmanager
    from core.handlers.device_session import Binding, Conversation, DeviceSessions, Pending
    from storage import surface_text as surface_store

    monkeypatch.syspath_prepend(str(Path(__file__).parents[1] / "packaging" / "avibe-device"))
    engine = create_engine(f"sqlite:///{tmp_path / 'voice.sqlite'}")
    metadata.create_all(engine)
    _patch_mail_env(monkeypatch, letters_on=True, outside_on=True)
    with engine.begin() as conn:
        _seed_contacts(conn, "https://avibe.bot", "inst_local")
        # Make ops@sandbox unnamed so the device exercises both named ("Sam") and unnamed ("ops").
        conn.execute(
            mail_friends.update()
            .where(mail_friends.c.instance_id == "inst_sandbox")
            .values(display_name=None, nickname=None)
        )

    binding = Binding(launch="l1", binding_id="b1", generation=1, bot="main", bot_agent_id="ag_main")
    conversation = Conversation(id="c1", binding=binding)
    sessions = DeviceSessions(SimpleNamespace(config=SimpleNamespace(language="en")), listeners={}, wakes=None)
    sessions.pending[binding] = {"r1": Pending(request_id="r1", delivery_id="d1")}

    @contextmanager
    def _fake_bound(_peer, _binding):
        with engine.connect() as conn:
            yield conn, _binding

    monkeypatch.setattr(sessions, "_bound", _fake_bound)
    monkeypatch.setattr(sessions, "_display_name", lambda _conn, _binding: "Partner")
    monkeypatch.setattr(
        surface_store,
        "_status",
        lambda _conn, _binding, _rid: {"state": "accepted", "completed": True, "outcome": "completed"},
    )
    monkeypatch.setattr(
        surface_store,
        "_output_page",
        lambda _conn, _binding, _status, _after: {
            "outputs": [
                {
                    "output_id": "m1",
                    "request_id": "r1",
                    "text": "I wrote to @<mail:pm@example> and @<mail:ops@sandbox>.",
                }
            ],
            "outputs_complete": True,
        },
    )

    state, page, name, contacts = asyncio.run(sessions.read("peer", conversation, "r1"))
    assert contacts == {"pm@example": "Sam", "ops@sandbox": None}
    projected = sessions._project(conversation, "r1", state, page, name, contacts)
    assert projected is not None
    parts, _ = projected
    assert parts == ("I wrote to Sam and ops.",)


def test_waiting_and_claimed_delivery_rows_hide_private_contact_name_from_non_owners(monkeypatch):
    from storage import message_deliveries

    engine = _memory_conn()
    _patch_mail_env(monkeypatch, letters_on=True, outside_on=True)
    owner_ctx = instance_owner_context()
    member_ctx = AuthorizationContext(
        instance_role="member", is_remote=True, instance_kind="personal", instance_id="inst_local"
    )
    viewer_ctx = AuthorizationContext(
        instance_role="viewer", is_remote=True, instance_kind="personal", instance_id="inst_local"
    )
    delegated_ctx = AuthorizationContext(
        instance_role="owner",
        is_remote=True,
        instance_access_source="email",
        instance_kind="personal",
        instance_id="inst_local",
    )

    def _delivery_row(state: str, *, stored_display_name: str | None) -> dict:
        ref = {"kind": "mail", "address": "pm@example"}
        if stored_display_name is not None:
            ref["display_name"] = stored_display_name
        return {
            "id": f"dlv_{state}",
            "session_id": "ses_main",
            "room_id": "topk7m2x9qf4c",
            "state": state,
            "snapshot_json": json.dumps(
                {
                    "author": "user",
                    "type": "user",
                    "source": "user",
                    "platform": "avibe",
                    "content_text": "Ask @<mail:pm@example> now",
                    "content_json": json.dumps({"text": "Ask @<mail:pm@example> now", "references": [ref]}),
                    "metadata_json": "{}",
                }
            ),
        }

    with engine.begin() as conn:
        _seed_contacts(conn, "https://avibe.bot", "inst_local")
        # Both clean (ingress-stripped) and legacy (stored display_name) waiting/claimed rows:
        for state, stored_name in (("queued", None), ("claimed", "Stale Private Name")):
            row = _delivery_row(state, stored_display_name=stored_name)
            owner_out = message_deliveries.public_delivery_payloads([row], conn, owner_ctx)[0]
            assert owner_out["content"]["references"] == [
                {"kind": "mail", "address": "pm@example", "display_name": "Sam"}
            ]
            for reader in (member_ctx, viewer_ctx, delegated_ctx):
                other_out = message_deliveries.public_delivery_payloads([row], conn, reader)[0]
                assert other_out["content"]["references"] == [
                    {"kind": "mail", "address": "pm@example"}
                ]


def test_http_message_create_strips_mail_display_name_before_delivery_snapshot(
    tmp_path, monkeypatch
):
    """Owner sends @<mail:pm@example> into a shared topic on a personal instance:
    stored snapshot holds no private display_name; Member queue read, Viewer active-input
    read, and delegated email admin read never see display_name; owner sees live display_name."""
    from sqlalchemy import select, update

    from config.v2_settings import SettingsStore
    from core.bots import BotService
    from core.vibe_agents import VibeAgentStore
    from storage import projects_service, topic_list_setting, workbench_sessions_service as sessions
    from storage.db import get_cached_sqlite_engine
    from storage.importer import ensure_sqlite_state
    from storage.models import message_deliveries as deliveries_table, session_turns
    from tests.ui_server_test_helpers import (
        _save_config,
        csrf_headers,
        remote_peer,
        remote_session_cookie,
    )
    from vibe import internal_client, local_caller, remote_access, ui_server

    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    config = _save_config(tmp_path, paired=True, instance_kind="personal")
    ensure_sqlite_state()
    SettingsStore.reset_instance()

    async def _reconciled(*_args, **_kwargs):
        return {"status_code": 200, "body": {"ok": True}}

    async def _dispatch_ok(*_args, **_kwargs):
        return {"status_code": 202, "body": {"ok": True}}

    monkeypatch.setattr(internal_client, "reconcile_platforms", _reconciled)
    monkeypatch.setattr(internal_client, "reconcile_agent_backends", _reconciled)
    monkeypatch.setattr(internal_client, "dispatch_async", _dispatch_ok)
    monkeypatch.setattr(ui_server, "_ensure_remote_access_monitoring", lambda *_a: None)
    monkeypatch.setattr("vibe.local_caller.local_caller", lambda *_a: local_caller.Caller("browser"))
    monkeypatch.setattr(mail_box.mail_names, "letters_released", lambda _c: True)
    monkeypatch.setattr(mail_box.mail_names, "outside_released", lambda _c: True)

    base_url = config.remote_access.vibe_cloud.public_url.rstrip("/")
    cookie_domain = urlparse(base_url).hostname or "localhost"

    def _connect(role: str, *, access_source: str):
        client = ui_server.app.test_client()
        client.set_cookie(
            remote_access.SESSION_COOKIE_NAME,
            remote_session_cookie(
                config,
                f"{role}@example.com",
                f"{role}-{access_source}",
                role=role,
                access_source=access_source,
            ),
            domain=cookie_domain,
        )
        headers = csrf_headers(client, base_url=base_url)

        def _req(method: str, route: str, *, payload=None):
            return client.request(
                method,
                route,
                json=payload,
                headers=headers,
                base_url=base_url,
                environ_base=remote_peer(),
            )

        return _req

    store = VibeAgentStore()
    try:
        store.ensure_builtin_default_agents([])
        with BotService(store) as bots:
            main_bot = bots.ensure_main_bot()
            main_agent_id = main_bot.agent.id

        db = get_cached_sqlite_engine()
        cloud = config.remote_access.vibe_cloud
        origin, local = cloud.backend_url.strip().rstrip("/"), cloud.instance_id.strip()
        with db.begin() as conn:
            _seed_contacts(conn, origin, local)
            topic_list_setting.update_settings(conn, {"enabled": True})
            shared_dir = tmp_path / "shared_proj"
            shared_dir.mkdir()
            proj = projects_service.create_project(conn, str(shared_dir))
            topic_id = sessions.create_partner_topic(
                conn,
                agent_id=main_agent_id,
                title="Shared",
                project_id=proj["id"],
                opened_from=None,
            )

        owner_req = _connect("owner", access_source="owner")
        delegated_req = _connect("owner", access_source="email")
        member_req = _connect("member", access_source="email")
        viewer_req = _connect("viewer", access_source="email")

        resp = owner_req(
            "POST",
            f"/api/sessions/{topic_id}/messages",
            payload={
                "text": "Ask @<mail:pm@example>",
                "content": {
                    "text": "Ask @<mail:pm@example>",
                    "references": [
                        {"kind": "mail", "address": "pm@example", "display_name": "Sam"},
                    ],
                },
            },
        )
        assert resp.status_code in (200, 202), resp.get_data(as_text=True)

        # Stored delivery snapshot must NOT retain the private display_name.
        with db.connect() as conn:
            snaps = conn.scalars(
                select(deliveries_table.c.snapshot_json).where(
                    deliveries_table.c.room_id == topic_id
                )
            ).all()
            assert snaps
            assert all('"display_name"' not in snap for snap in snaps)

        def _mail_refs(rows):
            return [
                ref
                for row in rows or ()
                for ref in ((row.get("content") or {}).get("references") or ())
                if isinstance(ref, dict) and ref.get("kind") == "mail"
            ]

        # 1. Queued delivery read via /queue: Member never sees display_name; owner does.
        with db.begin() as conn:
            conn.execute(
                update(deliveries_table)
                .where(deliveries_table.c.room_id == topic_id)
                .values(state="queued")
            )
        owner_queue = owner_req("GET", f"/api/sessions/{topic_id}/queue").get_json()
        member_queue = member_req("GET", f"/api/sessions/{topic_id}/queue").get_json()
        delegated_queue = delegated_req("GET", f"/api/sessions/{topic_id}/queue").get_json()
        assert _mail_refs(owner_queue.get("queued")) == [
            {"kind": "mail", "address": "pm@example", "display_name": "Sam"}
        ]
        assert _mail_refs(member_queue.get("queued")) == [
            {"kind": "mail", "address": "pm@example"}
        ]
        assert _mail_refs(delegated_queue.get("queued")) == [
            {"kind": "mail", "address": "pm@example"}
        ]

        # 2. Claimed unmaterialized input via /bootstrap: Viewer & delegated admin never see display_name; owner does.
        now_iso = datetime(2026, 12, 29, 12, 5, tzinfo=timezone.utc).isoformat()
        with db.begin() as conn:
            dlv_id = conn.scalar(
                select(deliveries_table.c.id).where(deliveries_table.c.room_id == topic_id)
            )
            assert dlv_id
            turn_id = "turn_mail_mention_test"
            conn.execute(
                insert(session_turns).values(
                    id=turn_id,
                    session_id="ses_main",
                    initial_delivery_id=dlv_id,
                    state="active",
                    backend="vibey",
                    start_attempt_id="attempt_mail_mention_test",
                    dispatch_text="Ask @<mail:pm@example>",
                    dispatch_sha256="0" * 64,
                    start_receipt_outcome="accepted",
                    created_at=now_iso,
                    updated_at=now_iso,
                )
            )
            conn.execute(
                update(deliveries_table)
                .where(deliveries_table.c.id == dlv_id)
                .values(state="claimed", turn_id=turn_id, turn_role="initial", turn_position=0)
            )
        owner_boot = owner_req("GET", f"/api/sessions/{topic_id}/bootstrap").get_json()
        viewer_boot = viewer_req("GET", f"/api/sessions/{topic_id}/bootstrap").get_json()
        delegated_boot = delegated_req("GET", f"/api/sessions/{topic_id}/bootstrap").get_json()
        assert _mail_refs(owner_boot.get("messages")) == [
            {"kind": "mail", "address": "pm@example", "display_name": "Sam"}
        ]
        assert _mail_refs(viewer_boot.get("messages")) == [
            {"kind": "mail", "address": "pm@example"}
        ]
        assert _mail_refs(delegated_boot.get("messages")) == [
            {"kind": "mail", "address": "pm@example"}
        ]
    finally:
        store.close()
        SettingsStore.reset_instance()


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
        "`@<mail:pm@example>` a contact outside, to whom you write with `vibe send pm@example`; "
        "an untyped `@<name>` in older messages is an Agent."
    )
    assert expected_with_topics in with_topics

    # 2. Partner that can write letters + topics off: exact mail clause without topic example.
    no_topics = _mentions_text(session_id="ses_main", bot_info=bot, skills=[letters_skill], names_topics=False)
    expected_no_topics = (
        "`@<bot:main>`, `@<agent:vibey>` and `#<sesabc1234567>` "
        "name a Bot, an Agent and a Session, "
        "`@<mail:pm@example>` a contact outside, to whom you write with `vibe send pm@example`; "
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
