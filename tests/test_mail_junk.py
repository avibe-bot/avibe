"""The second look at strangers' mail: one word of a model, which can lower a letter and nothing else."""
import asyncio
import json
from types import SimpleNamespace

import pytest

from core import mail_junk
from core.mail_junk import JunkJudge, verdict
from core.runtime_work import RuntimeWorkLane, RuntimeWorkSupervisor
from storage import models
from tests.test_mail_exchange import homes  # noqa: F401
from tests.test_mail_outside import _contact, _last, post  # noqa: F401
from tests.test_mail_people import _plans, _two
from tests.test_mail_strangers import _rows, _send, _pull, _wakes, shell  # noqa: F401


@pytest.fixture
def judge(homes, monkeypatch):  # noqa: F811
    engine = homes.services["Two"].engine
    with engine.begin() as conn:
        conn.execute(models.agents.update().values(model="a-model"))
    judge = JunkJudge(SimpleNamespace(session_turns=SimpleNamespace(_sqlite_engine=lambda: engine)))
    judge.asked, judge.says = [], "ordinary"

    async def ask(controller, *, model, purpose, system, prompt, budget_seconds):
        judge.asked.append(json.loads(prompt))
        return judge.says() if callable(judge.says) else judge.says

    monkeypatch.setattr(mail_junk, "ask", ask)

    def run():
        while items := judge.scan(limit=8, occupied=frozenset(), cursor=None)[0]:
            asyncio.run(judge.process(items[0]))

    judge.run = run
    return judge


def test_a_scam_goes_to_junk_and_comes_back_by_one_tap(homes, shell, post, judge):  # noqa: F811
    post(subject="Your account closes today")
    judge.says = "scam"
    judge.run()
    assert (_last(homes).quiet, _last(homes).stranger) == ("scam", "outside")
    assert judge.asked == [dict(sender="li@acme.example", calls_itself="Lee", domain_proven=True, subject="Your account closes today",
                                text=_last(homes).body, files=[])]
    sender, = _two(homes, "quiet")["senders"]
    assert sender["reason"] == "scam" and shell("Two", "inbox")[1] == "Nothing unread.\n"
    number = shell("Two", "inbox", "--all")[1].split()[0]
    assert "It lies in Junk and came without a notice: a model took it for a scam, and can be wrong." in shell("Two", "inbox", "read", number)[1]
    _two(homes, "hand_over", id=sender["newest"])
    assert (_last(homes).quiet, _last(homes).stranger) == (None, None) and _wakes(homes, "Two") == ["bob"]
    judge.run()
    assert len(judge.asked) == 1


@pytest.mark.parametrize("says", ["ordinary", None, "", "scam, because it asks for money", "I think: advertising", "SPAM"])
def test_any_other_word_leaves_it_where_it_is_and_is_asked_once(homes, post, judge, says):  # noqa: F811
    post()
    judge.says = says
    judge.run()
    judge.run()
    assert _last(homes).quiet is None and len(judge.asked) == 1


def test_only_strangers_unread_and_new_are_judged(homes, shell, post, judge):  # noqa: F811
    judge.says = "advertising"
    _contact(homes, "li@acme.example")
    post()                      # Somebody he knows.
    post(proof="failed")        # Somebody posing as him: that is said, not hidden.
    post(name="hr")             # To nobody.
    _send(homes)                # From another Avibe.
    _pull(homes)
    judge.run()
    assert judge.asked == []
    post(**{"from": "x@other.example"})
    assert shell("Two", "inbox", "read", "x@other.example")[0] == 0
    judge.run()
    assert judge.asked == []
    post(**{"from": "x@other.example"})
    homes.relay.advance(7 * 3600)
    judge.run()
    assert judge.asked == []


def test_what_is_read_meanwhile_stays(homes, shell, post, judge):  # noqa: F811
    post()

    def reads():
        shell("Two", "inbox", "read")
        return "scam"

    judge.says = reads
    judge.run()
    assert _last(homes).quiet is None and _last(homes).read_at


