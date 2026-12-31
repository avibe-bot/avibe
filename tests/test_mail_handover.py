"""A new key pair after a change of owner: made by the Avibe itself, once, and only where the new owner paired it on this computer."""
from dataclasses import replace
import json
from datetime import timedelta

import pytest
from sqlalchemy import func, select

from config.v2_config import V2Config
from core import mail_handover, mail_names
from core.mail import Address
from core.mail_exchange import State
from core.mail_relay import Failure, Relay, RelayError
from storage import models
from storage.mobile_store import owner_unavailable
from tests.mail_relay_double import uid
from tests.test_mail_exchange import homes as homes
from vibe import mail_identity as identity
from vibe.authorization import instance_owner_context
from vibe import mailboxes
from vibe.mailboxes import request_mailbox

W, O = models.mail_friend_work, models.mail_outbox


@pytest.fixture
def two(homes, monkeypatch):  # noqa: F811
    """Two has letters with One, and belongs to ``homes.owner``."""
    homes.owner = "first"

    def live_owner(config):
        if homes.owner is None:
            raise owner_unavailable("cloud_unavailable")
        return {"owner_subject": homes.owner}

    monkeypatch.setattr("core.handlers.mobile_health.live_owner", live_owner)
    homes.start()
    homes.tick("Two")
    homes.made = lambda: homes.pipes.calls["provision"]
    homes.first = homes.relay.keys["Two"]
    return homes


def _fact(homes):
    with homes.use("Two").engine.connect() as conn:
        raw = conn.scalar(select(W.c.payload_json).filter_by(kind=mail_handover.KIND, slot=""))
    return json.loads(raw) if raw else {}


def _pair_again(homes):
    homes.use("Two")
    config = V2Config.load()
    config.remote_access.vibe_cloud.instance_secret = homes.relay.devices["Two"] = uid()
    config.save()


def _hand_over(homes, *, to="second", paired=True):
    homes.relay.retire("Two", transfer=True)
    homes.owner = to
    if paired:
        _pair_again(homes)


def _until(homes, state=State.READY, rounds=4):
    seen = []
    for _ in range(rounds):
        homes.relay.advance(1000)
        seen.append(homes.tick("Two"))
    assert seen[-1] == state, seen


def _stands_still(homes, made):
    _until(homes, State.OWNER)
    assert homes.made() == made and "Two" not in homes.relay.registered
    homes.use("Two")
    saved = identity.read_snapshot()
    assert saved.current.key_id == homes.first.key_id and saved.candidate is None


def test_the_new_owner_has_a_new_pair_and_what_the_old_one_wrote_does_not_go_out_in_his_name(two):
    fact = _fact(two)
    assert fact["key_id"] == two.first.key_id and "first" not in json.dumps(fact)
    two.relay.override["send"] = (503, {"error": "unavailable"})
    waiting, asks = [two.use("Two").send("ses_bob", Address("alice", "one"), "subject", "of the first owner") for _ in range(2)]
    with two.use("Two").engine.begin() as conn:
        conn.execute(O.update().filter_by(letter_id=asks.letter_id).values(state="asks"))  # As one that waits for the first owner's yes.
    del two.relay.override["send"]
    made = two.made()
    _hand_over(two)
    _until(two)
    new = two.relay.keys["Two"]
    assert new.key_id != two.first.key_id and two.relay.live("Two") and two.made() == made + 1
    two.use("Two")
    saved = identity.read_snapshot()
    assert saved.current.key_id == new.key_id and saved.candidate is None
    with two.use("Two").engine.connect() as conn:
        assert conn.scalars(select(O.c.state).where(O.c.letter_id.in_((waiting.letter_id, asks.letter_id)))).all() == ["failed"] * 2
        said = [json.loads(raw) for raw in conn.scalars(select(W.c.payload_json).filter_by(kind="key_notice"))]
    assert [each["text"] for each in said] == ["mail.notice.newPair"]
    after = _fact(two)
    assert after["key_id"] == new.key_id and after["epoch"] != fact["epoch"] and after["owner"] != fact["owner"]
    _until(two)
    assert two.made() == made + 1
    # And it goes on for the next one after him.
    two.first = new
    _hand_over(two, to="third")
    _until(two)
    assert two.relay.keys["Two"].key_id != new.key_id and two.made() == made + 2


