"""Remote access opened on Avibe's own page, by an Avibe that redeems an ordinary key too: the key goes to the browser that comes back."""
import json
import secrets

import pytest

from config import paths
from tests.test_pairing_recovery import pairing_host as pairing_host
from tests.test_personal_claims import (_assert_bad_return, _start, callback_proof, claim_peer as claim_peer,
                                        owner_browser as owner_browser)
from tests.test_remote_login_choices import _bound, _chosen, sent as sent
from vibe import personal_claims as claims, ui_server

TOKEN = secrets.token_urlsafe(32)


@pytest.fixture(autouse=True)
def awake(monkeypatch):
    monkeypatch.setenv("AVIBE_REMOTE_LOGIN", "1")


@pytest.fixture
def page(claim_peer, owner_browser):
    return _page(owner_browser)


def _page(owner_browser):
    """The page and its browser: ``back(more)`` is the return from avibe.bot, ``ends(state)`` what the page reads then."""
    origin, environ = owner_browser

    class Page:
        client = ui_server.app.test_client()
        body = _start(client, origin, environ).get_json()
        url = "/remote/claim/callback?claim_id=" + body["claim_id"] + "&state=" + callback_proof(body)

        def back(self, more="", client=None):
            return (client or self.client).get(self.url + more, base_url=origin, environ_base=environ)

        def ends(self, state):
            flow = claims.redirect_claims._get(self.body["claim_id"])
            with flow.lock:
                assert flow.lock.wait_for(lambda: flow.view["state"] in ("bound", "error", "declined"), timeout=10)
            # Read at the source: once bound, a browser elsewhere in the network has to sign in first.
            view = claims.redirect_claims.state(self.body["claim_id"])
            assert view["state"] == state, view
            return view

    return Page()


def test_it_says_that_it_redeems_a_key_and_shows_the_token_of_the_return(claim_peer, page, sent):
    _chosen(claim_peer, shared=True)
    assert page.back("&return_token=" + TOKEN).headers["Location"] == "/settings/remote-access"

    view = page.ends("bound")
    # What the page has to say afterwards, for nobody is asked again.
    assert (view["account"]["email"], view["hostname"], view["organization"], view["shared"]) == (
        "actual@fixture.test", claim_peer.hostname, "Example Studio", True)
    start, *asked = [sent_ for _, sent_ in claim_peer.calls]
    assert start["mode"] == "page" and start["return_origin"] and start["cancel_return"] is True and "return_token" not in start
    assert len(asked) == 2 and all(one["return_token"] == TOKEN for one in asked)
    assert _bound() == "inst_A" and ["redeem_request_id" in body for body in sent.bodies] == [False]


def test_an_address_that_came_from_another_computer_is_named(claim_peer, page, sent):
    _chosen(claim_peer)
    for _, facts, _ in claim_peer.outcomes:
        facts.pop("organization")
        facts["replaces"] = {"computer": "MacBook Pro"}
    page.back("&return_token=" + TOKEN)
    view = page.ends("bound")
    assert view["replaces"] == "MacBook Pro" and "replaces_perhaps" not in view


def test_a_computer_of_the_same_name_may_be_this_one(claim_peer, page, sent):
    _chosen(claim_peer)
    for _, facts, _ in claim_peer.outcomes:
        facts["replaces"] = {"computer": claim_peer.calls[0][1]["device_name"]}
    page.back("&return_token=" + TOKEN)
    assert page.ends("bound")["replaces_perhaps"] is True


def test_the_token_of_the_return_is_written_nowhere(claim_peer, page, sent, caplog):
    """It came in an address. The browser is sent on to one without it, and Avibe keeps it in memory alone."""
    caplog.set_level("DEBUG")
    _chosen(claim_peer)
    token = "&return_token=" + TOKEN
    answers = [page.back(token + token), page.back(token)]  # A refused return and the one that counts.
    view = page.ends("bound")
    assert [answer.status_code for answer in answers] == [303, 303] and all(answer.headers["Referrer-Policy"] == "no-referrer" for answer in answers)
    logged = [record.getMessage() for record in caplog.records if not record.name.startswith("httpx")]  # That one is the browser here.
    assert logged
    said = "".join(logged) + json.dumps(view) + "".join(answer.headers["Location"] + answer.text for answer in answers)
    assert TOKEN not in said
    files = [file for file in paths.get_vibe_remote_dir().rglob("*") if file.is_file()]
    assert files and not [file for file in files if TOKEN.encode() in file.read_bytes()]


