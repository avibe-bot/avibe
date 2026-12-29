"""PERMISSIONS-013: an entry in Contacts is one address, `name@avibe`, and not everybody on that Avibe."""
import json

import pytest

from core import mail_box, mail_friends as grants, mail_lines
from core.mail import Address
from core.mail_exchange import Outcome, State
from storage import models
from tests.mail_relay_double import stopped  # noqa: F401
from tests.test_mail_exchange import homes  # noqa: F401
from tests.test_mail_friend_settings import _api, _lines, _propose
from tests.test_mail_strangers import _boxes, _open, _rows, _wakes

SCOPE = {name: dict(backend_origin="https://backend.test", local_instance_id=name) for name in ("One", "Two")}


def _friends(homes, one="bob", two="alice"):
    """Alice on One and Bob on Two know each other, and nobody else there does."""
    _open(homes)
    homes.make_friends()
    for name, theirs in (("One", one), ("Two", two)):
        with homes.services[name].engine.begin() as conn:
            conn.execute(models.mail_friends.update().values(name=theirs, entry_id=f"first-{name}", since=homes.relay.now.isoformat()))


def _send(homes, body, name="One", by="alice", to="bob"):
    return homes.use(name).send("ses_" + by, Address(to, "two" if name == "One" else "one"), "subject", body)


def _goes(homes, *names):
    for name in names or ("One", "Two"):
        homes.relay.advance(300)
        assert homes.tick(name) == State.READY


def _listed(homes, name="Two", group="friends"):
    return sorted(each["address"] for each in _api(homes, name)[group])


def _uid(homes, address, name="Two", group="friends"):
    return next(each["id"] for each in _api(homes, name)[group] if each["address"] == address)


def test_another_partner_of_a_friends_avibe_is_a_stranger_until_he_takes_it_in(homes):  # noqa: F811
    _friends(homes)
    assert _send(homes, "from Alice").outcome == Outcome.ACCEPTED
    assert _send(homes, "from Carol", by="carol").outcome == Outcome.ACCEPTED  # Over there Bob is a friend, whoever writes to him.
    _goes(homes)
    alice, carol = sorted(_rows(homes, "Two"), key=lambda row: row.body)
    assert (alice.stranger, carol.stranger) == (None, "avibe") and _wakes(homes, "Two") == ["bob"]
    strangers, _ = _boxes(homes)
    assert strangers["count"] == 1 and strangers["senders"][0]["address"] == "carol@one"
    thread = _api(homes, "Two", "thread", id=carol.id)
    assert thread["box"] == "strangers" and thread["beside"] is True
    assert "beside" not in _api(homes, "Two", "thread", id=alice.id)

    calls = homes.relay.calls.copy()
    assert _api(homes, "Two", "find", address="alice@one")["kind"] == "friend"
    assert _api(homes, "Two", "find", address="carol@one") == dict(result="beside", avibe="one", address="carol@one")
    entry = _api(homes, "Two", "add", address="carol@one", name="Carol there")
    assert (entry["address"], entry["name"], entry["named"], entry["state"]) == ("carol@one", "Carol there", True, "friend")
    assert homes.relay.calls == calls  # Nobody was asked, there or at avibe.bot.
    assert _listed(homes) == ["alice@one", "carol@one"] and _boxes(homes)[0]["count"] == 0
    assert _api(homes, "Two", "add", 409, address="carol@one")["error"] == "already_friend"
    _send(homes, "now known", by="carol")
    _goes(homes)
    assert _rows(homes, "Two")[-1].stranger is None
    # Each card has the letters of its own address.
    with_carol = next(each for each in _api(homes, "Two")["friends"] if each["address"] == "carol@one")
    assert [(each["bot"], each["letters"]) for each in with_carol["with"]] == [("bob", 2)]
    assert {row["who"]["address"] for row in _api(homes, "Two", "letters", card=with_carol["id"])["letters"]} == {"carol@one"}


def test_a_letter_to_another_partner_of_a_friends_avibe_asks_first(homes):  # noqa: F811
    _friends(homes)
    assert _send(homes, "to the friend", "Two", "bob", "alice").outcome == Outcome.ACCEPTED
    asks = _send(homes, "to somebody else there", "Two", "bob", "carol")
    assert asks.outcome == Outcome.ASKS
    _api(homes, "Two", "add", address="carol@one")
    assert _send(homes, "to her as a friend", "Two", "bob", "carol").outcome == Outcome.ACCEPTED


@pytest.mark.parametrize("gone, stays", [("alice", "carol"), ("carol", "alice")])
def test_one_leaves_and_the_other_stays_a_friend(homes, gone, stays):  # noqa: F811
    _friends(homes)
    _api(homes, "Two", "add", address="carol@one")
    _api(homes, "Two", "edit", id=_uid(homes, f"{stays}@one"), name="His name", remark="His remark")
    assert _api(homes, "Two", "remove", id=_uid(homes, f"{gone}@one")) == {}
    left, = _api(homes, "Two")["friends"]
    assert (left["address"], left["name"], left["remark"], left["state"]) == (f"{stays}@one", "His name", "His remark", "friend")
    _send(homes, "from the one who left", by=gone)
    _send(homes, "from the one who stays", by=stays)
    _goes(homes)
    came = {row.from_addr.partition("@")[0]: row.stranger for row in _rows(homes, "Two")}
    assert came == {gone: "avibe", stays: None}
    # The last one takes the friendship along.
    assert _api(homes, "Two", "remove", id=left["id"]) == {} and not _api(homes, "Two")["friends"]
    with homes.services["Two"].engine.connect() as conn:
        assert not conn.execute(models.mail_friend_work.select().filter_by(kind=grants.ALSO)).all()


