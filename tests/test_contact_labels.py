"""The user's own words on those in Contacts: kept beside the name and the note, told to nobody outside."""
import pytest
from sqlalchemy import select

from core import contact_labels, mail_box, mail_friends as grants, mail_own
from core.handlers.who_labels import label
from storage import models
from tests.test_bots import home, service  # noqa: F401
from tests.test_mail_exchange import homes  # noqa: F401
from tests.test_mail_friend_settings import _api
from tests.test_mail_friends import _two
from tests.test_mail_outside import post  # noqa: F401
from tests.test_mail_own import _group, his  # noqa: F401
from tests.test_mail_strangers import shell  # noqa: F401
from vibe.authorization import AuthorizationContext, invocation_authority
from vibe.who_output import render

W = models.mail_friend_work


def _give(homes, uid, *words, take=(), status=200, **more):  # noqa: F811
    return _api(homes, "Two", "edit", status, id=uid, labels=dict(give=list(words), take=list(take)), **more)


def _words(entry):
    return contact_labels.ordered(entry.get("labels", {}))


def _kept(homes):  # noqa: F811
    with homes.use("Two").engine.connect() as conn:
        return set(conn.scalars(select(W.c.slot).filter_by(kind=contact_labels.KIND)))


def _friend(homes, address="alice@one"):  # noqa: F811
    return next((each for each in _api(homes, "Two")["friends"] if each["address"] == address), None)


def test_given_and_taken_on_a_friends_card_beside_his_name_and_note(homes):  # noqa: F811
    _two(homes)
    friend = _api(homes, "Two", "add", address="alice@one", name="Mine", remark="private")
    beside = _api(homes, "Two", "add", address="carol@one")
    assert "labels" not in friend
    assert _words(_give(homes, friend["id"], "发版")) == ["发版"]
    assert _words(_give(homes, friend["id"], "Client")) == ["发版", "Client"]
    # The same word in other letters is the label there is, at the place it has. Given twice, it is there once.
    assert _words(_give(homes, beside["id"], "client", "朋友")) == ["Client", "朋友"]
    made = _friend(homes)["labels"]["Client"]
    assert _friend(homes, "carol@one")["labels"]["Client"] == made and _words(_give(homes, friend["id"], "CLIENT")) == ["发版", "Client"]
    assert _words(_give(homes, friend["id"], take=["client"])) == ["发版"] and _words(_friend(homes, "carol@one")) == ["Client", "朋友"]
    # A new name leaves the labels, and a label leaves name and note.
    named = _api(homes, "Two", "edit", id=friend["id"], name="Other")
    assert (named["name"], named["remark"], _words(named)) == ("Other", "private", ["发版"])
    # Nobody carries it any more: it is nowhere.
    assert "labels" not in _give(homes, friend["id"], take=["发版"]) and _kept(homes) == {"carol@One"}


@pytest.mark.parametrize("bad", [{}, [], "x", dict(give=[]), dict(give="x"), dict(give=[" "]), dict(give=["x" * 17]), dict(give=[1]),
                                 dict(give=["a\x00b"]), dict(give=["a"], take=["A"]), dict(give=["a"], more=[]), dict(give=[str(n) for n in range(21)])])
def test_what_is_no_label_changes_nothing(homes, bad):  # noqa: F811
    _two(homes)
    friend = _api(homes, "Two", "add", address="alice@one")
    assert _api(homes, "Two", "edit", 422, id=friend["id"], labels=bad) == {"error": "invalid_request"}
    assert not _kept(homes)


def test_a_card_has_twenty_at_most(homes):  # noqa: F811
    _two(homes)
    friend = _api(homes, "Two", "add", address="alice@one")
    _give(homes, friend["id"], *(f"n{n}" for n in range(20)))
    assert _give(homes, friend["id"], "one more", status=422) == {"error": "invalid_request"}
    assert len(_words(_give(homes, friend["id"], "one more", take=["n0"]))) == 20


