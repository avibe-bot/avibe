"""PERMISSIONS-013: an entry in Contacts is one address, `name@avibe`, and not everybody on that Avibe."""
import json

import pytest

from core import mail_box, mail_friends as grants, mail_lines
from core.mail import Address, MailError
from core.mail_exchange import Outcome, State
from storage import models
from tests.mail_relay_double import stopped  # noqa: F401
from tests.test_mail_exchange import homes  # noqa: F401
from tests.test_mail_friend_settings import _api, _lines, _propose
from tests.test_mail_strangers import _boxes, _open, _rows, _wakes

SCOPE = {name: dict(backend_origin="https://backend.test", local_instance_id=name) for name in ("One", "Two")}


@pytest.fixture(autouse=True)
def since_ever(monkeypatch):
    """The clock of these homes stands before the day from which on a letter can be new to him."""
    monkeypatch.setattr("core.mail_pages.SINCE", "")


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
    assert thread["box"] == "strangers"

    calls = homes.relay.calls.copy()
    assert _api(homes, "Two", "find", address="alice@one")["kind"] == "friend"
    assert _api(homes, "Two", "find", address="carol@one") == dict(result="found", avibe="one", same_owner=None)
    entry = _api(homes, "Two", "add", address="carol@one", name="Carol there", remark="does the books")
    assert (entry["address"], entry["name"], entry["named"], entry["remark"], entry["state"]) == ("carol@one", "Carol there", True, "does the books", "friend")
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
    # What she wrote meanwhile is a contact's: it lies with the letters, and her partner here hears of it.
    hers = next(row for row in _rows(homes, "Two") if row.body == "nobody reads this")
    assert (hers.quiet, hers.stranger) == (None, None) and _boxes(homes)[0]["count"] == 0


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


def test_whoever_was_blocked_alone_can_be_added_when_nobody_else_of_it_is_left(homes):  # noqa: F811
    _friends(homes)
    _api(homes, "Two", "add", address="carol@one")
    _api(homes, "Two", "block", id=_uid(homes, "carol@one"))
    _api(homes, "Two", "remove", id=_uid(homes, "alice@one"))
    assert _api(homes, "Two", "find", address="carol@one")["kind"] == "blocked"
    assert _api(homes, "Two", "find", address="alice@one")["result"] == "found"
    assert _api(homes, "Two", "add", address="carol@one")["state"] == "friend" and not _api(homes, "Two")["blocked"]
    _goes(homes, "Two")
    _send(homes, "heard again", by="carol")
    _goes(homes)
    row, = _rows(homes, "Two")
    assert (row.quiet, row.stranger) == (None, None) and _send(homes, "and answered", "Two", "bob", "carol").outcome == Outcome.ACCEPTED


def test_a_block_of_the_whole_avibe_takes_in_the_one_address(homes):  # noqa: F811
    _friends(homes)
    _api(homes, "Two", "add", address="carol@one")
    _send(homes, "from Carol", by="carol")
    _goes(homes)
    _api(homes, "Two", "block", id=_uid(homes, "carol@one"))
    _send(homes, "from Dave", by="alice", to="bob")
    _api(homes, "Two", "remove", id=_uid(homes, "alice@one"))
    _goes(homes)
    from tests.test_mail_strangers import _send as _written

    _written(homes, "as a stranger")
    _goes(homes)
    letter = next(row for row in _rows(homes, "Two") if row.stranger and not row.quiet)
    _api(homes, "Two", "block", id=letter.id)
    assert len(_api(homes, "Two")["blocked"]) == 1
    everything = _boxes(homes)[1]
    assert everything["count"] == len([row for row in _rows(homes, "Two") if row.quiet]) == sum(each["letters"] for each in everything["senders"])


def test_whom_he_has_blocked_alone_stays_blocked_when_he_lets_the_last_contact_go(homes):  # noqa: F811
    _friends(homes)
    _api(homes, "Two", "add", address="carol@one")
    _api(homes, "Two", "block", id=_uid(homes, "carol@one"))
    alice = _uid(homes, "alice@one")
    _api(homes, "Two", "block", id=alice)  # The last one, and so the whole Avibe.
    for by in ("alice", "carol"):
        _send(homes, "from " + by, by=by)
    _goes(homes)
    assert _listed(homes, group="blocked") == ["alice@one", "carol@one"]
    _api(homes, "Two", "unblock", id=alice)
    assert {row.body: row.quiet for row in _rows(homes, "Two")} == {"from alice": None, "from carol": "blocked"}
    assert _listed(homes, group="blocked") == ["carol@one"] and _boxes(homes)[0]["count"] == 0
    _api(homes, "Two", "unblock", id=_uid(homes, "carol@one", group="blocked"))
    assert {row.quiet for row in _rows(homes, "Two")} == {None} and _listed(homes) == ["alice@one", "carol@one"]


