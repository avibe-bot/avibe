"""AUTH-SETUP-973 in a file of its own: the paired Avibe it runs on comes with fixtures that hold for a whole file."""
from tests.test_device_guard import HERE, his as his, is_in, knock, sign_in, sign_out, stands
from tests.test_device_passkeys import asked_by, here as here, new_key, post, proves, read, told as told, touches
from tests.test_instance_device_registry import ORIGIN, install as install, listing
from tests.test_known_devices import fresh as fresh, new_browser


def test_his_passkey_lets_a_new_device_in_and_ends_with_a_lost_one(install, monkeypatch, his, here, told):  # noqa: F811
    """AUTH-SETUP-973: asked for at this computer and made in the browser beside it, at this Avibe's own address -> a new device shows this way, and his
    touch there lets it in through the ordinary door -> that device is signed out from elsewhere: nobody is offered this way, until he touches the key
    where he is in -> he takes it away. The browsers share nothing but the server."""
    key, laptop = new_key(), knock(install, monkeypatch)
    assert "passkey" not in stands(laptop)
    made = {"answer": key.made(asked_by(here(), "make", HERE))}
    assert post(new_browser(), "/auth/new-device/passkey", made).get_json() == {"state": "made"}

    assert proves(laptop, key).get_json() == {"state": "yes"} and not is_in(laptop)
    assert sign_in(monkeypatch, install, laptop).headers["Location"] == "/inbox" and is_in(laptop)
    lost = next(row for row in listing(his)["mine"] if row.get("first_seen", {}).get("yes", {}).get("by") == "passkey")

    sign_out(his, lost["id"] + "/sign-out")
    back = knock(install, monkeypatch)
    assert not is_in(laptop) and read(his)["state"] == "stopped" and "passkey" not in stands(back)
    assert touches(his, key) == {"state": "counts"} and stands(back)["passkey"] == "ask"

    assert post(his, "/api/devices/passkeys", method="delete", base=ORIGIN).get_json() == {"state": "none"}
    assert "passkey" not in stands(back) and is_in(his)
