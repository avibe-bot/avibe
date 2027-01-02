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


_DEVICE_UNAVAILABLE_NEXT = (
    "No linked device can do this now (none linked, switched off in Settings > Devices, or not this kind). "
    "Run `vibe device list` and tell the user what it shows; do not pick another device or a Task."
)
_NO_PHONE_NEXT = (
    "No iPhone is linked. To add one, the user installs the Avibe App, signs in, and opens this instance in it."
)
_NO_LINKED_DEVICE_NEXT = (
    "No iPhone is linked to this Avibe yet, so there is no Health status to check. Tell the user to install "
    "the Avibe App, sign in, and open this instance in it; run this command again only after they say they have."
)
_NOT_CONNECTED_NEXT = (
    "The user has not connected Health. Run `vibe device health connect`; they approve on the iPhone. "
    "`vibe device health people` names who else here has."
)
_NOTHING_TO_DISCONNECT_NEXT = "Health was not syncing from a phone, so nothing changed."
_UNAVAILABLE_NEXT = (
    "Avibe could not check its devices just now, so this command did nothing: nothing new was sent and "
    "nothing changed. Try again in a minute; if it fails again, tell the user. It does not mean no device can do it."
)


def _enter_ready_unlinked_home(stack, home, monkeypatch, *, cloud_reachable: bool = True):
    """Build a real READY paired home with no linked phone and no owner observation."""
    from contextlib import closing
    import sqlite3
    from types import SimpleNamespace

    from config import paths
    from config.v2_config import V2Config
    from core import device_channel_release
    from core.handlers import mobile_health
    from storage.db import dispose_cached_sqlite_engines
    from storage.importer import reset_ensured_sqlite_state
    from storage.remote_access_authorization_service import reconcile_instance_binding
    from tests.fixtures.device_serving_origin import serving_paired_origin
    from vibe import permissions
    from vibe.device_storage_state import current_state

    home.mkdir(mode=0o700)
    monkeypatch.setenv("AVIBE_HOME", str(home))
    monkeypatch.delenv("AVIBE_SESSION_ID", raising=False)
    dispose_cached_sqlite_engines()
    reset_ensured_sqlite_state()
    monkeypatch.setattr(device_channel_release, "SHIPS_V1", True)
    monkeypatch.setattr(cli_device, "_service", lambda: devices)

    cfg = V2Config.default()
    cloud = cfg.remote_access.vibe_cloud
    cloud.enabled = True
    cloud.backend_url = "https://fixture.invalid"
    cloud.instance_id = "inst_unlinked_ready"
    cloud.instance_secret = "fixture-runtime-credential"
    cloud.instance_kind = "personal"
    cfg.save()

    cloud_calls = []

    def fake_permissions(c):
        cloud_calls.append(c.remote_access.vibe_cloud.instance_id)
        if not cloud_reachable:
            raise mobile_health.LiveOwnerUnavailable()
        return SimpleNamespace(
            source="live",
            projection={
                "instance": {"id": c.remote_access.vibe_cloud.instance_id},
                "access": {"owner": {"user_id": "owner", "email": "owner@test.invalid"}},
            },
        )

    monkeypatch.setattr(permissions, "_get_current_permissions", fake_permissions)
    stack.enter_context(serving_paired_origin(monkeypatch, cfg))
    assert reconcile_instance_binding(instance_id=cloud.instance_id, instance_kind=cloud.instance_kind)["ready"]
    registry = paths.get_sqlite_state_path()
    assert registry.resolve().is_relative_to(home.resolve())
    with closing(sqlite3.connect(registry)) as db:
        assert db.execute("SELECT count(*) FROM device_channel_links").fetchone()[0] == 0
        assert db.execute("SELECT count(*) FROM device_channel_observations").fetchone()[0] == 0
    assert current_state().state == "ready"
    return registry, cloud_calls