def test_taken_out_and_added_again_he_has_them_for_thirty_days(homes):  # noqa: F811
    _, two = _two(homes)
    uid = _api(homes, "Two", "add", address="alice@one")["id"]
    _give(homes, uid, "发版")
    _api(homes, "Two", "remove", id=uid)
    homes.relay.advance(86400)
    again = _api(homes, "Two", "add", address="alice@one")
    assert _words(again) == ["发版"]
    # He stands there again: the thirty days are over for nobody.
    homes.relay.advance(31 * 86400)
    two.expire()
    assert _words(_friend(homes)) == ["发版"]
    homes.relay.advance(31 * 86400)
    two.expire()
    assert _words(_friend(homes)) == ["发版"]
    _api(homes, "Two", "remove", id=again["id"])
    homes.relay.advance(31 * 86400)
    two.expire()
    assert not _kept(homes) and "labels" not in _api(homes, "Two", "add", address="alice@one")


def test_a_block_takes_no_label_from_him(homes):  # noqa: F811
    _, two = _two(homes)
    _api(homes, "Two", "add", address="carol@one")
    uid = _api(homes, "Two", "add", address="alice@one")["id"]
    _give(homes, uid, "发版")
    _api(homes, "Two", "block", id=uid)
    assert _friend(homes) is None
    homes.relay.advance(31 * 86400)
    two.expire()
    _api(homes, "Two", "unblock", id=uid)
    assert _words(_friend(homes)) == ["发版"]


def test_an_ordinary_address_has_them_until_it_is_taken_out(homes, post):  # noqa: F811
    post()
    uid = _api(homes, "Two", "add", address="Li@acme.example")["id"]
    assert _words(_give(homes, uid, "客户")) == ["客户"] == _words(_friend(homes, "Li@acme.example"))
    assert _words(_api(homes, "Two", "edit", id=uid, name="Li")) == ["客户"] and _kept(homes) == {"li@acme.example"}
    _api(homes, "Two", "remove", id=uid)
    assert not _kept(homes)


def test_partners_of_his_other_avibes_have_their_own_and_that_avibe_never_hears(his):  # noqa: F811
    his.rounds(5)
    entry = _group(his, "Two")[0][0]
    assert _give(his, entry["id"], "发版", partner="alice") == {} and _give(his, entry["id"], "x", partner="nobody", status=409)
    assert {each["name"]: _words(each) for each in _group(his, "Two")[0][0]["names"]}["alice"] == ["发版"] and _kept(his) == {"alice@One"}
    with his.use("Two").engine.connect() as conn:
        assert "发版" not in str(mail_own.OwnAvibes(grants.Friends(his.store("Two"))).due())
        assert "发版" not in str(mail_own.OwnAvibes(grants.Friends(his.store("Two"))).roster(conn))
    _api(his, "Two", "own", id=entry["id"], answer="not_mine")
    assert not _kept(his)


def test_a_friend_taken_out_who_is_one_of_his_own_again_keeps_them(his):  # noqa: F811
    """The end that was set when he was taken out is looked at again on the day: by then he stands in the group."""
    his.rounds(5)
    entry = _group(his, "Two")[0][0]
    _give(his, entry["id"], "发版", partner="alice")
    two = his.store("Two")
    with his.use("Two").engine.begin() as conn:
        contact_labels.rest(conn, grants.Friends(two).scope, his.relay.now, grants.LIFETIME, instance="One")
        grants.expire_local(conn, grants.Friends(two).scope, his.relay.now + 2 * grants.LIFETIME)
        assert conn.execute(select(W.c.slot, W.c.due_at).filter_by(kind=contact_labels.KIND)).all() == [("alice@One", None)]


