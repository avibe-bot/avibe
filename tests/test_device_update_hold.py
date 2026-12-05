"""Focused tests for declining later Avibe installs while a device cutover waits."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from core import device_channel_release
from core.update_checker import UpdateChecker, handle_update_button_click as slack_handle_update_button_click
from config.v2_config import UpdateConfig
from vibe import api, cli, device_cutover_handoff, device_update_hold, runtime, ui_server, upgrade


def _enable_switch(monkeypatch: pytest.MonkeyPatch, status: dict | None, *, cut_state: str = "pre_cut", token: str | None = "1700000000.0") -> None:
    monkeypatch.setattr(device_channel_release, "SHIPS_V1", True)
    monkeypatch.setattr(device_cutover_handoff, "local_status", lambda: status)
    monkeypatch.setattr(device_cutover_handoff, "_has_device_data", lambda: True)
    monkeypatch.setattr(device_cutover_handoff, "cut_state", lambda **_kw: cut_state)
    monkeypatch.setattr(runtime, "process_start_token", lambda _pid: token)


def test_update_hold_off_when_switch_is_false(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(device_channel_release, "SHIPS_V1", False)
    called = False

    def fail_if_called():
        nonlocal called
        called = True
        raise AssertionError("handoff must not be queried when SHIPS_V1 is False")

    monkeypatch.setattr(device_cutover_handoff, "local_status", fail_if_called)
    monkeypatch.setattr(device_cutover_handoff, "cut_state", fail_if_called)
    assert device_update_hold.update_hold() is None
    assert asyncio.run(device_update_hold.update_hold_async()) is None
    assert not called


def test_update_hold_none_when_switch_on_but_no_status_or_already_paired(monkeypatch: pytest.MonkeyPatch) -> None:
    _enable_switch(monkeypatch, None)
    assert device_update_hold.update_hold() is None

    _enable_switch(monkeypatch, {"reason": "waiting_for_previous_service"}, cut_state="paired")
    assert device_update_hold.update_hold() is None


def test_update_hold_names_process_only_when_verified_and_readable(monkeypatch: pytest.MonkeyPatch) -> None:
    status = {
        "reason": "waiting_for_previous_service",
        "last_observed_blocker": {
            "pid": 4242,
            "start": "1700000000.0",
            "label": "python main.py",
            "reason": "awaiting_exit",
        },
    }
    _enable_switch(monkeypatch, status, token="1700000000.0")
    assert device_update_hold.update_hold() == {
        "reason": "waiting_for_previous_service",
        "pid": 4242,
        "label": "python main.py",
    }

    # Dead / recycled PID -> omit pid and label
    _enable_switch(monkeypatch, status, token="1700009999.0")
    assert device_update_hold.update_hold() == {"reason": "waiting_for_previous_service"}

    # Unreadable labels -> omit pid and label
    for bad_label in ("command unreadable", "python command unreadable", "process command unreadable"):
        bad = {
            "reason": "waiting_for_previous_service",
            "last_observed_blocker": {
                "pid": 4242,
                "start": "1700000000.0",
                "label": bad_label,
                "reason": "argv_unavailable",
            },
        }
        _enable_switch(monkeypatch, bad, token="1700000000.0")
        assert device_update_hold.update_hold() == {"reason": "waiting_for_previous_service"}

    # Record conflict -> never names a process (top-level or nested blocker reason)
    for conflict in ("record_conflict", "partial_cut_record_conflict"):
        conflict_status = {
            "reason": conflict,
            "last_observed_blocker": {
                "pid": 4242,
                "start": "1700000000.0",
                "label": "python main.py",
                "reason": "record_conflict",
            },
        }
        _enable_switch(monkeypatch, conflict_status, token="1700000000.0")
        assert device_update_hold.update_hold() == {"reason": conflict}

    for top_reason, expected in (
        ("coverage_unknown", "record_conflict"),
        ("partial_cut_waiting_for_recovery", "partial_cut_record_conflict"),
    ):
        nested_conflict = {
            "reason": top_reason,
            "last_observed_blocker": {
                "pid": 4242,
                "start": "1700000000.0",
                "label": "python main.py",
                "reason": "record_conflict",
            },
        }
        _enable_switch(monkeypatch, nested_conflict, token="1700000000.0")
        assert device_update_hold.update_hold() == {"reason": expected}


def test_update_hold_preserved_when_cut_state_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(device_channel_release, "SHIPS_V1", True)
    monkeypatch.setattr(device_cutover_handoff, "local_status", lambda: {"reason": "registry_phase_unknown"})
    monkeypatch.setattr(device_cutover_handoff, "_has_device_data", lambda: True)
    monkeypatch.setattr(
        device_cutover_handoff,
        "cut_state",
        lambda **_kw: (_ for _ in ()).throw(device_cutover_handoff.InvalidCutoverState("unreadable")),
    )
    assert device_update_hold.update_hold() == {"reason": "registry_phase_unknown"}


def test_update_hold_async_fails_closed_on_timeout_or_exception_when_switch_on(monkeypatch: pytest.MonkeyPatch) -> None:
    import time

    monkeypatch.setattr(device_cutover_handoff, "_has_device_data", lambda: True)
    # Switch on + timeout on a populated home -> fail closed without naming a process
    monkeypatch.setattr(device_channel_release, "SHIPS_V1", True)
    monkeypatch.setattr(device_update_hold, "update_hold", lambda: time.sleep(0.2))
    assert asyncio.run(device_update_hold.update_hold_async(timeout=0.02)) == {"reason": "waiting_for_admission"}

    # Switch on + exception -> fail closed without naming a process
    monkeypatch.setattr(
        device_update_hold,
        "update_hold",
        lambda: (_ for _ in ()).throw(RuntimeError("boom")),
    )
    assert asyncio.run(device_update_hold.update_hold_async(timeout=0.5)) == {"reason": "waiting_for_admission"}

    # Switch off -> returns None without invoking update_hold
    monkeypatch.setattr(device_channel_release, "SHIPS_V1", False)
    assert asyncio.run(device_update_hold.update_hold_async(timeout=0.02)) is None


def test_python_install_edges_reread_hold_inside_upgrade_lock(monkeypatch: pytest.MonkeyPatch) -> None:
    from contextlib import nullcontext

    monkeypatch.setattr(upgrade, "is_desktop_managed_runtime", lambda *_a, **_kw: False)
    monkeypatch.setattr(api, "is_desktop_managed_runtime", lambda *_a, **_kw: False)
    monkeypatch.setattr(api.V2Config, "load", classmethod(lambda cls: SimpleNamespace(language="en")))
    monkeypatch.setattr(cli, "get_latest_version", lambda: {"error": None, "has_update": True, "latest": "9.9.9"})
    monkeypatch.setattr(cli, "cache_running_vibe_path", lambda: "/usr/local/bin/vibe")
    monkeypatch.setattr(cli, "_runtime_process_was_running", lambda: False)
    monkeypatch.setattr(api, "get_running_vibe_path", lambda: "/usr/local/bin/vibe")
    monkeypatch.setattr(api, "_runtime_process_was_running", lambda: False)
    monkeypatch.setattr(api, "get_build_identity", lambda: SimpleNamespace(kind="source"))
    monkeypatch.setattr(api, "get_version_info", lambda: {"latest": "9.9.9", "has_update": True, "error": None})

    plan = upgrade.UpgradePlan(command=["true"], env={}, method="pip", preflight_error=None)
    monkeypatch.setattr(upgrade, "build_upgrade_plan", lambda **_kw: plan)
    monkeypatch.setattr(api, "build_upgrade_plan", lambda **_kw: plan)
    monkeypatch.setattr(upgrade, "atomic_upgrade_lock", lambda *_a, **_kw: nullcontext())
    monkeypatch.setattr(api, "atomic_upgrade_lock", lambda *_a, **_kw: nullcontext())
    monkeypatch.setattr(upgrade, "restart_is_pending", lambda: False)
    monkeypatch.setattr(api, "restart_is_pending", lambda: False)
    monkeypatch.setattr(upgrade, "record_install_locked", lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("must not record")))
    monkeypatch.setattr(api, "record_install_locked", lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("must not record")))
    monkeypatch.setattr(upgrade, "execute_upgrade_plan", lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("must not execute")))
    monkeypatch.setattr(api, "execute_upgrade_plan", lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("must not execute")))

    # cmd_upgrade: None on initial check, hold appears before lock edge
    calls = iter([None, {"reason": "waiting_for_previous_service"}])
    monkeypatch.setattr(device_update_hold, "update_hold", lambda: next(calls))
    assert cli.cmd_upgrade() == 2

    # do_upgrade: None on initial check, hold appears before lock edge
    calls = iter([None, {"reason": "waiting_for_previous_service"}])
    monkeypatch.setattr(device_update_hold, "update_hold", lambda: next(calls))
    res = api.do_upgrade(target_version="9.9.9")
    assert res["ok"] is False
    assert res["code"] == "update_held_by_cutover"


def test_cmd_upgrade_declines_before_lookup_or_plan(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setattr(upgrade, "is_desktop_managed_runtime", lambda *_a, **_kw: False)
    monkeypatch.setattr(cli, "get_latest_version", lambda: (_ for _ in ()).throw(AssertionError("must not look up version")))
    monkeypatch.setattr(upgrade, "build_upgrade_plan", lambda **_kw: (_ for _ in ()).throw(AssertionError("must not plan")))
    monkeypatch.setattr(upgrade, "execute_upgrade_plan", lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("must not execute")))

    _enable_switch(
        monkeypatch,
        {
            "reason": "waiting_for_previous_service",
            "last_observed_blocker": {
                "pid": 4242,
                "start": "1700000000.0",
                "label": "python main.py",
                "reason": "awaiting_exit",
            },
        },
    )
    assert cli.cmd_upgrade() == 2
    out = capsys.readouterr().out
    assert out.splitlines()[-3:] == [
        "Quit the program below, or restart this computer, then run `vibe upgrade` again.",
        "The update was not installed and nothing was changed: the last update hasn't finished, and Avibe is waiting for that program to exit.",
        "python main.py (PID 4242)",
    ]

    # Record conflict variant
    _enable_switch(monkeypatch, {"reason": "record_conflict"})
    assert cli.cmd_upgrade() == 2
    out = capsys.readouterr().out
    assert out.splitlines()[-2:] == [
        "Restart this computer, then run `vibe upgrade` again.",
        "The update was not installed and nothing was changed: the last update hasn't finished.",
    ]

    # Unnamed waiting variant
    _enable_switch(monkeypatch, {"reason": "coverage_unknown"})
    assert cli.cmd_upgrade() == 2
    out = capsys.readouterr().out
    assert out.splitlines()[-2:] == [
        "Run `vibe restart`; if it is still the same, restart this computer, then run `vibe upgrade` again.",
        "The update was not installed and nothing was changed: the last update hasn't finished.",
    ]


def test_do_upgrade_declines_without_planning_or_state(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(api, "is_desktop_managed_runtime", lambda *_a, **_kw: False)
    monkeypatch.setattr(api, "build_upgrade_plan", lambda **_kw: (_ for _ in ()).throw(AssertionError("must not plan")))
    monkeypatch.setattr(api, "execute_upgrade_plan", lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("must not execute")))
    monkeypatch.setattr(api, "record_install_locked", lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("must not record install")))
    monkeypatch.setattr(api.V2Config, "load", classmethod(lambda cls: SimpleNamespace(language="en")))

    _enable_switch(
        monkeypatch,
        {
            "reason": "waiting_for_previous_service",
            "last_observed_blocker": {
                "pid": 4242,
                "start": "1700000000.0",
                "label": "python main.py",
                "reason": "awaiting_exit",
            },
        },
    )
    res = api.do_upgrade(target_version="9.9.9")
    assert res["ok"] is False
    assert res["code"] == "update_held_by_cutover"
    assert res["restarting"] is False
    assert res["update_hold"] == {"reason": "waiting_for_previous_service", "pid": 4242, "label": "python main.py"}
    assert res["upgrade_result"]["state"] == "update_held_by_cutover"
    assert res["upgrade_result"]["pid"] == 4242
    assert res["upgrade_result"]["label"] == "python main.py"


@pytest.mark.parametrize('switched', [False, True], ids=['released', 'switched-no-responder'])
def test_version_without_a_serving_device_generation(monkeypatch, switched):
    # A UI can accept a request without any paired, staged controller behind it.
    # Preserve the ordinary version fields; an absent key means legacy to the phone.
    ordinary = {'current': 'fixture', 'latest': 'fixture', 'has_update': False}
    monkeypatch.setattr(api, 'get_version_info', lambda: ordinary.copy())
    monkeypatch.setattr(device_channel_release, 'SHIPS_V1', switched)
    response = ui_server.app.test_client().get('/api/version', base_url='http://127.0.0.1:5123')
    assert response.status_code == 200
    payload = response.get_json()
    if switched:
        assert type(payload.get('device_channel')) is int and payload.pop('device_channel') == 0
        assert 'no-store' in response.headers['Cache-Control']
        assert int(response.headers['Retry-After']) > 0
    else:
        assert 'device_channel' not in payload
    assert payload == ordinary


def test_get_version_info_omits_update_hold_when_clear_and_includes_when_held(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(api, "is_desktop_managed_runtime", lambda *_a, **_kw: False)
    monkeypatch.setattr(api, "get_build_identity", lambda: SimpleNamespace(kind="package", as_dict=lambda: {"kind": "package"}))
    monkeypatch.setattr(api, "get_latest_version_info", lambda *_a, **_kw: {"current": "3.2.10", "latest": "3.2.11", "has_update": True, "error": None})
    monkeypatch.setattr(api, "install_snapshot", lambda _v: (None, None))
    monkeypatch.setattr(api, "prerelease_updates_enabled", lambda: False)
    monkeypatch.setattr(api.V2Config, "load", classmethod(lambda cls: SimpleNamespace(update=SimpleNamespace(auto_update=True))))

    monkeypatch.setattr(device_channel_release, "SHIPS_V1", False)
    plain = api.get_version_info()
    assert "update_hold" not in plain

    _enable_switch(monkeypatch, {"reason": "coverage_unknown"})
    held = api.get_version_info()
    assert held["update_hold"] == {"reason": "coverage_unknown"}


def test_auto_updater_defers_silently_without_notice_or_block_record(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    monkeypatch.setattr("config.paths.get_config_path", lambda: tmp_path / "missing.json")
    monkeypatch.setattr("core.update_checker.UpdateState._get_path", staticmethod(lambda: tmp_path / "update_state.json"))
    controller = SimpleNamespace(config=SimpleNamespace(language="en", platform="slack"))
    checker = UpdateChecker(controller, UpdateConfig(auto_update=True, notify_admins=True, check_interval_minutes=60, idle_minutes=30))
    checker._reconcile_managed_dependencies = AsyncMock()
    checker._reconcile_backend_auto_updates = AsyncMock()
    checker._send_update_notification = AsyncMock(side_effect=AssertionError("must not notify while held"))
    checker._perform_update = AsyncMock(side_effect=AssertionError("must not update while held"))
    monkeypatch.setattr(
        "core.update_checker._fetch_pypi_version_sync",
        lambda announced_only=True: {"current": "3.2.10", "latest": "3.2.11", "has_update": True, "error": None, "announced": True},
    )

    _enable_switch(monkeypatch, {"reason": "waiting_for_previous_service"})
    asyncio.run(checker._do_check())

    assert checker.state.notified_version is None
    assert checker.state.blocked_auto_update_version is None
    checker._send_update_notification.assert_not_called()
    checker._perform_update.assert_not_called()

    # Once hold clears, next tick proceeds normally
    _enable_switch(monkeypatch, None)
    checker._send_update_notification = AsyncMock(return_value=True)
    checker._is_idle = lambda: False
    asyncio.run(checker._do_check())
    checker._send_update_notification.assert_awaited_once_with("3.2.10", "3.2.11")


def test_im_update_now_buttons_reply_with_hold_sentence_and_skip_install(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    monkeypatch.setattr("core.update_checker.UpdateState._get_path", staticmethod(lambda: tmp_path / "update_state.json"))
    im_client = SimpleNamespace(edit_message=AsyncMock(), send_message=AsyncMock(), web_client=SimpleNamespace(chat_update=AsyncMock()))
    controller = SimpleNamespace(
        config=SimpleNamespace(language="zh", platform="slack"),
        get_im_client_for_context=lambda _ctx: im_client,
        _get_im_client_for_platform=lambda _p: im_client,
    )
    checker = UpdateChecker(controller, UpdateConfig())
    controller.update_checker = checker
    checker._perform_update = AsyncMock(side_effect=AssertionError("must not perform update while held"))

    _enable_switch(
        monkeypatch,
        {
            "reason": "waiting_for_previous_service",
            "last_observed_blocker": {
                "pid": 4242,
                "start": "1700000000.0",
                "label": "python main.py",
                "reason": "awaiting_exit",
            },
        },
    )
    ctx = SimpleNamespace(channel_id="c1", message_id="m1", platform="discord", platform_specific={})
    asyncio.run(checker.handle_update_button_click(ctx, target_version="3.2.11"))
    im_client.edit_message.assert_awaited_once()
    reply_text = im_client.edit_message.await_args.kwargs["text"]
    assert "python main.py (PID 4242)" in reply_text
    assert "再点一次“立即更新”" in reply_text
    keyboard = im_client.edit_message.await_args.kwargs["keyboard"]
    assert keyboard.buttons[0][0].callback_data == "vibe_update_now:3.2.11"

    asyncio.run(
        slack_handle_update_button_click(
            controller,
            {"channel": {"id": "c1"}, "message": {"ts": "m1"}, "actions": [{"value": "3.2.11"}]},
        )
    )
    im_client.web_client.chat_update.assert_awaited_once()
    slack_text = im_client.web_client.chat_update.await_args.kwargs["text"]
    assert "python main.py (PID 4242)" in slack_text
    assert "再点一次“立即更新”" in slack_text
    slack_blocks = im_client.web_client.chat_update.await_args.kwargs["blocks"]
    assert slack_blocks[1]["type"] == "actions"
    assert slack_blocks[1]["elements"][0]["action_id"] == "vibe_update_now"
    assert slack_blocks[1]["elements"][0]["value"] == "3.2.11"


def test_ui_server_endpoints_idle_desktop_request_and_upgrade(monkeypatch: pytest.MonkeyPatch) -> None:
    from tests.ui_server_test_helpers import csrf_headers

    client = ui_server.app.test_client()
    base_url = "http://127.0.0.1:5123"
    headers = csrf_headers(client, base_url)

    # 1. Idle endpoint byte-identical when switch off
    monkeypatch.setattr(device_channel_release, "SHIPS_V1", False)
    monkeypatch.setattr("vibe.internal_client.desktop_update_idle", AsyncMock(return_value={"idle_seconds": 1800}))
    r_off = client.get("/api/desktop/update/idle", base_url=base_url)
    assert r_off.status_code == 200
    assert r_off.get_json() == {"idle_seconds": 1800}

    # 2. Idle endpoint with hold returns idle_seconds=0 + update_hold without calling controller
    monkeypatch.setattr(
        "vibe.internal_client.desktop_update_idle",
        AsyncMock(side_effect=AssertionError("controller must not be called when held")),
    )
    _enable_switch(monkeypatch, {"reason": "coverage_unknown"})
    r_hold = client.get("/api/desktop/update/idle", base_url=base_url)
    assert r_hold.status_code == 200
    assert r_hold.get_json() == {"idle_seconds": 0, "update_hold": {"reason": "coverage_unknown"}}

    # 3. POST /api/desktop/update/request declines with 409 before mailbox write
    monkeypatch.setattr(upgrade, "is_desktop_managed_runtime", lambda *_a, **_kw: True)
    monkeypatch.setattr(
        "vibe.desktop_update_request.create_or_reuse_desktop_update_request",
        lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("must not write mailbox")),
    )
    r_req = client.post(
        "/api/desktop/update/request",
        json={"target_version": "3.2.11", "confirm_interrupt": True},
        headers=headers,
        base_url=base_url,
    )
    assert r_req.status_code == 409
    body = r_req.get_json()
    assert body["ok"] is False
    assert body["error"] == "update_held_by_cutover"
    assert body["update_hold"] == {"reason": "coverage_unknown"}
    assert body["upgrade_result"]["state"] == "update_held_by_cutover"

    # 4. POST /api/upgrade declines directly from observed hold without calling count_upgrade_interruptions or do_upgrade
    monkeypatch.setattr(upgrade, "is_desktop_managed_runtime", lambda *_a, **_kw: False)
    monkeypatch.setattr(api, "is_desktop_managed_runtime", lambda *_a, **_kw: False)
    monkeypatch.setattr(api.V2Config, "load", classmethod(lambda cls: SimpleNamespace(language="en")))
    monkeypatch.setattr(
        "vibe.upgrade_interruptions.count_upgrade_interruptions",
        AsyncMock(side_effect=AssertionError("must not count interruptions when held")),
    )
    monkeypatch.setattr(
        api,
        "do_upgrade",
        lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("must not invoke do_upgrade on held branch")),
    )
    r_upg = client.post(
        "/api/upgrade",
        json={"target_version": "3.2.11", "confirm_interrupt": False},
        headers=headers,
        base_url=base_url,
    )
    assert r_upg.status_code == 200
    upg = r_upg.get_json()
    assert upg["ok"] is False
    assert upg["code"] == "update_held_by_cutover"
    assert upg["upgrade_result"]["state"] == "update_held_by_cutover"

    # The same hold cannot supersede a permanent installation refusal.
    monkeypatch.setattr(upgrade, "windows_pip_self_update_blocked", lambda: True)
    blocked = client.post(
        "/api/upgrade", json={"target_version": "3.2.11", "confirm_interrupt": False},
        headers=headers, base_url=base_url,
    )
    assert blocked.status_code == 200
    assert blocked.get_json() == api.self_update_refusal()
    assert blocked.get_json()["code"] == "windows_pip_install"