def test_who_pairs_his_own_avibe_again_keeps_the_pair(two):
    made, before = two.made(), _fact(two)
    _pair_again(two)
    _until(two)
    assert two.relay.keys["Two"] == two.first and two.made() == made
    assert _fact(two)["epoch"] != before["epoch"] and _fact(two)["owner"] == before["owner"]


@pytest.mark.parametrize("case", ["the same owner", "no fact", "another key", "a fact of another pair", "half a fact"])
def test_it_stands_still_where_no_new_owner_has_paired_it(two, case):
    made = two.made()
    _hand_over(two, to="first" if case == "the same owner" else "second")
    with two.use("Two").engine.begin() as conn:
        if case == "no fact":
            conn.execute(W.delete().filter_by(kind=mail_handover.KIND))
        elif case == "half a fact":
            conn.execute(W.update().filter_by(kind=mail_handover.KIND).values(payload_json=json.dumps({"key_id": two.first.key_id})))
        elif case == "a fact of another pair":
            conn.execute(W.update().filter_by(kind=mail_handover.KIND).values(payload_json=json.dumps({**_fact(two), "key_id": "x"})))
    if case == "another key":
        two.relay.keys["Two"] = two.relay.keys["One"]
    if case == "another key":
        _until(two, State.OWNER)
        assert two.made() == made
    else:
        _stands_still(two, made)


def test_handed_over_and_not_paired_again_it_makes_nothing(two):
    made = two.made()
    _hand_over(two, paired=False)
    _until(two, State.REBIND)
    assert two.made() == made


def test_whoever_cannot_be_asked_for_the_owner_changes_nothing_and_is_asked_again(two):
    made = two.made()
    _hand_over(two, to=None)
    _until(two, State.RETRY)
    assert two.made() == made
    two.owner = "second"
    _until(two)
    assert two.made() == made + 1


def test_nothing_else_of_the_owner_before_speaks_in_the_new_ones_name(two):
    from core import mail_friends as grants, mail_key_notices, mail_own

    F, now = models.mail_friends, two.relay.now
    with two.use("Two").engine.begin() as conn:
        book = grants.Friends(two.store("Two"))
        friend = conn.execute(select(F).filter_by(instance_id="One")).mappings().one()
        for name, state, more in (("Asked", "asked", {}), ("Agreed", "friend", {}), ("His", "friend", dict(added_by=mail_own.OWN)), ("Hand", "friend", dict(added_by=mail_own.OWN))):
            conn.execute(F.insert().values({**friend, "instance_id": name, "label": name.lower(), "request": name, "entry_id": name, "state": state, "note": "from the first owner", **more}))
        grants._put(conn, book.scope, "request", "Asked", dict(request="Asked", receipt="r", letter_id=uid()), now, due=now + timedelta(days=9))
        grants._put(conn, book.scope, "yes", "Agreed", dict(request="Agreed", receipt="r", letter_id=uid()), now, due=now + timedelta(days=9))
        grants._put(conn, book.scope, mail_own.HAND, "Hand", dict(added_by=None, name="hand", display_name=None), now)
        mail_key_notices.tell(conn, book.scope, "own:x", "mail.notice.ownAsk", "x", now)  # A question to the first owner.
        for kind in (mail_own.ASK, mail_own.NO, mail_own.SAID):
            grants._put(conn, book.scope, kind, "x", dict(label="x", key_id="k", wary=True), now)
    _hand_over(two)
    sent = two.relay.calls["send"]
    _until(two)
    with two.use("Two").engine.connect() as conn:
        there = {row.instance_id: (row.state, row.added_by) for row in conn.execute(select(F).where(F.c.state != "ended"))}
        kinds = set(conn.scalars(select(W.c.kind)))
    assert there == {"One": ("friend", None), "Asked": ("friend", None), "Agreed": ("friend", None), "Hand": ("friend", None)} and two.relay.calls["send"] == sent
    assert _notices(two) == ["mail.notice.newPair"] and not kinds & {"request", "yes"} and not {kind for kind in kinds if kind.startswith("own_")}


