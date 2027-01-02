"""AUTH-SETUP-974 in a file of its own: the paired Avibe it runs on comes with fixtures that hold for a whole file."""
import json

import pytest

from storage.models import remote_account_revocations as asked_to_end
from tests.test_device_account_signout import fake_issuer
from tests.test_instance_device_registry import ORIGIN, install as install
from tests.test_known_devices import fresh as fresh, new_browser, rows, sign_in
from tests.ui_server_test_helpers import csrf_headers
from vibe import account_signout_worker


@pytest.mark.parametrize("whose", ["owner", "guest"])
def test_signing_out_in_the_page_leads_nobody_back_in(install, monkeypatch, whose):  # noqa: F811
    """AUTH-SETUP-974: signed in with what avibe.bot signed about this sign-in -> "Sign out" in the page: out here at once -> back with
    the same sign-in before avibe.bot has heard: refused -> this Avibe asks avibe.bot to end exactly that one, once -> signed in anew
    at avibe.bot: in. About somebody the owner gave access to avibe.bot names no sign-in, so this Avibe asks it for the way by which
    the browser itself passes by there, and hands that to the page."""
    config = install
    config.remote_access.vibe_cloud.backend_url = "https://issuer.invalid"
    config.remote_access.vibe_cloud.instance_secret = "test-device-secret"
    config.save()
    by = "https://issuer.invalid/oauth/sign-out?link=x"
    told, browser = fake_issuer(monkeypatch, 204 if whose == "owner" else 200, body=json.dumps({"url": by}).encode()), new_browser()
    first, anew = (f"asr1_{letter * 43}" for letter in "ab")
    owner = whose == "owner"

    def comes(reference, status=302):
        role = "owner" if owner else "member"
        return sign_in(monkeypatch, config, browser, whose, role=role, status=status, claims={
            "avibe_account_session_ref": reference, "vibe_instance_access_source": "owner" if owner else "email", "vibe_instance_role": role})

    def is_in():
        return browser.get("/api/devices", base_url=ORIGIN).status_code == 200

    comes(first)
    assert is_in()
    left = browser.post("/auth/logout", base_url=ORIGIN, headers=csrf_headers(browser, ORIGIN), json={"account": True, "goes_on": True})
    assert left.get_json() == {"ok": True, **({} if owner else {"go": by})} and not is_in()
    if not owner:
        (method, path, body, headers), = told
        assert (method, body) == ("POST", {"host": ORIGIN.removeprefix("https://")}) and path.endswith("/inst_123/sign-out-link")
        assert headers["X-Vibe-Device-Secret"] == "test-device-secret"
        assert not rows(asked_to_end) and not account_signout_worker.run_once(lambda: config) and len(told) == 1
        return
    comes(first, status=403)
    assert not is_in() and not told
    assert account_signout_worker.run_once(lambda: config) and not account_signout_worker.run_once(lambda: config)
    (method, path, body, _), = told
    assert (method, body) == ("POST", {"account_session_ref": first}) and path.endswith("/account-sessions/revoke")
    assert [(row["status"], row["reference"]) for row in rows(asked_to_end)] == [("accepted", None)]
    comes(first, status=403)
    comes(anew)
    assert is_in() and len(told) == 1
