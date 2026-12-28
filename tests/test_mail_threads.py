"""Ordinary mails of one matter stand together, and nobody gets into somebody else's."""
from types import SimpleNamespace

import pytest

from core import mail_outside, mail_quiet
from core.mail_threads import matter
from storage import models
from tests.test_mail_exchange import homes as homes
from tests.test_mail_outside import LETTERS, _change, _contact, _last, post as post
from tests.test_mail_sending import LI, SCOPE, out as out
from tests.test_mail_strangers import _rows, shell as shell

WU = "wu@other.example"


@pytest.fixture
def come(homes, post):  # noqa: F811
    """One mail from outside: which thread it is in."""
    def one(n, *refs, sender=LI, subject="The offer", proof="domain", named=True, reply_to=None, **head):
        post(message_id=f"<{n}@m.example>", subject=subject, proof=proof, **{"from": sender}, **(dict(refs=list(refs), reply_to=reply_to) if named else {}), **head)
        homes.relay.advance(60)
        return _last(homes).thread_id
    return one


def test_an_answer_stands_with_what_it_answers(homes, come):  # noqa: F811
    first = come(1)
    assert come(2, "<1@m.example>", subject="Something else now") == first and come(3, "<1@m.example>", "<2@m.example>") == first
    assert come(4) == first  # It names nothing, and is about the same.
    assert come(5, "<nobody@knows.example>") != first  # It names something that is not here.
    row = _last(homes)
    assert row.thread_id == row.message_id and row.in_reply_to is None


def test_an_avibe_bot_that_names_nothing_is_no_loss(come):
    first = come(1, named=False)
    assert come(2, named=False, subject="Re: Re: the  Offer") == first and come(3, named=False, subject="回复：the offer") == first and come(4, named=False, subject="Another") != first


def test_the_same_subject_after_a_month_is_another_matter(homes, come):  # noqa: F811
    _contact(homes, LI)  # A stranger's letters are gone by then.
    first = come(1)
    homes.relay.advance(31 * 86400)
    assert come(2) != first and come(3, "<1@m.example>") == first  # What names the old one belongs there all the same.


@pytest.mark.parametrize("subject, same", [("Re: a", "a"), ("RE[2]: a", "a"), ("回复: a", "a"), ("答复：Re: a", "a"), ("Fwd: a", "fwd: a"), ("Research: a", "research: a"), ("Re:", ""), ("", "")])
def test_what_a_subject_is_about(subject, same):
    assert matter(subject) == same


def test_without_a_subject_nothing_is_the_same(come):
    assert come(1, subject="") != come(2, subject="") != come(3, subject="Re:")


@pytest.mark.parametrize("proof", ["failed", "none", "no_rule"])
def test_nobody_less_proven_gets_among_his_letters(homes, come, proof):  # noqa: F811
    _contact(homes, LI)
    first = come(1)
    assert come(2, "<1@m.example>", proof=proof) != first and come(3, proof=proof) != first


def test_a_domain_without_a_rule_has_threads_of_its_own(come):
    first = come(1, proof="no_rule")
    assert come(2, "<1@m.example>", proof="no_rule") == first and come(3, "<1@m.example>", proof="failed") != first
    assert come(4, "<1@m.example>") == first  # Better proven than what stands there does no harm.
    assert come(5, "<1@m.example>", proof="no_rule") != first  # And from then on the thread is that much worth.


def test_somebody_else_only_if_he_stands_in_contacts(homes, come):  # noqa: F811
    first = come(1)
    assert come(2, "<1@m.example>", sender=WU) != first
    _contact(homes, WU)
    assert come(3, sender=WU) != first  # By the subject alone never into another one's.
    assert come(4, "<1@m.example>", sender=WU) == first and come(5, "<4@m.example>") == first


def test_junk_and_blocked_stand_alone(homes, come):  # noqa: F811
    first = come(1)
    assert come(2, "<1@m.example>", spam="fail") != first and come(3, "<2@m.example>") != first


def test_the_answer_to_ours_is_found_by_our_number(out, come):
    out.send()
    ours, = _rows(out.homes, "Two", "outgoing")
    assert come(1, ours.peer_message_id, subject="Whatever") == ours.thread_id and _last(out.homes).in_reply_to == ours.message_id
    assert "answered" in out.box("--all")
    assert come(2, ours.peer_message_id, sender=WU) != ours.thread_id  # Our number is no key for somebody else.


def _goes(homes):  # noqa: F811
    """Which letters are deleted by themselves one day. Whatever stays must still be found: the boxes look by the same row."""
    c = models.mail_friend_work.c
    with homes.use("Two").engine.connect() as conn:
        rows = conn.execute(models.mail_friend_work.select().with_only_columns(c.slot, c.due_at).filter_by(kind="quiet")).all()
        shown = set(conn.scalars(mail_quiet._current(SCOPE, models.mail_letters.c.id, box=mail_quiet._STRANGERS | mail_quiet._JUNK)))
    assert {row.slot for row in rows} == shown
    return {row.slot for row in rows if row.due_at != mail_quiet.FOR_GOOD}


