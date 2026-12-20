"""Unit tests for the CLI-to-Desktop migration matrix rehearsal (Cases A, B, C1/C2, E)."""
from __future__ import annotations

from dataclasses import replace
import json
from pathlib import Path
import stat

import pytest

from scripts import smoke_desktop_case_d as case_d
from scripts import smoke_desktop_first_open_attach as attach
from scripts import smoke_desktop_migration_matrix as matrix


@pytest.mark.parametrize(
    ("raw_mode", "second_tag", "expected"),
    [
        ("case_a", "", "case_a"),
        ("case_b", "", "case_b"),
        ("case_e", "", "case_e"),
        ("case_c", "gh-v3.2.15rc4", "case_c"),
        ("cases_a_e", "gh-v3.2.15rc4", "cases_a_e"),
        ("cases_a_e_with_d", "gh-v3.2.15rc4", "cases_a_e_with_d"),
    ],
)
def test_resolve_mode_accepts_matrix_modes(raw_mode: str, second_tag: str, expected: str):
    assert case_d.resolve_mode(raw_mode, second_tag) == expected


@pytest.mark.parametrize("raw_mode", ["case_c", "cases_a_e", "cases_a_e_with_d"])
def test_resolve_mode_requires_second_tag_for_skew_and_full_matrix(raw_mode: str):
    with pytest.raises(ValueError):
        case_d.resolve_mode(raw_mode, "")


def test_cold_computer_use_handshake_positive_and_negative_cases():
    valid_cu = {
        "supported": True,
        "status": "off",
        "reason": "never_enabled",
        "enabled": False,
        "host_platform": "macos",
    }
    valid_caps = {
        "computer_use_schema": 1,
        "computer_use_tool_profile": "session-display-v1",
        "computer_use_desktop_profile": "mac-desktop-control-v1",
    }
    res = matrix.assert_cold_computer_use_handshake(
        page_status=200,
        page_content_type="text/html; charset=utf-8",
        page_body=b"<!doctype html><html><body></body></html>",
        cu_status=valid_cu,
        capabilities_status=200,
        capabilities_payload=valid_caps,
    )
    assert res["supported"] is True
    assert res["status"] == "off"
    assert res["reason"] == "never_enabled"
    assert res["capabilities_desktop_profile"] == "mac-desktop-control-v1"

    # supported=false / unsupported_host proves no lock handshake -> fail.
    with pytest.raises(attach.AttachAssertionError) as no_hs:
        matrix.assert_cold_computer_use_handshake(
            page_status=200,
            page_content_type="text/html",
            page_body=b"<html></html>",
            cu_status={"supported": False, "status": "unavailable", "reason": "unsupported_host", "host_platform": "macos"},
            capabilities_status=200,
            capabilities_payload=valid_caps,
        )
    assert no_hs.value.reason == "cu_cold_handshake_not_supported"

    # Capabilities 503 -> fail.
    with pytest.raises(attach.AttachAssertionError) as bad_caps:
        matrix.assert_cold_computer_use_handshake(
            page_status=200,
            page_content_type="text/html",
            page_body=b"<html></html>",
            cu_status=valid_cu,
            capabilities_status=503,
            capabilities_payload={},
        )
    assert bad_caps.value.reason == "desktop_capabilities_unavailable"


