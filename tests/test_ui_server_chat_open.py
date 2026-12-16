from __future__ import annotations

import json
import logging

import pytest

from tests.ui_server_test_helpers import csrf_headers
from vibe import ui_chat_open_routes
from vibe.ui_server import app


def _report(**overrides):
    body = {
        "sessionId": "sesr8eeuv9jxy",
        "openedAt": 1_797_000_000_000,
        "browserFamily": "safari",
        "visibleAtOpen": True,
        "sinceVisibleMs": 4200,
        "settleMs": 1900,
        "fromBottom": 8200,
        "newestInView": False,
        "pinned": False,
        "rows": 50,
        "hasOlder": True,
        "movingWrites": 0,
        "writes": [
            {"t": 120, "site": "open-pin", "from": 0, "to": 8669, "sh": 9167, "ch": 498},
            {"t": 410, "site": "restore-pin", "from": 8669, "to": 8773, "sh": 9271, "ch": 498},
        ],
        "flags": [
            {"t": 0, "on": True, "reason": "open"},
            {"t": 430, "on": False, "reason": "person-scroll"},
        ],
        "resizes": [{"t": 100, "sh": 9167, "ch": 498}],
        "overflow": {"writes": 0, "flags": 0, "resizes": 0},
    }
    body.update(overrides)
    return body


@pytest.fixture(autouse=True)
def _fresh_budget():
    ui_chat_open_routes._logged_at.clear()
    yield
    ui_chat_open_routes._logged_at.clear()


def test_chat_open_report_logs_one_line_of_numbers_and_names(caplog):
    client = app.test_client()
    with caplog.at_level(logging.INFO, logger="vibe.ui_server"):
        response = client.post(
            "/api/ui/chat-open",
            json=_report(text="private words", title="private title", messageId="msg_secret"),
            headers=csrf_headers(client),
        )

    assert response.status_code == 200
    assert response.json() == {"ok": True, "logged": True}
    record = next(r for r in caplog.records if r.message.startswith("chat_open_anomaly "))
    line = json.loads(record.message.removeprefix("chat_open_anomaly "))
    assert line["sessionId"] == "sesr8eeuv9jxy"
    assert line["fromBottom"] == 8200
    assert line["movingWrites"] == 0
    assert [w["site"] for w in line["writes"]] == ["open-pin", "restore-pin"]
    assert line["flags"][1] == {"t": 430, "on": False, "reason": "person-scroll"}
    assert line["release"]
    assert "private" not in record.message
    assert "msg_secret" not in record.message
    assert len(record.message) < 2500


@pytest.mark.parametrize(
    "overrides",
    [
        {"sessionId": "../etc/passwd"},
        {"sessionId": "x" * 65},
        {"browserFamily": "netscape"},
        {"fromBottom": -1},
        {"fromBottom": "8200"},
        {"fromBottom": True},
        {"movingWrites": -1},
        {"movingWrites": "2"},
        {"pinned": "yes"},
        {"writes": [{"t": 1, "site": "free-text site", "from": 0, "to": 1, "sh": 1, "ch": 1}]},
        {"writes": [{"t": 1, "site": "open-pin", "from": "0", "to": 1, "sh": 1, "ch": 1}]},
        {"flags": [{"t": 1, "on": False, "reason": "because I said so"}]},
        {"writes": [{"t": 1, "site": "open-pin", "from": 0, "to": 1, "sh": 1, "ch": 1}] * 17},
        {"flags": [{"t": 1, "on": True, "reason": "open"}] * 13},
        {"resizes": [{"t": 1, "sh": 1, "ch": 1}] * 11},
        {"writes": "not a list"},
        {"overflow": {"writes": "many"}},
    ],
)
def test_chat_open_report_rejects_anything_outside_the_allowlist(overrides, caplog):
    client = app.test_client()
    with caplog.at_level(logging.INFO, logger="vibe.ui_server"):
        response = client.post("/api/ui/chat-open", json=_report(**overrides), headers=csrf_headers(client))

    assert response.status_code == 400
    assert not any(r.message.startswith("chat_open_anomaly") for r in caplog.records)


def test_chat_open_report_is_bounded_to_one_a_minute_and_five_a_day(monkeypatch, caplog):
    client = app.test_client()
    clock = [1000.0]
    monkeypatch.setattr(ui_chat_open_routes.time, "monotonic", lambda: clock[0])
    logged = []
    with caplog.at_level(logging.INFO, logger="vibe.ui_server"):
        for _ in range(7):
            response = client.post("/api/ui/chat-open", json=_report(), headers=csrf_headers(client))
            assert response.status_code == 200
            logged.append(response.json()["logged"])
            clock[0] += 30  # two requests inside every minute
        assert logged == [True, False, True, False, True, False, True]
        clock[0] += 61
        assert client.post("/api/ui/chat-open", json=_report(), headers=csrf_headers(client)).json()["logged"] is True
        # The fifth in the day is the last until the first one is a day old.
        clock[0] += 61
        assert client.post("/api/ui/chat-open", json=_report(), headers=csrf_headers(client)).json()["logged"] is False
        clock[0] += 86_400
        assert client.post("/api/ui/chat-open", json=_report(), headers=csrf_headers(client)).json()["logged"] is True
    assert sum(1 for r in caplog.records if r.message.startswith("chat_open_anomaly ")) == 6


def test_chat_open_report_refuses_an_oversized_body():
    client = app.test_client()
    response = client.post(
        "/api/ui/chat-open",
        json=_report(writes=[{"t": 1, "site": "open-pin", "from": 0, "to": 1, "sh": 1, "ch": 1}] * 16),
        headers={**csrf_headers(client), "content-length": "999999"},
    )
    assert response.status_code in {400, 413}


def test_chat_open_report_refuses_a_big_document_whatever_the_length_header_says(caplog):
    client = app.test_client()
    # Valid fields plus a large ignored one, under a length header that says the body is small: only
    # the parsed document's size can refuse it.
    with caplog.at_level(logging.INFO, logger="vibe.ui_server"):
        response = client.post(
            "/api/ui/chat-open",
            json=_report(padding="x" * 50_000),
            headers={**csrf_headers(client), "content-length": "100"},
        )
    assert response.status_code == 413
    assert not any(r.message.startswith("chat_open_anomaly") for r in caplog.records)
    # Refused reports do not spend the day's budget.
    assert len(ui_chat_open_routes._logged_at) == 0
