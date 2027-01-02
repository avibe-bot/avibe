"""`vibe device` against a double of the device service (docs/plans/device-channel.md).

The CLI owns every Agent-facing string; the service returns facts. These tests pin
the facts -> output mapping at that boundary: parsing, envelopes, and `next`.
"""

import json
import shlex

import pytest

from vibe import cli, cli_device_channel as cli_device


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


def run(monkeypatch, capsys, line, service):
    monkeypatch.setattr(cli_device, "_service", lambda: service)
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
    assert (code, out.err) == (0, "")
    assert {key: body[key] for key in ("schema_version", "ok", "kind", "items")} == {
        "schema_version": 1, "ok": True, "kind": "device_items", "items": []}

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
         "Sent to My iPhone as a notification; the user taps it"),
        ("alarm", {"operation": "alarm.create", "state": "waiting_for_device", "notified": False},
         "Ask the user to open Avibe on My iPhone"),
        ("reminder", {"operation": "reminder.create", "state": "waiting_for_user", "notified": True},
         "The user confirms on My iPhone"),
        ("alarm", {"operation": "alarm.cancel", "state": "waiting_for_device", "notified": False},
         "stays set until My iPhone receives the cancel"),
        ("alarm", {"operation": "alarm.cancel", "state": "expired", "notified": False},
         "expired before it started the removal, so the item keeps its state: see `vibe device alarm list`"),
        ("alarm", {"operation": "alarm.create", "state": "declined", "reason": "permission_denied", "notified": True},
         "iOS Settings > Avibe"),
        ("reminder", {"operation": "reminder.create", "state": "failed", "reason": "app_update_required",
                      "notified": False}, "My iPhone needs the newer Avibe App; tell the user to update it"),
        ("health", {"operation": "health.connect", "state": "waiting_for_user", "notified": True},
         "chooses in iOS what to share"),
        ("alarm", {"operation": "alarm.create", "state": "done", "notified": True}, None),
        ("alarm", {"operation": "alarm.create", "state": "canceled", "notified": False},
         "check `vibe device alarm list` before telling the user whether it is still there"),
        ("alarm", {"operation": "alarm.create", "state": "failed", "notified": False},
         "may have set it anyway: check `vibe device alarm list`"),
        ("reminder", {"operation": "reminder.create", "state": "expired", "notified": True},
         "may still have set it: check `vibe device reminder list`"),
        ("health", {"operation": "health.refresh", "state": "failed", "notified": False}, "It did not happen. Tell"),
        ("alarm", {"operation": "alarm.cancel", "state": "waiting_for_device", "notified": False},
         "Ask the user to open Avibe on My iPhone if they want it removed sooner"),
        ("alarm", {"operation": "alarm.cancel", "state": "waiting_for_user", "notified": False},
         "it stays set until the cancel finishes"),
        ("health", {"operation": "health.connect", "state": "canceled", "reason": "withdrawn", "notified": True},
         "Health may still be connected: check `vibe device health status`"),
        ("health", {"operation": "health.connect", "state": "failed", "reason": "link_revoked", "notified": False},
         "the data on this instance stays"),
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
        ("alarm", "item_not_found", None, "it may still exist in Clock on a phone"),
        ("reminder", "item_not_found", None, "it may still exist in Reminders on a phone"),
        ("health", "instance_eligibility_unavailable", "legacy_owner_unproven", "disconnect --erase`, then"),
        ("alarm", "instance_eligibility_unavailable", "legacy_owner_unproven", "if it fails again, tell the user"),
        ("health", "health_read_changed", None, "still arriving on this instance; nothing failed"),
        ("alarm", "device_not_linked", None, "open this instance once in Avibe"),
        ("alarm", "link_revoked", None, "to use that iPhone again, they sign in"),
        ("health", "link_revoked", None, "connected again from a linked phone"),
        ("reminder", "app_update_required", None, "The iPhone named in --device needs the newer Avibe App"),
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


class CodedError(Exception):
    def __init__(self, code):
        super().__init__(code)
        self.code = code


def test_refresh_accepted_then_read_fails_shows_both(monkeypatch, capsys):
    service = FakeService(
        create_request=request(capability="health", operation="health.refresh", state="waiting_for_device",
                               notified=False),
        health_read=CodedError("private_storage_unavailable"),
    )
    code, body, _ = run(monkeypatch, capsys, "vibe device health read --metric steps --refresh --wait 0", service)
    assert code == 0 and body["ok"]
    assert body["refresh"]["id"] and body["refresh"]["state"] == "waiting_for_device"
    assert body["read_error"]["code"] == "private_storage_unavailable"
    assert "accepted" in body["next"] and "do not send another" in body["next"]
    assert "nothing was sent" not in body["next"].lower() and "say how old" not in body["refresh"]["next"]
    # Without a refresh the read failure is still the whole answer.
    plain = FakeService(health_read=CodedError("private_storage_unavailable"))
    code, body, _ = run(monkeypatch, capsys, "vibe device health read --metric steps", plain)
    assert code == 1 and body["code"] == "private_storage_unavailable"


def test_commands_on_an_existing_request_do_not_promise_this_session_a_callback(monkeypatch, capsys):
    pending = request(capability="alarm", operation="alarm.create", state="waiting_for_device", notified=False)
    service = FakeService(show_request=pending, wait_request=pending, cancel_request=pending,
                          create_request=pending)
    for line in ("vibe device request show dreq_1", "vibe device request wait dreq_1 --wait 0",
                 "vibe device request cancel dreq_1"):
        _code, body, _ = run(monkeypatch, capsys, line, service)
        text = body["request"]["next"]
        assert "The Session that made this request (not necessarily this one) is called back" in text, line
        assert "This Session" not in text, line
    _code, body, _ = run(monkeypatch, capsys,
                         "vibe device alarm create --title x --at 2099-01-01T08:00 --time-zone UTC", service)
    assert "This Session is called back" in body["request"]["next"]


def test_observer_text_says_what_to_do_and_the_cleanup_it_made_is_called_back_here(monkeypatch, capsys):
    pending = request(capability="alarm", operation="alarm.create", state="waiting_for_device", notified=False)
    _code, body, _ = run(monkeypatch, capsys, "vibe device request show dreq_1", FakeService(show_request=pending))
    tail = "nothing will call this one back: check later with `vibe device request show " + "dreq_" + "0" * 32 + "`."
    assert body["request"]["next"].endswith(tail)
    # A text with no callback promise gets no tail.
    done = request(capability="alarm", operation="alarm.create", state="declined", notified=False)
    _code, body, _ = run(monkeypatch, capsys, "vibe device request show dreq_1", FakeService(show_request=done))
    assert "call this one back" not in body["request"]["next"]
    # The removal that `request cancel` creates is made by this Session, so its callback does come here.
    canceled = {"request": {**pending["request"], "state": "canceled", "reason": "withdrawn"},
                "cleanup_request": {**pending["request"], "id": "dreq_" + "1" * 32, "operation": "alarm.cancel",
                                    "state": "waiting_for_device"}}
    _code, body, _ = run(monkeypatch, capsys, "vibe device request cancel dreq_1", FakeService(cancel_request=canceled))
    assert "This Session is called back" in body["cleanup_request"]["next"]
    assert "call this one back" not in body["cleanup_request"]["next"]


