"""`vibe device` against a double of the device service (docs/plans/device-channel.md).

The CLI owns every Agent-facing string; the service returns facts. These tests pin
the facts -> output mapping at that boundary: parsing, envelopes, and `next`.
"""

import json
import shlex

import pytest

from vibe import cli, cli_device


class Refusal(Exception):
    def __init__(self, code, **details):
        super().__init__(code)
        self.code = code
        self.details = details


class FakeService:
    """Records calls; each method returns or raises what the test queued for it."""

    def __init__(self, **answers):
        self.answers = answers
        self.calls = []
        self.gate_calls = 0
        self.outputs = 0

    def invocation(self):
        return "ctx"

    def run_with_output(self, write, command, *args, **kwargs):
        # The real wrapper settles an owed callback only once ``write`` has returned.
        response = command(*args, **kwargs)
        write(response)
        self.outputs += 1
        return "not for printing"

    def __getattr__(self, name):
        def call(*args, **kwargs):
            self.calls.append((name, args[1:], kwargs))
            answer = self.answers[name]
            if isinstance(answer, Exception):
                raise answer
            return answer(*args, **kwargs) if callable(answer) else answer

        return call


def run(monkeypatch, capsys, line, service, *, health_refused=False):
    monkeypatch.setattr(cli_device, "_service", lambda: service)

    def gate():
        service.gate_calls += 1
        if health_refused:
            raise Refusal(cli_device.HEALTH_REFUSED)

    monkeypatch.setattr(cli_device, "_health_gate", lambda: gate)
    args = cli.build_parser().parse_args(shlex.split(line)[1:])
    code = cli_device.cmd_device(args)
    out = capsys.readouterr()
    return code, json.loads(out.out or out.err), out


def request(**fields):
    return {"request": {"id": "dreq_" + "0" * 32, "device_id": "dev_1", "device": "My iPhone", **fields}}


def test_success_and_error_use_the_standard_envelope(monkeypatch, capsys):
    service = FakeService(list_items={"items": []}, create_request=Refusal("device_required", candidates=[
        {"id": "dev_1", "name": "My iPhone"}, {"id": "dev_2", "name": "Work iPhone"}]))

    code, body, out = run(monkeypatch, capsys, "vibe device alarm list", service)
    assert (code, body, out.err) == (0, {"schema_version": 1, "ok": True, "kind": "device_items", "items": []}, "")

    code, body, out = run(monkeypatch, capsys, "vibe device alarm create --title 'Wake up' --at 2026-12-01T07:00",
                          service)
    assert code == 1 and out.out == ""
    assert {key: body[key] for key in ("schema_version", "ok", "kind", "code")} == {
        "schema_version": 1, "ok": False, "kind": "error", "code": "device_required"}
    assert "dev_1 (My iPhone), dev_2 (Work iPhone)" in body["next"] and "--device ID" in body["next"]
    assert body["candidates"][1]["id"] == "dev_2"
    # The CLI passes the user's words; the service resolves the device's clock and zone.
    assert service.calls[-1] == ("create_request", ("alarm.create", {"title": "Wake up", "at": "2026-12-01T07:00"}),
                                 {"device": None, "wait": 20.0})


