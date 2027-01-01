from __future__ import annotations

from dataclasses import dataclass
import logging
import ssl
from unittest.mock import Mock, call

import pytest
import requests

from config.v2_config import (
    AgentsConfig,
    RemoteAccessConfig,
    RuntimeConfig,
    SlackConfig,
    V2Config,
)
from storage import project_access_service, projects_service
from storage.db import create_sqlite_engine
from storage.importer import ensure_sqlite_state
from tests.test_remote_system_credentials import PROOF, paired, publish, seal  # noqa: F401
from tests.test_system_secrets import custody  # noqa: F401
from vibe import project_access_sync


@dataclass
class _Response:
    payload: dict
    status_code: int = 200

    @property
    def ok(self) -> bool:
        return 200 <= self.status_code < 300

    def json(self):
        return self.payload


def _config() -> V2Config:
    config = V2Config(
        mode="self_host",
        version="v2",
        slack=SlackConfig(bot_token=""),
        runtime=RuntimeConfig(default_cwd="."),
        agents=AgentsConfig(),
        remote_access=RemoteAccessConfig(),
    )
    cloud = config.remote_access.vibe_cloud
    cloud.enabled = True
    cloud.backend_url = "https://control.example"
    cloud.instance_id = "inst_123"
    cloud.instance_secret = "device-secret"
    return config


def _create_project(tmp_path, name: str = "Project One"):
    ensure_sqlite_state()
    engine = create_sqlite_engine()
    folder = tmp_path / name.replace(" ", "-").lower()
    folder.mkdir()
    with engine.begin() as conn:
        project = projects_service.create_project(conn, str(folder), display_name=name)
    return engine, project


def test_project_index_descriptors_exclude_local_content(tmp_path) -> None:
    engine, active = _create_project(tmp_path)
    archived_folder = tmp_path / "archived"
    archived_folder.mkdir()
    with engine.begin() as conn:
        archived = projects_service.create_project(
            conn,
            str(archived_folder),
            display_name="Archived Project",
        )
        project_access_service.apply_project_access_intent(
            conn,
            {
                "project_id": active["id"],
                "revision": 4,
                "mode": "inherit",
                "bindings": [],
            },
        )
        projects_service.archive_project(conn, archived["id"])

    descriptors = project_access_sync.project_index_descriptors()
    by_id = {descriptor["project_id"]: descriptor for descriptor in descriptors}

    assert set(by_id[active["id"]]) == {
        "project_id",
        "display_name",
        "metadata_revision",
        "applied_access_revision",
        "sync_status",
    }
    assert by_id[active["id"]]["applied_access_revision"] == 4
    assert by_id[active["id"]]["sync_status"] == "in_sync"
    assert by_id[archived["id"]]["sync_status"] == "deleted"
    serialized = repr(descriptors)
    assert str(tmp_path) not in serialized
    assert "folder_path" not in serialized


@pytest.mark.parametrize('renewed', [False, True])
def test_sync_publishes_applies_and_acks_exact_revision(monkeypatch, tmp_path, paired, renewed) -> None:
    from tests.test_instance_proof import filing_names

    config = _config()
    if renewed:
        seal(paired)
        config = publish()
    engine, project = _create_project(tmp_path)
    calls: list[tuple[str, str, dict | None]] = []

    def request(method, url, **kwargs):
        calls.append((method, url, kwargs.get("json")))
        if renewed:
            wire = repr((url, kwargs))
            assert not any(name in wire for name in filing_names(config)) and wire.count(PROOF) == 1
        assert kwargs["headers"]["X-Vibe-Device-Secret"] == (PROOF if renewed else "device-secret")
        assert kwargs["allow_redirects"] is False
        if url.endswith("/project-index"):
            return _Response({"poll_after_seconds": 30, "projects": []})
        if url.endswith("/project-access-intents"):
            return _Response(
                {
                    "poll_after_seconds": 45,
                    "intents": [
                        {
                            "project_id": project["id"],
                            "revision": 2,
                            "mode": "restricted",
                            "bindings": [
                                {
                                    "principal_kind": "email",
                                    "principal_value": "member@example.com",
                                    "access_role": "editor",
                                }
                            ],
                        }
                    ],
                }
            )
        return _Response({"project": {}})

    monkeypatch.setattr(project_access_sync._SESSION, "request", request)
    result = project_access_sync.sync_project_access_once(config)

    assert result == {
        "ok": True,
        "configured": True,
        "projects": 1,
        "intents": 1,
        "applied": 1,
        "rejected": 0,
        "stale": 0,
        "ack_errors": 0,
        "poll_after_seconds": 45,
    }
    assert [method for method, _, _ in calls] == ['PUT', 'GET', 'POST']
    base = 'https://avibe.bot/api/v1/instances/inst_1234' if renewed else 'https://control.example/api/v1/instances/inst_123'
    assert calls[-1] == (
        "POST",
        f"{base}/project-access-acks",
        {"project_id": project["id"], "revision": 2, "outcome": "applied"},
    )
    with engine.connect() as conn:
        policy = project_access_service.get_project_policy(conn, project["id"])
    assert policy is not None
    assert policy["last_applied_control_plane_revision"] == 2


