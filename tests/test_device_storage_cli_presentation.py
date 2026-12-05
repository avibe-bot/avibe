"""CLI presentation tests for device_storage states from tests/fixtures/device_storage/answers.json."""

from __future__ import annotations

import json
import shlex
from pathlib import Path

import pytest

from vibe import cli, cli_device_channel

ANSWERS = Path(__file__).parent / "fixtures" / "device_storage" / "answers.json"


def _answers() -> dict:
    return json.loads(ANSWERS.read_text(encoding="utf-8"))


class _ListService:
    def __init__(self, body: dict) -> None:
        self._body = body

    def invocation(self):
        return object()

    def list_devices(self, _ctx):
        return self._body


@pytest.mark.parametrize(
    ("state", "expected_next"),
    [
        ("ready", cli_device_channel.NO_PHONE_NEXT),
        ("waiting", "Restart Avibe once and the phone features come back."),
        ("unusable", "The device data on this Avibe can't be used. Clear it, then link your phone again."),
    ],
)
def test_device_list_renders_each_storage_state_from_fixture(
    monkeypatch,
    capsys,
    state: str,
    expected_next: str,
) -> None:
    fixture = _answers()[state]["device_list"]
    monkeypatch.setattr(cli_device_channel, "_service", lambda: _ListService(fixture))
    args = cli.build_parser().parse_args(shlex.split("device list"))

    assert cli_device_channel.cmd_device(args) == 0
    out = capsys.readouterr().out
    expected = {
        "schema_version": 1,
        "ok": True,
        "kind": "device_list",
        "devices": fixture["devices"],
        "next": expected_next,
    }
    assert out.splitlines() == json.dumps(expected, ensure_ascii=False, indent=2).splitlines()


def test_device_list_ready_with_linked_phone_adds_no_next_line(monkeypatch, capsys) -> None:
    fixture = _answers()["ready"]["device_list"]
    phone = {
        "id": "dev_phone",
        "kind": "iphone",
        "name": "iPhone",
        "linked": True,
        "reach": "live",
        "capabilities": {},
    }
    body = {**fixture, "devices": [*fixture["devices"], phone]}
    monkeypatch.setattr(cli_device_channel, "_service", lambda: _ListService(body))
    args = cli.build_parser().parse_args(shlex.split("device list"))

    assert cli_device_channel.cmd_device(args) == 0
    out = capsys.readouterr().out
    expected = {
        "schema_version": 1,
        "ok": True,
        "kind": "device_list",
        "devices": body["devices"],
    }
    assert out.splitlines() == json.dumps(expected, ensure_ascii=False, indent=2).splitlines()


@pytest.mark.parametrize(
    ("state", "expected_message"),
    [
        ("ready", None),
        ("waiting", "Restart Avibe once and the phone features come back."),
        ("unusable", "The device data on this Avibe can't be used. Clear it, then link your phone again."),
    ],
)
def test_cmd_status_renders_each_storage_state_from_fixture(
    monkeypatch,
    capsys,
    state: str,
    expected_message: str | None,
) -> None:
    fixture = _answers()[state]["status"]
    monkeypatch.setattr(cli, "_render_status", lambda: json.dumps(fixture))
    monkeypatch.setattr("vibe.upgrade.blocked_upgrade_for_cli", lambda _v: None)

    assert cli.cmd_status() == 0
    out = capsys.readouterr().out
    expected = {
        "schema_version": 1,
        "ok": True,
        "kind": "service_status",
        "state": fixture["state"],
        "running": fixture["running"],
    }
    if expected_message is not None:
        expected["device_storage"] = {"state": state, "message": expected_message}
    assert out.splitlines() == json.dumps(expected, ensure_ascii=False, indent=2).splitlines()
