"""`vibe device` against the real device service (#4570), from a linked phone's create to its removal.

`tests/test_cli_device.py` pins each output against a double; this test catches drift between those
doubles and the merged service: a renamed function, argument or field would fail here.
"""

import argparse
import shlex

import pytest

from core.handlers import devices
from tests.fixtures.device_fresh_paired import fresh_paired_home  # noqa: F401 - pytest fixture
from tests.test_device_channel_schedule_flow import flow as flow  # noqa: F401 - pytest fixture
from tests.test_device_channel_service import enrollment as enrollment  # noqa: F401 - pytest fixture
from vibe import cli, cli_device_channel as cli_device, ui_device_channel_routes as routes


def vibe_device(line: str) -> dict:
    outputs = []
    args = cli.build_parser().parse_args(shlex.split(line)[1:])
    assert isinstance(args, argparse.Namespace)
    cli_device.execute(args, outputs.append)
    (output,) = outputs
    return output


def test_alarm_create_list_and_cancel_through_the_real_service(flow, monkeypatch):  # noqa: F811
    _ctx, proof, _provider, post = flow
    monkeypatch.setattr(cli_device, "_service", lambda: devices)

    devices_out = vibe_device("vibe device list")
    phone = next(device for device in devices_out["devices"] if device["kind"] == "iphone")
    assert devices_out["ok"] and phone["capabilities"] == {"alarm": "ready"}

    created = vibe_device("vibe device alarm create --title 'Wake up' --at 2099-12-01T07:00 --wait 0")
    request = created["request"]
    assert created["ok"] and request["state"] == "waiting_for_device" and request["next"]
    assert (request["at"], request["time_zone"]) == ("2099-12-01T07:00+00:00", "UTC")
    # Asking again for the same alarm returns the one that exists.
    again = vibe_device("vibe device alarm create --title 'Wake up' --at 2099-12-01T07:00 --wait 0")
    assert again["request"]["id"] == request["id"]

    claim, = post(routes.CLAIM_PATH, {"wait_seconds": 0, "allow_create": True, "exclude": [],
                                       "request_id": request["id"]}).json()["requests"]
    receipt = dict(contract=1, requestId=claim["id"], operationId=claim["item_id"], kind="alarm", state="scheduled",
                   systemIdentifier="fixture-os-id", fireAt=claim["args"]["fire_at"], timeZone="UTC",
                   authorization="authorized", error=None)
    payload = {key: claim[key] for key in ("id", "item_id", "generation", "lease_token", "operation")}
    assert post(routes.RESULT_PATH, {**payload, "receipt": receipt}).json()["state"] == "done"

    shown = vibe_device(f"vibe device request show {request['id']}")["request"]
    assert shown["state"] == "done" and "next" not in shown
    item, = vibe_device("vibe device alarm list")["items"]
    assert (item["id"], item["state"], item["at"]) == (request["id"], "set", "2099-12-01T07:00+00:00")

    removal = vibe_device(f"vibe device alarm cancel {request['id']} --wait 0")["request"]
    assert removal["operation"] == "alarm.cancel" and removal["state"] == "waiting_for_device"
    assert "stays set until" in removal["next"]

    missing = vibe_device("vibe device alarm cancel dreq_" + "0" * 32 + " --wait 0")
    assert (missing["ok"], missing["code"]) == (False, "item_not_found") and "Clock" in missing["next"]

    proof.pairing_epoch = "retired"
    unavailable = vibe_device("vibe device alarm list")
    assert unavailable["code"] == "instance_eligibility_unavailable"
    assert "does not mean no device" in unavailable["next"]


@pytest.mark.parametrize("line", ["vibe device list", "vibe device alarm list"])
def test_a_build_without_the_device_channel_says_so(monkeypatch, line):
    from core import device_channel_release

    monkeypatch.setattr(device_channel_release, "SHIPS_V1", False)
    monkeypatch.setattr(cli_device, "_service", lambda: devices)
    out = vibe_device(line)
    assert (out["ok"], out["code"]) == (False, "not_found") and "needs an Avibe update" in out["next"]


def test_cancelling_an_unconfirmed_alarm_withdraws_it(flow, monkeypatch):  # noqa: F811
    """No removal is needed before the phone set it: the create ends canceled, and the output says so."""

    monkeypatch.setattr(cli_device, "_service", lambda: devices)
    created = vibe_device("vibe device alarm create --title 'Nap' --at 2099-12-01T13:00 --wait 0")["request"]
    withdrawn = vibe_device(f"vibe device alarm cancel {created['id']} --wait 0")["request"]
    assert (withdrawn["operation"], withdrawn["state"]) == ("alarm.create", "canceled")
    assert withdrawn["next"].startswith("Withdrawn.")
    assert vibe_device("vibe device alarm list")["items"] == []


def _set_alarm(post, request):
    claim, = post(routes.CLAIM_PATH, {"wait_seconds": 0, "allow_create": True, "exclude": [],
                                       "request_id": request["id"]}).json()["requests"]
    receipt = dict(contract=1, requestId=claim["id"], operationId=claim["item_id"], kind="alarm", state="scheduled",
                   systemIdentifier="fixture-os-id", fireAt=claim["args"]["fire_at"], timeZone="UTC",
                   authorization="authorized", error=None)
    payload = {key: claim[key] for key in ("id", "item_id", "generation", "lease_token", "operation")}
    assert post(routes.RESULT_PATH, {**payload, "receipt": receipt}).json()["state"] == "done"


def test_a_cancel_that_returns_an_existing_removal_says_so(flow, monkeypatch):  # noqa: F811
    """A second cancel of the same item reuses the pending removal, whichever Session asks; only then is
    `reused` set, so the CLI does not promise the second Session a callback that goes to the first."""

    from storage.db import get_cached_sqlite_engine
    from storage.models import agent_sessions

    _ctx, _proof, _provider, post = flow
    monkeypatch.setattr(cli_device, "_service", lambda: devices)
    with get_cached_sqlite_engine().begin() as db:
        db.execute(agent_sessions.insert().values(
            id="other", agent_backend="fixture", agent_variant="default", session_anchor="other",
            native_session_id="other", status="active", metadata_json="{}", created_at="2026-01-01T00:00:00Z",
            updated_at="2026-01-01T00:00:00Z"))
    created = vibe_device("vibe device alarm create --title 'Wake up' --at 2099-12-01T07:00 --wait 0")["request"]
    _set_alarm(post, created)

    raw = devices.cancel_item(devices.invocation(), "alarm", created["id"])
    assert "reused" not in raw  # a fresh removal
    removal = raw["request"]

    for session in ("other", "source"):
        monkeypatch.setenv("AVIBE_SESSION_ID", session)
        again = devices.cancel_item(devices.invocation(), "alarm", created["id"])
        assert again["request"]["id"] == removal["id"] and again["reused"] is True, session
        shown = vibe_device(f"vibe device alarm cancel {created['id']} --wait 0")
        assert "reused" not in shown and shown["request"]["id"] == removal["id"]
        assert "The Session that made this request (not necessarily this one) is called back" in shown["request"]["next"]
        assert "If it was not this Session" in shown["request"]["next"]