def test_health_status_approved_but_waiting_for_the_phone_says_what_to_tell_the_user(monkeypatch, capsys):
    service = FakeService(health_status={"read_allowed": False, "sync_state": "unknown",
                                         "diagnostic": {"code": "health_approved_waiting_for_phone"}})
    code, body, _ = run(monkeypatch, capsys, "vibe device health status", service)
    assert code == 0 and body["next"] == (
        "Health was approved and the phone has not answered yet. Tell the user to open the Avibe App on the iPhone "
        "once. Do not retry in a loop.")


def test_health_status_before_first_link_says_how_to_link_a_phone(monkeypatch, capsys):
    service = FakeService(health_status={"read_allowed": False, "sync_state": "unknown",
                                         "diagnostic": {"code": "no_linked_device"}})
    code, body, _ = run(monkeypatch, capsys, "vibe device health status", service)
    assert code == 0 and body["next"] == (
        "No iPhone is linked to this Avibe yet, so there is no Health status to check. Tell the user to install "
        "the Avibe App, sign in, and open this instance in it; run this command again only after they say they have.")


def test_device_storage_waiting_and_unusable_use_exact_cli_texts():
    for capability in (None, *cli_device.CAPABILITIES):
        assert cli_device.next_for_error(capability, "device_storage_waiting", {}) == (
            "Restart Avibe once to use phone features. Tell the user this; do not restart Avibe yourself."
        )
        assert cli_device.next_for_error(capability, "device_storage_waiting", {"reason": "low_space"}) == (
            "Not enough disk space for phone features. Free up space, then restart Avibe once. "
            "Tell the user this; do not restart Avibe yourself."
        )
        assert cli_device.next_for_error(capability, "device_storage_waiting", {"reason": "windows_unavailable"}) == (
            "Alarms, reminders and Health on your iPhone don't work with Avibe on Windows yet. "
            "We're fixing it. Opening Avibe and chatting work as usual."
        )
        assert cli_device.next_for_error(capability, "device_storage_unusable", {}) == (
            "The device data on this Avibe can't be used. The user clears it in Settings > Devices, then links the "
            "phone again."
        )


def test_a_cancel_that_reused_a_removal_does_not_promise_this_session_the_callback(monkeypatch, capsys):
    removal = request(capability="alarm", operation="alarm.cancel", state="waiting_for_device", notified=False)
    observer = "The Session that made this request (not necessarily this one) is called back"
    # Fresh cancel: this Session made the removal.
    _code, body, _ = run(monkeypatch, capsys, "vibe device alarm cancel dreq_1", FakeService(cancel_item=removal))
    assert "This Session is called back" in body["request"]["next"] and "reused" not in body
    # Reused removal: it may be another Session's.
    reused = {**removal, "reused": True}
    _code, body, _ = run(monkeypatch, capsys, "vibe device alarm cancel dreq_1", FakeService(cancel_item=reused))
    assert observer in body["request"]["next"] and "If it was not this Session" in body["request"]["next"]
    assert "reused" not in body
    # request cancel: the cleanup it made is this Session's.
    create = request(capability="alarm", operation="alarm.create", state="canceled", reason="withdrawn", notified=False)
    cleanup = {"cleanup_request": removal["request"]}
    _code, body, _ = run(monkeypatch, capsys, "vibe device request cancel dreq_1",
                         FakeService(cancel_request={**create, **cleanup}))
    assert "This Session is called back" in body["cleanup_request"]["next"]


def test_request_wait_help_says_it_waits_only_in_the_session_that_made_it(capsys):
    with pytest.raises(SystemExit):
        cli.build_parser().parse_args(["device", "request", "--help"])
    text = " ".join(capsys.readouterr().out.split())
    assert "in the Session that made it; from another Session it returns the current state at once" in text


def test_read_failure_after_an_accepted_refresh_uses_the_exact_texts(monkeypatch, capsys):
    refresh = request(capability="health", operation="health.refresh", state="waiting_for_device", notified=False)
    _code, body, _ = run(monkeypatch, capsys, "vibe device health read --metric steps --refresh --wait 0",
                         FakeService(create_request=refresh, health_read=CodedError("private_storage_unavailable")))
    assert body["read_error"]["next"] == cli_device.READ_AFTER_REFRESH_FAILED_NEXT == (
        "The refresh above was accepted and is not undone, so do not send another. The stored data could not be "
        "read, so none is shown: read again with `vibe device health read` (no --refresh), and tell the user if "
        "that fails too.")
    assert body["refresh"]["next"] == "My iPhone was asked to sync; This Session is called back when it ends."
    for code in ("invalid_period", "summary_overflow", "health_read_changed"):
        _code, body, _ = run(monkeypatch, capsys, "vibe device health read --metric steps --refresh --wait 0",
                             FakeService(create_request=refresh, health_read=CodedError(code)))
        assert body["read_error"]["next"] == (
            "The refresh above was accepted and is not undone, so do not send another. "
            + cli_device.ERROR_NEXT[code])
        assert "did nothing" not in body["read_error"]["next"]


def test_only_health_connect_chooses_a_phone(monkeypatch, capsys):
    """One Health source at a time: connect asks on a chosen phone; status, read and disconnect take no --device."""

    service = FakeService(erase_health={}, disconnect_health={}, create_request=request(
        capability="health", operation="health.connect", state="waiting_for_user", notified=True))
    for line in ("vibe device health disconnect", "vibe device health disconnect --erase",
                 "vibe device health connect --device dev_2"):
        run(monkeypatch, capsys, line, service)
    assert [(name, kwargs) for name, _args, kwargs in service.calls] == [
        ("disconnect_health", {}), ("erase_health", {}), ("create_request", {"device": "dev_2", "wait": 20.0})]
    for verb in ("read", "status", "disconnect"):
        with pytest.raises(SystemExit):
            cli.build_parser().parse_args(["device", "health", verb, "--device", "dev_1"])
    choose = cli_device.next_for_error(cli_device.HEALTH, "device_required", {"candidates": [
        {"id": "dev_1", "name": "My iPhone"}, {"id": "dev_2", "name": "Work iPhone"}]})
    assert "dev_2 (Work iPhone)" in choose and "rerun with --device ID" in choose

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


