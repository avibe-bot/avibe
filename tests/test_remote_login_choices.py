"""A login that chose an organisation, or an Avibe that waits: avibe.bot answers with an ordinary pairing key."""
import json
from types import SimpleNamespace

import pytest

from config import paths
from config.v2_config import V2Config
from tests.test_pairing_recovery import _response, pairing_host as pairing_host
from tests.test_personal_claims import claim_peer as claim_peer
from tests.test_remote_login_agent import halves as halves, service as service
from tests.test_remote_login_cli import terminal as terminal
from vibe import binding_admission, cli, personal_claims, remote_access, remote_login, remote_login_agent as agent

KEY = "vrp_ordinary-key-of-the-link"
STUDIO = {"organization": {"name": "Example Studio"}}


def _chosen(peer, *, shared=False):
    """What avibe.bot says of such a claim, once he has confirmed."""
    facts = {**STUDIO, **({"shared": True} if shared else {})}
    seen = {"status": "granted", "account": peer.account, "hostname": peer.hostname, **facts}
    key = {"status": "redeemed", "account": peer.account, **facts,
           "instance": {"id": "inst_A", "hostname": peer.hostname, "slug": "fixture-app", "public_url": "https://" + peer.hostname},
           "pairing": {"pairing_key": KEY, "expires_at": peer.expiry, "plain": True}}
    peer.outcomes += [(200, seen, None), (200, key, None)]


def test_an_ordinary_key_is_redeemed_where_there_are_no_settings_yet(claim_peer, sent):
    paths.get_config_path().unlink()
    _chosen(claim_peer)

    result = personal_claims.run_link(show_link=lambda _: None, confirm=lambda *_a, **_k: True)

    assert result["state"] == "bound" and _bound() == "inst_A"
    assert [body["origin_service"] for body in sent.bodies] == ["http://127.0.0.1:5123"]


def _bound():
    return V2Config.load().remote_access.vibe_cloud.instance_id


@pytest.fixture
def sent(monkeypatch):
    """The pairing requests as they leave this computer. ``lost`` ones are taken by avibe.bot and never answered."""
    requests = SimpleNamespace(bodies=[], lost=0)

    def request(url, payload, **_how):
        assert url.endswith("/api/v1/pairing/redeem")
        requests.bodies.append(payload)
        if requests.lost:
            requests.lost -= 1
            raise TimeoutError("the answer never came")
        return _response()

    monkeypatch.setattr(remote_access, "_json_request", request)
    return requests


def test_the_ordinary_key_binds_and_is_never_sent_with_a_request_id(claim_peer, sent):
    _chosen(claim_peer)

    view = personal_claims.run_link(show_link=lambda _: None, confirm=lambda *_a, **_k: True)

    assert view["state"] == "bound" and view["organization"] == "Example Studio" and _bound() == "inst_A"
    assert claim_peer.calls[0][1]["mode"] == "login"
    assert [(body["pairing_key"], "redeem_request_id" in body) for body in sent.bodies] == [(KEY, False)]
    # Named by its claim like any other, so the owner can be told of it.
    assert personal_claims.binding_from(claim_peer.id) is True and not remote_access.pending_pairing_record_exists()


def test_asleep_a_link_is_asked_for_as_ever(claim_peer, sent, monkeypatch):
    """`vibe remote rebind` asks for one too, and an avibe.bot that does not know the new word would refuse it."""
    monkeypatch.delenv("AVIBE_REMOTE_LOGIN")

    assert personal_claims.run_link(show_link=lambda _: None, confirm=lambda *_a, **_k: True)["state"] == "bound"
    assert claim_peer.calls[0][1]["mode"] == "link"


def test_the_question_says_where_it_belongs_and_who_else_can_open_it(claim_peer, terminal, sent, capsys):
    _chosen(claim_peer, shared=True)
    terminal.answers = ["n"]

    assert cli.cmd_remote_login(SimpleNamespace()) == 1

    said = capsys.readouterr().out
    assert "Organization: Example Studio" in said and "can delete\nit. They can open it only if you give access to them or to a group" in said
    assert "Other people already have access" in said and not sent.bodies and not _bound()


def test_an_agent_reads_the_organisation_in_the_result(claim_peer, halves, sent, capsys):
    _chosen(claim_peer)
    assert agent.start("actual@fixture.test") == 0 and halves.finish() == 0
    capsys.readouterr()

    assert agent.wait() == 0 and "belongs to the organization Example Studio" in capsys.readouterr().out


@pytest.mark.parametrize("place", [{"organization": "Studio"}, {"organization": {"name": "a\nb"}}, {"organization": {}},
                                   {"shared": 1}, {"shared": "true"}, {"shared": {}}])
def test_a_place_that_cannot_be_shown_is_not_accepted(claim_peer, sent, place):
    claim_peer.outcomes.append((200, {"status": "granted", "account": claim_peer.account, "hostname": claim_peer.hostname, **place}, None))

    view = personal_claims.run_link(show_link=lambda _: None, confirm=lambda *_a, **_k: pytest.fail("he was asked"))

    assert view["code"] == "invalid_claim_response" and not sent.bodies