def test_a_label_is_looked_up_by_the_key_and_what_cannot_be_read_is_none(homes):  # noqa: F811
    from sqlalchemy import event

    _two(homes)
    uid = _api(homes, "Two", "add", address="alice@one")["id"]
    _give(homes, uid, "发版")
    engine, plans = homes.use("Two").engine, []

    def explain(conn, cursor, statement, parameters, context, many):
        if statement.lstrip().startswith("SELECT") and "mail_friend_work" in statement:
            plans.extend(row[3] for row in cursor.connection.execute("EXPLAIN QUERY PLAN " + statement, parameters))

    event.listen(engine, "before_cursor_execute", explain)
    with engine.begin() as conn:
        assert set(contact_labels._in_use(conn)) == {"发版"}
    event.remove(engine, "before_cursor_execute", explain)
    # The first look has no lower end, and stops at the first entry of the key.
    assert [plan for plan in plans if not plan.startswith("SEARCH")] == ["SCAN mail_friend_work USING COVERING INDEX ix_mail_friend_work_due"], plans
    with engine.begin() as conn:
        conn.execute(W.update().filter_by(kind=contact_labels.KIND).values(payload_json="{"))
        conn.execute(models.state_meta.insert().values(key=contact_labels.HERE, value_json="[", updated_at=""))
        assert contact_labels.here(conn) == {}
    assert "labels" not in _friend(homes) and _words(_give(homes, uid, "新")) == ["新"]


def test_a_partner_reads_and_gives_them_by_the_address(homes):  # noqa: F811
    _two(homes)
    _api(homes, "Two", "add", address="alice@one", name="Li")
    engine = homes.use("Two").engine
    assert label(engine, "Alice@one.avibe.email", ["发版", "客户"], []) == dict(ok=True, address="Alice@one.avibe.email", labels=["发版", "客户"])
    assert label(engine, "alice@one", ["朋友"], ["发版"])["labels"] == ["客户", "朋友"] == _words(_friend(homes))
    with engine.connect() as conn:
        group = {}
        mail_box.describe(conn, {}, "bob", group=group)
        assert mail_box.found(conn, "bob", ["朋友"])["items"][0]["address"] == "alice@one" and not mail_box.found(conn, "bob", ["发版"])
    assert '  alice@one  your user calls it "Li", your user\'s labels: "客户", "朋友"' in render(group).splitlines()
    assert label(engine, "nobody@one", ["x"], []) == dict(ok=False, code="not_found") == label(engine, "a@b.example", ["x"], [])
    assert label(engine, "alice@one", ["x" * 17], [])["code"] == "invalid_label"
    assert label(engine, "alice@one/42", ["朋友"], [])["labels"] == ["客户", "朋友"]
    _api(homes, "Two", "block", id=_friend(homes)["id"])
    assert label(engine, "alice@one", ["x"], [])["code"] == "blocked"
    _api(homes, "Two", "unblock", id=_api(homes, "Two")["blocked"][0]["id"])
    for bad in (dict(address="alice@one", name="x"), dict(address="alice@one", labels=dict(give=["x"]), name="x"), dict(labels=dict(give=["x"])),
                dict(address="alice@one", id="x", labels=dict(give=["x"]))):
        _api(homes, "Two", "edit", 422, **bad)
    # The right is that to his name and note: asked where those are.
    for role in ("viewer", "member"):
        with invocation_authority(AuthorizationContext(is_remote=True, instance_role=role)):
            assert label(engine, "alice@one", ["x"], [])["code"] == "instance_access_forbidden"
    assert _words(_friend(homes)) == ["客户", "朋友"]