@pytest.mark.parametrize("cut", ["before the PUT", "after the PUT", "before it is installed", "before the old letters are ended"])
def test_a_cut_anywhere_ends_with_one_new_pair(two, monkeypatch, cut):
    made = two.made()
    _hand_over(two)
    puts, real = [], two.relay.apply

    def apply(name, action, body):
        if action == "put" and name == "Two":
            puts.append(body)
            if len(puts) == 2:  # The first one was the old pair, and was refused.
                if cut == "before the PUT":
                    raise OSError
                if cut == "after the PUT":
                    real(name, action, body)
                    raise OSError
        return real(name, action, body)

    monkeypatch.setattr(two.relay, "apply", apply)
    where = {"before it is installed": (identity, "install_candidate"), "before the old letters are ended": (mail_handover, "taken")}.get(cut)
    if where:
        whole, once = getattr(*where), []

        def stops(*args, **kwargs):
            if not once:
                once.append(1)
                raise RuntimeError("cut")
            return whole(*args, **kwargs)
        monkeypatch.setattr(*where, stops)
    two.relay.advance(1000)
    two.tick("Two")
    two.use("Two")
    between = json.loads(identity.mail_key_path().read_text())
    for _ in range(4):
        two.relay.advance(1000)
        two.tick("Two", restart=True)
    two.use("Two")
    saved = identity.read_snapshot()
    assert two.made() == made + 1 and two.relay.keys["Two"].key_id == saved.current.key_id != two.first.key_id and saved.candidate is None
    # The version before reads the file in between: the same fields as always.
    with two.use("Two").engine.connect() as conn:
        assert conn.scalar(select(func.count()).select_from(W).filter_by(kind="key_notice")) == 1
    assert between.keys() == json.loads(identity.mail_key_path().read_text()).keys()


def test_a_new_pair_that_is_refused_too_is_not_followed_by_another(two):
    made = two.made()
    _hand_over(two)
    two.relay.override["put"] = 409, {"error": "new_key_required"}
    for _ in range(5):
        two.relay.advance(1000)
        two.relay.state["Two"] = uid().replace("-", "")  # Whatever it says each time.
        two.tick("Two", restart=True)
    assert two.made() == made + 1
    del two.relay.override["put"]
    _until(two, State.OWNER)  # Not again before one of the two sides has changed.
    two.relay.state["Two"] = uid().replace("-", "")
    _until(two)
    assert two.made() == made + 1


@pytest.mark.parametrize("new_one_too", [False, True])
def test_a_state_that_changes_with_every_question_makes_no_circle(two, monkeypatch, new_one_too):
    made, real, asked = two.made(), two.relay.apply, []
    _hand_over(two)

    def apply(name, action, body):
        if name == "Two" and action in ("get", "put"):
            asked.append(action)
            if action == "get":
                two.relay.state["Two"] = uid().replace("-", "")
            elif new_one_too:
                return 409, {"error": "new_key_required"}
        return real(name, action, body)

    monkeypatch.setattr(two.relay, "apply", apply)
    two.relay.advance(1000)
    state = two.tick("Two")
    # The last question is whether avibe.bot has the new pair, before the owner is written down with it.
    assert asked == ["get", "put"] * 2 + ([] if new_one_too else ["get"]) and two.made() == made + 1
    assert state == (State.OWNER if new_one_too else State.READY)
    asked.clear()
    two.relay.advance(1000)
    two.tick("Two", restart=True)
    assert asked == ["get", "put"] and two.made() == made + 1


def _stop_before_the_new_pair_goes_out(two, monkeypatch):
    """As when the process dies just after the candidate was saved."""
    real = identity.create_candidate

    def cut(*args, **kwargs):
        real(*args, **kwargs)
        raise RuntimeError("cut")

    with monkeypatch.context() as patch:
        patch.setattr(identity, "create_candidate", cut)
        two.relay.advance(1000)
        two.tick("Two")
    two.use("Two")
    assert identity.read_snapshot().candidate


