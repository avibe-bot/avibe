"""What stays of the first topics: rows an older version wrote are still read, and its two tables still migrate."""
import sqlite3

from alembic import command
import httpx
import pytest

from core import internal_server
from core.agent_input import harness_source
from core.input_admission import InputEnvelope, InputProvenance, InputSender, admit_input
from core.message_dispatcher import turn_owes_direct_reply
from core.session_turns import DeliveryRequest
from storage import message_deliveries as deliveries, migrations
from storage.models import message_deliveries
from storage.read_only_query import ReadOnlyQueryError, run_read_only_query
from storage.session_delegations import turn_took_person_input
from tests.test_im_bot_delivery import accept_start, app, store  # noqa: F401
from tests.two_rooms import said_before_the_one_road

SID, TOPIC = "ses_main", "top_" + "0" * 26


@pytest.mark.parametrize("platform", ["avibe", "telegram", "slack", "discord", "lark", "feishu", "wechat"])
def test_labels_of_an_older_card_and_of_rooms_of_chat_apps(platform):
    """A card of the older experiment keeps its label. A room of a chat app is addressed like a topic (``vibe send``)."""
    card_room = platform == "avibe"
    room = f"{platform}::channel::" + ("ses_main.msg" if card_room else "top_123")
    origin = {"platform": platform, "room": room, "message_id": "m", "sender_name": "Pat", "sender_id": "p",
              "role": "admin", "is_reply": not card_room, "topic": "not a topic"}
    if not card_room:
        origin["channel_name"] = "Launch"
    assert harness_source({"im_origin": origin}) == (
        f'IM {platform} room={room} message=m sender="Pat"<p> role=admin' if card_room else
        f'Topic {room}, IM {platform} channel="Launch" in_reply=true sender="Pat"<p> role=admin')


async def test_an_older_topics_words_protect_a_delegated_turn_without_owing_a_web_reply(store, app):  # noqa: F811
    engine, manager = store._service.engine, app.session_turns
    await manager.deliver(DeliveryRequest(SID, "p1", "delegated work", source="harness", author="harness"))
    turn, context, _ = accept_start(manager)
    with engine.connect() as conn:
        assert not turn_took_person_input(conn, turn)
    with engine.begin() as conn:
        did = said_before_the_one_road(conn, SID, TOPIC, "private")["id"]
    transport = httpx.ASGITransport(app=internal_server.create_app(app))
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.post("/internal/dispatch_async", json={"session_id": SID, "user_message_id": did, "text": "wrong"})
        assert response.status_code == 202, response.text
    manager._steer.assert_awaited_once()
    with engine.connect() as conn:
        assert turn_took_person_input(conn, turn)
    assert not await turn_owes_direct_reply(context, engine, turn)


def test_automatic_queue_does_not_hold_an_older_topics_words_behind_parked_background_work(store, app):  # noqa: F811
    with store._service.engine.begin() as conn:
        background = InputEnvelope(SID, None, InputSender("harness"), "harness",
                                   InputProvenance("harness", origin="harness", trigger="scheduled"), text="later")
        admit_input(conn, background, delivery_id="background")
        deliveries.park_outage_action_delivery(conn, "background", ("vibey", "route"))
        did = said_before_the_one_road(conn, SID, TOPIC, "now")["id"]
        conn.execute(message_deliveries.update().where(message_deliveries.c.id == did).values(state="queued"))
        assert deliveries.ordering_head(conn, SID, automatic=True)["id"] == did


@pytest.mark.no_sqlite_template
def test_additive_upgrade_replay_denial_and_downgrade(tmp_path):
    path = tmp_path / "topics.sqlite"
    parent, revision = "20261221_0135", "20261221_0136"
    migrations.run_migrations(path, revision=parent)
    with sqlite3.connect(path) as db:
        db.execute("INSERT INTO state_meta VALUES ('topic_test', '{}', 'before')")
    migrations.run_migrations(path, revision=revision)
    with sqlite3.connect(path) as db:
        db.execute("INSERT INTO topics VALUES ('t','secret','auto','[]','open','a','a','a',1,NULL,1,0,NULL)")
        db.execute("INSERT INTO topic_messages VALUES ('m','t',1,'out','bot','b','private','{}',NULL,NULL,'r','a')")
    for sql in ("SELECT title FROM topics", "SELECT text FROM topic_messages"):
        with pytest.raises(ReadOnlyQueryError, match="prohibited|authorized|denied"):
            run_read_only_query(sql, page_request=None, db_path=path)
    command.stamp(migrations.alembic_config(path), parent)
    migrations.run_migrations(path, revision=revision)
    with sqlite3.connect(path) as db:
        assert db.execute("SELECT title, text FROM topics JOIN topic_messages ON topic_id=topics.id").fetchone() == (
            "secret", "private")
        for seq, key in [(1, "other"), (2, "r")]:
            with pytest.raises(sqlite3.IntegrityError, match="UNIQUE"):
                db.execute("INSERT INTO topic_messages SELECT 'other', topic_id, ?, direction, sender_kind, sender_handle, "
                           "text, content_json, in_reply_to, delivery_id, ?, created_at FROM topic_messages", (seq, key))
    command.downgrade(migrations.alembic_config(path), parent)
    with sqlite3.connect(path) as db:
        assert not db.execute("SELECT name FROM sqlite_master WHERE name IN ('topics','topic_messages')").fetchall()
        assert db.execute("SELECT updated_at FROM state_meta WHERE key='topic_test'").fetchone() == ("before",)