def test_asking_for_a_tab_leads_an_agent_from_the_request_to_the_page(monkeypatch, capsys):
    """A request ends with the Turn that made it: an Agent that is not told so asks, stops, and has withdrawn its own request."""
    from core.mobile_health_contract import MobileError
    from vibe import internal_client

    request_id, hold_id = "bhreq_" + "1" * 32, "hold_1"
    answers = [{"request_id": request_id, "expires_at": 9}, *[{"request_id": request_id, "code": "pending", "expires_at": 9}] * 2,
               {"request_id": request_id, "code": "accepted", "hold_id": hold_id}, {"request_id": request_id, "code": "pending", "expires_at": 9},
               MobileError("browser_offline", 409)]
    asked = []

    async def controller(operation, data):
        asked.append((operation, data["verb"], data["target"]))
        answer = answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(internal_client, "browser_channel_request", controller)
    monkeypatch.setattr(cli_device, "_TAB_WAIT_STEP", 0.0)

    def tab(line):
        code = cli_device.cmd_device(cli.build_parser(account_browser=True).parse_args(["device", "tab", *line.split()]))
        out = capsys.readouterr()
        return code, json.loads(out.out or out.err)

    code, body = tab("request browser_1")
    assert code == 0 and "Hand over this tab" in body["next"] and "in this same Turn" in body["next"]
    assert f"vibe device tab status {request_id} --wait 60" in body["next"]
    code, body = tab(f"status {request_id} --wait 60")
    assert (code, body["code"]) == (0, "accepted") and f"vibe device tab snapshot {hold_id}" in body["next"]
    assert asked[1:] == [("agent", "status", request_id)] * 3, "it waited for the answer"
    assert tab(f"status {request_id}")[1]["code"] == "pending" and len(asked) == 5
    code, body = tab("request browser_1")
    assert (code, body["code"]) == (1, "browser_offline") and "Ask the user to open it" in body["next"]


@pytest.mark.parametrize("argv", [["schedule", "create"], ["schedule"], ["mobile", "health", "read"], ["mobile"]])
def test_the_old_commands_are_unknown(argv):
    """Nothing is designed for the old entries: the parser does not know them."""

    with pytest.raises(SystemExit) as exit_info:
        cli.build_parser().parse_args(argv)
    assert exit_info.value.code == 2


def test_vibe_device_voicebox_reaches_the_voice_entry_with_the_arguments_after_voicebox(monkeypatch):
    """`vibe device voicebox ...` is the optional voice hardware's entry (#4221); nothing else is forwarded to it."""

    from vibe import cli_device as voice

    forwarded = []
    monkeypatch.setattr(voice, "main", lambda arguments: forwarded.append(arguments) or 0)
    for argv in (["device", "voicebox", "status"], ["device", "voicebox", "pair", "--device-id", "x"], ["device", "voicebox"]):
        monkeypatch.setattr("sys.argv", ["vibe", *argv])
        with pytest.raises(SystemExit) as exit_info:
            cli.main()
        assert exit_info.value.code == 0
    assert forwarded == [["status"], ["pair", "--device-id", "x"], []]
    assert cli._CLI_COMMAND_FLOORS[("device",)] == "owner"  # as on master, for the voice entry
    for word in ("list", "alarm", "reminder", "health", "request"):
        assert cli_device.route(["device", word]) == "channel"
    assert cli_device.route(["device", "voicebox", "status"]) == "voice"
    assert cli_device.route(["device", "voice"]) == "channel"  # only the one word
    assert [cli_device.route(["device", *words]) for words in ([], ["-h"], ["--help"])] == ["help"] * 3


@pytest.mark.parametrize("word", ["status", "pair", "doctor", "serve", "connect", "bogus"])
def test_any_other_first_level_device_word_is_an_unknown_command(monkeypatch, capsys, word):
    from vibe import cli_device as voice

    monkeypatch.setattr(voice, "main", lambda arguments: pytest.fail("a first-level word reached the voice entry"))
    assert cli_device.route(["device", word]) == "channel"
    monkeypatch.setattr("sys.argv", ["vibe", "device", word])
    with pytest.raises(SystemExit) as exit_info:
        cli.main()
    err = capsys.readouterr().err
    assert exit_info.value.code == 2 and "invalid choice" in err and "not installed" not in err


@pytest.mark.parametrize("words", [[], ["--help"], ["-h"]])
def test_bare_vibe_device_and_help_show_the_phone_family_then_one_voice_line(monkeypatch, capsys, words):
    forwarded = []
    from vibe import cli_device as voice

    monkeypatch.setattr(voice, "main", lambda arguments: forwarded.append(arguments) or 0)
    monkeypatch.setattr("sys.argv", ["vibe", "device", *words])
    with pytest.raises(SystemExit) as exit_info:
        cli.main()
    out = capsys.readouterr().out
    assert exit_info.value.code == 0 and forwarded == []
    assert "vibe device alarm --help" in out and out.index("alarm") < out.index("optional voice hardware")
    assert out.rstrip().endswith("voicebox: optional voice hardware (needs the avibe-device plugin)")


def test_erase_help_agrees_with_the_skill_on_asking_first(capsys):
    with pytest.raises(SystemExit):
        cli.build_parser().parse_args(["device", "health", "disconnect", "--help"])
    text = " ".join(capsys.readouterr().out.split())
    assert "Ask the user one question first, and run it only after they say yes" in text
    assert "Only when the user asks" not in text


def test_device_list_waiting_storage_says_restart_once_instead_of_the_no_phone_sentence(monkeypatch, capsys):
    host = {"id": "dev_host", "name": "MacBook", "kind": "mac", "host": True, "reach": "live", "capabilities": {}}
    _code, body, _ = run(
        monkeypatch,
        capsys,
        "vibe device list",
        FakeService(list_devices={
            "devices": [host],
            "device_storage": {"state": "waiting", "next": "Restart Avibe once to use phone features."},
        }),
    )
    assert body["next"] == (
        "Restart Avibe once to use phone features. Tell the user this; do not restart Avibe yourself."
    ) == cli_device.DEVICE_STORAGE_WAITING_NEXT
    assert "device_storage" not in body and body["devices"][0]["id"] == "dev_host"
    _code, body, _ = run(monkeypatch, capsys, "vibe device list", FakeService(list_devices={"devices": [host]}))
    assert body["next"] == cli_device.NO_PHONE_NEXT
    # Non-restart waiting / reset_pending (no next): say iPhones could not be checked, never NO_PHONE_NEXT.
    for storage in ({"state": "waiting"}, {"state": "unusable"}):
        _code, body, _ = run(monkeypatch, capsys, "vibe device list",
                             FakeService(list_devices={"devices": [host], "device_storage": storage}))
        assert body["next"] == cli_device.PHONES_UNAVAILABLE_NEXT and "device_storage" not in body
    # Windows unavailable sentence never gets the restart-avoidance tail appended.
    win_sentence = (
        "Alarms, reminders and Health on your iPhone don't work with Avibe on Windows yet. "
        "We're fixing it. Opening Avibe and chatting work as usual."
    )
    _code, body, _ = run(
        monkeypatch,
        capsys,
        "vibe device list",
        FakeService(list_devices={"devices": [host], "device_storage": {"state": "waiting", "next": win_sentence}}),
    )
    assert body["next"] == win_sentence and "device_storage" not in body