def test_preseeded_computer_use_writer_and_assertions(tmp_path: Path):
    state_path = matrix.write_preseeded_computer_use_state(tmp_path)
    assert stat.S_IMODE(state_path.stat().st_mode) == 0o600
    seeded = json.loads(state_path.read_text(encoding="utf-8"))
    assert seeded["schema_version"] == 1
    assert seeded["enabled"] is True
    assert seeded["state"] == "needs_runtime"
    assert seeded["shell_pid"] == 1
    assert Path(seeded["tool_snapshot"]["path"]).is_absolute()
    assert len(seeded["tool_snapshot"]["sha256"]) == 64

    cu_ok = {
        "supported": True,
        "status": "needs_permission",
        "reason": "accessibility",
        "enabled": True,
        "host_platform": "macos",
    }
    state_ok = {
        **seeded,
        "state": "needs_permission",
        "reason": "accessibility",
        "shell_pid": 54321,
        "tool_snapshot": {
            "path": "/Applications/Avibe.app/Contents/Resources/snapshot.json",
            "sha256": matrix.COMPUTER_USE_DESKTOP_SNAPSHOT_SHA256,
        },
    }
    res_a = matrix.assert_preseeded_computer_use_handshake(
        cu_status=cu_ok,
        state_record=state_ok,
        expected_shell_pid=54321,
        require_desktop_control_snapshot=True,
    )
    assert res_a["state_shell_pid_matches"] is True
    assert res_a["negotiated_profile"] == "mac-desktop-control-v1"

    # screen_recording is also valid.
    res_sr = matrix.assert_preseeded_computer_use_handshake(
        cu_status={**cu_ok, "reason": "screen_recording"},
        state_record=state_ok,
        expected_shell_pid=54321,
        require_desktop_control_snapshot=True,
    )
    assert res_sr["reason"] == "screen_recording"

    # Negative: shell_not_running / state_unverified / needs_runtime must fail.
    for bad_status, bad_reason in (
        ("unavailable", "shell_not_running"),
        ("unavailable", "state_unverified"),
        ("needs_runtime", "needs_runtime"),
    ):
        with pytest.raises(attach.AttachAssertionError) as bad_exc:
            matrix.assert_preseeded_computer_use_handshake(
                cu_status={**cu_ok, "status": bad_status, "reason": bad_reason},
                state_record=state_ok,
                expected_shell_pid=54321,
                require_desktop_control_snapshot=True,
            )
        assert bad_exc.value.reason == "cu_preseeded_not_needs_permission"

    # Negative: mismatched shell_pid fails closed.
    with pytest.raises(attach.AttachAssertionError) as pid_exc:
        matrix.assert_preseeded_computer_use_handshake(
            cu_status=cu_ok,
            state_record={**state_ok, "shell_pid": 99999},
            expected_shell_pid=54321,
            require_desktop_control_snapshot=True,
        )
    assert pid_exc.value.reason == "cu_state_shell_pid_mismatch"

    # Case A requires mac-desktop-control-v1; Case C accepts older approved session-display-v1 profile.
    older_state = {
        **state_ok,
        "tool_snapshot": {
            "path": "/Applications/Avibe.app/Contents/Resources/snapshot.json",
            "sha256": matrix.COMPUTER_USE_SESSION_DISPLAY_SHA256,
        },
    }
    with pytest.raises(attach.AttachAssertionError) as snap_exc:
        matrix.assert_preseeded_computer_use_handshake(
            cu_status=cu_ok,
            state_record=older_state,
            expected_shell_pid=54321,
            require_desktop_control_snapshot=True,
        )
    assert snap_exc.value.reason == "cu_snapshot_not_mac_desktop_control_v1"

    res_c = matrix.assert_preseeded_computer_use_handshake(
        cu_status=cu_ok,
        state_record=older_state,
        expected_shell_pid=54321,
        require_desktop_control_snapshot=False,
    )
    assert res_c["negotiated_profile"] == "session-display-v1"

    # Unapproved sha256 fails even in Case C.
    with pytest.raises(attach.AttachAssertionError) as unapp_exc:
        matrix.assert_preseeded_computer_use_handshake(
            cu_status=cu_ok,
            state_record={**state_ok, "tool_snapshot": {"path": "/x", "sha256": "0" * 64}},
            expected_shell_pid=54321,
            require_desktop_control_snapshot=False,
        )
    assert unapp_exc.value.reason == "cu_snapshot_unapproved"


