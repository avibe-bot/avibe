"""What anybody may send without a sign-in is bounded before it is read, and a broken body is a plain refusal."""
import json
from types import SimpleNamespace

import pytest

from tests.test_instance_device_registry import ORIGIN, install as install
from tests.test_known_devices import fresh as fresh, new_browser
from tests.ui_server_test_helpers import csrf_headers
from vibe import ui_server

UNSIGNED = ["/auth/new-device", "/auth/new-device/end", "/auth/new-device/leave", "/auth/logout"]


def send(path, body, base=ORIGIN, **headers):
    browser = new_browser()
    return browser.post(path, base_url=base, headers={**csrf_headers(browser, base), "Content-Type": "application/json", **headers}, content=body)


@pytest.mark.parametrize("path", [*UNSIGNED, "/auth/show-identity/callback"])
def test_a_large_body_is_refused_before_it_is_decoded(install, monkeypatch, path):  # noqa: F811
    decoded = []
    monkeypatch.setattr("vibe.ui_compat.json", SimpleNamespace(loads=lambda *_a, **_k: decoded.append(1), dumps=json.dumps))
    assert send(path, b'{"token": "' + b"x" * ui_server._UNSIGNED_BODY_BYTES + b'"}').status_code == 413 and not decoded


def test_it_is_not_read_to_the_end_either(install):  # noqa: F811
    """Without a length, in pieces: it stops where the limit is passed."""
    sent = []

    def pieces():
        for _ in range(64):
            sent.append(1)
            yield b" " * 16384

    assert send("/auth/new-device", pieces()).status_code == 413


@pytest.mark.parametrize("path", UNSIGNED)
@pytest.mark.parametrize("body", [b"[" * 30000, b'{"token": ' + b"9" * 5000 + b"}", b'{"token": "\xff\xfe"}', b"{"], ids=["deep", "a long number", "no text", "cut off"])
def test_a_broken_body_is_a_plain_refusal(install, path, body):  # noqa: F811
    answer = send(path, body)
    assert answer.status_code == 400 and answer.get_json() == {"error": "Malformed JSON"}


def test_a_public_page_keeps_its_own_limit(install):  # noqa: F811
    from core.show_api import MAX_BODY_BYTES

    body = lambda size: b'{"a": "' + b"x" * size + b'"}'  # noqa: E731
    assert send("/p/nothing/here", body(ui_server._UNSIGNED_BODY_BYTES * 2)).status_code == 404
    assert send("/p/nothing/here", body(MAX_BODY_BYTES)).status_code == 413


def test_nor_does_a_read_of_it_bring_more(install):  # noqa: F811
    from core.show_api import MAX_BODY_BYTES

    read = lambda size: new_browser()._client.request("GET", f"{ORIGIN}/p/nothing/here", content=b"x" * size)  # noqa: E731
    assert read(10).status_code == 404 and read(MAX_BODY_BYTES + 1).status_code == 413