def test_health_requests_refused_by_the_service_show_the_refusal_only(monkeypatch, capsys):
    service = FakeService(cancel_request=Refusal(cli_device.HEALTH_REFUSED))
    _code, body, _ = run(monkeypatch, capsys, "vibe device request cancel dreq_1", service)
    assert body["code"] == cli_device.HEALTH_REFUSED and body["next"] == cli_device.ERROR_NEXT[cli_device.HEALTH_REFUSED]
    assert body["error"] == "Sign in to this Avibe again to use Health."
    assert set(body) == {"schema_version", "ok", "kind", "code", "error", "next"}

def test_a_refused_account_gets_the_health_refusal_before_parsing(monkeypatch, capsys):
    """Even a malformed Health command gets only the refusal, and the service is never reached."""

    from core import mobile_health_authority as authority

    def refuse():
        raise authority.MobileError(authority.HEALTH_AUTHORITY_REQUIRED, 403)

    monkeypatch.setattr(authority, "resolve_health_command_context", refuse)
    monkeypatch.setattr(cli_device, "_service", lambda: pytest.fail("a refused account reached the service"))
    for argv in (["read", "--period", "nonsense"], ["disconnect", "--erase"], ["connect"]):
        monkeypatch.setattr("sys.argv", ["vibe", "device", "health", *argv])
        with pytest.raises(SystemExit) as exit_info:
            cli.main()
        body = json.loads(capsys.readouterr().err)
        assert exit_info.value.code == 1 and set(body) == {"schema_version", "ok", "kind", "code", "error", "next"}
        # The same texts as `core.mobile_health_authority`, which other Health surfaces render.
        assert (body["code"], body["error"], body["next"]) == (
            authority.HEALTH_AUTHORITY_REQUIRED, authority.HEALTH_AUTHORITY_MESSAGE, authority.HEALTH_AUTHORITY_NEXT)
        assert (body["code"], body["next"]) == (cli_device.HEALTH_REFUSED, cli_device.ERROR_NEXT[cli_device.HEALTH_REFUSED])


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


# --- every code and state the service can hand the CLI has its own next -----------------

import re  # noqa: E402
from pathlib import Path  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
#: Where the service raises what `vibe device` can receive: the device and Health handlers, the stores they
#: call, and the shared contracts. A new service file belongs here, or this test will not see its codes.
SERVICE_SOURCES = (
    "core/handlers/devices.py", "core/handlers/device_discovery.py", "storage/device_request_store.py",
    "core/device_channel_contract.py", "storage/device_channel_registry.py", "core/mobile_health_authority.py",
    "core/mobile_health_contract.py", "storage/mobile_store.py",
    *sorted(str(path.relative_to(ROOT)) for pattern in ("core/handlers/device_schedule*.py",
            "core/handlers/device_health*.py", "storage/device_health*.py", "storage/mobile_health*.py")
            for path in ROOT.glob(pattern)),
)
#: Raised only on the phone's routes (link, claim, receipt, push), never to a CLI caller; each with its reason.
NATIVE_ONLY = {
    "admission_closed": "redeem", "claim_mismatch": "claim lease",
    "credential_reused": "link issue", "device_revoked": "link issue/redeem", "device_unauthorized": "bearer",
    "device_kind_mismatch": "link kind",
    "incomplete_window": "health receipt", "invalid_receipt": "receipt", "link_changed": "redeem",
    "link_rate_limited": "link issue", "poll_detached": "held poll", "push_delivery_unavailable": "alert handoff",
    "receipt_conflict": "receipt", "receipt_mismatch": "receipt", "recovery_required": "receipt",
    "unknown_credential": "bearer",
    "binding_ticket_rate_limited": "pairing ticket", "grant_retired": "health upload", "history_conflict": "health upload",
    "source_changed": "phone consent", "stale_seq": "health upload",
}
#: Request reasons the service can set: native receipt states, phone errors, and its own.
REASONS = ("user_denied", "permission_denied", "unsupported", "failed", "expired", "stale_context", "cancelled",
           "withdrawn", "link_revoked", "app_update_required", "user_declined", "protected_data_unavailable",
           "capability_unavailable", "internal", "already_connected", "deadline_elapsed", "contract_unsupported",
           "item_not_managed")
OPERATIONS = ("alarm.create", "alarm.cancel", "reminder.create", "reminder.cancel", "health.connect", "health.refresh")


def first_argument_codes(text: str, start: int) -> set[str]:
    """String literals at the top level of a call's first argument: `'a' if x.get('k') else 'b'` gives a and b."""

    codes, depth, index = set(), 0, start
    while index < len(text):
        char = text[index]
        if char in "'\"":
            close = text.index(char, index + 1)
            if depth == 0 and re.fullmatch(r"[a-z_]+", text[index + 1:close]):
                codes.add(text[index + 1:close])
            index = close + 1
            continue
        if char in "([{":
            depth += 1
        elif char in ")]}":
            if depth == 0:
                break
            depth -= 1
        elif char == "," and depth == 0:
            break
        index += 1
    return codes


def service_codes() -> set[str]:
    codes = set()
    for source in SERVICE_SOURCES:
        text = (ROOT / source).read_text()
        for match in re.finditer(r"MobileError\(", text):
            codes |= first_argument_codes(text, match.end())
    from core.mobile_health_authority import HEALTH_AUTHORITY_REQUIRED, HEALTH_CONNECT_MEMBERS_ONLY

    return codes | {HEALTH_AUTHORITY_REQUIRED, HEALTH_CONNECT_MEMBERS_ONLY}


#: Codes the CLI has a text for before any service code raises them (they arrive with later cutover PRs).
LATER_CODES = {"device_channel_not_ready"}
NOT_READY_TEXT = 'Avibe was just updated and its device features are not ready yet, so this command did nothing: nothing was sent to a phone and nothing was changed. They start by themselves once the update finishes; run the command again when the user asks, or after Avibe has been restarted. If they do not start, ask the user to restart Avibe. Do not retry in a loop, say anything was set, or use a Task or another way meanwhile.'


def assert_filled(text: str) -> None:
    assert text and "{" not in text and "}" not in text and "<" not in text, text