def test_a_pair_made_for_somebody_else_is_not_taken_for_this_handover(two, monkeypatch):
    made = two.made()
    _hand_over(two)
    _stop_before_the_new_pair_goes_out(two, monkeypatch)
    # Back to the first owner before it went out: his letters wait on, and nothing is replaced.
    two.owner = "first"
    _pair_again(two)
    waiting = two.use("Two").send("ses_bob", Address("alice", "one"), "subject", "of the first owner")
    _until(two, State.OWNER)
    assert two.made() == made + 1 and "Two" not in two.relay.registered
    two.use("Two")
    assert identity.read_snapshot().current.key_id == two.first.key_id
    with two.use("Two").engine.connect() as conn:
        assert conn.scalar(select(O.c.reason).filter_by(letter_id=waiting.letter_id)) != "pairing_reset"
    # And on to a third: the pair that nobody has had yet serves him, no other is made.
    two.owner = "third"
    _pair_again(two)
    _until(two)
    assert two.made() == made + 1 and two.relay.live("Two") and _fact(two)["key_id"] == two.relay.keys["Two"].key_id


def _notices(two):
    with two.use("Two").engine.connect() as conn:
        return [json.loads(raw)["text"] for raw in conn.scalars(select(W.c.payload_json).filter_by(kind="key_notice"))]


@pytest.mark.parametrize("third", [False, True])
def test_a_refusal_of_the_old_pair_is_none_of_the_new_one(two, monkeypatch, third):
    """The new pair fails to go out for a while, at the very state at which the old one was refused."""
    made, real, down = two.made(), two.relay.apply, [True]
    _hand_over(two)
    _stop_before_the_new_pair_goes_out(two, monkeypatch)
    if third:
        two.owner = "third"
        _pair_again(two)

    def apply(name, action, body):
        if name == "Two" and action == "put" and down and body["seal_key"] != two.first.seal_key:
            return 503, {"error": "unavailable"}
        return real(name, action, body)

    monkeypatch.setattr(two.relay, "apply", apply)
    for _ in range(3):
        two.relay.advance(1000)
        two.tick("Two", restart=True)
    down.clear()
    _until(two)
    assert two.made() == made + 1 and two.relay.live("Two") and _notices(two) == ["mail.notice.newPair"]


def test_a_held_letter_stops_a_new_pair_that_is_made_already_only_for_its_days(two, monkeypatch):
    made, held = two.made(), [1]
    _hand_over(two)
    _stop_before_the_new_pair_goes_out(two, monkeypatch)
    monkeypatch.setattr("core.mail_peer.PeerMailStore.has_held", lambda self, key_id: bool(held))
    puts = two.relay.calls["put"]
    _until(two, State.OWNER)
    assert two.relay.calls["put"] == puts  # Nor is the old one offered again.
    held.clear()
    _until(two)
    assert two.made() == made + 1


def test_a_pair_that_avibe_bot_names_and_refuses_is_not_sent_again_and_again(two, monkeypatch):
    _hand_over(two)
    _stop_before_the_new_pair_goes_out(two, monkeypatch)
    two.use("Two")
    new, real, state = identity.read_snapshot().candidate, two.relay.apply, uid().replace("-", "")

    def apply(name, action, body):
        if name == "Two" and action == "get":
            return 200, dict(key_id=new.key_id, on=False, state=state)
        return (409, {"error": "new_key_required"}) if name == "Two" and action == "put" else real(name, action, body)

    monkeypatch.setattr(two.relay, "apply", apply)
    puts = two.relay.calls["put"]
    _until(two, State.OWNER)
    assert two.relay.calls["put"] == puts + 1


def test_a_candidate_that_no_handover_made_is_left_alone(two):
    made = two.made()
    two.use("Two")
    identity.create_candidate()
    _until(two)
    assert two.relay.keys["Two"] == two.first and two.made() == made + 1  # Registered as ever, with the pair it has.
    _hand_over(two)
    _until(two, State.OWNER)
    two.use("Two")
    assert identity.read_snapshot().current.key_id == two.first.key_id and "Two" not in two.relay.registered


def test_the_owner_is_written_down_only_while_avibe_bot_has_this_very_pair(two):
    """A computer that was paired before a transfer still hears the name of the new owner."""
    with two.use("Two").engine.begin() as conn:
        conn.execute(W.delete().filter_by(kind=mail_handover.KIND))
    made = two.made()
    _hand_over(two, paired=False)
    two.elapsed += 5
    two.relay.advance(5)
    two.tick("Two")
    assert _fact(two).get("owner") is None
    _pair_again(two)
    _until(two, State.OWNER)  # Without the fact it stands still. With a false one it would too, and for good.
    assert _fact(two) == {} and two.made() == made