def test_full_desktop_switch_i18n_lookup_reads_real_en_and_zh_catalogs():
    skew = matrix.summarize_full_desktop_switch(
        200,
        {"supported": True, "available": False, "enabled": False, "reason": "desktop_profile_unavailable"},
    )
    assert skew["i18n_key"] == "settings.computerUse.desktopControl.availability.desktopProfileUnavailable"
    assert "Avibe Desktop" in (skew["ui_text_en"] or "")
    assert "Avibe Desktop" in (skew["ui_text_zh"] or "")

    perm = matrix.summarize_full_desktop_switch(
        200,
        {"supported": True, "available": False, "enabled": False, "reason": "accessibility"},
    )
    assert "Accessibility" in (perm["ui_text_en"] or "")
    assert "辅助功能" in (perm["ui_text_zh"] or "")

    owner = matrix.summarize_full_desktop_switch(403, {"ok": False, "code": "not_owner"})
    assert owner["reason"] == "owner_only"
    assert "owner" in (owner["ui_text_en"] or "").lower()
    assert "所有者" in (owner["ui_text_zh"] or "")

    unknown = matrix.summarize_full_desktop_switch(
        200,
        {"supported": True, "available": False, "enabled": False, "reason": "future_reason_code"},
    )
    assert unknown["i18n_key"] == matrix.DEFAULT_DESKTOP_CONTROL_UNAVAILABLE_KEY
    assert unknown["ui_text_en"]
    assert unknown["ui_text_zh"]


def test_inspect_served_ui_badge_bundle_follows_vite_chunks_and_checks_ownership():
    pages = {
        "/": (200, "text/html", b'<html><script type="module" src="/assets/index-aaa.js"></script></html>'),
        "/assets/index-aaa.js": (
            200,
            "application/javascript",
            b'const chunks=["assets/VersionBadge-bbb.js","../evil.js"];'
            b'const a="data-version-trigger";',
        ),
        "/assets/VersionBadge-bbb.js": (
            200,
            "application/javascript",
            b'const o={desktopManaged:null};const s="data-version-chip data-update-panel /api/upgrade confirm_interrupt";',
        ),
    }

    def fake_fetch(path: str):
        assert ".." not in path
        return pages.get(path, (404, "text/plain", b""))

    summary = matrix.inspect_served_ui_badge_bundle(
        version_payload={"current": "3.2.15rc6", "managed_by": None},
        expected_version="3.2.15rc6",
        fetcher=fake_fetch,
    )
    assert summary["service_managed_by"] is None
    assert summary["markers_missing"] == []
    assert summary["pr5885_badge_fix_present"] is True

    # Pre-PR-#5885 bundle containing existing `dashboard.desktopManagedUpdate*` i18n keys
    # must NOT false-positive as pr5885_badge_fix_present.
    pre_fix_pages = {
        "/": (200, "text/html", b'<html><script type="module" src="/assets/index-old.js"></script></html>'),
        "/assets/index-old.js": (
            200,
            "application/javascript",
            b'const k="dashboard.desktopManagedUpdate dashboard.desktopManagedUpdateMemberHint '
            b'data-version-trigger data-version-chip data-update-panel /api/upgrade confirm_interrupt";',
        ),
    }
    pre_summary = matrix.inspect_served_ui_badge_bundle(
        version_payload={"current": "3.2.15rc5", "managed_by": None},
        expected_version="3.2.15rc5",
        fetcher=lambda p: pre_fix_pages.get(p, (404, "", b"")),
    )
    assert pre_summary["markers_missing"] == []
    assert pre_summary["pr5885_badge_fix_present"] is False

    # Desktop-managed service must fail standalone badge assertion.
    with pytest.raises(attach.AttachAssertionError) as mgd_exc:
        matrix.inspect_served_ui_badge_bundle(
            version_payload={"current": "3.2.15rc6", "managed_by": "desktop"},
            expected_version="3.2.15rc6",
            fetcher=fake_fetch,
        )
    assert mgd_exc.value.reason == "version_badge_not_standalone_service"

    # Missing required markers fails closed.
    with pytest.raises(attach.AttachAssertionError) as miss_exc:
        matrix.inspect_served_ui_badge_bundle(
            version_payload={"current": "3.2.15rc6", "managed_by": None},
            expected_version="3.2.15rc6",
            fetcher=lambda p: (200, "text/html", b"<html></html>") if p == "/" else (404, "", b""),
        )
    assert miss_exc.value.reason == "version_badge_bundle_markers_missing"


