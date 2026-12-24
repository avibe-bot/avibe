"""Server-side `experiments.changed` broadcast contract for `revise_latest_setting`."""

import json

from storage import message_revisions
from storage.db import get_cached_sqlite_engine
from tests.test_member_management_parity import management_http  # noqa: F401
from vibe import internal_client
from vibe.authorization import AuthorizationContext
from vibe.sse_broker import broker
from vibe.ui_server import _workbench_payload_for_delivery

PATH = "/api/settings/experimental/revise-latest"


def test_saved_put_publishes_one_empty_experiments_changed_event(management_http, monkeypatch):
    changes: list[tuple[str, dict]] = []
    monkeypatch.setattr(broker, "publish", lambda kind, data: changes.append((kind, data)))

    async def fake_settings(data):
        assert data["settings"] == {"enabled": True}
        return {"enabled": True}

    monkeypatch.setattr(internal_client, "revise_latest_settings", fake_settings)
    response = management_http("owner")("PUT", PATH, payload={"enabled": True})
    assert response.status_code == 200
    assert response.get_json() == {"enabled": True}
    assert changes == [("experiments.changed", {})]


def test_lost_answer_and_unavailable_put_publish_one_empty_experiments_changed_event(management_http, monkeypatch):
    changes: list[tuple[str, dict]] = []
    monkeypatch.setattr(broker, "publish", lambda kind, data: changes.append((kind, data)))

    async def lost_answer(_data):
        raise TimeoutError("ipc answer lost")

    monkeypatch.setattr(internal_client, "revise_latest_settings", lost_answer)
    lost_response = management_http("owner")("PUT", PATH, payload={"enabled": True})
    assert lost_response.status_code == 503
    assert lost_response.get_json() == {"ok": False, "code": "unavailable"}
    assert changes == [("experiments.changed", {})]

    changes.clear()

    async def unavailable_result(_data):
        return {"ok": False, "code": "unavailable"}

    monkeypatch.setattr(internal_client, "revise_latest_settings", unavailable_result)
    unavailable_response = management_http("owner")("PUT", PATH, payload={"enabled": False})
    assert unavailable_response.status_code == 503
    assert unavailable_response.get_json() == {"ok": False, "code": "unavailable"}
    assert changes == [("experiments.changed", {})]


def test_get_refused_and_invalid_put_publish_no_experiments_changed_event(management_http, monkeypatch):
    changes: list[tuple[str, dict]] = []
    monkeypatch.setattr(broker, "publish", lambda kind, data: changes.append((kind, data)))

    # GET publishes nothing (200 or 503).
    assert management_http("owner")("GET", PATH).status_code == 200
    assert not changes

    # Non-owner GET and PUT are refused with 403 and publish nothing.
    for role in ("viewer", "member"):
        client = management_http(role)
        assert client("GET", PATH).status_code == 403
        assert client("PUT", PATH, payload={"enabled": True}).status_code == 403
    assert not changes

    # Owner PUT rejected with 400 invalid_payload or 403 not_owner publishes nothing.
    async def invalid_payload(_data):
        return {"ok": False, "code": "invalid_payload"}

    monkeypatch.setattr(internal_client, "revise_latest_settings", invalid_payload)
    assert management_http("owner")("PUT", PATH, payload={"enabled": "yes"}).status_code == 400
    assert not changes

    async def refused_not_owner(_data):
        return {"ok": False, "code": "not_owner"}

    monkeypatch.setattr(internal_client, "revise_latest_settings", refused_not_owner)
    assert management_http("owner")("PUT", PATH, payload={"enabled": True}).status_code == 403
    assert not changes

    # GET failure (503) also publishes nothing.
    def broken_enabled(_conn):
        raise RuntimeError("db unavailable")

    monkeypatch.setattr(message_revisions, "enabled", broken_enabled)
    assert management_http("owner")("GET", PATH).status_code == 503
    assert not changes


def test_viewer_receives_empty_experiments_changed_event_and_learns_no_value(management_http, monkeypatch):
    changes: list[tuple[str, dict]] = []
    monkeypatch.setattr(broker, "publish", lambda kind, data: changes.append((kind, data)))

    async def enable_setting(_data):
        with get_cached_sqlite_engine().begin() as conn:
            message_revisions.update_settings(conn, {"enabled": True})
        return {"enabled": True}

    monkeypatch.setattr(internal_client, "revise_latest_settings", enable_setting)
    assert management_http("owner")("PUT", PATH, payload={"enabled": True}).status_code == 200
    assert changes == [("experiments.changed", {})]

    event_type, data = changes[0]
    raw_payload = json.dumps({"type": event_type, "data": data}, separators=(",", ":"))
    viewer = AuthorizationContext(
        is_remote=True,
        instance_kind="organization",
        instance_role="viewer",
    )
    delivered = _workbench_payload_for_delivery(viewer, event_type, raw_payload)
    assert delivered is not None
    envelope = json.loads(delivered)
    assert envelope == {"type": "experiments.changed", "data": {}}
    assert "revise_latest" not in envelope["data"]
    assert management_http("viewer")("GET", "/api/session").get_json()["revise_latest"] is False