def test_a_clock_that_was_set_back_does_not_put_the_question_off(two):
    with two.use("Two").engine.begin() as conn:
        conn.execute(W.delete().filter_by(kind=mail_handover.KIND))
    two.services["Two"].owner_at = two.relay.now.timestamp() + 9 * 3600
    _until(two)
    assert _fact(two)["key_id"] == two.first.key_id


def test_a_held_letter_is_not_thrown_away_and_after_its_days_the_new_pair_comes(two, monkeypatch):
    made, held = two.made(), []
    monkeypatch.setattr("core.mail_peer.PeerMailStore.has_held", lambda self, key_id: bool(held))
    held.append(1)
    _hand_over(two)
    _stands_still(two, made)
    held.clear()
    _until(two)
    assert two.made() == made + 1


def test_letters_that_were_off_when_it_was_handed_over(two):
    with two.use("Two").engine.begin() as conn:
        generation = conn.scalar(select(models.mail_names.c.generation).filter_by(closed_at=None))
        conn.execute(models.mail_names.update().values(closed_at="now"))
    _until(two, State.OFF)
    made = two.made()
    _hand_over(two)
    _until(two, State.OFF)
    with two.use("Two").engine.begin() as conn:
        conn.execute(models.mail_names.update().filter_by(generation=generation).values(closed_at=None))
        assert conn.scalar(select(func.count()).select_from(W).filter_by(kind=mail_handover.KIND)) == 1
    _until(two)
    assert two.made() == made + 1 and two.relay.keys["Two"].key_id != two.first.key_id


def test_a_registration_does_not_wait_for_the_owners_name(homes, monkeypatch):  # noqa: F811
    asked = []

    def live_owner(config):
        asked.append(1)
        raise owner_unavailable("cloud_unavailable")

    monkeypatch.setattr("core.handlers.mobile_health.live_owner", live_owner)
    homes.start()
    assert homes.relay.live("One") and homes.relay.live("Two") and asked
    asked.clear()
    homes.tick("One")
    assert not asked  # Not with every round.
    homes.relay.advance(1000)
    homes.tick("One")
    assert asked


def _open(homes, bot="bob", action="open"):
    """As the page does it. While he waits, the service works."""
    engine = homes.use("Two").engine

    def works(_):
        homes.relay.advance(130)
        homes.tick("Two")

    homes.patch.setattr(mailboxes, "sleep", works)
    return request_mailbox(lambda: engine, instance_owner_context(), action, {"bot": bot})


def _new_computer(homes, *, keep=False):
    """The key stayed on the old one. ``keep``: a copy of everything but the key, mailboxes still open."""
    _pair_again(homes)
    identity.mail_key_path().unlink()
    if not keep:
        homes.switch_off("Two")
        with homes.services["Two"].engine.begin() as conn:
            conn.execute(W.delete())


def _stays(homes, made):
    _until(homes, State.OWNER)
    homes.use("Two")
    assert homes.made() == made and homes.relay.keys["Two"].key_id == homes.first.key_id and identity.read_snapshot().candidate is None


def test_on_a_new_computer_his_opening_makes_the_new_pair_once(two):
    made = two.made()
    _new_computer(two)
    assert _open(two)[1] == 200
    _until(two)
    new = two.relay.keys["Two"]
    assert two.made() == made + 1 and new.key_id != two.first.key_id and identity.read_snapshot().current.key_id == new.key_id
    assert _notices(two).count("mail.notice.startedAnew") == 1 and "mail.notice.newPair" not in _notices(two)
    # It is lost again under the same pairing: he has not spoken since.
    identity.mail_key_path().unlink()
    two.first, made = new, two.made()
    _stays(two, made)
    _open(two, action="close")
    assert _open(two)[1] == 200
    _until(two)
    assert two.made() == made + 1


def test_a_word_that_was_said_while_all_was_well_is_spent_at_once(two):
    """Else a copy of this home, a year later and without the key, makes a pair by itself and ends the one that runs."""
    engine = two.use("Two").engine
    with engine.begin() as conn:
        conn.execute(models.mail_names.update().filter_by(bot="carol").values(closed_at="now"))
    assert _open(two, "carol")[1] == 200
    two.relay.advance(130)
    two.tick("Two")
    with engine.connect() as conn:
        assert not conn.execute(select(W).filter_by(kind=mail_handover.KIND, slot="by_hand")).first()
    made = two.made()
    identity.mail_key_path().unlink()
    _stays(two, made)
    assert "mail.notice.startedAnew" not in _notices(two)


