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
        "controller_id": "ctrl-case-a",
        "computer_use_schema": 1,
        "computer_use_tool_profile": "session-display-v1",
        "computer_use_desktop_profile": "mac-desktop-control-v2",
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
    assert res["capabilities_desktop_profile"] == "mac-desktop-control-v2"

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

    # Legacy schema-0 response (vibe/internal_client.py:1467-1471) must fail closed [P2-3].
    with pytest.raises(attach.AttachAssertionError) as legacy_caps:
        matrix.assert_cold_computer_use_handshake(
            page_status=200,
            page_content_type="text/html",
            page_body=b"<html></html>",
            cu_status=valid_cu,
            capabilities_status=200,
            capabilities_payload={"computer_use_schema": 0, "controller_id": "legacy"},
        )
    assert legacy_caps.value.reason == "desktop_capabilities_schema_unsupported"

    # Schema >= 1 missing required tool profile marker must fail closed [P2-3].
    with pytest.raises(attach.AttachAssertionError) as missing_profile:
        matrix.assert_cold_computer_use_handshake(
            page_status=200,
            page_content_type="text/html",
            page_body=b"<html></html>",
            cu_status=valid_cu,
            capabilities_status=200,
            capabilities_payload={"computer_use_schema": 1, "controller_id": "ctrl-1"},
        )
    assert missing_profile.value.reason == "desktop_capabilities_profile_missing"

    # Case A requires mac-desktop-control-v2; Case C accepts schema>=1 + session-display-v1 without desktop profile.
    caps_without_desktop_profile = {
        "computer_use_schema": 1,
        "controller_id": "ctrl-1",
        "computer_use_tool_profile": "session-display-v1",
    }
    with pytest.raises(attach.AttachAssertionError) as missing_desk_prof:
        matrix.assert_cold_computer_use_handshake(
            page_status=200,
            page_content_type="text/html",
            page_body=b"<html></html>",
            cu_status=valid_cu,
            capabilities_status=200,
            capabilities_payload=caps_without_desktop_profile,
            require_desktop_control_profile=True,
        )
    assert missing_desk_prof.value.reason == "desktop_capabilities_desktop_profile_missing"

    ok_c = matrix.assert_cold_computer_use_handshake(
        page_status=200,
        page_content_type="text/html",
        page_body=b"<html></html>",
        cu_status=valid_cu,
        capabilities_status=200,
        capabilities_payload=caps_without_desktop_profile,
        require_desktop_control_profile=False,
    )
    assert ok_c["capabilities_computer_use_schema"] == 1
    assert ok_c["capabilities_tool_profile"] == "session-display-v1"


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
    assert res_a["negotiated_profile"] == "mac-desktop-control-v2"

    # screen_recording is also valid.
    res_sr = matrix.assert_preseeded_computer_use_handshake(
        cu_status={**cu_ok, "reason": "screen_recording"},
        state_record=state_ok,
        expected_shell_pid=54321,
        require_desktop_control_snapshot=True,
    )
    assert res_sr["reason"] == "screen_recording"

    # Hosted runners may be pre-granted Accessibility/Screen Recording and reach status="ready" (reason=None).
    cu_ready = {
        "supported": True,
        "status": "ready",
        "reason": None,
        "enabled": True,
        "host_platform": "macos",
    }
    res_ready = matrix.assert_preseeded_computer_use_handshake(
        cu_status=cu_ready,
        state_record={**state_ok, "state": "ready", "reason": None},
        expected_shell_pid=54321,
        require_desktop_control_snapshot=True,
    )
    assert res_ready["status"] == "ready"
    assert res_ready["reason"] is None
    assert res_ready["negotiated_profile"] == "mac-desktop-control-v2"

    # Negative: status="ready" with a non-null reason fails closed.
    with pytest.raises(attach.AttachAssertionError) as bad_ready:
        matrix.assert_preseeded_computer_use_handshake(
            cu_status={**cu_ready, "reason": "unexpected"},
            state_record=state_ok,
            expected_shell_pid=54321,
            require_desktop_control_snapshot=True,
        )
    assert bad_ready.value.reason == "cu_preseeded_ready_unexpected_reason"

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
        assert bad_exc.value.reason == "cu_preseeded_status_unexpected"

    # Negative: mismatched shell_pid fails closed.
    with pytest.raises(attach.AttachAssertionError) as pid_exc:
        matrix.assert_preseeded_computer_use_handshake(
            cu_status=cu_ok,
            state_record={**state_ok, "shell_pid": 99999},
            expected_shell_pid=54321,
            require_desktop_control_snapshot=True,
        )
    assert pid_exc.value.reason == "cu_state_shell_pid_mismatch"

    # Case A requires mac-desktop-control-v2; Case C accepts older approved session-display-v1 profile.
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
    assert snap_exc.value.reason == "cu_snapshot_not_mac_desktop_control_v2"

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


