"""Slow-API warning suppression for intentional long-poll routes."""

from __future__ import annotations

import logging

import pytest

from core.handlers import device_schedule
from core.mobile_health_contract import MobileError
from tests.device_channel_fixture import enable_channel
from vibe import ui_server
from vibe.ui_device_channel_routes import CLAIM_PATH

_VALID_TOKEN = "A" * 43
_AUTH_HEADERS = {"Authorization": f"Bearer {_VALID_TOKEN}"}


def _slow_api_warnings(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [
        record.getMessage()
        for record in caplog.records
        if record.levelno == logging.WARNING and "slow api request " in record.getMessage()
    ]


def _assert_timing_headers(response) -> None:
    server_timing = response.headers.get("Server-Timing", "")
    request_ms = response.headers.get("X-Vibe-Request-Ms", "")
    assert server_timing.startswith("app;dur=")
    assert float(request_ms) >= 0.0
    assert server_timing == f"app;dur={request_ms}"


def _enable_claim_route(monkeypatch: pytest.MonkeyPatch, *, ticket: str | None = "ticket-1") -> None:
    enable_channel(monkeypatch)

    async def fake_ticket():
        return ticket

    monkeypatch.setattr(ui_server, "device_listener_ticket", fake_ticket)
    monkeypatch.setattr(ui_server, "SLOW_API_REQUEST_MS", 0.0)


def test_normal_slow_api_request_logs_warning_and_sets_timing_headers(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    from vibe import internal_client

    async def fake_health_identity():
        return {"system_credentials": {"ready": True}}

    monkeypatch.setattr(internal_client, "health_identity", fake_health_identity)
    monkeypatch.setattr(ui_server, "SLOW_API_REQUEST_MS", 0.0)
    caplog.set_level(logging.WARNING, logger=ui_server.logger.name)

    response = ui_server.app.test_client().get("/api/health")

    assert response.status_code == 200
    _assert_timing_headers(response)
    warnings = _slow_api_warnings(caplog)
    assert any("slow api request path=/api/health method=GET status=200 " in msg for msg in warnings)


def test_claim_long_poll_suppresses_slow_warning_but_keeps_timing_headers(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    _enable_claim_route(monkeypatch)
    monkeypatch.setattr(
        device_schedule,
        "claim_once",
        lambda token, data, *, detached=None, open_source=None, recheck=None: {"requests": []},
    )
    caplog.set_level(logging.WARNING, logger=ui_server.logger.name)

    response = ui_server.app.test_client().post(
        CLAIM_PATH,
        headers=_AUTH_HEADERS,
        json={"wait_seconds": 25, "allow_create": True, "exclude": []},
    )

    assert response.status_code == 200
    assert response.get_json() == {"requests": [], "device_channel": 1}
    _assert_timing_headers(response)
    assert _slow_api_warnings(caplog) == []


def test_claim_long_poll_detached_suppresses_slow_warning_but_keeps_timing_headers(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    _enable_claim_route(monkeypatch)

    def detached_claim(token, data, *, detached=None, open_source=None, recheck=None):
        raise MobileError("poll_detached", 409)

    monkeypatch.setattr(device_schedule, "claim_once", detached_claim)
    caplog.set_level(logging.WARNING, logger=ui_server.logger.name)

    response = ui_server.app.test_client().post(
        CLAIM_PATH,
        headers=_AUTH_HEADERS,
        json={"wait_seconds": 25, "allow_create": True, "exclude": []},
    )

    assert response.status_code == 409
    assert response.get_json() == {"ok": False, "code": "poll_detached", "device_channel": 1}
    _assert_timing_headers(response)
    assert _slow_api_warnings(caplog) == []


def test_claim_non_waiting_request_still_logs_slow_warning(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    _enable_claim_route(monkeypatch)
    monkeypatch.setattr(
        device_schedule,
        "claim_once",
        lambda token, data, *, detached=None, open_source=None, recheck=None: {"requests": []},
    )
    caplog.set_level(logging.WARNING, logger=ui_server.logger.name)

    response = ui_server.app.test_client().post(
        CLAIM_PATH,
        headers=_AUTH_HEADERS,
        json={"wait_seconds": 0, "allow_create": True, "exclude": []},
    )

    assert response.status_code == 200
    _assert_timing_headers(response)
    warnings = _slow_api_warnings(caplog)
    assert any(f"slow api request path={CLAIM_PATH} method=POST status=200 " in msg for msg in warnings)


@pytest.mark.parametrize(
    ("case", "headers", "payload", "ticket", "claim_error", "expected_status"),
    [
        (
            "missing_auth",
            {},
            {"wait_seconds": 25, "allow_create": True, "exclude": []},
            "ticket-1",
            None,
            401,
        ),
        (
            "unknown_token_rejected_in_claim",
            _AUTH_HEADERS,
            {"wait_seconds": 25, "allow_create": True, "exclude": []},
            "ticket-1",
            MobileError("device_unauthorized", 401),
            401,
        ),
        (
            "invalid_payload_with_bool_wait",
            _AUTH_HEADERS,
            {"wait_seconds": True, "allow_create": True, "exclude": []},
            "ticket-1",
            MobileError("invalid_payload", 400),
            400,
        ),
        (
            "invalid_payload_with_wait_and_request_id",
            _AUTH_HEADERS,
            {"wait_seconds": 25, "allow_create": True, "exclude": [], "request_id": "req-1"},
            "ticket-1",
            MobileError("invalid_payload", 400),
            400,
        ),
        (
            "channel_not_ready",
            _AUTH_HEADERS,
            {"wait_seconds": 25, "allow_create": True, "exclude": []},
            None,
            None,
            503,
        ),
    ],
)
def test_rejected_claim_requests_still_log_slow_warning(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    case: str,
    headers: dict[str, str],
    payload: dict,
    ticket: str | None,
    claim_error: MobileError | None,
    expected_status: int,
) -> None:
    _enable_claim_route(monkeypatch, ticket=ticket)

    def failing_claim(token, data, *, detached=None, open_source=None, recheck=None):
        assert claim_error is not None, f"unexpected claim_once call for {case}"
        raise claim_error

    monkeypatch.setattr(device_schedule, "claim_once", failing_claim)
    caplog.set_level(logging.WARNING, logger=ui_server.logger.name)

    response = ui_server.app.test_client().post(CLAIM_PATH, headers=headers, json=payload)

    assert response.status_code == expected_status
    _assert_timing_headers(response)
    warnings = _slow_api_warnings(caplog)
    assert any(
        f"slow api request path={CLAIM_PATH} method=POST status={expected_status} " in msg
        for msg in warnings
    )