def test_what_cannot_be_written_down_is_not_opened(two, monkeypatch):
    from types import SimpleNamespace

    _open(two, action="close")
    with monkeypatch.context() as patch:
        patch.setattr("vibe.system_secrets.resolve_remote_access", lambda config: (config.remote_access.vibe_cloud, SimpleNamespace(error="locked")))
        assert _open(two) == ({"error": "later"}, 503)
    with two.use("Two").engine.connect() as conn:
        assert mail_names.writer(conn, "bob") is None
    assert _open(two)[1] == 200


@pytest.mark.parametrize("case", ["a copy, he opened nothing", "opened under the pairing before", "not to be read", "opened by nobody", "of another pairing"])
def test_without_his_word_it_stands_still(two, case):
    if case == "opened under the pairing before":
        _open(two, action="close")
        assert _open(two)[1] == 200
        with two.services["Two"].engine.connect() as conn:
            assert conn.execute(select(W).filter_by(kind=mail_handover.KIND, slot="by_hand")).first()
    made = two.made()
    if case == "not to be read":
        _new_computer(two)
        identity.mail_key_path().write_bytes(b"{ half a key")
        assert _open(two)[1] == 200
        _until(two, State.CUSTODY)
        assert two.made() == made and two.relay.keys["Two"].key_id == two.first.key_id and identity.mail_key_path().read_bytes() == b"{ half a key"
        return
    _new_computer(two, keep=True)
    if case == "of another pairing":
        assert _open(two, "bob", "close")[1] == 200 and _open(two)[1] == 200
        _pair_again(two)
    if case == "opened by nobody":  # In the same place, but not by his act: the program's own path.
        two.switch_off("Two")
        with two.services["Two"].engine.begin() as conn:
            mail_names.edit(conn, "open", {"bot": "bob"})
    _stays(two, made)


@pytest.mark.parametrize("cut", ["before the pair", "before it goes out", "after it went out", "before it is told"])
def test_a_cut_after_his_word_ends_with_one_new_pair(two, monkeypatch, cut):
    made = two.made()
    _new_computer(two)
    _open(two)

    class Cut(BaseException):
        pass

    def cutting(*args, **kwargs):
        raise Cut

    with monkeypatch.context() as patch:
        if cut == "before the pair":
            patch.setattr(identity, "create_candidate", cutting)
        elif cut == "before it goes out":
            patch.setattr(identity, "attest_snapshot", cutting)
        elif cut == "after it went out":
            patch.setattr(mail_handover, "spent", cutting)
        else:
            patch.setattr(identity, "install_candidate", cutting)
        two.relay.advance(1000)
        with pytest.raises(Cut):
            two.tick("Two", restart=True)
    two.relay.advance(1000)
    two.tick("Two", restart=True)
    _until(two)
    assert two.made() == made + 1 and identity.read_snapshot().current.key_id == two.relay.keys["Two"].key_id != two.first.key_id
    assert _notices(two).count("mail.notice.startedAnew") == 1


def test_a_pair_left_over_from_another_time_does_not_spoil_his_word(two):
    """It was made here and never taken, and avibe.bot refuses it for good."""
    _new_computer(two, keep=True)
    two.use("Two")
    left = identity.create_candidate().candidate
    _until(two, State.OWNER)  # Without his word nothing happens to it.
    assert identity.read_snapshot().candidate.key_id == left.key_id
    two.relay.retired.setdefault("Two", set()).update((left.seal_key, left.sign_key))
    assert _open(two, action="close")[1] == _open(two)[1] == 200
    _until(two)
    assert identity.read_snapshot().current.key_id == two.relay.keys["Two"].key_id not in (left.key_id, two.first.key_id)


def test_a_pair_that_was_refused_for_good_before_anybody_had_one_does_not_spoil_it_either(two):
    """The first registration went out, its answer was lost, the Avibe was handed over: avibe.bot names no key and refuses that pair."""
    _new_computer(two, keep=True)
    two.use("Two")
    left = identity.create_candidate().candidate
    two.relay.retired.setdefault("Two", set()).update((left.seal_key, left.sign_key))
    two.relay.keys.pop("Two"), two.relay.registered.pop("Two", None)
    _until(two, State.OWNER)
    assert _open(two, action="close")[1] == _open(two)[1] == 200
    _until(two)
    assert identity.read_snapshot().current.key_id == two.relay.keys["Two"].key_id != left.key_id
    assert "mail.notice.startedAnew" not in _notices(two)  # Nobody had one before.