def test_project_sync_rejects_redirects_without_forwarding_device_secret(monkeypatch) -> None:
    def request(method, url, **kwargs):
        assert method == "POST"
        assert url == "https://control.example/project-index"
        assert kwargs["headers"]["X-Vibe-Device-Secret"] == "device-secret"
        assert kwargs["allow_redirects"] is False
        return _Response({}, status_code=307)

    monkeypatch.setattr(project_access_sync._SESSION, "request", request)

    with pytest.raises(
        project_access_sync.ProjectAccessSyncError,
        match="project_access_sync_redirect_blocked",
    ):
        project_access_sync._request_json(
            "POST",
            "https://control.example/project-index",
            device_secret="device-secret",
        )


def test_lost_ack_retries_without_reapplying_policy(monkeypatch, tmp_path) -> None:
    engine, project = _create_project(tmp_path)
    ack_attempts = 0
    sessions = set()

    def request(session, method, url, **kwargs):
        nonlocal ack_attempts
        sessions.add(session)
        assert not session.cookies
        session.cookies.set("from-server", "discard-me")
        if url.endswith("/project-index"):
            return _Response({"poll_after_seconds": 30, "projects": []})
        if url.endswith("/project-access-intents"):
            return _Response(
                {
                    "poll_after_seconds": 30,
                    "intents": [
                        {
                            "project_id": project["id"],
                            "revision": 1,
                            "mode": "restricted",
                            "bindings": [],
                        }
                    ],
                }
            )
        ack_attempts += 1
        if ack_attempts == 1:
            raise requests.ConnectionError("lost response")
        return _Response({"project": {}})

    monkeypatch.setattr(requests.Session, "request", request)

    first = project_access_sync.sync_project_access_once(_config())
    second = project_access_sync.sync_project_access_once(_config())

    assert len(sessions) == 1
    assert first["ack_errors"] == 1
    assert second["ack_errors"] == 0
    assert ack_attempts == 2
    with engine.connect() as conn:
        policy = project_access_service.get_project_policy(conn, project["id"])
    assert policy is not None
    assert policy["policy_revision"] == 1
    assert policy["last_applied_control_plane_revision"] == 1


def test_refused_ack_publishes_only_committed_changes_until_the_next_poll(monkeypatch, tmp_path):
    # Unlike a lost reply to a single ACK, a refusal ends the batch. Local
    # subscribers must still hear about the policy committed before that ACK.
    from vibe.sse_broker import broker

    engine, first = _create_project(tmp_path)
    _, second = _create_project(tmp_path, 'Project Two')
    intents = [dict(project_id=p['id'], revision=1, mode='restricted', bindings=[]) for p in (first, second)]
    acks, notices = [], []

    def request(method, url, **kwargs):
        if method == 'POST':
            acks.append(kwargs['json']['project_id'])
            if len(acks) == 1:
                return _Response({'error': 'invalid_device_secret'}, 401)
        return _Response({'intents': intents} if method == 'GET' else {})

    monkeypatch.setattr(project_access_sync._SESSION, 'request', request)
    monkeypatch.setattr(broker, 'publish', lambda kind, event: notices.append((kind, event)))
    with pytest.raises(project_access_sync.ProjectAccessSyncError, match='invalid_device_secret'):
        project_access_sync.sync_project_access_once(_config())
    assert acks == [first['id']]
    assert notices == [('authorization.changed', {'project_ids': [first['id']]})]
    with engine.connect() as conn:
        assert project_access_service.get_project_policy(conn, second['id']) is None
    assert project_access_sync.sync_project_access_once(_config())['ok']
    assert acks == [first['id'], first['id'], second['id']]
    assert notices[1:] == [('authorization.changed', {'project_ids': [second['id']]})]