def test_evaluate_case_b_cli_start_accepts_single_service_and_rejects_duplicates():
    rid = "a" * 64
    base_kw = dict(
        expected_runtime_id=rid,
        expected_version="3.2.15rc5",
        desktop_service_pid=1001,
        desktop_ui_pid=1002,
        desktop_service_origin={"origin": "desktop_private_tree", "rel_exe": "trees.noindex/x", "cwd_scope": "desktop_private_tree"},
        desktop_ui_origin={"origin": "desktop_private_tree", "rel_exe": "trees.noindex/x", "cwd_scope": "desktop_private_tree"},
        desktop_ready={"product": "avibe", "ready": True, "desktop_runtime_id": rid},
        desktop_version_payload={"current": "3.2.15rc5", "managed_by": "desktop"},
        desktop_listeners=(1002,),
        cli_start_exit=0,
        after_service_pid=1001,
        after_ui_pid=1002,
        after_service_alive=True,
        after_ui_alive=True,
        after_ready={"product": "avibe", "ready": True, "desktop_runtime_id": rid},
        after_listeners=(1002,),
        extra_cli_samples=[],
    )
    ok = matrix.evaluate_case_b_cli_start(**base_kw)
    assert ok["service_count"] == 1
    assert ok["cli_start_behavior"] == "adopted_existing_single_service"

    refused = matrix.evaluate_case_b_cli_start(**{**base_kw, "cli_start_exit": 1})
    assert refused["cli_start_behavior"] == "refused_leaving_single_service"

    # Duplicate CLI service spawned -> FAIL.
    with pytest.raises(attach.AttachAssertionError) as dup_exc:
        matrix.evaluate_case_b_cli_start(
            **{
                **base_kw,
                "extra_cli_samples": [
                    case_d.ProcessSample(2001, 1, "script_install_generation", "service", "install-generations/g/py", "service_main")
                ],
            }
        )
    assert dup_exc.value.reason == "case_b_duplicate_service_started"

    # Replaced service PID -> FAIL.
    with pytest.raises(attach.AttachAssertionError) as rep_exc:
        matrix.evaluate_case_b_cli_start(**{**base_kw, "after_service_pid": 2001})
    assert rep_exc.value.reason == "case_b_service_replaced_by_cli_start"


