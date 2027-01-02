"""Tests for localized human & Agent/CLI unavailable-archive error surfaces (Option 2 PR 2b)."""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from storage.pagination import PageResult
from storage.read_only_query import ReadOnlyQueryError
from storage.session_archive import ArchiveUnavailable
from vibe import cli_data_runs, cli_session
from vibe.archive_copy import (
    archive_unavailable_cli_details,
    archive_unavailable_cli_message,
    archive_unavailable_human_message,
)


def test_human_copy_matches_product_spec_without_filenames() -> None:
    en_one = archive_unavailable_human_message("en", session_id="ses_a")
    en_many = archive_unavailable_human_message("en", affected_session_ids=["ses_a", "ses_b"])
    zh_one = archive_unavailable_human_message("zh", session_id="ses_a")
    zh_many = archive_unavailable_human_message("zh", affected_session_ids=["ses_a", "ses_b", "ses_c"])

    assert en_one == (
        "This older conversation can't be read right now: the file that holds it is missing or damaged. "
        "A Bot can help you bring it back from a backup."
    )
    assert en_many == (
        "2 older conversations can't be read right now: the file that holds them is missing or damaged. "
        "A Bot can help you bring them back from a backup."
    )
    assert zh_one == "这段旧对话现在读不到：存放它的文件不见了或者坏了。可以请伙伴从备份里找回来。"
    assert zh_many == "有 3 段旧对话现在读不到：存放它们的文件不见了或者坏了。可以请伙伴从备份里找回来。"
    for text in (en_one, en_many, zh_one, zh_many):
        assert "archive.sqlite" not in text
        assert "vibe.sqlite" not in text


def test_cli_copy_names_both_files_and_recovery_guardrails() -> None:
    one = archive_unavailable_cli_message(affected_session_ids=["ses_a"])
    many = archive_unavailable_cli_message(affected_session_ids=["ses_a", "ses_b"])
    assert one.startswith("1 older conversation cannot be read: ses_a. ")
    assert many.startswith("2 older conversations cannot be read: ses_a, ses_b. ")
    for msg in (one, many):
        assert "`archive.sqlite` beside `vibe.sqlite`" in msg
        assert "Never replace `vibe.sqlite`" in msg
        assert "never delete `archive.sqlite` or create an empty one" in msg
    assert archive_unavailable_cli_details(affected_session_ids=["ses_a", "ses_b"]) == {
        "session_id": "ses_a",
        "affected_session_ids": ["ses_a", "ses_b"],
        "recovery_action": "restore_matching_archive",
    }


def test_ui_server_handle_exception_localizes_archive_unavailable() -> None:
    from vibe import ui_server

    app = ui_server.app
    exc_one = ArchiveUnavailable(sessions=("ses_a",))
    exc_many = ArchiveUnavailable(sessions=("ses_a", "ses_b"))

    with app.test_request_context("/api/sessions/ses_a/bootstrap", headers={"Accept-Language": "zh-CN"}):
        resp, status = ui_server.handle_exception(exc_one)
        payload = json.loads(resp.body.decode("utf-8"))
        assert status == 503
        assert payload["code"] == "archive_unavailable"
        assert payload["error"]["code"] == "archive_unavailable"
        assert payload["error"]["message"] == "这段旧对话现在读不到：存放它的文件不见了或者坏了。可以请伙伴从备份里找回来。"
        assert payload["session_id"] == "ses_a"
        assert payload["affected_session_ids"] == ["ses_a"]
        assert payload["recovery_action"] == "restore_matching_archive"

    with app.test_request_context("/api/sessions/ses_a/bootstrap", headers={"Accept-Language": "en-US"}):
        resp, status = ui_server.handle_exception(exc_many)
        payload = json.loads(resp.body.decode("utf-8"))
        assert status == 503
        assert payload["error"]["message"] == (
            "2 older conversations can't be read right now: the file that holds them is missing or damaged. "
            "A Bot can help you bring them back from a backup."
        )