@pytest.mark.parametrize(
    ("capability", "fields", "expected"),
    [
        ("alarm", {"operation": "alarm.create", "state": "waiting_for_device", "notified": True},
         "was sent a notification; the user taps it"),
        ("alarm", {"operation": "alarm.create", "state": "waiting_for_device", "notified": False},
         "Ask the user to open Avibe on My iPhone"),
        ("reminder", {"operation": "reminder.create", "state": "waiting_for_user", "notified": True},
         "The user confirms on My iPhone"),
        ("alarm", {"operation": "alarm.cancel", "state": "waiting_for_device", "notified": False},
         "stays set until My iPhone receives the cancel"),
        ("alarm", {"operation": "alarm.cancel", "state": "expired", "notified": False},
         "expired before it started the removal, so the item keeps its state"),
        ("alarm", {"operation": "alarm.create", "state": "declined", "reason": "permission_denied", "notified": True},
         "iOS Settings > Avibe"),
        ("reminder", {"operation": "reminder.create", "state": "failed", "reason": "app_update_required",
                      "notified": False}, "update the Avibe App on My iPhone"),
        ("health", {"operation": "health.connect", "state": "waiting_for_user", "notified": True},
         "chooses in iOS what to share"),
        ("alarm", {"operation": "alarm.create", "state": "done", "notified": True}, None),
        ("alarm", {"operation": "alarm.create", "state": "canceled", "reason": "withdrawn", "notified": False}, None),
        ("alarm", {"operation": "alarm.create", "state": "canceled", "reason": "link_revoked", "notified": False},
         "connection to Avibe ended"),
        ("alarm", {"operation": "alarm.create", "state": "done", "notified": True, "item_state": "unknown",
                   "capability": "alarm"}, "Nothing new was created"),
        ("reminder", {"operation": "reminder.create", "state": "waiting_for_user", "notified": True,
                      "item_state": "canceling", "capability": "reminder"}, "`vibe device reminder list`"),
    ],
)
def test_request_next_follows_state_reason_and_delivery(capability, fields, expected):
    shown = cli_device.present_request({"capability": capability, "device": "My iPhone", **fields})
    if expected is None:
        assert "next" not in shown
    else:
        assert expected in shown["next"]


def test_every_unfinished_request_has_a_next():
    """A state the Agent cannot act on alone must always say what to do (#4510)."""

    for capability in cli_device.CAPABILITIES:
        for action in ("create", "cancel", "connect", "refresh"):
            for state in ("waiting_for_device", "waiting_for_user"):
                for notified in (True, False):
                    text = cli_device.next_for_request(capability, {
                        "operation": f"{capability.name}.{action}", "state": state, "notified": notified})
                    assert text and "{" not in text, (capability.name, action, state, notified)


def test_create_echoes_the_resolved_clock_time_in_the_device_zone(monkeypatch, capsys):
    service = FakeService(create_request=request(
        capability="alarm", operation="alarm.create", state="waiting_for_user", notified=True,
        title="Wake up", fire_at="2026-11-30T23:00:00.000Z", time_zone="Asia/Shanghai"))
    _code, body, _ = run(monkeypatch, capsys, "vibe device alarm create --title 'Wake up' --at 2026-12-01T07:00",
                         service)
    assert body["request"]["at"] == "2026-12-01T07:00+08:00"
    assert body["request"]["time_zone"] == "Asia/Shanghai"


@pytest.mark.parametrize(
    ("capability", "code", "reason", "expected"),
    [
        ("alarm", "item_not_found", None, "delete it in Clock on their phone"),
        ("reminder", "item_not_found", None, "delete it in Reminders on their phone"),
        ("health", "instance_eligibility_unavailable", "legacy_owner_unproven", "disconnect --erase`, then"),
        ("alarm", "instance_eligibility_unavailable", "legacy_owner_unproven", "nothing was sent; stored data is kept"),
        ("health", "health_read_changed", None, "still arriving on this instance; nothing failed"),
        ("alarm", "device_not_linked", None, "open this instance once in Avibe"),
        ("alarm", "link_revoked", None, "Do not retry or switch phones"),
        ("reminder", "app_update_required", None, "update the Avibe App on that iPhone"),
        ("reminder", "execution_unknown", None, "Run `vibe device reminder list` before anything else"),
        ("alarm", "a_code_added_later", None, "It did not go through (a_code_added_later)"),
    ],
)
def test_error_next_follows_code_reason_and_capability(capability, code, reason, expected):
    fields = {"reason": reason} if reason else {}
    text = cli_device.next_for_error(cli_device._BY_NAME[capability], code, fields)
    assert expected in text and "{" not in text


