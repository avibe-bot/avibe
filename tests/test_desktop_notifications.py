from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import time

import pytest

from config.atomic_io import write_atomic
from vibe import cli
from vibe import desktop_notifications


def _decision(index: int) -> dict[str, object]:
    return {
        "schema_version": 1,
        "timestamp": f"2026-12-04T00:00:{index:02}Z",
        "source": {"kind": "run", "id": f"run-{index}"},
        "decision": "delivered",
        "reason": "system_accepted",
        "title_category": "run_succeeded",
    }


def test_recent_decisions_span_rotation_skip_malformed_and_are_newest_first(tmp_path: Path):
    previous = [_decision(1), _decision(2)]
    active = [_decision(3), _decision(4)]
    active[-1]["body"] = "must be stripped"
    (tmp_path / f"{desktop_notifications.DECISION_LOG_NAME}.1").write_text(
        "\n".join(json.dumps(row) for row in previous) + "\nnot-json\n",
        encoding="utf-8",
    )
    (tmp_path / desktop_notifications.DECISION_LOG_NAME).write_text(
        "\n".join(json.dumps(row) for row in active),
        encoding="utf-8",
    )

    decisions = desktop_notifications._read_decisions(tmp_path, 3)
    assert [row["source"]["id"] for row in decisions] == [
        "run-4",
        "run-3",
        "run-2",
    ]
    assert all("body" not in row for row in decisions)


def test_signed_shell_response_is_request_bound_and_content_limited(monkeypatch, tmp_path: Path):
    real_write = desktop_notifications.write_atomic

    def answer(path: Path, data: str | bytes, **kwargs):
        real_write(path, data, **kwargs)
        request = json.loads(data)
        response = {
            "schema_version": 1,
            "request_id": request["request_id"],
            "status": "ok",
            "generated_at": "2026-12-04T00:00:00.000Z",
            "notifications": [
                {
                    "identifier": "avibe:ses_a:key",
                    "delivered_at": "2026-12-04T00:00:00.000Z",
                    "title": "Avibe",
                    "subtitle": "New reply",
                    "category_identifier": "avibe.answer.123",
                    "thread_identifier": "ses_a",
                    "body": "must not leave the mailbox reader",
                    "userInfo": {"private": True},
                }
            ],
        }
        real_write(
            desktop_notifications._inspection_response_path(
                tmp_path,
                request["request_id"],
            ),
            json.dumps(response),
        )

    monkeypatch.setattr(desktop_notifications, "write_atomic", answer)
    result = desktop_notifications.notification_diagnostics(10, directory=tmp_path)

    assert result["ok"] is True
    assert result["delivered"]["status"] == "ok"
    assert result["delivered"]["notifications"][0]["subtitle"] == "New reply"
    serialized = json.dumps(result)
    assert '"body"' not in serialized
    assert "userInfo" not in serialized


def test_wrong_response_is_ignored_until_timeout(monkeypatch, tmp_path: Path):
    monkeypatch.setattr(desktop_notifications, "INSPECTION_TIMEOUT_SECONDS", 0.0)
    wrong_id = "00000000-0000-0000-0000-000000000000"
    desktop_notifications._inspection_response_path(tmp_path, wrong_id).write_text(
        json.dumps(
            {
                "schema_version": 1,
                "request_id": wrong_id,
                "status": "ok",
                "notifications": [],
            }
        ),
        encoding="utf-8",
    )

    result = desktop_notifications.notification_diagnostics(10, directory=tmp_path)

    assert result["delivered"] == {
        "status": "unavailable",
        "reason": "desktop_not_responding",
        "notifications": [],
    }