def test_one_who_is_let_go_while_the_whole_avibe_is_blocked_lets_go_both_as_the_card_says(homes):  # noqa: F811
    _friends(homes)
    _api(homes, "Two", "add", address="carol@one", name="Carol there")
    _api(homes, "Two", "block", id=_uid(homes, "carol@one"))
    _api(homes, "Two", "block", id=_uid(homes, "alice@one"))
    _send(homes, "while both were blocked", by="carol")
    _goes(homes)
    assert {each["address"]: each.get("whole", False) for each in _api(homes, "Two")["blocked"]} == {"alice@one": False, "carol@one": True}
    _api(homes, "Two", "unblock", id=_uid(homes, "carol@one", group="blocked"))
    assert _listed(homes) == ["alice@one", "carol@one"] and not _api(homes, "Two")["blocked"]
    assert [(row.quiet, row.stranger) for row in _rows(homes, "Two")] == [(None, None)] and _wakes(homes, "Two") == ["bob"]


def test_a_third_one_stays_blocked_alone_when_one_of_them_lets_go_the_whole(homes):  # noqa: F811
    _friends(homes)
    for each in ("carol", "dave"):
        _api(homes, "Two", "add", address=f"{each}@one")
        _api(homes, "Two", "block", id=_uid(homes, f"{each}@one"))
    _api(homes, "Two", "block", id=_uid(homes, "alice@one"))
    _api(homes, "Two", "unblock", id=_uid(homes, "carol@one", group="blocked"))
    assert _listed(homes) == ["alice@one", "carol@one"] and [(each["address"], each.get("whole")) for each in _api(homes, "Two")["blocked"]] == [("dave@one", None)]


@pytest.mark.parametrize("who", ["alice", "carol"])
def test_the_open_card_finds_him_again_when_one_address_is_blocked_and_let_go(homes, who):  # noqa: F811
    _friends(homes)
    _api(homes, "Two", "add", address="carol@one")
    uid = _uid(homes, f"{who}@one")
    _api(homes, "Two", "block", id=uid)
    assert _uid(homes, f"{who}@one", group="blocked") == uid and len({each["id"] for each in _api(homes, "Two")["friends"]} | {uid}) == 2
    _api(homes, "Two", "unblock", id=uid)
    assert _uid(homes, f"{who}@one") == uid


def test_a_changed_key_is_taken_for_all_of_that_avibe_when_he_adds_one_of_them_again(homes):  # noqa: F811
    """As the card says: take it out and add it again. Somebody else of that Avibe stands there too, and is not in the way."""
    from dataclasses import replace
    from vibe import mail_identity as identity

    _friends(homes)
    _api(homes, "Two", "add", address="carol@one", name="Carol there")
    book = grants.Friends(homes.store("Two"))
    waits = homes.store("Two").queue("ses_bob", homes.relay.keys["One"], "carol", "", "for the old key")
    homes.use("One")
    slot = identity.install_candidate(identity.create_candidate()).current
    new = homes.relay.keys["One"] = replace(homes.relay.keys["One"], seal_key=slot.seal_key, sign_key=slot.sign_key, key_id=slot.key_id)
    with book.store.engine.begin() as conn:
        assert not grants.observed(conn, book.binding, new, grants._friend(conn, book.scope, "One"), homes.relay.now)
    assert {each["state"] for each in _api(homes, "Two")["friends"]} == {"stopped"}
    # He may take it as it stands there, after the question. Here he goes the longer way, that of the card.
    said = _api(homes, "Two", "add", 409, address="alice@one")
    assert said["error"] == "confirm" and said["others"] == ["Carol there"]
    _api(homes, "Two", "remove", id=_uid(homes, "alice@one"))
    assert _api(homes, "Two", "find", address="alice@one")["result"] == "found"
    said = _api(homes, "Two", "add", 409, address="alice@one")
    assert said["error"] == "confirm" and said["key_changed_on"] and said["others"] == ["Carol there"] and {each["state"] for each in _api(homes, "Two")["friends"]} == {"stopped"}
    entry = _api(homes, "Two", "add", address="alice@one", confirmed=True, remark="asked by telephone")
    assert (entry["address"], entry["state"], entry["remark"]) == ("alice@one", "friend", "asked by telephone")
    assert {(each["address"], each["name"], each["state"], each["key_changed"]) for each in _api(homes, "Two")["friends"]} == {("alice@one", None, "friend", None), ("carol@one", "Carol there", "friend", None)}
    with book.store.engine.connect() as conn:
        assert grants._peer(grants._friend(conn, book.scope, "One")).keys() == new.keys() and book.current().dirty
        assert conn.scalar(models.mail_outbox.select().with_only_columns(models.mail_outbox.c.reason).filter_by(letter_id=waits.letter_id)) == "key_changed"