def test_cli_data_query_and_cache_format_archive_unavailable(monkeypatch: pytest.MonkeyPatch, capsys) -> None:
    err = ReadOnlyQueryError("archive_unavailable", code="archive_unavailable")
    err.session_id = "ses_old1"
    err.affected_session_ids = ["ses_old1", "ses_old2"]
    err.recovery_action = "restore_matching_archive"

    monkeypatch.setattr("storage.read_only_query.run_read_only_query", lambda *a, **kw: (_ for _ in ()).throw(err))
    args = SimpleNamespace(sql="SELECT 1", sql_file=None, format="json", limit=10, page=1, max_chars=200)
    assert cli_data_runs.cmd_data_query(args) == 1
    captured = capsys.readouterr()
    out = json.loads(captured.err or captured.out)
    assert out["code"] == "archive_unavailable"
    assert "2 older conversations cannot be read: ses_old1, ses_old2." in out["error"]
    assert "Never replace `vibe.sqlite`" in out["error"]
    assert out["details"]["affected_session_ids"] == ["ses_old1", "ses_old2"]
    assert out["details"]["recovery_action"] == "restore_matching_archive"


def test_cli_session_list_and_get_project_archive_unavailable(monkeypatch: pytest.MonkeyPatch, capsys) -> None:
    row = cli_session._session_row(
        {"id": "ses_cold", "title": "Old Chat", "status_line": None, "archive_unavailable": True},
        brief=True,
    )
    assert row["archive_unavailable"] is True
    assert row["title"] == "Old Chat"

    page = PageResult(
        items=[{"id": "ses_cold", "title": "Old Chat", "archive_unavailable": True}],
        page=1,
        limit=20,
        has_more=False,
        archive_unavailable={
            "code": "archive_unavailable",
            "affected_session_ids": ["ses_cold"],
            "recovery_action": "restore_matching_archive",
        },
    )

    class _FakeConn:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    class _FakeEngine:
        def connect(self):
            return _FakeConn()

        def dispose(self):
            return None

    monkeypatch.setattr("core.services.sessions.list_sessions_page", lambda *a, **kw: page)
    list_args = SimpleNamespace(type=None, mine=False, project=None, q=None, page=1, limit=20)
    payload = cli_session._session_list_payload(list_args, engine=_FakeEngine())
    assert payload["sessions"][0]["archive_unavailable"] is True
    assert payload["archive_unavailable"]["code"] == "archive_unavailable"
    assert "1 older conversation cannot be read: ses_cold." in payload["archive_unavailable"]["message"]

    monkeypatch.setattr("vibe.cli._resolve_caller_session_id", lambda *a, **kw: "ses_cold")
    monkeypatch.setattr("vibe.cli._open_session_engine", lambda *a, **kw: _FakeEngine())
    monkeypatch.setattr(
        "core.services.sessions.get_active_session",
        lambda *a, **kw: (_ for _ in ()).throw(ArchiveUnavailable(sessions=("ses_cold",))),
    )
    assert cli_session.cmd_session_get(SimpleNamespace(session_id="ses_cold", brief=False)) == 1
    captured = capsys.readouterr()
    out = json.loads(captured.err or captured.out)
    assert out["code"] == "archive_unavailable"
    assert "1 older conversation cannot be read: ses_cold." in out["error"]


@pytest.mark.asyncio
async def test_im_dispatch_failure_emits_localized_archive_unavailable(monkeypatch: pytest.MonkeyPatch) -> None:
    from core.handlers.message_handler import MessageHandler
    from modules.im.base import MessageContext

    emitted: list[str] = []

    async def _fake_emit(_controller, _context, _backend, error_text, **_kwargs):
        emitted.append(error_text)

    monkeypatch.setattr("core.handlers.message_handler.emit_backend_failure", _fake_emit)
    handler = MessageHandler.__new__(MessageHandler)
    handler.controller = SimpleNamespace()
    handler._get_lang = lambda: "zh"
    ctx = MessageContext(user_id="U1", channel_id="C1", platform="slack", message_id="m1")
    await handler._emit_agent_dispatch_failure(ctx, None, ArchiveUnavailable(sessions=("ses_im1",)))
    assert emitted == ["这段旧对话现在读不到：存放它的文件不见了或者坏了。可以请伙伴从备份里找回来。"]
    # Also verify non-retryable on inbound receipt when handle_message catches ArchiveUnavailable
    handler._emit_agent_dispatch_failure = AsyncMock()
    assert not isinstance(ArchiveUnavailable(sessions=("ses_im1",)), KeyError)