def _read_i18n_string(path: Path, dotted_key: str) -> str:
    data = json.loads(path.read_text(encoding="utf-8"))
    cur: object = data
    for segment in dotted_key.split("."):
        assert isinstance(cur, dict) and segment in cur, f"Missing i18n key {dotted_key!r} in {path}"
        cur = cur[segment]
    assert isinstance(cur, str) and cur.strip(), f"Expected non-empty string for {dotted_key!r} in {path}"
    return cur


def test_full_desktop_switch_i18n_lookup_reads_real_en_and_zh_catalogs():
    skew_key = "settings.computerUse.desktopControl.availability.desktopProfileUnavailable"
    skew = matrix.summarize_full_desktop_switch(
        200,
        {"supported": True, "available": False, "enabled": False, "reason": "desktop_profile_unavailable"},
    )
    assert skew["i18n_key"] == skew_key
    assert skew["ui_text_en"] == _read_i18n_string(matrix.I18N_EN_PATH, skew_key)
    assert skew["ui_text_zh"] == _read_i18n_string(matrix.I18N_ZH_PATH, skew_key)

    perm_key = "settings.computerUse.desktopControl.availability.accessibility"
    perm = matrix.summarize_full_desktop_switch(
        200,
        {"supported": True, "available": False, "enabled": False, "reason": "accessibility"},
    )
    assert perm["i18n_key"] == perm_key
    assert perm["ui_text_en"] == _read_i18n_string(matrix.I18N_EN_PATH, perm_key)
    assert perm["ui_text_zh"] == _read_i18n_string(matrix.I18N_ZH_PATH, perm_key)

    owner_key = "settings.computerUse.desktopControl.ownerOnly"
    owner = matrix.summarize_full_desktop_switch(403, {"ok": False, "code": "not_owner"})
    assert owner["reason"] == "owner_only"
    assert owner["i18n_key"] == owner_key
    assert owner["ui_text_en"] == _read_i18n_string(matrix.I18N_EN_PATH, owner_key)
    assert owner["ui_text_zh"] == _read_i18n_string(matrix.I18N_ZH_PATH, owner_key)

    unknown = matrix.summarize_full_desktop_switch(
        200,
        {"supported": True, "available": False, "enabled": False, "reason": "future_reason_code"},
    )
    assert unknown["i18n_key"] == matrix.DEFAULT_DESKTOP_CONTROL_UNAVAILABLE_KEY
    assert unknown["ui_text_en"] == _read_i18n_string(matrix.I18N_EN_PATH, matrix.DEFAULT_DESKTOP_CONTROL_UNAVAILABLE_KEY)
    assert unknown["ui_text_zh"] == _read_i18n_string(matrix.I18N_ZH_PATH, matrix.DEFAULT_DESKTOP_CONTROL_UNAVAILABLE_KEY)


def test_version_at_least_pr5885_compares_rc_and_stable_versions():
    assert matrix.version_at_least_pr5885("3.2.15rc4") is False
    assert matrix.version_at_least_pr5885("3.2.15rc5") is False
    assert matrix.version_at_least_pr5885("3.2.15-rc.5") is False
    assert matrix.version_at_least_pr5885("3.2.15rc6") is True
    assert matrix.version_at_least_pr5885("3.2.15-rc.6") is True
    assert matrix.version_at_least_pr5885("3.2.15rc7") is True
    assert matrix.version_at_least_pr5885("3.2.15") is True
    assert matrix.version_at_least_pr5885("3.2.16rc1") is True
    with pytest.raises(attach.AttachAssertionError) as bad_v:
        matrix.version_at_least_pr5885("not-a-version")
    assert bad_v.value.reason == "version_badge_unparseable_service_version"