def test_where_our_partner_has_written_nothing_is_deleted_by_itself(out, come):
    _contact(out.homes, WU)
    before = come(1, sender=LI + ".cn")
    out.send()
    ours, = _rows(out.homes, "Two", "outgoing")
    with out.homes.use("Two").engine.begin() as conn:
        conn.execute(models.mail_friend_work.delete().filter_by(kind="outside", slot=LI))
    assert come(2, ours.peer_message_id) == ours.thread_id and _last(out.homes).stranger == "outside"
    answer = _last(out.homes).id
    come(3, "<2@m.example>", spam="fail")
    assert answer not in _goes(out.homes) and {row.id for row in _rows(out.homes, "Two")} - {answer} == _goes(out.homes) and before


def test_what_a_stranger_wrote_before_we_answered_stays_from_then_on(out, come):
    come(1, sender=WU)
    first = _last(out.homes).id
    assert first in _goes(out.homes)
    _contact(out.homes, WU)
    out.shell("Two", "inbox", "read")
    with out.homes.use("Two").engine.connect() as conn:
        number = conn.scalar(models.mail_numbers.select().with_only_columns(models.mail_numbers.c.number).filter_by(row_id=first))
    code, said = out.send(to=f"{WU}/{number}", subject=None, go=False)  # Also while it still waits.
    assert code == 0 and first not in _goes(out.homes), said


def test_our_answer_names_what_they_named(out, come):
    come(1, "<begun@m.example>", "<then@m.example>")
    out.shell("Two", "inbox", "read")
    with out.homes.use("Two").engine.connect() as conn:
        number = conn.scalar(models.mail_numbers.select().with_only_columns(models.mail_numbers.c.number).filter_by(row_id=_last(out.homes).id))
    assert out.send(to=f"{LI}/{number}", subject=None)[0] == 0
    call = out.relay.amazon[0]
    assert (call["in_reply_to"], call["references"]) == ("<1@m.example>", ["<begun@m.example>", "<then@m.example>", "<1@m.example>"])
    ours, = _rows(out.homes, "Two", "outgoing")
    out.relay.advance(60)
    assert come(2, "<1@m.example>", ours.peer_message_id) == ours.thread_id == _rows(out.homes, "Two")[0].thread_id
    out.shell("Two", "inbox", "read")
    with out.homes.use("Two").engine.connect() as conn:
        number = conn.scalar(models.mail_numbers.select().with_only_columns(models.mail_numbers.c.number).filter_by(row_id=_last(out.homes).id))
    out.send(to=f"{LI}/{number}", subject=None)
    said = out.relay.amazon[1]["references"]
    assert said[-1] == "<2@m.example>" and ours.peer_message_id in said and len(said) == len(set(said))


def test_another_partner_has_threads_of_his_own(homes, come):  # noqa: F811
    first = come(1)
    with homes.use("Two").engine.begin() as conn:
        conn.execute(models.mail_letters.update().values(to_bot="carol"))
    assert come(2, "<1@m.example>") != first and come(3) != first


@pytest.mark.parametrize("change", [dict(refs="<a@b.example>"), dict(refs=["<a@b.example>"] * 21), dict(refs=[5]), dict(reply_to=5)])
def test_a_field_that_breaks_the_format_drops_the_letter(change):
    with pytest.raises(ValueError):
        mail_outside.parse_outside(_change(LETTERS["plain"], **dict(refs=[], reply_to=None) | change))
    with pytest.raises(ValueError):
        mail_outside.parse_outside(_change(LETTERS["plain"], refs=[]))  # Both, or none.


def test_a_hint_that_is_none_costs_the_hint_and_not_the_letter():
    letter = mail_outside.parse_outside(_change(LETTERS["plain"], refs=["no", "<a@b.example>", f"<{'n' * 128}@{'m' * 125}>"], reply_to="a@two.avibe.email"))
    assert (letter.refs, letter.reply_to) == (("<a@b.example>",), None)


def test_where_he_would_like_the_answer_is_kept_and_not_followed(out, come):
    import json

    come(1, reply_to="boss@evil.example")
    assert json.loads(_last(out.homes).outside)["reply_to"] == "boss@evil.example"


def test_a_long_history_costs_little(homes, come):  # noqa: F811
    from core import mail_threads
    from tests.test_mail_people import _plans

    come(1)
    scope = dict(backend_origin="https://backend.test", local_instance_id="Two")

    def look():
        with homes.use("Two").engine.connect() as conn:
            for refs in (("<1@m.example>",), ()):
                letter = SimpleNamespace(refs=refs, subject="The offer", proof="domain")
                assert mail_threads.find(conn, scope, letter, LI, "bob", False, homes.relay.now)

    plans = _plans(homes, look)
    assert any("ix_mail_letters_wire" in plan for plan in plans) and not [plan for plan in plans if plan.startswith("SCAN")], plans