def test_every_code_the_service_raises_to_the_cli_has_its_own_next():
    codes = service_codes()
    assert {"device_required", "item_not_found", "execution_unknown", "instance_eligibility_unavailable",
            "app_update_required", "device_not_linked"} <= codes  # the last two are one conditional raise
    assert set(NATIVE_ONLY) <= codes, "a native-only code is gone from the service; drop it here"
    for code in sorted(codes - set(NATIVE_ONLY)):
        for capability in (None, *cli_device.CAPABILITIES):
            text = cli_device.next_for_error(capability, code, {})
            assert text != cli_device.GENERIC_ERROR_NEXT.format(code=code), (code, capability and capability.name)
            assert_filled(text)


def test_a_viewer_cannot_connect_and_reads_so_in_one_sentence(monkeypatch, capsys):
    from core.mobile_health_authority import require_health_member
    from core.mobile_health_contract import MobileError
    from vibe.authorization import AuthorizationContext

    with pytest.raises(MobileError) as refused:
        require_health_member(AuthorizationContext(instance_role="viewer", subject="sub", is_remote=True))
    for role in ("member", "owner"):
        require_health_member(AuthorizationContext(instance_role=role, subject="sub", is_remote=True))
    _code, body, _ = run(monkeypatch, capsys, "vibe device health connect", FakeService(create_request=refused.value))
    assert (body["ok"], body["code"]) == (False, "health_connect_members_only")
    assert body["error"] == "Viewers can't connect Apple Health."
    assert body["next"] == "Nothing was done. Tell the user this; do not try another way."


ANNA = {"id": "hp_a", "name": "anna", "self": False, "phone": "iPhone 13", "last_contact_at": "2026-11-01T06:47:00+00:00"}


class PersonError(Exception):
    def __init__(self, code, **details):
        super().__init__(code)
        self.code, self.details = code, details


def test_people_names_who_has_connected_and_what_wakes_a_quiet_phone(monkeypatch, capsys):
    from datetime import datetime, timezone

    now = datetime.now(timezone.utc).isoformat()
    service = FakeService(health_people={"people": [
        {**ANNA, "self": True, "last_contact_at": now}, ANNA, {**ANNA, "id": "hp_b", "last_contact_at": None}]})
    code, body, _ = run(monkeypatch, capsys, "vibe device health people", service)
    fresh, quiet, never = body["people"]
    assert code == 0 and body["kind"] == "health_people" and service.calls == [("health_people", (), {})]
    assert "next" not in fresh and "next" not in body
    assert quiet["next"] == never["next"] and "Opening the Avibe App on it once" in quiet["next"]
    _code, empty, _ = run(monkeypatch, capsys, "vibe device health people", FakeService(health_people={"people": []}))
    assert empty["people"] == [] and empty["next"] == (
        "Nobody has connected Health here. Each person connects their own; for the user: `vibe device health connect`.")


@pytest.mark.parametrize("named", [False, True])
def test_a_person_is_named_only_when_asked_for(monkeypatch, capsys, named):
    """Without --person the service decides, and it takes the user."""

    tail, given = (" --person anna", {"person": "anna"}) if named else ("", {})
    service = FakeService(health_status={"connected": True}, health_read={"metrics": {}, "person": ANNA})
    run(monkeypatch, capsys, "vibe device health status" + tail, service)
    _code, body, _ = run(monkeypatch, capsys, "vibe device health read --metric sleep" + tail, service)
    assert service.calls == [("health_status", (), given),
                             ("health_read", (["sleep"],), {"period": "today", "by": None, "max_age": None, **given})]
    assert body["person"] == ANNA  # whose data it is stands beside it


def test_a_refresh_by_name_is_decided_once(monkeypatch, capsys):
    done = request(capability="health", operation="health.refresh", state="done", notified=False)
    service = FakeService(create_request=done, health_read={"metrics": {}})
    run(monkeypatch, capsys, "vibe device health read --metric sleep --person me --refresh --wait 0", service)
    (asked, arguments, _), (read, _, kwargs) = service.calls
    assert (asked, arguments) == ("create_request", ("health.refresh", {"metrics": ["sleep"], "person": "me"}))
    assert read == "health_read" and "person" not in kwargs


@pytest.mark.parametrize("error, says, shown", [
    (PersonError("health_person_ambiguous", candidates=[ANNA, {**ANNA, "id": "hp_b"}]),
     "hp_a (anna), hp_b (anna). Ask the user whom they mean", {"candidates": [ANNA, {**ANNA, "id": "hp_b"}]}),
    (PersonError("health_person_not_found"), "`vibe device health people` names who has", {}),
    (PersonError("health_refresh_self_only", person=ANNA), "anna's iPhone last reached Avibe at 2026-11-01T06:47", {"person": ANNA}),
    (PersonError("health_refresh_self_only", person={**ANNA, "last_contact_at": None}), "anna's iPhone has not reached Avibe yet",
     {"person": {**ANNA, "last_contact_at": None}}),
    (PersonError("health_read_forbidden"), "may only view here", {}),
])
def test_a_refused_person_is_told_in_plain_words(monkeypatch, capsys, error, says, shown):
    service = FakeService(health_read=error, create_request=error)
    line = "vibe device health read --metric sleep --person anna" + (" --refresh" if "refresh" in error.code else "")
    code, body, _ = run(monkeypatch, capsys, line, service)
    assert (code, body["code"]) == (1, error.code) and says in body["next"]
    assert_filled(body["next"])
    assert {key: body[key] for key in ("candidates", "person") if key in body} == shown


@pytest.mark.parametrize("answer, says", [
    ({"connected": False}, "anna is not connected now. Only they can connect"),
    ({"connected": True, "metrics": {"hrv": {"confirmation_required": True}}}, "Only anna can add them"),
    ({"read_allowed": False, "diagnostic": {"code": "health_approved_waiting_for_phone"}}, "anna approved Health"),
])
def test_what_somebody_else_has_to_do_is_not_said_to_the_user_as_his(monkeypatch, capsys, answer, says):
    _code, body, _ = run(monkeypatch, capsys, "vibe device health status --person anna",
                         FakeService(health_status={**answer, "person": ANNA}))
    assert says in body["next"] and "vibe device health connect" not in body["next"]
    _code, own, _ = run(monkeypatch, capsys, "vibe device health status",
                        FakeService(health_status={**answer, "person": {**ANNA, "self": True}}))
    assert "anna" not in own["next"]