def test_inspect_served_ui_badge_bundle_follows_vite_chunks_and_checks_ownership():
    pages = {
        "/": (200, "text/html", b'<html><script type="module" src="/assets/index-aaa.js"></script></html>'),
        "/assets/index-aaa.js": (
            200,
            "application/javascript",
            b'const chunks=[`assets/VersionBadge-bbb.js`,"../evil.js"];'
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
    assert summary["pr5885_markers_required"] is True
    assert summary["desktop_managed_property_marker_seen_in_sampled_chunks"] is True

    # Pre-PR-#5885 release (3.2.15rc5) with only chip+trigger and existing `dashboard.desktopManagedUpdate*`
    # i18n keys PASSES and records 'marker absent: predates #5885' as informational (not a failure).
    pre_fix_pages = {
        "/": (200, "text/html", b'<html><script type="module" src="/assets/index-old.js"></script></html>'),
        "/assets/index-old.js": (
            200,
            "application/javascript",
            b'const k="dashboard.desktopManagedUpdate dashboard.desktopManagedUpdateMemberHint '
            b'data-version-trigger data-version-chip";',
        ),
    }
    pre_summary = matrix.inspect_served_ui_badge_bundle(
        version_payload={"current": "3.2.15rc5", "managed_by": None},
        expected_version="3.2.15rc5",
        fetcher=lambda p: pre_fix_pages.get(p, (404, "", b"")),
    )
    assert pre_summary["pr5885_markers_required"] is False
    assert pre_summary["pr5885_check_status"] == "marker absent: predates #5885"
    assert pre_summary["desktop_managed_property_marker_seen_in_sampled_chunks"] is False

    # Same bundle on >= 3.2.15rc6 MUST FAIL because #5885 markers are required.
    with pytest.raises(attach.AttachAssertionError) as rc6_miss:
        matrix.inspect_served_ui_badge_bundle(
            version_payload={"current": "3.2.15rc6", "managed_by": None},
            expected_version="3.2.15rc6",
            fetcher=lambda p: pre_fix_pages.get(p, (404, "", b"")),
        )
    assert rc6_miss.value.reason == "version_badge_pr5885_markers_missing"

    # Oversized bundle chunks (e.g. > 2 MiB Vite chunks) must sample without raising local_http_response_too_large.
    big_chunk = (
        b'const x="data-version-trigger data-version-chip data-update-panel /api/upgrade confirm_interrupt";'
        + (b" " * (3 * 1024 * 1024))
    )
    big_pages = {
        "/": (200, "text/html", b'<html><script type="module" src="/assets/index-big.js"></script></html>'),
        "/assets/index-big.js": (200, "application/javascript", big_chunk),
    }

    def capped_fetch(path: str, *, max_bytes: int = 2 * 1024 * 1024, truncate_at_max: bool = False):
        status, ct, body = big_pages.get(path, (404, "", b""))
        if len(body) > max_bytes:
            if not truncate_at_max:
                raise attach.AttachAssertionError("local_http_response_too_large")
            return status, ct, body[:max_bytes], True
        return status, ct, body, False

    big_summary = matrix.inspect_served_ui_badge_bundle(
        version_payload={"current": "3.2.15rc5", "managed_by": None},
        expected_version="3.2.15rc5",
        fetcher=lambda p: capped_fetch(p, max_bytes=1024 * 1024, truncate_at_max=True),
    )
    assert big_summary["markers_missing"] == []
    assert big_summary["truncated_chunk_count"] == 1

    # Priority ordering must reach systemApi/apiClient chunks even behind 200 alphabetically earlier chunks.
    decoy_refs = [f'"assets/a_decoy_{i:03d}.js"' for i in range(200)]
    decoy_pages = {
        "/": (200, "text/html", b'<html><script type="module" src="/assets/index-entry.js"></script></html>'),
        "/assets/index-entry.js": (
            200,
            "application/javascript",
            f'const deps=[{",".join(decoy_refs)},"assets/systemApi-zzz.js","assets/VersionBadge-zzz.js"];'.encode("utf-8"),
        ),
        "/assets/VersionBadge-zzz.js": (
            200,
            "application/javascript",
            b'const s="data-version-trigger data-version-chip data-update-panel";',
        ),
        "/assets/systemApi-zzz.js": (
            200,
            "application/javascript",
            b'const u="/api/upgrade";const c="confirm_interrupt";const o={desktopManaged:null};',
        ),
    }
    prioritized = matrix.inspect_served_ui_badge_bundle(
        version_payload={"current": "3.2.15rc6", "managed_by": None},
        expected_version="3.2.15rc6",
        fetcher=lambda p: decoy_pages.get(p, (200, "application/javascript", b"")),
    )
    assert prioritized["markers_missing"] == []
    assert prioritized["chunks_inspected"] <= 5

    # Desktop-managed service must fail standalone badge assertion.
    with pytest.raises(attach.AttachAssertionError) as mgd_exc:
        matrix.inspect_served_ui_badge_bundle(
            version_payload={"current": "3.2.15rc6", "managed_by": "desktop"},
            expected_version="3.2.15rc6",
            fetcher=fake_fetch,
        )
    assert mgd_exc.value.reason == "version_badge_not_standalone_service"

    # Missing always-required chip/trigger fails closed even on rc5.
    with pytest.raises(attach.AttachAssertionError) as miss_exc:
        matrix.inspect_served_ui_badge_bundle(
            version_payload={"current": "3.2.15rc5", "managed_by": None},
            expected_version="3.2.15rc5",
            fetcher=lambda p: (200, "text/html", b"<html></html>") if p == "/" else (404, "", b""),
        )
    assert miss_exc.value.reason == "version_badge_bundle_markers_missing"


def test_evaluate_case_b_cli_start_strict_singleton_pids_post_version_and_exit_classification():
    rid = "a" * 64
    clean_samples = [
        case_d.ProcessSample(1001, 1, "desktop_private_tree", "service", "trees.noindex/x/py", "service_main"),
        case_d.ProcessSample(1002, 1, "desktop_private_tree", "ui", "trees.noindex/x/py", "vibe.ui_server"),
    ]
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
        cli_start_output_tail="",
        after_service_pid=1001,
        after_ui_pid=1002,
        after_service_alive=True,
        after_ui_alive=True,
        after_ready={"product": "avibe", "ready": True, "desktop_runtime_id": rid},
        after_version_payload={"current": "3.2.15rc5", "managed_by": "desktop"},
        after_listeners=(1002,),
        after_samples=clean_samples,
    )
    ok = matrix.evaluate_case_b_cli_start(**base_kw)
    assert ok["service_count"] == 1
    assert ok["ui_count"] == 1
    assert ok["after_helper_count"] == 0
    assert ok["cli_start_behavior"] == "adopted_existing_single_service"

    # [P1-2] Documented runtime-claim refusal (exit 3) passes as runtime_claim_refused_leaving_single_service.
    refused = matrix.evaluate_case_b_cli_start(
        **{
            **base_kw,
            "cli_start_exit": 3,
            "cli_start_output_tail": "Another Avibe Runtime is running here and does not belong to this desktop app",
        }
    )
    assert refused["cli_start_behavior"] == "runtime_claim_refused_leaving_single_service"

    # [P1-2] Non-3 nonzero exits (1, 2, -9 signal) MUST NOT pass as a refusal.
    for bad_exit in (1, 2, -9):
        with pytest.raises(attach.AttachAssertionError) as exit_exc:
            matrix.evaluate_case_b_cli_start(
                **{**base_kw, "cli_start_exit": bad_exit, "cli_start_output_tail": "Traceback: boom"}
            )
        assert exit_exc.value.reason == f"case_b_cli_start_unexpected_exit_{bad_exit}"
        assert exit_exc.value.details["cli_start_behavior"] == "unknown_cli_failure"
        assert "Traceback: boom" in exit_exc.value.details["cli_start_output_tail"]

    # [P1-1] Second Desktop-origin private service with no listener MUST FAIL (not hidden!).
    with pytest.raises(attach.AttachAssertionError) as priv_dup_exc:
        matrix.evaluate_case_b_cli_start(
            **{
                **base_kw,
                "after_samples": [
                    *clean_samples,
                    case_d.ProcessSample(1099, 1, "desktop_private_tree", "service", "trees.noindex/x/py", "service_main"),
                ],
            }
        )
    assert priv_dup_exc.value.reason == "case_b_duplicate_service_started"
    assert priv_dup_exc.value.details["service_count"] == 2

    # [P1-1] Second script-origin service MUST FAIL.
    with pytest.raises(attach.AttachAssertionError) as dup_exc:
        matrix.evaluate_case_b_cli_start(
            **{
                **base_kw,
                "after_samples": [
                    *clean_samples,
                    case_d.ProcessSample(2001, 1, "script_install_generation", "service", "install-generations/g/py", "service_main"),
                ],
            }
        )
    assert dup_exc.value.reason == "case_b_duplicate_service_started"

    # [P1-1] A surviving CLI helper alone is reported separately and NOT misclassified as a second service.
    with_helper = matrix.evaluate_case_b_cli_start(
        **{
            **base_kw,
            "after_samples": [
                *clean_samples,
                case_d.ProcessSample(2050, 1, "script_install_generation", "cli_helper", "install-generations/g/py", "vibe start"),
            ],
        }
    )
    assert with_helper["service_count"] == 1
    assert with_helper["ui_count"] == 1
    assert with_helper["after_helper_count"] == 1

    # [P1-1] Unavailable process scan (None) fails closed.
    with pytest.raises(attach.AttachAssertionError) as scan_exc:
        matrix.evaluate_case_b_cli_start(**{**base_kw, "after_samples": None})
    assert scan_exc.value.reason == "case_b_process_scan_unavailable"

    # [P1-1] Post-start /api/version managed_by or current drift fails closed.
    with pytest.raises(attach.AttachAssertionError) as ver_exc:
        matrix.evaluate_case_b_cli_start(
            **{**base_kw, "after_version_payload": {"current": "3.2.15rc5", "managed_by": None}}
        )
    assert ver_exc.value.reason == "case_b_version_changed_after_cli_start"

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
    attached_cu_ok = {"supported": True, "status": "off", "reason": "never_enabled", "host_platform": "macos"}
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
        attached_cu_status=attached_cu_ok,
        cu_status={"supported": False, "status": "unavailable", "reason": "unsupported_host"},
        vibe_version_exit=0,
        vibe_version_output="avibe 3.2.15rc5\n",
        vibe_launcher_intact=True,
    )
    assert ok["app_deleted"] is True
    assert ok["cu_baseline_supported"] is True
    assert ok["cu_degraded_cleanly"] is True

    # Runner ambient hca.plist modified in real user's LaunchAgents passes Case E and is recorded.
    hca_v1 = attach.FileEntry(kind="file", mode=0o644, sha256="1" * 64)
    hca_v2 = attach.FileEntry(kind="file", mode=0o644, sha256="2" * 64)
    ok_hca = matrix.assert_case_e_after_desktop_removal(
        before=replace(before, real_launch_agents={"hca.plist": hca_v1}),
        after=replace(after, real_launch_agents={"hca.plist": hca_v2}),
        control_after=before,
        expected_version="3.2.15rc5",
        app_exists=False,
        app_support_exists=False,
        service_alive=True,
        ui_alive=True,
        ready_payload={"product": "avibe", "ready": True},
        health_payload={"status": "ok"},
        version_payload={"current": "3.2.15rc5", "managed_by": None},
        attached_cu_status=attached_cu_ok,
        cu_status={"supported": False, "status": "unavailable", "reason": "unsupported_host"},
        vibe_version_exit=0,
        vibe_version_output="avibe 3.2.15rc5\n",
        vibe_launcher_intact=True,
    )
    assert ok_hca["runner_ambient"] == ["modified:hca.plist"]

    # Any other real LaunchAgent plist change still fails Case E.
    with pytest.raises(attach.AttachAssertionError) as la_exc:
        matrix.assert_case_e_after_desktop_removal(
            before=replace(before, real_launch_agents={"hca.plist": hca_v1}),
            after=replace(after, real_launch_agents={"hca.plist": hca_v2, "bot.avibe.autostart.plist": hca_v2}),
            control_after=before,
            expected_version="3.2.15rc5",
            app_exists=False,
            app_support_exists=False,
            service_alive=True,
            ui_alive=True,
            ready_payload={"product": "avibe", "ready": True},
            health_payload={"status": "ok"},
            version_payload={"current": "3.2.15rc5", "managed_by": None},
            attached_cu_status=attached_cu_ok,
            cu_status={"supported": False, "status": "unavailable", "reason": "unsupported_host"},
            vibe_version_exit=0,
            vibe_version_output="avibe 3.2.15rc5\n",
            vibe_launcher_intact=True,
        )
    assert la_exc.value.reason == "case_e_launch_agents_changed"

    # [P2-4] No positive CU baseline while Desktop was attached -> fail closed.
    with pytest.raises(attach.AttachAssertionError) as base_exc:
        matrix.assert_case_e_after_desktop_removal(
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
            attached_cu_status={"supported": False, "status": "unavailable", "reason": "unsupported_host"},
            cu_status={"supported": False, "status": "unavailable", "reason": "unsupported_host"},
            vibe_version_exit=0,
            vibe_version_output="avibe 3.2.15rc5\n",
            vibe_launcher_intact=True,
        )
    assert base_exc.value.reason == "case_e_cu_baseline_not_supported"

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
            attached_cu_status=attached_cu_ok,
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
                "details": {
                    "full_desktop_switch_preseeded": fd,
                    "skew_profile_note": matrix.NO_PROFILE_SKEW_NOTE,
                },
            }
        ],
    )
    assert "| C1 | gh-v3.2.15rc5 -> gh-v3.2.15rc4 | PASS |" in md
    assert "desktop_profile_unavailable" in md
    skew_key = "settings.computerUse.desktopControl.availability.desktopProfileUnavailable"
    assert _read_i18n_string(matrix.I18N_EN_PATH, skew_key).replace("|", "/") in md
    assert _read_i18n_string(matrix.I18N_ZH_PATH, skew_key).replace("|", "/") in md
    assert matrix.NO_PROFILE_SKEW_NOTE in md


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


