"""AUTH-SETUP-973 in a file of its own: the paired Avibe it runs on comes with fixtures that hold for a whole file."""
from storage import device_passkeys as passkeys
from tests.helpers.passkey import Passkey, raw
from tests.test_device_guard import his as his, is_in, knock, sign_in, stands
from tests.test_device_passkeys import NAME, account as account, handed, here as here, post, read, short_name as short_name, touch_here
from tests.test_instance_device_registry import ORIGIN, install as install, listing
from tests.test_known_devices import fresh as fresh, new_browser


def test_his_passkey_lets_a_new_device_in_and_nobody_borrows_it(install, monkeypatch, his, here, account):  # noqa: F811
    """AUTH-SETUP-973: the passkey of his avibe.bot account, touched once at this computer -> a new device shows this way, and what he touches there
    lets it in through the ordinary door -> a stranger's request, touched by him in his own browser: that request ends, and
    he reads whose it was -> taken away at avibe.bot: nobody is offered this way. The browsers share nothing but the server."""
    key, laptop = Passkey(), knock(install, monkeypatch)
    assert "passkey" not in stands(laptop)
    assert touch_here(here(), account.add(key))[0] == {"state": "counts"}

    def touched(asks):
        given = handed(post(asks, "/auth/new-device/passkey/ask").get_json()["go"])
        assert (given["do"], given["at"]) == ("prove", NAME)
        return {"answer": key.touched(passkeys.signs("prove", NAME, raw(given["n"])))}

    assert post(laptop, "/auth/new-device/passkey", touched(laptop)).get_json() == {"state": "yes"} and not is_in(laptop)
    assert sign_in(monkeypatch, install, laptop).headers["Location"] == "/inbox" and is_in(laptop)
    assert "passkey" in {row.get("first_seen", {}).get("yes", {}).get("by") for row in listing(his)["mine"]}

    stranger, owner = knock(install, monkeypatch), new_browser()
    answer = touched(stranger)
    assert post(owner, "/auth/new-device/passkey", answer).get_json()["device"]["account"] == "owner@test.invalid"
    assert stands(stranger)["state"] == "refused" and post(stranger, "/auth/new-device/passkey", answer).get_json() == {"state": "no"}
    assert not is_in(stranger) and not is_in(owner)

    account.held.clear()
    assert read(his)["state"] == "none"
    assert "passkey" not in stands(knock(install, monkeypatch)) and is_in(laptop), "that signs nobody out"