@pytest.mark.parametrize(
    ("line", "window"),
    [
        ("vibe device health read", {"period": "today"}),
        ("vibe device health read --period last7d", {"period": "last7d"}),
        ("vibe device health read --from 2026-01-01 --to 2026-11-29 --by month",
         {"start": "2026-01-01", "end": "2026-11-29"}),
        ("vibe device health read --from 2026-11-02 --to 2026-11-01", "invalid_window"),
        ("vibe device health read --from 2026-11-01", "invalid_window"),
        ("vibe device health read --to 2026-11-01", "invalid_window"),
        ("vibe device health read --from 2026-13-01 --to 2026-13-02", "invalid_window"),
        ("vibe device health read --metric steps,pulse", "invalid_metric"),
        ("vibe device health read --max-age soon", "invalid_max_age"),
    ],
)
def test_health_read_window_is_checked_before_the_service_runs(monkeypatch, capsys, line, window):
    service = FakeService(health_read={"metrics": {}})
    code, body, _ = run(monkeypatch, capsys, line, service)
    if isinstance(window, str):
        assert (code, body["code"], service.calls) == (1, window, [])
        assert body["next"]
    else:
        name, (metrics,), kwargs = service.calls[0]
        assert name == "health_read" and metrics and kwargs == {**window, "by": "month" if "--by" in line else None,
                                                                 "max_age": None}


def test_refresh_returns_stored_data_with_the_unfinished_refresh(monkeypatch, capsys):
    service = FakeService(
        create_request=request(capability="health", operation="health.refresh", state="waiting_for_device",
                               notified=False),
        health_read={"metrics": {"steps": {"items": [], "confirmation_required": False}}},
    )
    _code, body, _ = run(monkeypatch, capsys,
                         "vibe device health read --metric steps --refresh --wait 0", service)
    assert [call[0] for call in service.calls] == ["create_request", "health_read"]
    assert service.calls[0][1] == ("health.refresh", {"metrics": ["steps"]})
    assert "say how old it is" in body["refresh"]["next"]


def test_erase_with_a_device_is_refused_before_any_service_call(monkeypatch, capsys):
    service = FakeService(erase_health={}, disconnect_health={})
    code, body, _ = run(monkeypatch, capsys, "vibe device health disconnect --erase --device dev_1", service)
    assert (code, body["code"], service.calls) == (1, "erase_is_all_devices", [])
    assert "--device ID" in body["next"]
    run(monkeypatch, capsys, "vibe device health disconnect --device dev_1", service)
    run(monkeypatch, capsys, "vibe device health disconnect --erase", service)
    assert [(name, kwargs) for name, _args, kwargs in service.calls] == [
        ("disconnect_health", {"device": "dev_1"}), ("erase_health", {})]


def test_device_list_says_what_each_device_needs(monkeypatch, capsys):
    service = FakeService(list_devices={"devices": [
        {"id": "dev_1", "name": "My iPhone", "kind": "iphone", "reach": "push",
         "capabilities": {"alarm": "needs_permission", "reminder": "ready", "health": "not_connected"}},
        {"id": "dev_2", "name": "Old iPhone", "kind": "iphone", "reach": "none", "linked": False,
         "reason": "link_exists", "capabilities": {}},
        {"id": "dev_3", "name": "Work iPhone", "kind": "iphone", "reach": "none", "linked": False,
         "capabilities": {}},
        {"id": "dev_host", "name": "MacBook", "kind": "mac", "host": True, "reach": "live",
         "capabilities": {"computer-use": "ready"}},
    ]})
    _code, body, _ = run(monkeypatch, capsys, "vibe device list", service)
    phone, old, work, host = body["devices"]
    assert "iOS Settings > Avibe" in phone["next"] and "vibe device health connect" in phone["next"]
    assert "sign Old iPhone out under Settings > Devices" in old["next"]
    assert "open this instance once in Avibe on Work iPhone" in work["next"]
    assert "next" not in host and "next" not in body

    _code, body, _ = run(monkeypatch, capsys, "vibe device list",
                         FakeService(list_devices={"devices": [{"id": "dev_host", "kind": "mac", "capabilities": {}}]}))
    assert "installs the Avibe App" in body["next"]