@pytest.mark.parametrize("first", ["none", "another"])
def test_one_word_makes_one_pair_whatever_avibe_bot_names_next(two, monkeypatch, first):
    made = two.made()
    _new_computer(two)
    assert _open(two)[1] == 200
    held, real = two.relay.keys["Two"], Relay.get
    names = {"none": [None, held.key_id, None, "x" * 43, held.key_id], "another": [held.key_id, None, "y" * 43, held.key_id, None]}[first]

    def get(self):
        record = real(self)
        return replace(record, key_id=names.pop(0), on=False) if names and self.instance_id == "Two" else record

    with monkeypatch.context() as patch:
        patch.setattr(Relay, "get", get)
        patch.setattr(Relay, "put", lambda *args: (_ for _ in ()).throw(RelayError(Failure.UNAVAILABLE)))
        while names:
            two.relay.advance(1000)
            two.tick("Two", restart=True)
    _until(two)
    assert two.made() == made + 1 and identity.read_snapshot().current.key_id == two.relay.keys["Two"].key_id


def test_who_puts_the_old_key_back_is_told_nothing(two, monkeypatch):
    two.use("Two")
    file = identity.mail_key_path()
    kept = file.read_bytes()
    with monkeypatch.context() as patch:
        file.unlink()
        assert _open(two, action="close")[1] == _open(two)[1] == 200

        class Cut(BaseException):
            pass

        def cutting(*args, **kwargs):
            raise Cut

        patch.setattr(identity, "create_candidate", cutting)
        two.relay.advance(1000)
        with pytest.raises(Cut):
            two.tick("Two", restart=True)
    file.write_bytes(kept)
    file.chmod(0o600)
    _until(two)
    assert identity.read_snapshot().current.key_id == two.first.key_id and "mail.notice.startedAnew" not in _notices(two)


def test_opening_another_one_in_the_middle_does_not_silence_what_was_replaced(two, monkeypatch):
    _new_computer(two)
    engine = two.use("Two").engine
    assert _open(two)[1] == 200

    class Cut(BaseException):
        pass

    def cutting(*args):
        raise Cut

    with monkeypatch.context() as patch:
        patch.setattr(mail_handover, "spent", cutting)  # avibe.bot has the new pair, and we stop.
        two.relay.advance(1000)
        with pytest.raises(Cut):
            two.tick("Two", restart=True)
    assert _open(two, "carol")[1] == 200
    _until(two)
    assert _notices(two).count("mail.notice.startedAnew") == 1
    with engine.connect() as conn:
        assert not conn.execute(select(W).filter_by(kind=mail_handover.KIND, slot="by_hand")).first()


def test_what_was_begun_under_another_pairing_is_not_told(two, monkeypatch):
    """His word was on its way, he paired again, and there avibe.bot has no pair at all: nothing was replaced."""
    _new_computer(two)
    assert _open(two)[1] == 200

    class Cut(BaseException):
        pass

    def cutting(*args, **kwargs):
        raise Cut

    with monkeypatch.context() as patch:
        patch.setattr(identity, "create_candidate", cutting)
        two.relay.advance(1000)
        with pytest.raises(Cut):
            two.tick("Two", restart=True)
    _pair_again(two)
    two.relay.keys.pop("Two"), two.relay.registered.pop("Two", None)
    _until(two)
    assert "mail.notice.startedAnew" not in _notices(two)


def test_a_first_mailbox_is_no_new_beginning(homes):  # noqa: F811
    """Nothing was there before: nobody is told of a new key, and nothing stays behind of his word."""
    homes.switch_off("Two")
    homes.tick("One")
    assert _open(homes)[1] == 200
    for _ in range(3):
        homes.relay.advance(130)
        homes.tick("Two")
    assert homes.services["Two"].state == State.READY and _notices(homes) == []
    with homes.services["Two"].engine.connect() as conn:
        assert not conn.execute(select(W).filter_by(kind=mail_handover.KIND, slot="by_hand")).first()