def test_two_yeses_for_one_avibe_before_a_partner_has_read_the_first(homes):  # noqa: F811
    _open(homes)
    book = grants.Friends(homes.store("One"))
    for address in ("bob@two", "carol@two"):
        _propose(homes, address=address)
        _api(homes, "One", "answer", id=_api(homes, "One")["proposals"][0]["id"], answer="agree")
    said = lambda *names: [mail_lines.FRIEND.format(to=f"{name}@two") for name in names]
    assert _lines(book, "alice") == said("bob", "carol")
    _api(homes, "One", "remove", id=_uid(homes, "carol@two", "One"))
    assert _lines(book, "alice") == said("bob")  # Of somebody who is gone again nobody is told.
    _api(homes, "One", "remove", id=_uid(homes, "bob@two", "One"))
    assert not _lines(book, "alice")


def test_his_words_for_somebody_come_back_with_that_very_address(homes):  # noqa: F811
    _friends(homes)
    _api(homes, "Two", "edit", id=_uid(homes, "alice@one"), name="Alice L.", remark="of the other house")
    _api(homes, "Two", "remove", id=_uid(homes, "alice@one"))
    entry = _api(homes, "Two", "add", address="carol@one")
    assert (entry["name"], entry["remark"]) == (None, None)
    entry = _api(homes, "Two", "add", address="alice@one")
    assert (entry["name"], entry["remark"]) == ("Alice L.", "of the other house")
    _api(homes, "Two", "remove", id=_uid(homes, "alice@one"))
    homes.relay.advance(31 * 86400)
    entry = _api(homes, "Two", "add", address="alice@one")
    assert (entry["name"], entry["remark"]) == (None, None)


def test_the_name_that_an_older_avibe_gives_is_of_the_one_who_asks(homes):  # noqa: F811
    from tests.test_mail_friends import older_asks

    _friends(homes)
    _api(homes, "Two", "add", address="carol@one")
    older_asks(homes, sender="carol", subject="Carol")
    _goes(homes, "Two")
    assert {each["address"]: each["name"] for each in _api(homes, "Two")["friends"]} == {"alice@one": None, "carol@one": None}
    older_asks(homes, sender="alice", subject="Alice")
    _goes(homes, "Two")
    assert next(each["name"] for each in _api(homes, "Two")["friends"] if each["address"] == "alice@one") == "Alice"


@pytest.mark.parametrize("answer", [None, "decline", "send"])
def test_a_letter_that_has_not_left_is_no_yes_to_whom_it_was_for(homes, answer):  # noqa: F811
    """With a yes of before 12-29, which names the Avibe alone."""
    from tests.test_mail_strangers import _send as _written, _yes

    _open(homes)
    _written(homes, "with his yes", "Two", "alice")
    with homes.services["Two"].engine.begin() as conn:
        conn.execute(models.mail_known.update().values(who="One"))
    asks = _written(homes, "to Carol", "Two", "carol", asked=False)
    if answer:
        _yes(homes, "Two", asks.row_id, answer)
        _goes(homes, "Two")
    with homes.services["Two"].engine.connect() as conn:
        store = homes.store("Two")
        assert (store.known(conn, homes.relay.keys["One"], "carol", "bob") is None) == (answer == "send")
        assert store.known(conn, homes.relay.keys["One"], "alice", "bob") is None


def test_only_the_first_letter_of_an_avibe_that_nobody_knows_rings(homes):  # noqa: F811
    from core import mail_key_notices as notices

    _friends(homes)
    book = grants.Friends(homes.store("Two"))
    owed = lambda: notices.owed(book.store.engine, book.binding)
    _send(homes, "from Carol", by="carol")  # Somebody else of an Avibe where he knows somebody.
    _goes(homes)
    assert owed() is None and _rows(homes, "Two")[0].stranger == "avibe"
    _api(homes, "Two", "remove", id=_uid(homes, "alice@one"))
    _goes(homes)
    _send(homes, "he has taken her out")  # He has letters of it from before.
    _goes(homes)
    assert owed() is None and len(_rows(homes, "Two")) == 2