def test_concurrent_inspection_clients_use_independent_mailboxes(monkeypatch, tmp_path: Path):
    monkeypatch.setattr(desktop_notifications, "INSPECTION_TIMEOUT_SECONDS", 2.0)
    monkeypatch.setattr(desktop_notifications, "POLL_SECONDS", 0.01)

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [
            pool.submit(desktop_notifications._request_delivered, tmp_path, limit)
            for limit in (10, 20)
        ]
        deadline = time.monotonic() + 1.0
        request_paths: list[Path] = []
        while time.monotonic() < deadline:
            request_paths = list(
                tmp_path.glob(
                    f"{desktop_notifications.INSPECTION_REQUEST_PREFIX}*.json"
                )
            )
            if len(request_paths) == 2:
                break
            time.sleep(0.01)

        assert len(request_paths) == 2
        request_ids = set()
        for path in request_paths:
            request = json.loads(path.read_text(encoding="utf-8"))
            request_ids.add(request["request_id"])
            response = {
                "schema_version": 1,
                "request_id": request["request_id"],
                "status": "ok",
                "generated_at": "2026-12-04T00:00:00.000Z",
                "notifications": [],
            }
            write_atomic(
                desktop_notifications._inspection_response_path(
                    tmp_path,
                    request["request_id"],
                ),
                json.dumps(response),
            )

        assert len(request_ids) == 2
        assert [future.result()["status"] for future in futures] == ["ok", "ok"]

    assert not list(
        tmp_path.glob(f"{desktop_notifications.INSPECTION_REQUEST_PREFIX}*.json")
    )
    assert not list(
        tmp_path.glob(f"{desktop_notifications.INSPECTION_RESPONSE_PREFIX}*.json")
    )


def test_notification_state_path_matches_tauri_app_local_data(tmp_path: Path):
    home = tmp_path / "user"
    env = {
        "APPDATA": str(tmp_path / "AppData" / "Roaming"),
        "LOCALAPPDATA": str(tmp_path / "AppData" / "Local"),
        "AVIBE_HOME": str(tmp_path / "runtime-home"),
    }

    assert desktop_notifications.desktop_notification_state_dir(
        environ=env,
        home=home,
        platform="darwin",
    ) == home / "Library" / "Application Support" / "bot.avibe.desktop"
    assert desktop_notifications.desktop_notification_state_dir(
        environ=env,
        home=home,
        platform="win32",
    ) == tmp_path / "AppData" / "Local" / "bot.avibe.desktop"


def test_notification_diagnostics_uses_shell_state_not_avibe_home(
    monkeypatch,
    tmp_path: Path,
):
    desktop_directory = tmp_path / "desktop"
    desktop_directory.mkdir()
    (desktop_directory / desktop_notifications.DECISION_LOG_NAME).write_text(
        json.dumps(_decision(9)),
        encoding="utf-8",
    )
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path / "runtime-home"))
    monkeypatch.setattr(
        desktop_notifications,
        "desktop_notification_state_dir",
        lambda: desktop_directory,
    )
    monkeypatch.setattr(desktop_notifications, "INSPECTION_TIMEOUT_SECONDS", 0.0)

    result = desktop_notifications.notification_diagnostics(10)

    assert result["decisions"][0]["source"]["id"] == "run-9"
    assert not list(
        (tmp_path / "runtime-home").glob(
            f"{desktop_notifications.INSPECTION_REQUEST_PREFIX}*.json"
        )
    )


def test_desktop_notifications_parser_bounds_limit():
    args = cli.build_parser().parse_args(["desktop", "notifications", "--limit", "75"])
    assert args.desktop_command == "notifications"
    assert args.limit == 75
    with pytest.raises(SystemExit):
        cli.build_parser().parse_args(["desktop", "notifications", "--limit", "101"])


def test_desktop_notifications_command_prints_compact_json(monkeypatch, capsys):
    monkeypatch.setattr(
        desktop_notifications,
        "notification_diagnostics",
        lambda limit: {
            "ok": True,
            "kind": "desktop_notifications",
            "decisions": [{"limit": limit}],
            "delivered": {"status": "unsupported", "notifications": []},
        },
    )

    assert cli.cmd_desktop_notifications(7) == 0
    assert json.loads(capsys.readouterr().out) == {
        "ok": True,
        "kind": "desktop_notifications",
        "decisions": [{"limit": 7}],
        "delivered": {"status": "unsupported", "notifications": []},
    }