def test_a_partner_here_has_them_in_its_record(service):  # noqa: F811
    from core.bots import BotError

    service.ensure_main_bot()
    service.create_bot(display_name="Alpha", handle="alpha", role="r")
    assert "labels" not in service.get_bot("alpha").to_payload()
    assert _words(service.update_bot("alpha", labels=dict(give=["发版", "Client"])).to_payload()) == ["Client", "发版"]
    assert list(service.update_bot("main", labels=dict(give=["client"])).labels) == ["Client"]
    # What else is changed leaves them; who only reads the list does not see them.
    assert set(service.update_bot("alpha", display_name="Beta").labels) == {"发版", "Client"} and "labels" not in service.get_bot("alpha").roster_payload()
    with pytest.raises(BotError) as refused:
        service.update_bot("alpha", labels=dict(give=["x" * 17]))
    assert refused.value.code == "bot_labels_invalid"
    # The role taken away and given back: as its voice.
    # The main Bot's record is written anew whenever its page is opened.
    service.ensure_main_bot()
    assert set(service.get_bot("main").labels) == {"Client"}
    service.remove_bot("alpha")
    service.set_bot("alpha", display_name="Alpha")
    assert set(service.get_bot("alpha").labels) == {"发版", "Client"}
    assert not service.update_bot("alpha", labels=dict(take=["发版", "client"])).labels
    with service.engine.connect() as conn:
        assert set(contact_labels.here(conn)) == {"main"}


def test_the_command_labels_a_bot_too_and_who_shows_it(service, monkeypatch):  # noqa: F811
    from datetime import datetime, timezone

    from core.services.who import Roster

    service.create_bot(display_name="Alpha", handle="alpha", role="r")
    assert label(service.engine, "alpha", ["发版"], []) == dict(ok=True, address="alpha", labels=["发版"]) == label(service.engine, "ses_alpha", ["发版"], [])
    assert label(service.engine, "nobody", ["x"], []) == dict(ok=False, code="not_found")
    with service.engine.connect() as conn:
        for ask in (dict(all_rows=True), dict(address="alpha"), dict(query="发版")):
            assert 'your user\'s labels: "发版"' in render(Roster(conn, None, datetime.now(timezone.utc)).snapshot(**ask)), ask
            with invocation_authority(AuthorizationContext(is_remote=True, instance_role="viewer")):
                assert "发版" not in render(Roster(conn, None, datetime.now(timezone.utc)).snapshot(**ask)), ask

    def refused(*args, **kwargs):
        raise PermissionError("not this Agent")

    monkeypatch.setattr(type(service), "update_bot", refused)
    assert label(service.engine, "alpha", ["x"], []) == dict(ok=False, code="instance_access_forbidden")


@pytest.mark.parametrize("argv, sent, answer, code, said", [
    (["qa@harbor", "--label", "客户", "--unlabel", "朋友"], dict(address="qa@harbor", give=["客户"], take=["朋友"]), dict(ok=True, address="qa@harbor", labels=["客户"]), 0, 'qa@harbor: your user\'s labels: "客户"\n'),
    (["--unlabel", "set", "product"], dict(address="product", give=[], take=["set"]), dict(ok=True, address="product", labels=[]), 0, "product: no label\n"),
    (["sesabc1234567", "--label", "x"], dict(address="sesabc1234567", give=["x"], take=[]), dict(ok=False, code="not_found"), 1,
     '"sesabc1234567" is no Bot here and stands in no contacts. `vibe who --all` shows both; a label is not for a Session.\n'),
    (["--label", "x"], None, None, 1, "Say whose label it is and nothing else: `vibe who qa@harbor --label WORD`.\n"),
    (["product", "--all", "--label", "x"], None, None, 1, "Say whose label it is and nothing else: `vibe who qa@harbor --label WORD`.\n"),
])
def test_the_words_of_the_command(monkeypatch, capsys, argv, sent, answer, code, said):
    from core.control_requests import OPERATIONS, result
    from core.handlers.cli_requests import _command_arguments
    from vibe import cli, internal_client

    calls = []
    monkeypatch.setattr(internal_client, "control_request_sync", lambda payload, timeout: calls.append(payload) or result(answer))
    assert cli.cmd_who(cli.build_parser().parse_args(["who", *argv])) == code
    out, err = capsys.readouterr()
    assert (err if code else out) == said and not (out if code else err)
    assert [each["arguments"] for each in calls] == ([sent] if sent else [])
    if sent:
        assert vars(_command_arguments("who.label", OPERATIONS["who.label"], sent)) == sent