@pytest.mark.parametrize(("command", "replacement"), [("schedule", "vibe device alarm"), ("mobile", "vibe device health")])
def test_removed_commands_fail_with_one_line_naming_vibe_device(monkeypatch, capsys, command, replacement):
    monkeypatch.setattr("sys.argv", ["vibe", command, "create"])
    with pytest.raises(SystemExit) as exit_info:
        cli.main()
    err = capsys.readouterr().err
    assert exit_info.value.code == 2 and err.count("\n") == 1
    body = json.loads(err)
    assert body["code"] == "command_removed" and replacement in body["next"]


def test_health_refusal_comes_first_and_carries_only_products_sentence(monkeypatch, capsys):
    """A non-owner identity gets one fixed answer, before any Health work, whatever exists."""

    lines = ["vibe device health read", "vibe device health status", "vibe device health connect",
             "vibe device health disconnect", "vibe device health disconnect --erase"]
    for line in lines:
        service = FakeService()
        code, body, _ = run(monkeypatch, capsys, line, service, health_refused=True)
        assert code == 1 and body["error"] == "Health commands are not available with this account on this instance."
        assert body["next"] == ("Tell the user plainly that Health on this Avibe is used from its owner's account. "
                                "Do not suggest a workaround.")
        assert set(body) == {"schema_version", "ok", "kind", "code", "error", "next"}
        # Nothing that reads or changes Health ran.
        assert (service.gate_calls, service.calls) == (1, []), line
    # The service refuses a Health request for the same caller; the CLI renders the same two texts.
    service = FakeService(cancel_request=Refusal(cli_device.HEALTH_REFUSED))
    _code, body, _ = run(monkeypatch, capsys, "vibe device request cancel dreq_1", service)
    assert body["error"].startswith("Health commands are not available") and service.gate_calls == 0


def test_a_refused_account_gets_the_health_refusal_before_parsing(monkeypatch, capsys):
    """Even a malformed Health command answers only Product's sentence to a refused account."""

    from core import mobile_health_authority as authority

    def refuse():
        raise authority.MobileError(authority.HEALTH_AUTHORITY_REQUIRED, 403)

    monkeypatch.setattr(authority, "resolve_health_command_context", refuse)
    monkeypatch.setattr("sys.argv", ["vibe", "device", "health", "read", "--period", "nonsense"])
    with pytest.raises(SystemExit) as exit_info:
        cli.main()
    body = json.loads(capsys.readouterr().err)
    assert exit_info.value.code == 1
    assert (body["code"], body["error"], body["next"]) == (
        authority.HEALTH_AUTHORITY_REQUIRED, authority.HEALTH_AUTHORITY_MESSAGE, authority.HEALTH_AUTHORITY_NEXT)


@pytest.mark.parametrize(
    ("line", "answer", "owes_output"),
    [
        ("vibe device alarm create --title 'Wake up' --at 2026-12-01T07:00", "create_request", True),
        ("vibe device reminder cancel dreq_1 --wait 30", "cancel_item", True),
        ("vibe device request wait dreq_1", "wait_request", True),
        ("vibe device health connect", "create_request", True),
        ("vibe device request show dreq_1", "show_request", False),
        ("vibe device alarm list", "list_items", False),
    ],
)
def test_calls_that_may_owe_a_callback_write_their_output_through_the_service(monkeypatch, capsys, line, answer,
                                                                                owes_output):
    """The service settles a callback only when the command's own output was written (#4570)."""

    shape = {"list_items": {"items": []}}.get(answer) or request(
        capability="alarm", operation="alarm.create", state="done", notified=True)
    service = FakeService(**{answer: shape})
    code, body, out = run(monkeypatch, capsys, line, service)
    assert code == 0 and body["ok"] and "not for printing" not in out.out
    assert service.outputs == (1 if owes_output else 0)