def test_invalid_intent_is_rejected_with_exact_ack(monkeypatch, tmp_path) -> None:
    _engine, project = _create_project(tmp_path)
    ack_payloads: list[dict] = []

    def request(method, url, **kwargs):
        if url.endswith("/project-index"):
            return _Response({"projects": []})
        if url.endswith("/project-access-intents"):
            return _Response(
                {
                    "intents": [
                        {
                            "project_id": project["id"],
                            "revision": 5,
                            "mode": "unknown",
                            "bindings": [],
                        }
                    ]
                }
            )
        ack_payloads.append(kwargs["json"])
        return _Response({"project": {}})

    monkeypatch.setattr(project_access_sync._SESSION, "request", request)
    result = project_access_sync.sync_project_access_once(_config())

    assert result["rejected"] == 1
    assert ack_payloads == [
        {
            "project_id": project["id"],
            "revision": 5,
            "outcome": "rejected",
            "error_code": "invalid_project_access_mode",
        }
    ]


def test_malformed_wire_revisions_are_rejected_without_ack(monkeypatch, tmp_path) -> None:
    _engine, project = _create_project(tmp_path)
    ack_payloads: list[dict] = []

    malformed_intents = [
        {
            "project_id": project["id"],
            "mode": "restricted",
            "bindings": [],
        },
        {
            "project_id": project["id"],
            "revision": True,
            "mode": "restricted",
            "bindings": [],
        },
        {
            "project_id": project["id"],
            "revision": "0",
            "mode": "restricted",
            "bindings": [],
        },
    ]

    def request(method, url, **kwargs):
        if url.endswith("/project-index"):
            return _Response({"projects": []})
        if url.endswith("/project-access-intents"):
            return _Response({"intents": malformed_intents})
        ack_payloads.append(kwargs["json"])
        return _Response({"project": {}})

    monkeypatch.setattr(project_access_sync._SESSION, "request", request)
    result = project_access_sync.sync_project_access_once(_config())

    assert result["rejected"] == 3
    assert result["ack_errors"] == 0
    assert ack_payloads == []


def test_stale_intent_does_not_revert_or_ack(monkeypatch, tmp_path) -> None:
    engine, project = _create_project(tmp_path)
    with engine.begin() as conn:
        project_access_service.apply_project_access_intent(
            conn,
            {
                "project_id": project["id"],
                "revision": 3,
                "mode": "inherit",
                "bindings": [],
            },
        )
    acked = False

    def request(method, url, **kwargs):
        nonlocal acked
        if url.endswith("/project-index"):
            return _Response({"projects": []})
        if url.endswith("/project-access-intents"):
            return _Response(
                {
                    "intents": [
                        {
                            "project_id": project["id"],
                            "revision": 2,
                            "mode": "restricted",
                            "bindings": [],
                        }
                    ]
                }
            )
        acked = True
        return _Response({"project": {}})

    monkeypatch.setattr(project_access_sync._SESSION, "request", request)
    result = project_access_sync.sync_project_access_once(_config())

    assert result["stale"] == 1
    assert acked is False
    with engine.connect() as conn:
        policy = project_access_service.get_project_policy(conn, project["id"])
    assert policy is not None
    assert policy["mode"] == "inherit"
    assert policy["last_applied_control_plane_revision"] == 3