def test_device_channel_not_ready_is_one_text_for_every_command():
    for code in LATER_CODES:
        assert code not in NATIVE_ONLY
    for capability in (None, *cli_device.CAPABILITIES):
        for fields in ({}, {"reason": "failed"}, {"device": "My iPhone"}):
            assert cli_device.next_for_error(capability, "device_channel_not_ready", fields) == NOT_READY_TEXT
        assert cli_device.next_for_error(
            capability, "device_channel_not_ready", {"reason": "windows_unavailable"}
        ) == (
            "Alarms, reminders and Health on your iPhone don't work with Avibe on Windows yet. "
            "We're fixing it. Opening Avibe and chatting work as usual."
        )
        assert cli_device.next_for_error(
            capability, "device_channel_not_ready", {"reason": "no_restart"}
        ) == cli_device._UNAVAILABLE
    lowered = NOT_READY_TEXT.lower()
    assert "nothing was sent to a phone and nothing was changed" in lowered
    assert "is set" not in lowered.replace("say anything was set", "") and "still set" not in lowered
    assert cli_device.next_for_error(None, cli_device.HEALTH_REFUSED, {}) != NOT_READY_TEXT


def test_every_request_state_and_reason_has_a_filled_next():
    for operation in OPERATIONS:
        capability = cli_device._BY_NAME[operation.split(".")[0]]
        for state in cli_device.STATES:
            for reason in (None, *REASONS):
                for notified in (True, False):
                    request = {"operation": operation, "capability": capability.name, "state": state,
                               "notified": notified, **({"reason": reason} if reason else {})}
                    text = cli_device.next_for_request(capability, request)
                    if state == "done":
                        continue
                    assert text is not None, (operation, state, reason)
                    assert_filled(text)


def test_health_status_and_read_carry_connection_guidance(monkeypatch, capsys):
    """A normal Health answer that is not connected, or has unconfirmed metrics, still prints with its next."""

    service = FakeService(health_status={"connected": False},
                          health_read={"metrics": {"hrv": {"items": [], "confirmation_required": True}}})
    _code, status, _ = run(monkeypatch, capsys, "vibe device health status", service)
    assert status["ok"] and "vibe device health connect" in status["next"]
    _code, read, _ = run(monkeypatch, capsys, "vibe device health read --metric hrv", service)
    assert read["ok"] and "Some metrics are not connected yet" in read["next"]


@pytest.mark.parametrize(
    ("kind", "body"),
    [
        ("health", {"connected": False}),
        ("health", {"connected": True, "metrics": {}}),
        ("health", {"connected": True, "metrics": {"hrv": {"items": [], "confirmation_required": True}}}),
        ("health", {"metrics": {"steps": {"items": []}}, "refresh": {
            "capability": "health", "operation": "health.refresh", "state": "waiting_for_device", "notified": False}}),
        *[("device_list", {"devices": [{"id": "dev_1", "kind": "iphone", "name": "My iPhone", "reach": "none",
                                        "capabilities": {"alarm": state}}]}) for state in cli_device.CAPABILITY_STATE_NEXT],
        ("device_list", {"devices": [{"id": "dev_1", "kind": "iphone", "linked": False, "capabilities": {}}]}),
        ("device_list", {"devices": [{"id": "dev_1", "kind": "iphone", "linked": False, "reason": "link_exists",
                                      "capabilities": {}}]}),
        ("device_list", {"devices": [{"id": "dev_1", "kind": "iphone", "update_required": True, "capabilities": {}}]}),
        ("device_list", {"devices": [{"id": "host", "kind": "host", "host": True, "capabilities": {}}]}),
        *[("device_items", {"items": [{"id": "dreq_1", "state": state, "fire_at": "2099-01-01T00:00:00Z",
                                       "time_zone": "UTC"}]}) for state in cli_device.ITEM_STATE_NEXT],
    ],
)
def test_every_body_state_prints_with_a_filled_next(kind, body):
    shown = cli_device.present(kind, body)
    texts = [shown.get("next"), *(device.get("next") for device in shown.get("devices", [])),
             (shown.get("refresh") or {}).get("next")]
    texts = [text for text in texts if text]
    if kind == "health" and body.get("connected") is True and not body.get("metrics"):
        assert not texts
    else:
        assert texts
    for text in texts:
        assert_filled(text)


def test_withdrawing_a_create_the_phone_already_claimed_does_not_say_it_is_gone(monkeypatch, capsys):
    """The service ends the create canceled and sends a removal; the alarm may ring until that is done."""

    create = request(capability="alarm", operation="alarm.create", state="canceled", notified=True)["request"]
    removal = {**create, "id": "dreq_" + "1" * 32, "operation": "alarm.cancel", "state": "waiting_for_device"}
    service = FakeService(cancel_request={"request": create, "cleanup_request": removal})
    _code, body, _ = run(monkeypatch, capsys, "vibe device request cancel dreq_1", service)
    assert "gone only when that removal is done" in body["request"]["next"]
    assert "stays set until" in body["cleanup_request"]["next"]


#: What an item can be on the phone after a request of this verb ends in this state. Written here, from
#: storage/device_request_store.py (``_end``), and checked against the real store by
#: test_item_after_matches_the_storage_lifecycle; the CLI keeps no copy.
ITEM_AFTER = {
    ("create", "done"): {"set"},
    ("create", "declined"): {"absent", "unknown"},
    ("create", "failed"): {"absent", "unknown"},
    ("create", "expired"): {"absent", "unknown"},
    ("create", "canceled"): {"absent", "unknown", "canceling"},  # canceling: the removal sent after a leased create
    ("cancel", "done"): {"absent"},
    ("cancel", "declined"): {"unknown"},
    ("cancel", "failed"): {"unknown", "unmanaged"},  # unmanaged: reason item_not_managed
    ("cancel", "expired"): {"set", "unknown"},
    ("cancel", "canceled"): {"set", "unknown"},
}


