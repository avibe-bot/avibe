"""AUTH-SETUP-970 in a file of its own: the paired Avibe it runs on comes with fixtures that hold for a whole file."""
from tests.test_instance_device_registry import ORIGIN, install as install, listing
from tests.test_known_devices import ask, fresh as fresh, kinds, new_browser, rows, run_notices, sign_in
from storage.models import remote_new_device_mails
from vibe import new_device_notices


def test_the_mail_about_a_new_device_signs_out_exactly_that_one(install, monkeypatch):  # noqa: F811
    """AUTH-SETUP-970: a first sign-in -> one notice and one mail, handed to avibe.bot -> its link opened in a browser that is
    signed in nowhere, which changes nothing -> pressed once: that device is out, the other stays -> pressed again: spent ->
    the device signs in again and is a new one, with a new mail. A device that is known signs in again without any."""
    handed, rung = run_notices(monkeypatch, *[(204, None)] * 3)

    def mailed():
        while rows(remote_new_device_mails):
            new_device_notices.run_once(lambda: install)
        return [words["token"] for _, words in handed]

    def is_in(browser):
        return browser.get("/api/devices", base_url=ORIGIN).status_code == 200

    his, stranger, mailbox = new_browser(), new_browser(), new_browser()
    sign_in(monkeypatch, install, his)
    assert len(mailed()) == 1
    sign_in(monkeypatch, install, his)
    assert len(mailed()) == 1, "a device that is known is told about once"

    sign_in(monkeypatch, install, stranger)
    link = mailed()[-1]
    assert len(handed) == len(rung) == 2 and not is_in(mailbox)
    assert ask(mailbox, "/auth/new-device", link)["state"] == "ask" and is_in(stranger), "opening it does nothing"
    assert ask(mailbox, "/auth/new-device/end", link)["state"] == "done"
    assert not is_in(stranger) and is_in(his) and not is_in(mailbox)
    assert ask(mailbox, "/auth/new-device/end", link)["state"] == "used"

    sign_in(monkeypatch, install, stranger)
    assert mailed()[-1] != link and len(handed) == 3
    assert ask(mailbox, "/auth/new-device/end", link)["state"] == "gone", "an old link ends no newer sign-in"
    assert is_in(stranger) and len(listing(his)["mine"]) >= 2 and kinds().count("firstSignedIn") == 3