@pytest.mark.no_sqlite_template
def test_device_commands_before_first_link_on_ready_home(tmp_path, monkeypatch):
    """Every `vibe device` command on a real READY home with no link and no observation reports its exact code and next."""
    from contextlib import ExitStack, closing
    import sqlite3

    dummy_id = "dreq_" + "0" * 32

    with ExitStack() as stack:
        registry, cloud_calls = _enter_ready_unlinked_home(stack, tmp_path / "local-cmds", monkeypatch)

        listed = vibe_device("vibe device list")
        assert listed["ok"] is True and listed["next"] == _NO_PHONE_NEXT

        status = vibe_device("vibe device health status")
        assert (status["ok"], status["read_allowed"], status["sync_state"], status["diagnostic"]) == (
            True, False, "unknown", {"code": "no_linked_device"})
        assert status["next"] == _NO_LINKED_DEVICE_NEXT

        disconnected = vibe_device("vibe device health disconnect")
        assert disconnected["ok"] is True and disconnected["disconnected"] is False
        assert disconnected["next"] == _NOTHING_TO_DISCONNECT_NEXT

        for cmd in (
            "vibe device health connect --wait 0",
            "vibe device alarm create --title 'Wake up' --at 2099-12-01T07:00 --wait 0",
            "vibe device alarm list",
            f"vibe device alarm cancel {dummy_id} --wait 0",
            "vibe device reminder create --title 'Check' --at 2099-12-01T07:00 --wait 0",
            "vibe device reminder list",
            f"vibe device reminder cancel {dummy_id} --wait 0",
            f"vibe device request show {dummy_id}",
            f"vibe device request wait {dummy_id} --wait 0",
            f"vibe device request cancel {dummy_id}",
        ):
            out = vibe_device(cmd)
            assert (out["ok"], out["code"], out["next"]) == (False, "device_unavailable", _DEVICE_UNAVAILABLE_NEXT), cmd

        assert cloud_calls == []
        with closing(sqlite3.connect(registry)) as db:
            assert db.execute("SELECT count(*) FROM device_channel_links").fetchone()[0] == 0
            assert db.execute("SELECT count(*) FROM device_channel_observations").fetchone()[0] == 0

        erased = vibe_device("vibe device health disconnect --erase")
        assert erased["ok"] is True and erased["purged"] is True and "next" not in erased
        assert cloud_calls == []

    for label, cmd in (
        ("read-default", "vibe device health read"),
        ("read-window", "vibe device health read --metric steps --period last7d"),
        ("read-refresh", "vibe device health read --metric steps --period today --refresh --wait 0"),
    ):
        with ExitStack() as stack:
            _, cloud_calls = _enter_ready_unlinked_home(stack, tmp_path / f"reachable-{label}", monkeypatch, cloud_reachable=True)
            out = vibe_device(cmd)
            assert (out["ok"], out["code"], out["next"]) == (False, "not_connected", _NOT_CONNECTED_NEXT), cmd
            assert len(cloud_calls) == 1

    with ExitStack() as stack:
        _, cloud_calls = _enter_ready_unlinked_home(stack, tmp_path / "unreachable-read", monkeypatch, cloud_reachable=False)
        out = vibe_device("vibe device health read")
        assert (out["ok"], out["code"], out["next"]) == (False, "instance_eligibility_unavailable", _UNAVAILABLE_NEXT)
        assert len(cloud_calls) == 1