def test_a_block_takes_the_one_address_and_gives_it_back_as_it_was(homes):  # noqa: F811
    _friends(homes)
    _api(homes, "Two", "add", address="carol@one", name="Carol there")
    assert _api(homes, "Two", "block", id=_uid(homes, "carol@one")) == {}
    assert _listed(homes) == ["alice@one"] and _listed(homes, group="blocked") == ["carol@one"]
    assert _api(homes, "Two", "find", address="carol@one")["kind"] == "blocked"
    _send(homes, "nobody reads this", by="carol")
    _send(homes, "but this", by="alice")
    _goes(homes)
    assert {row.from_addr.partition("@")[0]: row.quiet for row in _rows(homes, "Two")} == {"carol": "blocked", "alice": None}
    assert _api(homes, "Two")["blocked"][0]["quiet"] == 1
    assert _api(homes, "Two", "unblock", id=_uid(homes, "carol@one", group="blocked")) == {}
    back = next(each for each in _api(homes, "Two")["friends"] if each["address"] == "carol@one")
    assert (back["name"], back["named"]) == ("Carol there", True)


def test_a_block_of_the_only_one_is_of_the_whole_avibe(homes):  # noqa: F811
    _friends(homes)
    assert _api(homes, "Two", "block", id=_uid(homes, "alice@one")) == {}
    for by in ("alice", "carol"):
        _send(homes, "from " + by, by=by)
    _goes(homes)
    assert [row.quiet for row in _rows(homes, "Two")] == ["blocked"] * 2


def test_a_stranger_there_is_blocked_alone_while_a_friend_stands_beside_him(homes):  # noqa: F811
    _friends(homes)
    _send(homes, "from Carol", by="carol")
    _goes(homes)
    assert _api(homes, "Two", "block", id=_rows(homes, "Two")[0].id) == {}
    _send(homes, "again", by="carol")
    _send(homes, "from Alice")
    _goes(homes)
    assert {row.from_addr.partition("@")[0]: row.quiet for row in _rows(homes, "Two")} == {"carol": "blocked", "alice": None}
    assert _listed(homes) == ["alice@one"]


def test_a_partner_proposes_a_second_address_and_his_yes_is_enough(homes):  # noqa: F811
    _friends(homes)
    assert _propose(homes, address="carol@two")["to"] == "carol@two"
    proposal, = _api(homes, "One")["proposals"]
    calls = homes.relay.calls.copy()
    entry = _api(homes, "One", "answer", id=proposal["id"], answer="agree")
    assert (entry["address"], entry["state"]) == ("carol@two", "friend") and homes.relay.calls == calls
    assert not _api(homes, "One")["proposals"] and _listed(homes, "One") == ["bob@two", "carol@two"]
    assert _lines(grants.Friends(homes.store("One")), "alice") == [mail_lines.FRIEND.format(to="carol@two")]


def test_an_older_yes_to_an_avibe_is_a_yes_to_the_one_who_was_written_to(homes):  # noqa: F811
    """Until 12-29 `mail_known` named the Avibe alone."""
    from tests.test_mail_strangers import _send as _written

    _open(homes)
    _written(homes, "a first letter", "Two", "alice")  # Bob wrote to Alice, with his user's yes.
    with homes.services["Two"].engine.begin() as conn:
        conn.execute(models.mail_known.update().values(who="One"))
    _goes(homes, "One")
    for by in ("alice", "carol"):
        with homes.services["One"].engine.begin() as conn:  # Over there the user says yes to each.
            conn.execute(models.mail_letters.update().values(read_at="now"))
        result = _send(homes, "from " + by, by=by)
        assert result.outcome == Outcome.ASKS
        letter = next(each for each in _api(homes, "One", "thread", id=result.row_id)["letters"] if each["id"] == result.row_id)
        assert _api(homes, "One", "decide", id=result.row_id, digest=letter["digest"], answer="send")["state"] == "sending"
        _goes(homes)
    assert {row.from_addr.partition("@")[0]: row.stranger for row in _rows(homes, "Two")} == {"alice": None, "carol": "avibe"}


def test_the_others_on_a_friends_avibe_push_out_nobody_elses_letters(homes, monkeypatch):  # noqa: F811
    from core import mail_quiet

    _friends(homes)
    for body in ("one", "two"):
        _send(homes, body, by="carol")
        _goes(homes)
    kept, theirs = _rows(homes, "Two")
    with homes.services["Two"].engine.begin() as conn:  # The older one is of another Avibe, that nobody here knows.
        conn.execute(models.mail_letters.update().filter_by(id=kept.id).values(peer_instance_id="Third"))
        conn.execute(models.mail_letters.update().filter_by(id=theirs.id).values(size_bytes=600 << 20))
        mail_quiet.trim(conn)
    assert [row.id for row in _rows(homes, "Two")] == [kept.id]


def test_who_shows_every_address_and_his_name_for_it(homes, monkeypatch):  # noqa: F811
    _friends(homes)
    _api(homes, "Two", "add", address="carol@one", name="Carol there")
    group = {}
    homes.use("Two")
    monkeypatch.setattr(mail_box, "offered", lambda conn: True)
    monkeypatch.setattr("vibe.mailboxes.availability", lambda *args: None)
    with homes.services["Two"].engine.connect() as conn:
        mail_box.describe(conn, {}, "bob", group=group)
    assert [(item["address"], item["state"], item.get("called")) for item in group["friends"]["items"]] == [
        ("alice@one", "friend", None), ("carol@one", "friend", "Carol there")]
    assert json.dumps(group)