@pytest.mark.parametrize(
    "failure",
    [
        requests.ConnectionError(ConnectionResetError("reset")),
        requests.exceptions.SSLError(ssl.SSLEOFError("unexpected EOF")),
        requests.ReadTimeout("timed out"),
    ],
)
def test_poll_recovers_from_transient_transport_failure(monkeypatch, failure) -> None:
    response = requests.Response()
    response.status_code = 200
    response._content = b'{"intents": []}'
    send = Mock(side_effect=[failure, response])
    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", send)
    clock = Mock()
    monkeypatch.setattr(project_access_sync, "time", clock)

    result = project_access_sync._request_json("GET", "https://control.example/intents", device_secret="test")

    assert result == {"intents": []}
    assert send.call_count == 2
    clock.sleep.assert_called_once_with(0.25)


def test_poll_does_not_retry_http_error(monkeypatch) -> None:
    response = requests.Response()
    response.status_code = 503
    response.headers["Retry-After"] = "1"
    response._content = b'{"error": "unavailable"}'
    send = Mock(return_value=response)
    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", send)

    with pytest.raises(project_access_sync.ProjectAccessSyncError, match="unavailable"):
        project_access_sync._request_json("PUT", "https://control.example/index", device_secret="test")
    send.assert_called_once()


@pytest.mark.parametrize(
    ("method", "failure"),
    [("GET", requests.exceptions.SSLError(ssl.SSLCertVerificationError("bad cert"))), ("POST", requests.ReadTimeout())],
)
def test_no_retry_for_certificate_failure_or_ack(monkeypatch, method, failure) -> None:
    send = Mock(side_effect=failure)
    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", send)
    with pytest.raises(project_access_sync.ProjectAccessSyncError, match="unreachable"):
        project_access_sync._request_json(method, "https://control.example/sync", device_secret="test")
    send.assert_called_once()


def test_worker_warns_once_after_exhausted_poll(monkeypatch, caplog) -> None:
    send = Mock(side_effect=requests.ReadTimeout("timed out\non read"))
    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", send)
    monkeypatch.setattr(project_access_sync, "project_index_descriptors", lambda: [])

    clock = Mock()
    clock.sleep.side_effect = [None, StopIteration]
    monkeypatch.setattr(project_access_sync, "time", clock)

    with pytest.raises(StopIteration):
        project_access_sync._worker_loop(_config())

    assert caplog.record_tuples == [
        (project_access_sync.__name__, logging.WARNING, "Project access sync failed: ReadTimeout: timed out on read")
    ]
    assert caplog.records[0].exc_info is None
    assert send.call_count == 2
    assert clock.sleep.call_args_list == [call(0.25), call(30)]


def test_worker_backs_off_only_the_refused_binding(monkeypatch, caplog):
    config = _config()
    monkeypatch.setattr(V2Config, 'load', lambda: config)
    monkeypatch.setattr(project_access_sync, 'project_index_descriptors', lambda: [])
    clock = Mock()
    now = 0
    requests_at = []

    def advance(seconds):
        nonlocal now
        now += seconds
        if now == 300:
            config.remote_access.vibe_cloud.instance_secret = 'new-device'
        if now > 390:
            raise StopIteration

    def request(method, url, **kwargs):
        if method == 'PUT':
            requests_at.append(now)
            if now < 300 or now > 330:
                return _Response({'error': 'invalid_device_secret'}, 401)
        return _Response({'intents': []})

    clock.sleep.side_effect = advance
    clock.monotonic.side_effect = lambda: now
    monkeypatch.setattr(project_access_sync, 'time', clock)
    monkeypatch.setattr(project_access_sync._SESSION, 'request', request)
    with pytest.raises(StopIteration):
        project_access_sync._worker_loop(config)
    assert requests_at == [0, 60, 180, 300, 330, 360]
    assert len(caplog.records) == 2 and all(not record.exc_info for record in caplog.records)


def test_unconfigured_sync_is_a_noop(monkeypatch) -> None:
    monkeypatch.setattr(
        project_access_sync._SESSION,
        "request",
        lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("network called")),
    )

    config = _config()
    config.remote_access.vibe_cloud.enabled = False
    result = project_access_sync.sync_project_access_once(config)

    assert result["ok"] is False
    assert result["configured"] is False
