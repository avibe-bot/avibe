"""AUTH-SETUP-969 in a file of its own: the paired Avibe it runs on comes with fixtures that hold for a whole file."""
from storage.models import remote_device_sessions
from tests.test_device_guard import answer, gives_up, is_in, sign_in, stands, turn, waiting
from tests.test_instance_device_registry import install as install, listing, sign_out
from tests.test_known_devices import fresh as fresh, new_browser, rows


def test_a_new_device_waits_for_the_owners_yes_and_comes_in(install, monkeypatch):  # noqa: F811
    """AUTH-SETUP-969: switch on -> a correct sign-in without a session -> refused, and out for good -> asked again,
    confirmed, signed in through the ordinary door -> signed out by the owner it has to ask again -> switch off, everybody
    signs in as before. The browsers share nothing but the server."""
    phone, laptop = new_browser(), new_browser()
    assert sign_in(monkeypatch, install, phone).headers["Location"] == "/inbox"
    turn(phone)

    def asks():
        before = len(rows(remote_device_sessions))
        assert sign_in(monkeypatch, install, laptop).headers["Location"].startswith("/new-device/wait?next=")
        assert len(rows(remote_device_sessions)) == before and not is_in(laptop)
        request, = waiting(phone)
        return request["id"]

    assert answer(phone, asks(), False).get_json() == {"state": "no"}
    assert stands(laptop)["state"] == "refused" and not is_in(laptop)
    gives_up(laptop)

    assert answer(phone, asks(), True).get_json() == {"state": "yes"}
    assert not is_in(laptop), "a yes is no session: it signs in once more"
    assert sign_in(monkeypatch, install, laptop).headers["Location"] == "/inbox" and is_in(laptop)

    here = next(row["id"] for row in listing(laptop)["mine"] if row["current"])
    assert sign_out(phone, here + "/sign-out").status_code == 200
    assert not is_in(laptop)
    asks()

    turn(phone, False)
    assert not is_in(laptop), "turning it off lets nobody in who waits"
    assert sign_in(monkeypatch, install, laptop).headers["Location"] == "/inbox" and is_in(laptop)