@pytest.mark.no_sqlite_template
@pytest.mark.parametrize("state_kind", ["waiting", "waiting-quiet", "unusable", "unreachable"])
def test_device_commands_on_waiting_unusable_and_unreachable_homes(tmp_path, monkeypatch, state_kind):
    """Every `vibe device` command gives one storage answer on real WAITING/UNUSABLE homes and falls back on unreachable."""
    from contextlib import ExitStack, closing
    import os
    import sqlite3

    import main as service
    from config import paths
    from config.v2_config import V2Config
    from core import device_channel_release
    from storage.db import dispose_cached_sqlite_engines
    from storage.importer import repair_sqlite_state, reset_ensured_sqlite_state
    from storage.mobile_store import MobileStore
    from storage.remote_access_authorization_service import reconcile_instance_binding
    from tests.fixtures.device_serving_origin import serving_prepared_origin
    from vibe import device_cutover_handoff as handoff, internal_client, permissions, runtime
    from vibe.device_storage_state import DeviceStorageState, current_state

    dummy_id = "dreq_" + "0" * 32
    all_non_list_commands = (
        "vibe device health status",
        "vibe device health connect --wait 0",
        "vibe device health read",
        "vibe device health read --metric steps --period last7d",
        "vibe device health read --metric steps --period today --refresh --wait 0",
        "vibe device health disconnect",
        "vibe device health disconnect --erase",
        "vibe device alarm create --title 'Wake up' --at 2099-12-01T07:00 --wait 0",
        "vibe device alarm list",
        f"vibe device alarm cancel {dummy_id} --wait 0",
        "vibe device reminder create --title 'Check' --at 2099-12-01T07:00 --wait 0",
        "vibe device reminder list",
        f"vibe device reminder cancel {dummy_id} --wait 0",
        f"vibe device request show {dummy_id}",
        f"vibe device request wait {dummy_id} --wait 0",
        f"vibe device request cancel {dummy_id}",
    )

    if state_kind == "unreachable":
        with ExitStack() as stack:
            _, cloud_calls = _enter_ready_unlinked_home(
                stack, tmp_path / "unreachable-home", monkeypatch, cloud_reachable=False
            )
            monkeypatch.setattr(internal_client, "health_identity_sync", lambda *_a, **_kw: None)

            listed = vibe_device("vibe device list")
            assert listed["ok"] is True and [d["kind"] for d in listed["devices"]] == ["host"]
            assert listed["next"] == cli_device.PHONES_UNAVAILABLE_NEXT

            status = vibe_device("vibe device health status")
            assert (status["ok"], status["read_allowed"], status["sync_state"], status["diagnostic"]) == (
                True, False, "unknown", {"code": "instance_eligibility_unavailable"},
            )
            assert status["next"] == _UNAVAILABLE_NEXT

            alarm_list = vibe_device("vibe device alarm list")
            assert (alarm_list["ok"], alarm_list["code"], alarm_list["next"]) == (
                False, "device_unavailable", _DEVICE_UNAVAILABLE_NEXT,
            )
            assert cloud_calls == []
        return

    home = tmp_path / f"home-{state_kind}"
    home.mkdir(mode=0o700)
    monkeypatch.setenv("AVIBE_HOME", str(home))
    monkeypatch.delenv("AVIBE_SESSION_ID", raising=False)
    dispose_cached_sqlite_engines()
    reset_ensured_sqlite_state()

    cfg = V2Config.default()
    cloud = cfg.remote_access.vibe_cloud
    cloud.enabled = True
    cloud.backend_url = "https://fixture.invalid"
    cloud.instance_id = f"inst_{state_kind.replace('-', '_')}"
    cloud.instance_secret = "fixture-runtime-credential"
    cloud.instance_kind = "personal"
    cfg.save()

    with monkeypatch.context() as prior:
        prior.setattr(device_channel_release, "SHIPS_V1", False)
        repair_sqlite_state(primary_platform=cfg.platform, include_counts=False)
        if state_kind == "waiting":
            MobileStore()
        elif state_kind == "unusable":
            mobile_dir = paths.get_sqlite_state_path().parent / "mobile"
            mobile_dir.mkdir(mode=0o700, exist_ok=True)
            (mobile_dir / "mobile.sqlite3").write_bytes(b"corrupted-health-database-bytes")

    reg = paths.get_sqlite_state_path()
    assert reg.resolve().is_relative_to(home.resolve())
    monkeypatch.setattr(device_channel_release, "SHIPS_V1", True)
    monkeypatch.setattr(cli_device, "_service", lambda: devices)

    def _forbid_cloud(*_args, **_kwargs):
        pytest.fail("non-ready device storage must not contact the account service")

    monkeypatch.setattr(permissions, "_get_current_permissions", _forbid_cloud)
    monkeypatch.setattr(permissions, "get_current_permissions", _forbid_cloud)

    if state_kind == "waiting-quiet":
        visible = handoff.processes.Generation(700000, "1234.5", "ui")
        monkeypatch.setattr(handoff.processes, "discover", lambda **_: {visible})
        real_listener = handoff.processes.has_listener
        monkeypatch.setattr(
            handoff.processes, "has_listener", lambda g: True if g == visible else real_listener(g)
        )
    else:
        monkeypatch.setattr(handoff.processes.psutil, "pids", lambda: [os.getpid()])

    expected_storage, expected_code, expected_reason, expected_next = {
        "waiting": (
            DeviceStorageState("waiting", quiet=False, restart_helps=True),
            "device_storage_waiting",
            None,
            cli_device.DEVICE_STORAGE_WAITING_NEXT,
        ),
        "waiting-quiet": (
            DeviceStorageState("waiting", quiet=True, restart_helps=True),
            "device_storage_waiting",
            None,
            cli_device.DEVICE_STORAGE_WAITING_NEXT,
        ),
        "unusable": (
            DeviceStorageState("unusable", quiet=False),
            "device_storage_unusable",
            None,
            cli_device.DEVICE_STORAGE_UNUSABLE_NEXT,
        ),
    }[state_kind]

    with ExitStack() as stack:
        if state_kind == "waiting":
            private = reg.parent / "mobile" / "mobile.sqlite3"
            locker = stack.enter_context(closing(sqlite3.connect(private, timeout=0, isolation_level=None)))
            locker.execute("BEGIN EXCLUSIVE")
            stack.callback(locker.execute, "ROLLBACK")

        stack.callback(
            lambda: runtime.release_service_instance_lock() if runtime.current_process_owns_service_instance() else None
        )
        dispose_cached_sqlite_engines()
        reset_ensured_sqlite_state()
        with service._shipping_preparation() as prepare:
            prepare(cfg)
        assert prepare.device_storage == expected_storage
        assert not getattr(prepare, "device_staged_generation", None)
        assert reconcile_instance_binding(instance_id=cloud.instance_id, instance_kind=cloud.instance_kind)["ready"]

        stack.enter_context(serving_prepared_origin(monkeypatch, prepare))
        assert current_state() == expected_storage

        listed = vibe_device("vibe device list")
        assert listed["ok"] is True and [d["kind"] for d in listed["devices"]] == ["host"]
        assert listed["next"] == expected_next

        for cmd in all_non_list_commands:
            out = vibe_device(cmd)
            assert (out["ok"], out["code"], out.get("reason"), out["next"]) == (
                False, expected_code, expected_reason, expected_next,
            ), (state_kind, cmd, out)

        with closing(sqlite3.connect(reg)) as db:
            assert db.execute("SELECT count(*) FROM device_channel_links").fetchone()[0] == 0
            assert db.execute("SELECT count(*) FROM device_channel_observations").fetchone()[0] == 0