def test_sanitize_cli_output_tail_and_strict_process_scan_fail_closed(monkeypatch, tmp_path: Path):
    home = tmp_path / "secret-home"
    home.mkdir()
    tail = matrix.sanitize_cli_output_tail(
        b"stdout info",
        f"Failed at {home}/runtime/lock\nwith control\x00bytes".encode("utf-8"),
        redact_paths=(home,),
    )
    assert str(home) not in tail
    assert "<path>/runtime/lock" in tail
    assert "\x00" not in tail

    # strict=True fails closed on nonzero ps exit or empty ps stdout.
    monkeypatch.setattr(
        case_d.subprocess,
        "run",
        lambda *_a, **_kw: type("R", (), {"returncode": 1, "stdout": b""})(),
    )
    with pytest.raises(attach.AttachAssertionError) as ps_exc:
        case_d.scan_home_processes(home, home / ".avibe", strict=True)
    assert ps_exc.value.reason == "process_scan_unavailable"


def test_evaluate_version_badge_popover_click_verifies_open_and_skip_absent():
    from scripts import macos_ax_helper as ax

    popover_nodes = [
        ax.AXNode("AXStaticText", "", 6, True, "", "", ("Up to date",), (153, 419, 100, 17), ()),
        ax.AXNode("AXButton", "", 6, True, "", "", ("Check for updates",), (379, 361, 28, 28), ("AXPress",)),
    ]
    ok = matrix.evaluate_version_badge_popover_click(
        click_result={"clicked": True, "method": "ax_press"},
        post_click_nodes=popover_nodes,
    )
    assert ok["popover_opened"] is True
    assert ok["skip_this_version_absent"] is True

    # Popover did not open -> FAIL.
    with pytest.raises(attach.AttachAssertionError) as no_open:
        matrix.evaluate_version_badge_popover_click(
            click_result={"clicked": True, "method": "ax_press"},
            post_click_nodes=[],
        )
    assert no_open.value.reason == "version_badge_click_did_not_open_popover"

    # 'Skip this version' button present on standalone service -> FAIL.
    with pytest.raises(attach.AttachAssertionError) as skip_exc:
        matrix.evaluate_version_badge_popover_click(
            click_result={"clicked": True, "method": "ax_press"},
            post_click_nodes=[
                *popover_nodes,
                ax.AXNode("AXButton", "", 6, True, "", "", ("Skip this version",), (200, 450, 110, 28), ("AXPress",)),
            ],
        )
    assert skip_exc.value.reason == "version_badge_skip_button_present_on_standalone"