def test_assert_case_e_after_desktop_removal_and_markdown_rendering():
    before = attach.AttachSnapshot(
        service_pid=4201,
        ui_pid=4202,
        avibe_tree={
            "config/config.json": attach.FileEntry(kind="file", mode=0o600, sha256="a" * 64),
            "state/vibe.sqlite": attach.FileEntry(kind="file", mode=0o644, sha256="b" * 64),
        },
        config_sha256="a" * 64,
        launch_agents={},
        real_launch_agents={},
        launchctl_labels=("com.apple.Finder",),
        sqlite_core_digests={"agent_sessions": "1" * 64},
        update_state_protected={"install_id": "id-1"},
    )
    after = replace(before)
    ok = matrix.assert_case_e_after_desktop_removal(
        before=before,
        after=after,
        control_after=before,
        expected_version="3.2.15rc5",
        app_exists=False,
        app_support_exists=False,
        service_alive=True,
        ui_alive=True,
        ready_payload={"product": "avibe", "ready": True},
        health_payload={"status": "ok"},
        version_payload={"current": "3.2.15rc5", "managed_by": None},
        cu_status={"supported": False, "status": "unavailable", "reason": "unsupported_host"},
        vibe_version_exit=0,
        vibe_version_output="avibe 3.2.15rc5\n",
        vibe_launcher_intact=True,
    )
    assert ok["app_deleted"] is True
    assert ok["cu_degraded_cleanly"] is True

    # SQLite core state mutation fails closed.
    with pytest.raises(attach.AttachAssertionError) as sql_exc:
        matrix.assert_case_e_after_desktop_removal(
            before=before,
            after=replace(after, sqlite_core_digests={"agent_sessions": "9" * 64}),
            control_after=before,
            expected_version="3.2.15rc5",
            app_exists=False,
            app_support_exists=False,
            service_alive=True,
            ui_alive=True,
            ready_payload={"product": "avibe", "ready": True},
            health_payload={"status": "ok"},
            version_payload={"current": "3.2.15rc5", "managed_by": None},
            cu_status={"supported": False, "status": "unavailable"},
            vibe_version_exit=0,
            vibe_version_output="avibe 3.2.15rc5\n",
            vibe_launcher_intact=True,
        )
    assert sql_exc.value.reason == "case_e_sqlite_core_state_changed"

    # Markdown table includes both case summary and Case C en/zh whole-desktop switch copy.
    fd = matrix.summarize_full_desktop_switch(
        200,
        {"supported": True, "available": False, "enabled": False, "reason": "desktop_profile_unavailable"},
    )
    md = matrix.render_matrix_markdown(
        "gh-v3.2.15rc5",
        "gh-v3.2.15rc4",
        [
            {
                "id": "C1",
                "status": "pass",
                "desktop_tag": "gh-v3.2.15rc5",
                "cli_tag": "gh-v3.2.15rc4",
                "what_a_user_gets": "Skewed attach succeeded.",
                "details": {"full_desktop_switch_preseeded": fd},
            }
        ],
    )
    assert "| C1 | gh-v3.2.15rc5 -> gh-v3.2.15rc4 | PASS |" in md
    assert "desktop_profile_unavailable" in md
    assert "当前 Avibe Desktop 不提供整个桌面操作" in md


def test_case_b_cleans_up_partially_started_cli_seed_on_failure(monkeypatch, tmp_path: Path):
    bundle = matrix.VerifiedReleaseBundle(
        tag="gh-v3.2.15rc5",
        desktop_version="3.2.15-rc.5",
        package_version="3.2.15rc5",
        wheel=tmp_path / "avibe.whl",
        app=tmp_path / "Avibe.app",
        binary=tmp_path / "Avibe.app/Contents/MacOS/Avibe",
        manifest={"archive_sha256": "a" * 64},
    )
    vibe_bin = tmp_path / "case-b/h/.local/bin/vibe"

    def fake_install(_wheel, _case_root, _avibe_home, _bin_dir, _env):
        vibe_bin.parent.mkdir(parents=True, exist_ok=True)
        vibe_bin.write_text("#!/bin/sh\n", encoding="utf-8")
        return vibe_bin

    stopped_cmds: list[list[str]] = []

    monkeypatch.setattr(matrix.intel_smoke, "occupied", lambda: False)
    monkeypatch.setattr(case_d, "_install_cli_wheel", fake_install)
    monkeypatch.setattr(case_d, "_start_cli_service", lambda *_a, **_kw: (_ for _ in ()).throw(TimeoutError("seed failed")))
    monkeypatch.setattr(
        matrix.subprocess,
        "run",
        lambda cmd, **_kw: stopped_cmds.append(list(cmd)) or type("R", (), {"returncode": 0})(),
    )

    with pytest.raises(TimeoutError, match="seed failed"):
        matrix._run_case_b(
            main_bundle=bundle,
            case_root=tmp_path / "case-b",
            uv_cache=tmp_path / "uv-cache",
            uv_python=tmp_path / "uv-python",
        )
    assert stopped_cmds == [[str(vibe_bin), "stop"]]