def _item_states_after(store, verb, state, reason):
    """Every item state the real store records when a request of this verb ends in this state, reached through
    the store's own settle, withdraw and expire paths."""

    from itertools import count
    from storage import device_request_store as q
    from tests.test_device_request_store import ARGS as BASE_ARGS, NOW, PHONE, claim, receipt

    serial = count()
    found = set()
    q.install(store)

    def fresh():
        return store  # one sealed store; every scenario makes its own item, so they do not meet

    class ARGS(dict):  # a new title for each item
        def __init__(self):
            super().__init__({**BASE_ARGS, "title": f"Item {next(serial)}"})

    def item_state(db, item_id):
        return db.execute("SELECT state FROM channel_items WHERE id=?", (item_id,)).fetchone()[0]

    def finish(db, row, receipt_state, identifier=None, error=None):
        data = {**receipt(row, receipt_state), "systemIdentifier": identifier, "error": error}
        if verb == "cancel":
            data["fireAt"] = data["timeZone"] = None
        why = "item_not_managed" if error else None if state == "done" else receipt_state
        q.settle(db, q.lookup(db, row["epoch"], row["id"]), receipt=data, state=state, reason=why, now=NOW + 3)

    # Receipt states the phone sends for each (verb, state): see core/device_channel_contract.schedule_outcome.
    sent = {
        ("create", "done"): [("scheduled", "os-id", None)],
        ("create", "declined"): [("user_denied", None, None), ("permission_denied", None, None),
                                 ("user_denied", "os-id", None)],
        ("create", "failed"): [("failed", None, None), ("failed", "os-id", None)],
        ("create", "expired"): [("expired", None, None), ("expired", "os-id", None)],
        ("create", "canceled"): [("cancelled", None, None), ("cancelled", "os-id", None)],
        ("cancel", "done"): [("cancelled", None, None)],
        ("cancel", "declined"): [("permission_denied", None, None)],
        ("cancel", "failed"): [("failed", None, None)] if reason is None else [("failed", None, {"code": "item_not_found", "message": "gone"})],
        ("cancel", "expired"): [("expired", None, None)],
    }.get((verb, state), [])
    for prior in ("set", "unknown"):
        for receipt_state, identifier, error in sent:
            if verb == "create" and prior == "unknown":
                continue  # a create has no earlier item state
            store = fresh()
            with store.transaction() as db:
                create, _ = q.create(db, PHONE, "alarm.create", ARGS(), "origin", NOW)
                claim(db, rid=create["id"])
                if verb == "create":
                    finish(db, create, receipt_state, identifier, error)
                    found.add(item_state(db, create["item_id"]))
                    continue
                # The item is either set, or left uncertain by a failed create that may have set it.
                first = q.lookup(db, create["epoch"], create["id"])
                q.settle(db, first, receipt=receipt(first, "scheduled" if prior == "set" else "failed")
                         | ({} if prior == "set" else {"systemIdentifier": "os-id"}),
                         state="done" if prior == "set" else "failed", reason=None if prior == "set" else "failed",
                         now=NOW + 1)
                removal, _ = q.cancel_item(db, PHONE, "alarm", create["item_id"], "origin", NOW + 2)
                claim(db, rid=removal["id"])
                finish(db, removal, receipt_state, identifier, error)
                found.add(item_state(db, create["item_id"]))
    # Ends that need no phone answer: a withdrawal, or a deadline that passes before the phone took it.
    for leased in (False, True):
        if state == "expired" and leased:
            continue  # a leased request is ended by its receipt, not by the deadline
        if (verb, state) == ("create", "canceled") or (verb, state) in {("cancel", "canceled"), ("cancel", "expired"),
                                                                        ("create", "expired")}:
            for prior in ("set", "unknown"):
                store = fresh()
                with store.transaction() as db:
                    create, _ = q.create(db, PHONE, "alarm.create", ARGS(), "origin", NOW)
                    if verb == "create":
                        if leased:
                            claim(db, rid=create["id"])
                        if state == "canceled":
                            q.withdraw(db, PHONE, create["id"], "origin", NOW + 1)
                        else:
                            q.expire(db, PHONE, NOW + 10**6)
                        found.add(item_state(db, create["item_id"]))
                        continue
                    claim(db, rid=create["id"])
                    first = q.lookup(db, create["epoch"], create["id"])
                    q.settle(db, first, receipt=receipt(first, "scheduled" if prior == "set" else "failed")
                             | ({} if prior == "set" else {"systemIdentifier": "os-id"}),
                             state="done" if prior == "set" else "failed", reason=None if prior == "set" else "failed",
                             now=NOW + 1)
                    removal, _ = q.cancel_item(db, PHONE, "alarm", create["item_id"], "origin", NOW + 2)
                    if state == "canceled":
                        q.withdraw(db, PHONE, removal["id"], "origin", NOW + 3)
                    else:
                        q.expire(db, PHONE, NOW + 10**6)
                    found.add(item_state(db, create["item_id"]))
    return found


@pytest.mark.parametrize(("verb", "state"), sorted(ITEM_AFTER))
def test_item_after_matches_the_storage_lifecycle(moved_device_source, verb, state):
    reasons = (None, "item_not_managed") if (verb, state) == ("cancel", "failed") else (None,)
    found = set().union(*(_item_states_after(moved_device_source.mobile_store(), verb, state, reason) for reason in reasons))
    assert found == ITEM_AFTER[(verb, state)], (verb, state, found)


#: Reasons the service sets with each terminal state of an alarm or reminder request.
TIMED_REASONS = {
    "declined": (None, "user_denied", "permission_denied", "item_not_managed"),
    "failed": (None, "unsupported", "failed", "stale_context", "app_update_required", "item_not_managed"),
    "expired": (None, "expired", "deadline_elapsed"),
    "canceled": (None, "withdrawn", "cancelled", "link_revoked"),
}
CLAIMS_ABSENT = ("nothing is on", "nothing was set", "is gone", "was removed", "it is removed", "did not happen")
CLAIMS_SET = (" it is set", "is still set")


def test_terminal_texts_claim_no_more_about_the_phone_than_the_service_knows():
    """For every terminal alarm/reminder request, the next asserts absence or presence only where the service
    established it (ITEM_AFTER, from device_request_store._end), and points to the list where it is unknown."""

    assert {verb for verb, _state in ITEM_AFTER} == {"create", "cancel"}
    for capability in (cli_device.ALARM, cli_device.REMINDER):
        for (verb, state), possible in ITEM_AFTER.items():
            for reason in TIMED_REASONS.get(state, (None,)):
                for notified in (True, False):
                    request = {"operation": f"{capability.name}.{verb}", "capability": capability.name,
                               "state": state, "notified": notified, "device": "My iPhone",
                               **({"reason": reason} if reason else {})}
                    text = (cli_device.next_for_request(capability, request) or "").lower()
                    claims = re.sub(r"whether [^.:;,]*", "", text)  # "check whether it is set" asserts nothing
                    where = (capability.name, verb, state, reason)
                    if possible != {"absent"}:
                        assert not any(claim in claims for claim in CLAIMS_ABSENT), (where, text)
                    if possible != {"set"}:
                        assert not any(claim in claims for claim in CLAIMS_SET), (where, text)
                    if "unknown" in possible and reason in (None, "link_revoked"):
                        assert f"vibe device {capability.name} list" in text, (where, text)


def test_cancel_for_an_item_the_phone_no_longer_manages_says_to_delete_it_there():
    for capability in (cli_device.ALARM, cli_device.REMINDER):
        for state in ("failed", "declined"):
            text = cli_device.next_for_request(capability, {
                "operation": f"{capability.name}.cancel", "capability": capability.name, "state": state,
                "device": "My iPhone", "reason": "item_not_managed"})
            assert "delete it there" in text and "Clock or Reminders" in text and capability.name in text
            assert "still set" not in text and "again" not in text


