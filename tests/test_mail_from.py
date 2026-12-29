"""From which of its own addresses a partner writes: its default, the one that was written to, or the one that it or its user names."""
import pytest

from core import mail_files, mail_names
from core.mail_exchange import Outcome
from storage import models
from tests.test_mail_exchange import homes as homes
from tests.test_mail_friend_settings import _api
from tests.test_mail_one_address import _friends, _goes
from tests.test_mail_outside import _last, post as post
from tests.test_mail_send_cards import _ask, cards as cards
from tests.test_mail_sending import LI, _number, out as out
from tests.test_mail_strangers import _open, _rows, _send, shell as shell


def _another(homes, name="Two", bot="bob", address="hiring", note="on the job page", **more):  # noqa: F811
    with homes.services[name].engine.begin() as conn:
        mail_names.edit(conn, "add", dict(bot=bot, name=address, note=note, **more))
    homes.tick(name)


def _from(row):
    return row.from_addr.partition("@")[0]


def test_a_letter_goes_out_from_the_address_it_names(homes, shell):  # noqa: F811
    _friends(homes, two="alice")
    _another(homes, "One", "alice", "sales")
    assert shell("One", "send", "bob@two", text="by default")[0] == shell("One", "send", "bob@two", "--from", "Sales", text="from the other")[0] == 0
    assert shell("One", "send", "bob@two", "--from", "sales@one", text="its whole address")[0] == 0
    assert sorted(_from(row) for row in _rows(homes, "One", "outgoing")) == ["alice", "sales", "sales"]
    _goes(homes)
    assert {row.body: _from(row) for row in _rows(homes, "Two")} == {"by default": "alice", "from the other": "sales", "its whole address": "sales"}


@pytest.mark.parametrize("wrong", ["bob", "nobody", "sales@three", "gone"])
def test_it_takes_only_an_open_one_of_its_own_and_says_which_there_are(homes, shell, wrong):  # noqa: F811
    _friends(homes)
    for address in ("sales", "gone"):
        _another(homes, "One", "alice", address)
    with homes.services["One"].engine.begin() as conn:
        mail_names.edit(conn, "close", dict(bot="alice", name="gone"))
    homes.tick("One")
    code, said = shell("One", "send", "bob@two", "--from", wrong, text="x")
    assert (code, said) == (1, "Not sent: --from takes one of your own open addresses: alice, sales.\n") and not _rows(homes, "One", "outgoing")


def test_an_answer_goes_from_the_address_that_was_written_to_unless_it_says_otherwise(homes, shell):  # noqa: F811
    _friends(homes)
    _another(homes, "Two")
    for body in ("one", "two"):
        shell("One", "send", "hiring@two", text=body) if body == "one" else shell("One", "send", "bob@two", text=body)
    _goes(homes)
    shell("Two", "inbox", "read")
    numbers = {row.body: _number(homes, row.id) for row in _rows(homes, "Two")}
    assert shell("Two", "send", f"alice@one/{numbers['two']}", text="as it came")[0] == 0
    assert shell("Two", "send", f"alice@one/{numbers['two']}", "--from", "hiring", text="from the other one")[0] == 0
    ours = _rows(homes, "Two", "outgoing")
    assert {row.body: _from(row) for row in ours} == {"as it came": "bob", "from the other one": "hiring"} and len({row.thread_id for row in ours}) == 1


def test_an_answer_to_a_name_that_is_gone_goes_from_another_one(homes, shell):  # noqa: F811
    _friends(homes, one="hiring")
    _another(homes, "Two")
    shell("One", "send", "hiring@two", text="hello")
    _goes(homes)
    shell("Two", "inbox", "read")
    with homes.services["Two"].engine.begin() as conn:
        mail_names.edit(conn, "close", dict(bot="bob", name="hiring"))
    homes.tick("Two")
    to = f"alice@one/{_number(homes, _rows(homes, 'Two')[0].id)}"
    assert shell("Two", "send", to, text="x")[0] == 1
    assert shell("Two", "send", to, "--from", "bob", text="x")[0] == 0


def test_ordinary_mail_goes_from_it_too(out):  # noqa: F811
    _another(out.homes)
    assert out.send("Hello.", "--from", "hiring")[0] == 0
    out.post(message_id="<first@acme.example>", subject="Your offer", **{"from": "li@acme.example"})
    out.shell("Two", "inbox", "read")
    assert out.send("Yes.", "--from", "hiring", to=f"{LI}/{_number(out.homes, _last(out.homes).id)}", subject=None)[0] == 0
    assert [call["name"] for call in out.relay.amazon] == ["hiring", "hiring"]
    code, said = out.send("Hello.", "--from", "alice")
    assert code == 1 and "bob, hiring" in said and len(out.relay.amazon) == 2