def test_one_stranger_never_takes_the_others_share(homes, post, judge):  # noqa: F811
    for n in range(7):
        post()
    judge.run()
    assert len(judge.asked) == 5
    for n in range(40):
        post(**{"from": f"a{n}@acme.example"})
    judge.run()
    assert len(judge.asked) == 40
    for n in range(45):
        post(proof="failed", **{"from": f"li@d{n}.example"})
    judge.run()
    assert len(judge.asked) == 80
    post(**{"from": "x@other.example"})
    judge.run()
    assert len(judge.asked) == 81 and judge.asked[-1]["sender"] == "x@other.example"


@pytest.mark.asyncio
async def test_the_service_judges_one_after_the_other_without_being_called_again(homes, post, judge):  # noqa: F811
    for n in range(4):
        await asyncio.to_thread(post, **{"from": f"x@d{n}.example"})
    supervisor = RuntimeWorkSupervisor(reconcile_interval=3600)
    supervisor.register(RuntimeWorkLane.MAIL_JUNK, judge)
    try:
        await supervisor.activate()
        for _ in range(100):
            if len(judge.asked) == 4:
                break
            await asyncio.sleep(0.05)
    finally:
        await supervisor.stop()
    assert len(judge.asked) == 4


def test_the_lane_reads_no_history(homes, post, judge):  # noqa: F811
    post()

    def look():
        judge.scan(limit=8, occupied=frozenset(), cursor=None)
        assert judge._next()[1] == "a-model"

    plans = _plans(homes, look)
    reads = [plan for plan in plans if "mail_" in plan]
    assert len(reads) == 4 and "SCAN" not in str(reads) and "TEMP B-TREE" not in str(plans), plans
    assert all("kind=?" in plan or "mail_letters USING" in plan and "(id=?)" in plan for plan in reads), plans


def test_a_lost_answer_is_not_asked_for_again(homes, post, judge):  # noqa: F811
    post()

    def dies():
        raise asyncio.CancelledError

    judge.says = dies
    with pytest.raises(asyncio.CancelledError):
        judge.run()
    judge.says = "scam"
    judge.run()
    assert len(judge.asked) == 1 and _last(homes).quiet is None


def test_nothing_is_left_on_the_list_of_what_he_dealt_with(homes, shell, post, judge):  # noqa: F811
    from core import mail_quiet

    for n in range(4):
        post(**{"from": f"a{n}@acme.example"})
    rows = _rows(homes, "Two")
    shell("Two", "inbox", "read", "a0@acme.example")
    _two(homes, "block", id=rows[1].id)
    _two(homes, "add", address="a2@acme.example")
    with homes.services["Two"].engine.begin() as conn:
        mail_quiet._delete(conn, [rows[3].id])
    judge.run()
    assert judge.asked == [] and judge.scan(limit=8, occupied=frozenset(), cursor=None) == ([], False)


def test_a_partner_without_a_model_costs_nothing(homes, post, judge):  # noqa: F811
    post()
    with homes.services["Two"].engine.begin() as conn:
        conn.execute(models.agents.update().values(model=None))
    judge.run()
    assert judge.asked == []
    with homes.services["Two"].engine.connect() as conn:
        assert not conn.exec_driver_sql("SELECT count(*) FROM mail_open_limits WHERE kind='junk'").scalar()


def test_a_flood_is_not_judged_to_its_end(homes, post, judge, monkeypatch):  # noqa: F811
    monkeypatch.setattr(mail_junk, "PER_DAY", 2)
    for _ in range(4):
        post()
    judge.run()
    assert len(judge.asked) == 2 and [r.quiet for r in _rows(homes, "Two")] == [None] * 4
    homes.relay.advance(86_401)
    post()
    judge.run()
    assert len(judge.asked) == 3


@pytest.mark.parametrize("answer,word", [("scam", "scam"), (" Scam.\n", "scam"), ("**advertising**", "advertising"), ("`ordinary`", "ordinary"),
                                         ("scam scam", None), (None, None)])
def test_one_word_and_nothing_else(answer, word):
    assert verdict(answer) == word