def test_item_lists_are_paged_like_every_other_list(monkeypatch, capsys):
    items = [{"id": f"dreq_{index:032x}", "capability": "alarm", "state": "set", "fire_at": "2099-01-01T00:00:00Z",
              "time_zone": "UTC"} for index in range(25)]
    service = FakeService(list_items={"items": items})
    _code, first, _ = run(monkeypatch, capsys, "vibe device alarm list", service)
    assert len(first["items"]) == 20 and first["pagination"]["has_more"]
    assert first["pagination"]["next_command"] == "vibe device alarm list --page 2"
    _code, second, _ = run(monkeypatch, capsys, "vibe device alarm list --page 2", service)
    assert [item["id"] for item in second["items"]] == [item["id"] for item in items[20:]]
    _code, small, _ = run(monkeypatch, capsys, "vibe device alarm list --limit 10 --page 2", service)
    assert small["pagination"]["next_command"] == "vibe device alarm list --limit 10 --page 3"
    assert [item["id"] for item in small["items"]] == [item["id"] for item in items[10:20]]
    _code, bad, _ = run(monkeypatch, capsys, "vibe device alarm list --page 0", service)
    assert bad["code"] == "invalid_page"


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        ({"read_allowed": False, "sync_state": "unknown", "diagnostic": {"code": "instance_eligibility_unavailable"}},
         "Try again in a minute"),
        ({"read_allowed": False, "sync_state": "unknown", "diagnostic": {"code": "no_linked_device"}},
         "No iPhone is linked to this Avibe yet"),
        ({"read_allowed": False, "sync_state": "unknown", "diagnostic": {
            "code": "instance_eligibility_unavailable", "details": {"reason": "legacy_owner_unproven"}}},
         "Ask the user first"),
        ({"disconnected": False, "reason": "not_source"}, "not the Health source"),
        ({"disconnected": False}, "nothing changed"),
    ],
)
def test_health_service_bodies_that_say_nothing_happened_carry_their_next(body, expected):
    assert expected in cli_device.present("health", body)["next"]


def test_connect_already_satisfied_says_so(monkeypatch, capsys):
    service = FakeService(create_request={"connected": True, "already_connected": True})
    _code, body, _ = run(monkeypatch, capsys, "vibe device health connect --wait 0", service)
    assert body["ok"] and "already connected" in body["next"]
    request = {"capability": "health", "operation": "health.connect", "state": "canceled",
               "reason": "already_connected", "notified": True, "device": "My iPhone"}
    assert "Another request already connected Health" in cli_device.next_for_request(cli_device.HEALTH, request)


@pytest.mark.parametrize("state", ["failed", "expired", "canceled"])
def test_a_health_connect_that_did_not_finish_may_still_have_connected(state):
    """Approval publishes the grant before the request ends: these texts must not say nothing changed."""

    request = {"capability": "health", "operation": "health.connect", "state": state, "notified": True,
               "device": "My iPhone"}
    text = cli_device.next_for_request(cli_device.HEALTH, request)
    assert "vibe device health status" in text and "nothing changed" not in text



#: The phone-route functions each native-only code may be raised in. A raise anywhere else may reach a CLI
#: caller, so the code needs its own `next` instead (contract_unsupported was listed here wrongly once).
def test_a_phone_only_code_that_reaches_the_cli_gets_the_safe_generic_sentence():
    """The codes only the phone's routes raise have no text of their own. If one ever reached a CLI caller it
    would get the generic sentence: tell the user in plain words, without the code, and try nothing else."""

    for code in sorted(NATIVE_ONLY):
        for capability in (None, *cli_device.CAPABILITIES):
            text = cli_device.next_for_error(capability, code, {})
            assert text == cli_device.GENERIC_ERROR_NEXT.format(code=code), (code, text)
    assert "without the code" in cli_device.GENERIC_ERROR_NEXT and "{code}" in cli_device.GENERIC_ERROR_NEXT


@pytest.mark.parametrize("state", ["failed", "expired", "canceled"])
def test_every_reason_on_an_unfinished_health_connect_keeps_the_hedge(state):
    """Approval publishes the grant before the request ends: a reason text must not hide that (read first)."""

    from core.mobile_health_contract import PHONE_ERRORS

    # What a Health request can carry: the phone's error codes, the App/contract mismatch, and the service's own.
    connect_reasons = {*PHONE_ERRORS, "contract_unsupported", "withdrawn", "link_revoked", "already_connected",
                       "deadline_elapsed", "app_update_required"}
    assert connect_reasons <= set(REASONS)
    different = {"link_revoked", "already_connected", "app_update_required"}  # never reached approval
    for reason in (None, *sorted(connect_reasons)):
        request = {"capability": "health", "operation": "health.connect", "state": state, "notified": True,
                   "device": "My iPhone", **({"reason": reason} if reason else {})}
        text = cli_device.next_for_request(cli_device.HEALTH, request)
        assert "nothing changed" not in text and "stored data" not in text, (state, reason, text)
        if reason not in different:
            assert "vibe device health status" in text, (state, reason, text)


def test_only_read_refresh_says_to_use_the_data_returned(monkeypatch, capsys):
    refresh = {"capability": "health", "operation": "health.refresh", "state": "waiting_for_device",
               "notified": False, "device": "My iPhone"}
    service = FakeService(create_request={"request": refresh},
                          health_read={"metrics": {"steps": {"items": [], "confirmation_required": False}}})
    _code, connect, _ = run(monkeypatch, capsys, "vibe device health connect --wait 0", service)
    assert "data returned" not in connect["request"]["next"] and "already connected" in connect["request"]["next"]
    _code, read, _ = run(monkeypatch, capsys, "vibe device health read --metric steps --refresh --wait 0", service)
    assert "Use the data returned" in read["refresh"]["next"]


def test_a_long_item_list_says_more_follow(monkeypatch, capsys):
    items = [{"id": f"dreq_{index:032x}", "capability": "alarm", "state": "set", "fire_at": "2099-01-01T00:00:00Z",
              "time_zone": "UTC"} for index in range(21)]
    _code, body, _ = run(monkeypatch, capsys, "vibe device alarm list", FakeService(list_items={"items": items}))
    assert "More items follow: run `vibe device alarm list --page 2`" in body["next"]


def test_every_app_too_old_text_says_the_same_plain_thing():
    """Product, 11-30: the gap people meet at the switch gets one wording everywhere."""

    texts = [cli_device.next_for_error(None, "app_update_required", {}),
             cli_device.next_for_request(cli_device.ALARM, {"capability": "alarm", "operation": "alarm.create",
                                                           "state": "failed", "reason": "app_update_required",
                                                           "device": "My iPhone"}),
             cli_device.present("device_list", {"devices": [{"id": "dev_1", "kind": "iphone", "name": "My iPhone",
                                                             "update_required": True, "capabilities": {}}]})
             ["devices"][0]["next"]]
    for text in texts:
        assert "needs the newer Avibe App; tell the user to update it" in text, text