def test_he_is_asked_where_the_name_under_a_letter_is_somebody_elses_by_now(homes):  # noqa: F811
    from tests.test_mail_strangers import _send as _written

    _open(homes)
    _written(homes, "hello")
    _goes(homes)
    letter, = _rows(homes, "Two")
    with homes.services["Two"].engine.begin() as conn:
        conn.execute(models.mail_letters.update().filter_by(id=letter.id).values(peer_instance_id="Third"))
        conn.execute(models.mail_peer_refs.update().filter_by(row_id=letter.id).values(peer_instance_id="Third#its-key"))
    said = _api(homes, "Two", "add", 409, address="alice@one", letter=letter.id)
    assert (said["error"], said["other_avibe"]) == ("confirm", "one") and not _api(homes, "Two")["friends"]
    assert _api(homes, "Two", "add", address="alice@one", letter=letter.id, confirmed=True)["state"] == "friend"
    assert _api(homes, "Two", "add", 409, address="carol@one", letter=letter.id)["error"] == "confirm"


def test_he_is_asked_where_the_key_under_a_letter_is_not_theirs_any_more(homes):  # noqa: F811
    """A stranger has no pinned key that could tell it. The letter itself says under which key it came."""
    from tests.test_mail_strangers import _send as _written

    _open(homes)
    _written(homes, "hello")
    _goes(homes)
    letter, = _rows(homes, "Two")
    refs = models.mail_peer_refs
    with homes.services["Two"].engine.begin() as conn:
        assert conn.scalar(refs.select().with_only_columns(refs.c.peer_instance_id).filter_by(row_id=letter.id)) == f"One#{homes.relay.keys['One'].key_id}"
        conn.execute(refs.update().filter_by(row_id=letter.id).values(peer_instance_id="One#an-older-key"))
    said = _api(homes, "Two", "add", 409, address="alice@one", letter=letter.id)
    assert said["error"] == "confirm" and said["key_changed_on"] and "other_avibe" not in said and not _api(homes, "Two")["friends"]
    assert _api(homes, "Two", "add", address="alice@one", letter=letter.id, confirmed=True)["state"] == "friend"
    # The same for another address there, where the friendship and its key stand already.
    assert _api(homes, "Two", "add", 409, address="carol@one", letter=letter.id)["key_changed_on"]


def test_a_reserved_name_is_nobodys_also_on_the_friends_way(homes):  # noqa: F811
    from tests.test_mail_peer import _opened, _frame, HEADER

    _friends(homes)
    store = homes.store("Two")
    opened = _opened(homes.relay.keys["One"], recipient=homes.relay.keys["Two"])
    frame = {**HEADER, "from": "admin", "from_avibe": "one", "to": "bob"}
    said = store.receive(opened, _frame(frame), relay_row_id="row")
    assert (said.action, said.reason) == ("refused", "refused") and not _rows(homes, "Two")


def _blocked(homes):  # noqa: F811
    _friends(homes)
    _api(homes, "Two", "add", address="carol@one")
    _api(homes, "Two", "block", id=_uid(homes, "carol@one"))


def test_what_the_blocked_one_writes_by_the_strangers_way_stays_unseen(homes):  # noqa: F811
    from tests.test_mail_strangers import _yes

    _blocked(homes)
    _api(homes, "One", "remove", id=_uid(homes, "bob@two", "One"))  # From now on One writes as a stranger.
    _goes(homes)
    sent = _send(homes, "it is me", by="carol")
    assert sent.outcome == Outcome.ASKS
    _yes(homes, "One", sent.row_id)
    _goes(homes)
    row = _rows(homes, "Two")[-1]
    assert (row.body, row.quiet) == ("it is me", "blocked") and _boxes(homes)[0]["count"] == 0 and _wakes(homes, "Two") == []


def test_nobody_here_writes_to_the_blocked_one(homes):  # noqa: F811
    _blocked(homes)
    try:
        said = _send(homes, "hello", name="Two", by="bob", to="carol").outcome
    except MailError as exc:
        said = exc.code
    assert str(getattr(said, "value", said)) == "contact_blocked"