def test_an_empty_name_is_none_of_its_own_and_never_the_default(homes, shell, out):  # noqa: F811
    """An empty variable in a script: `--from "$NAME"`."""
    _friends(homes)
    assert shell("One", "send", "bob@two", "--from", "", text="x") == (1, "Not sent: --from takes one of your own open addresses: alice.\n")
    assert shell("One", "send", "carol", "--from", "", text="x")[0] == 1 and not _rows(homes, "One", "outgoing")
    assert out.send("Hello.", "--from", "") == (1, "Not sent: --from takes one of your own open addresses: bob.\n") and not out.relay.amazon


def test_nothing_else_takes_it(shell, homes):  # noqa: F811
    assert shell("One", "send", "carol", "--from", "sales", text="x") == (1, "Not sent: --from is for letters and ordinary mail, which go out from an address.\n")


def test_he_changes_it_on_the_card_of_an_ordinary_mail(out, cards, tmp_path):  # noqa: F811
    file = tmp_path / "notes.txt"
    file.write_text("made up")
    out.send("Dear Wu", "--file", str(file), to="wu@other.example")
    _another(out.homes)
    uid = cards[0][1]
    letter, = _api(out.homes, "Two", "thread", id=uid)["letters"]
    assert (letter["from"], letter["froms"]) == ("bob@two", ["bob@two", "hiring@two"])
    # The yes is still for the very mail he saw, and only an address of this partner is taken.
    assert _ask(out, uid, status=409, **{"from": "hiring@two", "digest": "0" * 64})["error"] == "changed"
    assert _ask(out, uid, status=409, **{"from": "alice"})["error"] == "not_your_address" and not out.relay.amazon
    assert _ask(out, uid, **{"from": "hiring@two"}) == dict(state="sending")
    call, = out.relay.amazon
    assert (call["name"], call["text"], len(call["files"])) == ("hiring", "Dear Wu", 1) and out.standing()[0] == "accepted"
    assert _from(_rows(out.homes, "Two", "outgoing")[-1]) == "hiring"


@pytest.mark.parametrize("lost", [False, True])
def test_a_kept_file_that_is_another_by_now_does_not_go_under_his_yes(out, cards, tmp_path, lost):  # noqa: F811
    """The gate deputy: what he saw is what goes, also where he picks another address on the card."""
    file = tmp_path / "notes.txt"
    file.write_text("made up")
    out.send("Dear Wu", "--file", str(file), to="wu@other.example")
    _another(out.homes)
    uid = cards[0][1]
    assert _api(out.homes, "Two", "thread", id=uid)["letters"][0]["froms"] == ["bob@two", "hiring@two"]
    kept, = [each for each in (mail_files.root() / uid).rglob("*") if each.is_file() and each.read_bytes() == b"made up"]
    kept.chmod(0o600)
    kept.unlink() if lost else kept.write_text("what he never saw")
    assert _ask(out, uid, status=409, **{"from": "hiring@two"})["error"] == "changed"
    assert not out.relay.amazon


def test_no_ordinary_mail_goes_out_under_a_reserved_name_by_the_card_either(out, cards, monkeypatch):  # noqa: F811
    out.send("Dear Wu", to="wu@other.example")
    _another(out.homes)
    monkeypatch.setattr(mail_names, "reserved", lambda name: name == "hiring")  # From a time when it could still be opened.
    uid = cards[0][1]
    letter, = _api(out.homes, "Two", "thread", id=uid)["letters"]
    assert "froms" not in letter  # One that is left is no choice.
    assert _ask(out, uid, status=409, **{"from": "hiring@two"})["error"] == "office_name" and not out.relay.amazon


def test_he_changes_it_on_the_card_of_a_letter(homes):  # noqa: F811
    _open(homes)
    _another(homes, "One", "alice", "sales")
    asked = _send(homes, "hello", asked=False)
    assert asked.outcome == Outcome.ASKS
    letter, = _api(homes, "One", "thread", id=asked.row_id)["letters"]
    assert letter["froms"] == ["alice@one", "sales@one"]
    assert _api(homes, "One", "decide", id=asked.row_id, digest=letter["digest"], answer="send", **{"from": "sales@one"})["state"] == "sending"
    homes.tick("One")
    _goes(homes)
    assert [_from(row) for row in _rows(homes, "Two")] == ["sales"]
    # Whoever answers finds the partner that wrote.
    with homes.services["One"].engine.connect() as conn:
        assert conn.execute(models.mail_known.select()).one().who == "bob@Two"


def test_with_one_address_the_card_offers_none(homes):  # noqa: F811
    _open(homes)
    asked = _send(homes, "hello", asked=False)
    assert "froms" not in _api(homes, "One", "thread", id=asked.row_id)["letters"][0]