@pytest.mark.parametrize("more", [{"shared": True}, STUDIO, {"replaces": {"computer": "MacBook Pro"}}])
def test_a_key_for_more_than_the_question_said_is_not_used(claim_peer, sent, more):
    """He said yes to an Avibe of his own that nobody else opens. What came with the key is something else."""
    _chosen(claim_peer)
    (_, seen, _), (_, key, _) = claim_peer.outcomes
    for facts in (seen, key):
        del facts["organization"]
    key.update(more)

    view = personal_claims.run_link(show_link=lambda _: None, confirm=lambda *_a, **_k: True)

    assert view["code"] == "fresh_claim_required" and not sent.bodies and not _bound()


def test_after_a_lost_answer_a_new_link_goes_on_by_itself(claim_peer, terminal, sent, capsys):
    """The old computer may be cut off by then: this one must not stand there without a way."""
    sent.lost = 1
    _chosen(claim_peer)
    terminal.answers = ["y"]
    assert cli.cmd_remote_login(SimpleNamespace()) == 1
    assert "approve once more" in capsys.readouterr().out and not _bound()
    # Nothing is kept that could be sent again, and the state is told apart from every other unfinished one.
    kept = remote_access._pending_pairing_path().read_text()
    assert KEY not in kept and "redeem_request\"" not in kept and remote_login.state() == "unanswered"

    _chosen(claim_peer)
    terminal.answers = ["y"]
    assert cli.cmd_remote_setup(SimpleNamespace()) == 0

    assert "A new link takes its place" in capsys.readouterr().out and _bound() == "inst_A"
    assert len(sent.bodies) == 2 and not remote_access.pending_pairing_record_exists()


def test_a_typed_key_whose_answer_was_lost_leaves_the_same_way_open(claim_peer, terminal, sent, capsys):
    sent.lost = 1
    assert not remote_access.pair("vrp_typed-by-hand", "https://avibe.bot")["ok"] and remote_login.state() == "unanswered"

    terminal.answers = ["y"]
    assert cli.cmd_remote_login(SimpleNamespace()) == 0 and _bound() == "inst_A"


def test_an_agent_hears_that_the_answer_was_lost_and_may_ask_again(claim_peer, halves, sent, capsys):
    sent.lost = 1
    _chosen(claim_peer)
    assert agent.start("actual@fixture.test") == 0 and halves.finish() == 1
    capsys.readouterr()

    assert agent.wait() == 1 and "confirm once more" in capsys.readouterr().err
    agent._path().unlink()  # Even when the waiting half left nothing behind.
    assert agent.wait() == 1 and "confirm once more" in capsys.readouterr().err
    _chosen(claim_peer)
    assert agent.start("actual@fixture.test") == 0 and halves.finish() == 0 and _bound() == "inst_A"


def test_no_other_unfinished_state_opens_that_way(claim_peer, terminal, sent, monkeypatch, capsys):
    # A request that can be repeated is repeated, not replaced.
    sent.lost = 1
    terminal.answers = ["y"]
    assert cli.cmd_remote_login(SimpleNamespace()) == 1 and remote_login.state() == "pairing_recovery_required"
    asked = len(claim_peer.calls)
    assert cli.cmd_remote_login(SimpleNamespace()) == 1 and len(claim_peer.calls) == asked


def test_a_bound_computer_is_not_replaced_after_a_lost_key(claim_peer, terminal, sent):
    assert remote_access.pair("vrp_first", "https://avibe.bot")["ok"]
    sent.lost = 1
    assert not remote_access.pair("vrp_second", "https://avibe.bot")["ok"]

    assert remote_login.state() == "pairing_recovery_required" and not personal_claims.login_may_replace()
    assert cli.cmd_remote_login(SimpleNamespace()) == 1 and _bound() == "inst_A" and not claim_peer.calls


def test_the_record_of_an_ordinary_key_holds_no_request(claim_peer, sent):
    sent.lost = 1
    _chosen(claim_peer)
    personal_claims.run_link(show_link=lambda _: None, confirm=lambda *_a, **_k: True)
    path = remote_access._pending_pairing_path()
    record = json.loads(path.read_text())
    assert record["personal_claim"]["plain"] is True and remote_access._read_pending_pairing_record()[1] is None

    # Either half alone is damage, not a third kind.
    path.write_text(json.dumps({**record, "personal_claim": {**record["personal_claim"], "plain": False}}))
    assert remote_access._read_pending_pairing_record()[1] == "missing personal claim redemption"
    with pytest.raises(personal_claims.ClaimError, match="fresh_claim_required"):
        path.write_text(json.dumps(record))
        personal_claims.recover_pairing(record["personal_claim"]["claim_id"])
    assert not binding_admission.reset_in_progress() and len(sent.bodies) == 1