def test_opened_twice_or_gone_back_to_it_binds_once(claim_peer, page, sent):
    _chosen(claim_peer)
    token = "&return_token=" + TOKEN
    first, twice = page.back(token), page.back(token)  # A second tab, or a browser that asks again.
    view = page.ends("bound")
    asked = len(claim_peer.calls)
    late = page.back(token)  # Back in the browser, once it is bound.
    assert first.headers["Location"] == "/settings/remote-access" and twice.headers["Location"].endswith("claim_error=invalid_return")
    # Once bound, a browser elsewhere in the network meets the sign-in guard first, and never this route.
    assert "claim_error=invalid_return" in late.headers.get("Location", "") or late.status_code == 503
    assert page.ends("bound") == view and _bound() == "inst_A"
    assert len(claim_peer.calls) == asked and len(sent.bodies) == 1  # One key, redeemed once.


@pytest.mark.parametrize("reason,more", [("active_pairing_recent", {}), ("other_account", {"confirming_account_email": "else@fixture.test"})])
def test_a_refusal_says_why_here_too(claim_peer, monkeypatch, owner_browser, reason, more):
    """Wait for the other computer, or sign in to the right account: what the page tells him to do."""
    claim_peer.start_fields = {"ordinary_decision_readback": True}
    claim_peer.outcomes.append((409, {"error": "binding_unavailable", "reason": reason, **more}, None))
    page = _page(owner_browser)

    page.back("&return_token=" + TOKEN)

    view = page.ends("error")
    assert view["code"] == reason and view.get("confirming_account_email") == more.get("confirming_account_email") and not _bound()


def test_a_new_name_comes_the_same_way(claim_peer, page):
    page.back("&return_token=" + TOKEN)
    view = page.ends("bound")
    assert not {"organization", "shared", "replaces"} & set(view) and claim_peer.decisions == ["owner-id"]


@pytest.mark.parametrize("more", ["", "&return_token=", "&return_token=short", "&return_token=" + TOKEN + "A", "&callback_token=" + TOKEN,
                                  "&return_token=" + TOKEN + "&return_token=" + TOKEN])
def test_a_return_without_its_token_changes_nothing(claim_peer, page, more):
    calls = len(claim_peer.calls)
    _assert_bad_return(page.back(more))
    assert len(claim_peer.calls) == calls and not _bound()
    page.back("&return_token=" + TOKEN)  # The real one still counts.
    page.ends("bound")


def test_another_browser_cannot_bring_it_back(claim_peer, page):
    _assert_bad_return(page.back("&return_token=" + TOKEN, ui_server.app.test_client()))
    assert claims.redirect_claims._get(page.body["claim_id"]).view["state"] == "pending" and not claim_peer.decisions


def test_a_cancel_at_avibe_bot_needs_no_token(claim_peer, page):
    calls = len(claim_peer.calls)
    assert page.back("&outcome=declined").headers["Location"] == "/settings/remote-access"
    assert page.ends("declined")["code"] == "declined" and len(claim_peer.calls) == calls


@pytest.mark.parametrize("more", [{"shared": True}, {"replaces": {"computer": "MacBook Pro"}}])
def test_a_key_for_more_than_was_said_is_not_used(claim_peer, page, sent, more):
    _chosen(claim_peer)
    claim_peer.outcomes[1][1].update(more)
    page.back("&return_token=" + TOKEN)
    assert page.ends("error")["code"] == "fresh_claim_required" and not sent.bodies and not _bound()


def test_asleep_it_asks_as_ever(claim_peer, owner_browser, monkeypatch):
    monkeypatch.delenv("AVIBE_REMOTE_LOGIN")
    origin, environ = owner_browser
    client = ui_server.app.test_client()
    body = _start(client, origin, environ).get_json()
    assert claim_peer.calls[0][1]["mode"] == "redirect"
    url = "/remote/claim/callback?claim_id=" + body["claim_id"] + "&state=" + callback_proof(body)
    _assert_bad_return(client.get(url + "&return_token=" + TOKEN, base_url=origin, environ_base=environ))
    assert client.get(url, base_url=origin, environ_base=environ).headers["Location"] == "/settings/remote-access"
