"""Unit checks for Case D (CLI restart, upgrade, and 90s service gap with Desktop open)."""
from __future__ import annotations

from pathlib import Path

import pytest

from scripts import smoke_desktop_case_d as case_d
from scripts import smoke_desktop_first_open_attach as attach


@pytest.mark.parametrize(
    ("raw_mode", "upgrade_tag", "expected"),
    [
        ("auto", "", "first_open"),
        ("auto", "gh-v3.2.15rc5", "case_d"),
        ("first_open", "", "first_open"),
        ("case_d", "gh-v3.2.15rc5", "case_d"),
        ("case_d_retry", "gh-v3.2.15rc5", "case_d_retry"),
        ("all", "gh-v3.2.15rc5", "all"),
    ],
)
def test_resolve_mode_valid(raw_mode: str, upgrade_tag: str, expected: str):
    assert case_d.resolve_mode(raw_mode, upgrade_tag) == expected


@pytest.mark.parametrize(
    ("raw_mode", "upgrade_tag"),
    [
        ("case_d", ""),
        ("case_d_retry", ""),
        ("all", ""),
        ("bogus", "gh-v3.2.15rc5"),
    ],
)
def test_resolve_mode_rejects_invalid_or_missing_upgrade_tag(raw_mode: str, upgrade_tag: str):
    with pytest.raises(ValueError):
        case_d.resolve_mode(raw_mode, upgrade_tag)


def test_parse_bounded_int_validates_bounds():
    assert case_d.parse_bounded_int("", default=90, minimum=15, maximum=300, name="long_gap") == 90
    assert case_d.parse_bounded_int("90", default=90, minimum=15, maximum=300, name="long_gap") == 90
    for bad in ("0", "14", "301", "-5", "90s"):
        with pytest.raises(ValueError):
            case_d.parse_bounded_int(bad, default=90, minimum=15, maximum=300, name="long_gap")


def test_parse_home_processes_distinguishes_script_generation_and_desktop_private_tree(tmp_path: Path):
    home = tmp_path / "h"
    avibe_home = home / ".avibe"
    private_root = home / case_d.PRIVATE_RUNTIME_REL
    gen_root = avibe_home / "runtime/install-generations"
    private_root.mkdir(parents=True)
    gen_root.mkdir(parents=True)

    ps_out = "\n".join(
        [
            f" 1001 1 {gen_root}/g1/uv/tools/avibe-os/bin/python {gen_root}/g1/uv/tools/avibe-os/lib/python3.15/site-packages/service_main.py",
            f" 1002 1 {gen_root}/g1/uv/tools/avibe-os/bin/python -c from vibe.ui_server import run_ui_server; run_ui_server()",
            f" 2001 1 {private_root}/3.2.15rc4/abcd1234/bin/python -I -B -m vibe start --desktop-receipt",
            f" 2002 1 {private_root}/3.2.15rc4/abcd1234/bin/python {private_root}/3.2.15rc4/abcd1234/lib/service_main.py",
            " 9999 1 /usr/bin/python3 /unrelated/script.py",
        ]
    )
    samples = case_d.parse_home_processes(ps_out, home, avibe_home)
    assert [(s.pid, s.origin, s.role, s.args_summary) for s in samples] == [
        (1001, "script_install_generation", "service", "service_main"),
        (1002, "script_install_generation", "ui", "vibe.ui_server"),
        (2001, "desktop_private_tree", "cli_helper", "start --desktop-receipt"),
        (2002, "desktop_private_tree", "service", "service_main"),
    ]
    assert samples[2].rel_exe == "trees.noindex/3.2.15rc4/abcd1234/bin/python"
    assert samples[0].rel_exe == "install-generations/g1/uv/tools/avibe-os/bin/python"


def test_classify_pid_paths_and_lsof_parsers(tmp_path: Path):
    home = tmp_path / "h"
    avibe_home = home / ".avibe"
    (home / case_d.PRIVATE_RUNTIME_REL).mkdir(parents=True)
    (avibe_home / "runtime/install-generations").mkdir(parents=True)

    assert case_d.parse_lsof_listener_pids("p1234\nf10\np1234\np5678\n") == (1234, 5678)
    cwd, txts = case_d.parse_lsof_cwd_and_txt(
        f"p1001\nfcwd\nn{avibe_home}\nftxt\nn{avibe_home}/runtime/install-generations/g1/bin/python\n"
    )
    assert cwd == str(avibe_home)
    assert txts == (f"{avibe_home}/runtime/install-generations/g1/bin/python",)

    script_info = case_d.classify_pid_paths(
        f"{avibe_home}/runtime/install-generations/g1/bin/python service_main.py",
        cwd,
        txts,
        home,
        avibe_home,
    )
    assert script_info["origin"] == "script_install_generation"
    assert script_info["cwd_scope"] == "avibe_home"

    private_info = case_d.classify_pid_paths(
        f"{home / case_d.PRIVATE_RUNTIME_REL}/3.2.15rc4/slot1/bin/python service_main.py",
        str(home / case_d.PRIVATE_RUNTIME_REL),
        (),
        home,
        avibe_home,
    )
    assert private_info["origin"] == "desktop_private_tree"
    assert private_info["cwd_scope"] == "desktop_private_tree"


def test_poller_captures_desktop_private_runtime_appearance_and_ready_hijack(tmp_path: Path):
    home = tmp_path / "h"
    avibe_home = home / ".avibe"
    ticks = iter(
        [
            (
                [case_d.ProcessSample(1001, 1, "script_install_generation", "service", "install-generations/g1/bin/python", "service_main")],
                {"product": "avibe", "ready": True},
                True,
            ),
            (
                [],
                {},
                True,
            ),
            (
                [
                    case_d.ProcessSample(2001, 1, "desktop_private_tree", "service", "trees.noindex/3.2.15rc4/slot/bin/python", "service_main"),
                    case_d.ProcessSample(2002, 1, "desktop_private_tree", "ui", "trees.noindex/3.2.15rc4/slot/bin/python", "vibe.ui_server"),
                ],
                {"product": "avibe", "ready": True, "desktop_runtime_id": "a" * 64},
                True,
            ),
        ]
    )
    current = [None]

    def next_tick():
        return current[0]

    poller = case_d.ProcessPollRecorder(
        home,
        avibe_home,
        scanner=lambda: next_tick()[0],
        ready_probe=lambda: next_tick()[1],
        app_alive_probe=lambda: next_tick()[2],
    )
    for idx, step in enumerate(ticks):
        current[0] = step
        poller.poll_once(float(idx * 3))

    snap = poller.snapshot()
    assert snap["ticks"] == 3
    assert snap["desktop_private_ever_appeared"] is True
    assert snap["max_desktop_private_count"] == 2
    assert snap["first_desktop_private_sec"] == 6.0
    assert snap["ready_down_ticks"] == 1
    assert snap["ready_ever_had_desktop_runtime_id"] is True
    assert snap["first_desktop_runtime_id_sec"] == 6.0
    assert [p["role"] for p in snap["desktop_private_processes_seen"]] == ["service", "ui"]


def _clean_variant_kwargs() -> dict:
    return dict(
        variant_id="restart",
        expected_version="3.2.15rc4",
        initial_service_pid=1001,
        action_exit_code=0,
        poll_summary={
            "ticks": 70,
            "desktop_private_ever_appeared": False,
            "desktop_private_ticks": 0,
            "max_desktop_private_count": 0,
            "first_desktop_private_sec": None,
            "desktop_private_processes_seen": [],
            "max_total_services_seen": 1,
            "max_total_uis_seen": 1,
            "ready_down_ticks": 4,
            "ready_ever_had_desktop_runtime_id": False,
            "first_desktop_runtime_id_sec": None,
            "app_died_during_poll": False,
        },
        final_service_pid=1101,
        final_ui_pid=1102,
        final_service_alive=True,
        final_ui_alive=True,
        final_service_origin={"origin": "script_install_generation", "rel_exe": "install-generations/g1/bin/python", "cwd_scope": "avibe_home"},
        final_ui_origin={"origin": "script_install_generation", "rel_exe": "install-generations/g1/bin/python", "cwd_scope": "avibe_home"},
        final_service_count=1,
        final_ui_count=1,
        final_port_listeners=(1102,),
        final_ready={"schema_version": 1, "product": "avibe", "ready": True},
        final_health={"status": "ok"},
        final_version={"current": "3.2.15rc4", "managed_by": None},
        desktop_alive=True,
        bootstrap_lines_during_variant=[],
        upgrade_checks=None,
    )


def test_evaluate_variant_passes_clean_restart_and_fails_on_product_regressions():
    ok = case_d.evaluate_variant(**_clean_variant_kwargs())
    assert ok["status"] == "pass"
    assert ok["failures"] == []

    # Product finding: Desktop spawned its private runtime during the gap!
    hijacked_kwargs = _clean_variant_kwargs()
    hijacked_kwargs["poll_summary"] = {
        **hijacked_kwargs["poll_summary"],
        "desktop_private_ever_appeared": True,
        "max_desktop_private_count": 2,
        "first_desktop_private_sec": 7.0,
        "desktop_private_processes_seen": [
            {
                "role": "service",
                "rel_exe": "trees.noindex/3.2.15rc4/slot/bin/python",
                "args_summary": "service_main",
                "first_seen_sec": 7.0,
                "pid_count": 1,
            }
        ],
        "ready_ever_had_desktop_runtime_id": True,
    }
    hijacked_kwargs["final_service_origin"] = {"origin": "desktop_private_tree", "rel_exe": "trees.noindex/3.2.15rc4/slot/bin/python", "cwd_scope": "avibe_home"}
    hijacked_kwargs["final_ready"] = {"product": "avibe", "ready": True, "desktop_runtime_id": "a" * 64}
    hijacked_kwargs["final_version"] = {"current": "3.2.15rc4", "managed_by": "desktop"}

    failed = case_d.evaluate_variant(**hijacked_kwargs)
    assert failed["status"] == "fail"
    assert "desktop_private_runtime_appeared" in failed["failures"]
    assert "ready_had_desktop_runtime_id" in failed["failures"]
    assert "service_origin_desktop_private_tree" in failed["failures"]
    assert "final_managed_by_desktop" in failed["failures"]
    assert "trees.noindex/3.2.15rc4/slot/bin/python" in failed["what_desktop_did"]

    # Negative: two listeners on port 5123 -> fail.
    dup = _clean_variant_kwargs()
    dup["final_port_listeners"] = (1102, 2202)
    dup_res = case_d.evaluate_variant(**dup)
    assert dup_res["status"] == "fail"
    assert "port_listener_count_2" in dup_res["failures"]

    # Negative: Desktop updater touched CLI during upgrade variant -> fail.
    upg = _clean_variant_kwargs()
    upg["variant_id"] = "upgrade"
    upg["expected_version"] = "3.2.15rc5"
    upg["final_version"] = {"current": "3.2.15rc5", "managed_by": None}
    upg["upgrade_checks"] = {
        "vibe_version_ok": True,
        "launcher_switched": True,
        "updater_cli_untouched": False,
        "updater_idle": True,
    }
    upg_res = case_d.evaluate_variant(**upg)
    assert upg_res["status"] == "fail"
    assert "desktop_updater_touched_cli" in upg_res["failures"]

    md = case_d.render_case_d_markdown("gh-v3.2.15rc4", "gh-v3.2.15rc5", [ok, failed])
    assert "| restart | PASS | 0 | script_install_generation | 3.2.15rc4 |" in md
    assert "| restart | FAIL | 2 | desktop_private_tree | 3.2.15rc4 |" in md


def test_inspect_updater_status_reads_top_level_phase_and_install_record(tmp_path: Path):
    status_file = tmp_path / "update-status.json"
    assert case_d.inspect_updater_status(status_file) == (None, False)

    # Idle status record (install=null, remote_request=null) -> idle.
    status_file.write_text(
        '{"schema_version":1,"phase":"current","current":"3.2.15-rc.4","install":null,"remote_request":null}\n',
        encoding="utf-8",
    )
    assert case_d.inspect_updater_status(status_file) == ("current", False)

    # Active local download: LocalInstall has no `phase` key; top-level phase is `downloading`.
    status_file.write_text(
        '{"schema_version":1,"phase":"downloading","current":"3.2.15-rc.4",'
        '"install":{"target":"3.2.15-rc.5","started_at":"2026-12-20T06:00:00Z","shell_pid":123,"restarting_at":null}}\n',
        encoding="utf-8",
    )
    assert case_d.inspect_updater_status(status_file) == ("downloading", True)

    # Non-null LocalInstall even while top-level phase is still `available` -> active!
    status_file.write_text(
        '{"schema_version":1,"phase":"available","current":"3.2.15-rc.4",'
        '"install":{"target":"3.2.15-rc.5","started_at":"2026-12-20T06:00:00Z","shell_pid":123,"restarting_at":null}}\n',
        encoding="utf-8",
    )
    assert case_d.inspect_updater_status(status_file) == ("available", True)

    # Active remote request downloading -> active!
    status_file.write_text(
        '{"schema_version":1,"phase":"available","current":"3.2.15-rc.4",'
        '"install":null,"remote_request":{"phase":"downloading"}}\n',
        encoding="utf-8",
    )
    assert case_d.inspect_updater_status(status_file) == ("available", True)

    # Malformed JSON -> fail closed (active=True).
    status_file.write_text("{broken", encoding="utf-8")
    assert case_d.inspect_updater_status(status_file) == ("<unreadable>", True)


def test_aborted_variant_preserves_recorded_poll_evidence_and_distinguishes_unobserved():
    observed_poll = {
        "ticks": 12,
        "desktop_private_ever_appeared": True,
        "desktop_private_ticks": 5,
        "max_desktop_private_count": 2,
        "first_desktop_private_sec": 7.0,
        "desktop_private_processes_seen": [
            {
                "role": "service",
                "rel_exe": "trees.noindex/3.2.15rc4/slot/bin/python",
                "args_summary": "service_main",
                "first_seen_sec": 7.0,
                "pid_count": 1,
            }
        ],
        "ready_ever_had_desktop_runtime_id": True,
    }
    aborted_with_poll = case_d.build_aborted_variant_verdict("upgrade", "TimeoutExpired", observed_poll)
    assert aborted_with_poll["poll"]["observed"] is True
    assert aborted_with_poll["poll"]["max_desktop_private_count"] == 2
    assert "desktop_private_runtime_appeared" in aborted_with_poll["failures"]
    assert "trees.noindex/3.2.15rc4/slot/bin/python" in aborted_with_poll["what_desktop_did"]

    aborted_before_poll = case_d.build_aborted_variant_verdict("restart", "install_exit_1", None)
    assert aborted_before_poll["poll"]["observed"] is False
    assert aborted_before_poll["poll"]["max_desktop_private_count"] is None

    md = case_d.render_case_d_markdown("gh-v3.2.15rc4", "gh-v3.2.15rc5", [aborted_with_poll, aborted_before_poll])
    assert "| upgrade | FAIL | 2 | unknown | none |" in md
    assert "| restart | FAIL | n/a | unknown | none |" in md


def test_short_lived_spawn_missed_by_ps_poll_fails_via_bootstrap_log_or_private_tree_diff(tmp_path: Path):
    # Case 1: 0 processes seen on 1s ps poll, but bootstrap.log recorded runtime.start.
    log_spawn_kwargs = _clean_variant_kwargs()
    log_spawn_kwargs["bootstrap_lines_during_variant"] = [
        'endpoint.query outcome="ok" ms="200"',
        'runtime.start outcome="Started" ms="410"',
    ]
    res_log = case_d.evaluate_variant(**log_spawn_kwargs)
    assert res_log["status"] == "fail"
    assert "bootstrap_private_runtime_spawn_logged" in res_log["failures"]
    assert res_log["bootstrap_private_spawn_events"] == ['runtime.start outcome="Started" ms="410"']

    # Case 2: 0 processes seen on 1s ps poll and no spawn log line, but a pid/state file
    # appeared under Application Support/bot.avibe.desktop/runtime/trees.noindex.
    trees_dir = tmp_path / "trees.noindex"
    trees_dir.mkdir()
    (trees_dir / "marker.json").write_text("{}", encoding="utf-8")
    before_snap = attach.snapshot_tree(trees_dir)
    (trees_dir / "transient.pid").write_text("9999\n", encoding="utf-8")
    after_snap = attach.snapshot_tree(trees_dir)
    tree_diff = case_d.summarize_private_tree_diff(before_snap, after_snap)
    assert tree_diff["observed"] is True
    assert tree_diff["mutated"] is True
    assert tree_diff["sample"] == ["transient.pid"]

    tree_kwargs = _clean_variant_kwargs()
    tree_kwargs["private_tree_diff"] = tree_diff
    res_tree = case_d.evaluate_variant(**tree_kwargs)
    assert res_tree["status"] == "fail"
    assert "private_tree_mutated" in res_tree["failures"]
    assert "transient.pid" in res_tree["what_desktop_did"]


def test_find_updater_staging_dirs_scans_both_app_parent_and_contents_macos(tmp_path: Path):
    app = tmp_path / "Applications" / "Avibe.app"
    macos_dir = app / "Contents" / "MacOS"
    macos_dir.mkdir(parents=True)
    binary = macos_dir / "Avibe"
    binary.write_bytes(b"bin")

    assert case_d.find_updater_staging_dirs(app, binary) == ()

    (macos_dir / ".avibe-update-stage1").mkdir()
    assert case_d.find_updater_staging_dirs(app, binary) == ("macos_bin/.avibe-update-stage1",)

    (app.parent / ".avibe-update-stage2").mkdir()
    assert case_d.find_updater_staging_dirs(app, binary) == (
        "app_parent/.avibe-update-stage2",
        "macos_bin/.avibe-update-stage1",
    )


def test_evaluate_variant_retry_with_service_down_checks_ax_tap_hold_and_auto_reconnect():
    ok_kwargs = _clean_variant_kwargs()
    ok_kwargs["variant_id"] = "retry_with_service_down"
    ok_kwargs["bootstrap_lines_during_variant"] = [
        'runtime.prepare app=3.2.15-rc.6 outcome=reused ms=12',
        'runtime.start.navigation app=3.2.15-rc.6 outcome=success',
    ]
    ok_kwargs["retry_checks"] = {
        "retry_tap_status": "clicked",
        "retry_tap_clicked": True,
        "retry_tap_method": "ax_press",
        "retry_command": "bootstrap_retry (desktop/src-tauri/src/lib.rs:1676)",
        "service_stayed_down_during_hold": True,
        "auto_reconnected_after_start": True,
    }
    res_ok = case_d.evaluate_variant(**ok_kwargs)
    assert res_ok["status"] == "pass"
    assert res_ok["desktop_attachment"]["state"] == "reconnected"
    assert "Try-again clicked via ax_press" in res_ok["what_desktop_did"]

    # Negative: retry tap failed to click -> FAIL.
    not_clicked = _clean_variant_kwargs()
    not_clicked["variant_id"] = "retry_with_service_down"
    not_clicked["retry_checks"] = {
        "retry_tap_status": "ax_target_not_found",
        "retry_tap_clicked": False,
        "retry_tap_method": "none",
        "service_stayed_down_during_hold": True,
        "auto_reconnected_after_start": False,
    }
    res_nc = case_d.evaluate_variant(**not_clicked)
    assert res_nc["status"] == "fail"
    assert "retry_tap_not_clicked" in res_nc["failures"]

    # Negative: service came up during 60s hold -> FAIL.
    bad_kwargs = _clean_variant_kwargs()
    bad_kwargs["variant_id"] = "retry_with_service_down"
    bad_kwargs["retry_checks"] = {
        "retry_tap_status": "clicked",
        "retry_tap_clicked": True,
        "retry_tap_method": "ax_press",
        "service_stayed_down_during_hold": False,
        "auto_reconnected_after_start": True,
    }
    res_bad = case_d.evaluate_variant(**bad_kwargs)
    assert res_bad["status"] == "fail"
    assert "service_did_not_stay_down_during_hold" in res_bad["failures"]

    # Negative: clicked retry, stayed down, but failed to auto-reconnect after vibe start -> FAIL.
    no_reconn = _clean_variant_kwargs()
    no_reconn["variant_id"] = "retry_with_service_down"
    no_reconn["retry_checks"] = {
        "retry_tap_status": "clicked",
        "retry_tap_clicked": True,
        "retry_tap_method": "ax_press",
        "service_stayed_down_during_hold": True,
        "auto_reconnected_after_start": False,
    }
    res_nr = case_d.evaluate_variant(**no_reconn)
    assert res_nr["status"] == "fail"
    assert "retry_did_not_auto_reconnect_after_start" in res_nr["failures"]


def test_read_only_endpoint_helper_separated_from_private_runtime_spawns(tmp_path: Path):
    home = tmp_path / "h"
    avibe_home = home / ".avibe"
    private_root = home / case_d.PRIVATE_RUNTIME_REL
    private_root.mkdir(parents=True)
    (avibe_home / "runtime/install-generations").mkdir(parents=True)

    # Exact helper command matches read_only_endpoint_helper; extra flags or start stay cli_helper.
    ps_helper_only = (
        f" 3001 1 {private_root}/3.2.15rc6/slot/bin/python -I -B -m vibe desktop endpoint --json\n"
    )
    samples_helper = case_d.parse_home_processes(ps_helper_only, home, avibe_home)
    assert len(samples_helper) == 1
    assert samples_helper[0].role == "read_only_endpoint_helper"
    assert samples_helper[0].args_summary == "desktop endpoint --json"

    ps_mixed = (
        f" 3001 1 {private_root}/3.2.15rc6/slot/bin/python -I -B -m vibe desktop endpoint --json\n"
        f" 3002 1 {private_root}/3.2.15rc6/slot/bin/python -I -B -m vibe start --desktop-receipt\n"
        f" 3003 1 {private_root}/3.2.15rc6/slot/bin/python -I -B -m vibe desktop endpoint --json --extra\n"
    )
    samples_mixed = case_d.parse_home_processes(ps_mixed, home, avibe_home)
    assert [(s.pid, s.role) for s in samples_mixed] == [
        (3001, "read_only_endpoint_helper"),
        (3002, "cli_helper"),
        (3003, "cli_helper"),
    ]

    # Case 1: Helper alone, exits in 2s -> PASS with read_only_endpoint_helper evidence.
    helper_ticks = iter(
        [
            (samples_helper, {}, True),
            (samples_helper, {}, True),
            (samples_helper, {}, True),
            ([], {"product": "avibe", "ready": True}, True),
        ]
    )
    cur = [None]
    poller_ok = case_d.ProcessPollRecorder(
        home,
        avibe_home,
        scanner=lambda: cur[0][0],
        ready_probe=lambda: cur[0][1],
        app_alive_probe=lambda: cur[0][2],
    )
    for sec, step in enumerate(helper_ticks):
        cur[0] = step
        poller_ok.poll_once(float(sec))
    snap_ok = poller_ok.snapshot()
    assert snap_ok["desktop_private_ever_appeared"] is False
    assert snap_ok["read_only_endpoint_helper"] == {
        "count": 1,
        "ticks": 3,
        "max_duration_sec": 2.0,
        "max_pid_ticks": 3,
        "still_alive_at_end": False,
    }
    eval_ok_kwargs = _clean_variant_kwargs()
    eval_ok_kwargs["poll_summary"] = snap_ok
    res_ok = case_d.evaluate_variant(**eval_ok_kwargs)
    assert res_ok["status"] == "pass"
    assert res_ok["read_only_endpoint_helper"]["count"] == 1
    assert "read_only_endpoint_helper=1 (max 2.0s / 3 ticks" in res_ok["what_desktop_did"]

    # Case 2: Helper + a vibe start-like process from trees.noindex -> FAIL.
    mixed_ticks = iter(
        [
            (samples_mixed[:2], {}, True),
            ([], {"product": "avibe", "ready": True}, True),
        ]
    )
    poller_bad = case_d.ProcessPollRecorder(
        home,
        avibe_home,
        scanner=lambda: cur[0][0],
        ready_probe=lambda: cur[0][1],
        app_alive_probe=lambda: cur[0][2],
    )
    for sec, step in enumerate(mixed_ticks):
        cur[0] = step
        poller_bad.poll_once(float(sec))
    snap_bad = poller_bad.snapshot()
    assert snap_bad["desktop_private_ever_appeared"] is True
    assert snap_bad["read_only_endpoint_helper"]["count"] == 1
    eval_bad_kwargs = _clean_variant_kwargs()
    eval_bad_kwargs["poll_summary"] = snap_bad
    res_bad = case_d.evaluate_variant(**eval_bad_kwargs)
    assert res_bad["status"] == "fail"
    assert "desktop_private_runtime_appeared" in res_bad["failures"]

    # Case 3: Helper lingers / still alive at end -> FAIL (read_only_endpoint_helper_hung).
    eval_hung_kwargs = _clean_variant_kwargs()
    eval_hung_kwargs["poll_summary"] = {
        **snap_ok,
        "read_only_endpoint_helper": {
            "count": 1,
            "ticks": 25,
            "max_duration_sec": 24.0,
            "max_pid_ticks": 25,
            "still_alive_at_end": True,
        },
    }
    eval_hung_kwargs["final_desktop_private_count"] = 1
    res_hung = case_d.evaluate_variant(**eval_hung_kwargs)
    assert res_hung["status"] == "fail"
    assert "read_only_endpoint_helper_hung" in res_hung["failures"]
    assert "final_desktop_private_process_alive" in res_hung["failures"]


def test_desktop_attachment_requires_reconnection_after_recovery_or_long_gap():
    raw_recovery_stuck = (
        '2026-12-20T06:00:01.000Z runtime.prepare app="3.2.15-rc.4" outcome="reused" ms="15"\n'
        '2026-12-20T06:00:01.300Z endpoint.query app="3.2.15-rc.4" outcome="ok" ms="300"\n'
    )
    raw_recovery_error = (
        raw_recovery_stuck
        + '2026-12-20T06:00:02.000Z runtime.start.navigation app="3.2.15-rc.4" outcome="error"\n'
    )
    raw_recovery_ok = (
        raw_recovery_stuck
        + '2026-12-20T06:00:02.000Z runtime.start.navigation app="3.2.15-rc.4" outcome="success"\n'
    )

    # Restart entered recovery (runtime.prepare) but never logged successful navigation -> FAIL.
    stuck_restart = _clean_variant_kwargs()
    stuck_restart["bootstrap_lines_during_variant"] = case_d.format_bootstrap_lines(raw_recovery_stuck)
    res_stuck = case_d.evaluate_variant(**stuck_restart)
    assert res_stuck["status"] == "fail"
    assert "desktop_did_not_reconnect" in res_stuck["failures"]
    assert res_stuck["desktop_attachment"]["state"] == "recovery_failed"

    # Navigation with outcome="error" must NOT count as reconnected -> FAIL.
    err_restart = _clean_variant_kwargs()
    err_restart["bootstrap_lines_during_variant"] = case_d.format_bootstrap_lines(raw_recovery_error)
    res_err = case_d.evaluate_variant(**err_restart)
    assert res_err["status"] == "fail"
    assert "desktop_did_not_reconnect" in res_err["failures"]

    # Restart entered recovery and navigated back via real formatted bootstrap.log lines -> PASS.
    recovered_restart = _clean_variant_kwargs()
    recovered_restart["bootstrap_lines_during_variant"] = case_d.format_bootstrap_lines(raw_recovery_ok)
    res_rec = case_d.evaluate_variant(**recovered_restart)
    assert res_rec["status"] == "pass"
    assert res_rec["desktop_attachment"]["state"] == "reconnected"
    assert "reconnected" in res_rec["what_desktop_did"]

    # Long gap MUST show reconnection navigation; empty log or failed recovery -> FAIL.
    stuck_gap = _clean_variant_kwargs()
    stuck_gap["variant_id"] = "long_gap"
    stuck_gap["bootstrap_lines_during_variant"] = []
    res_gap_fail = case_d.evaluate_variant(**stuck_gap)
    assert res_gap_fail["status"] == "fail"
    assert "desktop_did_not_reconnect" in res_gap_fail["failures"]

    # Long gap with recovery + successful navigation -> PASS.
    ok_gap = _clean_variant_kwargs()
    ok_gap["variant_id"] = "long_gap"
    ok_gap["bootstrap_lines_during_variant"] = case_d.format_bootstrap_lines(raw_recovery_ok)
    res_gap_ok = case_d.evaluate_variant(**ok_gap)
    assert res_gap_ok["status"] == "pass"
    assert res_gap_ok["desktop_attachment"]["state"] == "reconnected"
    assert case_d.is_successful_navigation_line(ok_gap["bootstrap_lines_during_variant"][-1]) is True


def test_parse_and_scan_home_processes_catch_uv_python_and_fallback_ui_server(monkeypatch, tmp_path: Path):
    home = tmp_path / "h"
    avibe_home = home / ".avibe"
    uv_python = tmp_path / "d-uv-python"
    (home / case_d.PRIVATE_RUNTIME_REL).mkdir(parents=True)
    (avibe_home / "runtime/install-generations").mkdir(parents=True)
    uv_python.mkdir(parents=True)

    # Real macOS uv shape from run 50593070637: UI argv[0] resolves to d-uv-python while
    # argv[1..] is `-c from vibe.ui_server import run_ui_server; ...` with no install-generations in cmd.
    ps_uv = (
        f" 4101 1 {uv_python}/cpython-3.15.0/bin/python3.15 -c "
        "from vibe.ui_server import run_ui_server; import sys; run_ui_server(sys.argv[1], int(sys.argv[2])) 127.0.0.1 5123\n"
        " 4102 1 /opt/homebrew/bin/python3 -c "
        "from vibe.ui_server import run_ui_server; import sys; run_ui_server(sys.argv[1], int(sys.argv[2])) 127.0.0.1 5123\n"
    )
    direct = case_d.parse_home_processes(ps_uv, home, avibe_home, uv_python=uv_python)
    assert [(s.pid, s.origin, s.role, s.rel_exe) for s in direct] == [
        (4101, "script_install_generation", "ui", "uv-python/cpython-3.15.0/bin/python3.15"),
    ]

    # scan_home_processes falls back to inspect_pid_origin for unmatched UI processes (e.g. Homebrew Python).
    monkeypatch.setattr(
        case_d.subprocess,
        "run",
        lambda *_a, **_kw: type("R", (), {"stdout": ps_uv.encode("utf-8")})(),
    )
    monkeypatch.setattr(
        case_d,
        "inspect_pid_origin",
        lambda pid, _h, _ah: (
            {
                "origin": "script_install_generation",
                "rel_exe": "install-generations/g1/site-packages/psutil/_psutil_osx.abi3.so",
                "cwd_scope": "script_install_generation",
            }
            if pid == 4102
            else {"origin": "other", "rel_exe": "<other>", "cwd_scope": "other"}
        ),
    )
    scanned = case_d.scan_home_processes(home, avibe_home, uv_python=uv_python)
    assert [(s.pid, s.origin, s.role) for s in scanned] == [
        (4101, "script_install_generation", "ui"),
        (4102, "script_install_generation", "ui"),
    ]


def test_cli_generations_untouched_by_desktop_allows_post_upgrade_predecessor_pruning():
    base_kw = dict(
        launcher_before_desktop="/h/.avibe/runtime/install-generations/gen-rc4/bin/vibe",
        generations_before_desktop=("gen-rc4",),
        launcher_after_desktop_open="/h/.avibe/runtime/install-generations/gen-rc4/bin/vibe",
        generations_after_desktop_open=("gen-rc4",),
        launcher_after_upgrade="/h/.avibe/runtime/install-generations/gen-rc5/bin/vibe",
        generations_after_upgrade=("gen-rc4", "gen-rc5"),
        launcher_after_settle="/h/.avibe/runtime/install-generations/gen-rc5/bin/vibe",
        generations_after_settle=("gen-rc5",),
    )
    # vibe's collect_install_generations() pruning gen-rc4 during settle is allowed.
    assert case_d.cli_generations_untouched_by_desktop(**base_kw) is True
    # Adding a new generation during settle -> FAIL.
    assert case_d.cli_generations_untouched_by_desktop(**{**base_kw, "generations_after_settle": ("gen-rc5", "gen-extra")}) is False
    # Losing the active upgraded generation -> FAIL.
    assert case_d.cli_generations_untouched_by_desktop(**{**base_kw, "generations_after_settle": ("gen-rc4",)}) is False
    # Launcher mutated during settle -> FAIL.
    assert case_d.cli_generations_untouched_by_desktop(**{**base_kw, "launcher_after_settle": "/other/vibe"}) is False
    # Desktop opening changed generations -> FAIL.
    assert case_d.cli_generations_untouched_by_desktop(**{**base_kw, "generations_after_desktop_open": ("gen-rc4", "gen-new")}) is False


def test_select_forward_upgrade_pair_always_upgrades_older_to_newer(tmp_path: Path):
    w5 = tmp_path / "rc5.whl"
    w6 = tmp_path / "rc6.whl"
    assert case_d.select_forward_upgrade_pair("3.2.15rc5", w5, "3.2.15rc6", w6) == ("3.2.15rc5", w5, "3.2.15rc6", w6)
    assert case_d.select_forward_upgrade_pair("3.2.15rc6", w6, "3.2.15rc5", w5) == ("3.2.15rc5", w5, "3.2.15rc6", w6)
    assert case_d.select_forward_upgrade_pair("3.2.15", w6, "3.2.15rc6", w5) == ("3.2.15rc6", w5, "3.2.15", w6)


def test_case_d_evaluator_rejects_created_migration_journal_and_resolves_rc8_modes():
    assert case_d.resolve_mode("rc8_proof", "gh-v3.2.15rc7") == "rc8_proof"
    assert case_d.resolve_mode("rc8_migration_rows", "gh-v3.2.15rc7") == "rc8_migration_rows"
    assert case_d.resolve_mode("browser_phone", "") == "browser_phone"
    with pytest.raises(ValueError, match="requires upgrade_release_tag"):
        case_d.resolve_mode("rc8_proof", "")

    verdict = case_d.evaluate_variant(
        variant_id="restart",
        expected_version="3.2.15rc8",
        initial_service_pid=100,
        action_exit_code=0,
        poll_summary={
            "ticks": 30,
            "desktop_private_ever_appeared": False,
            "max_desktop_private_count": 0,
            "desktop_private_processes_seen": [],
            "ready_ever_had_desktop_runtime_id": False,
            "app_died_during_poll": False,
        },
        final_service_pid=200,
        final_ui_pid=201,
        final_service_alive=True,
        final_ui_alive=True,
        final_service_origin={"origin": "script_install_generation"},
        final_ui_origin={"origin": "script_install_generation"},
        final_service_count=1,
        final_ui_count=1,
        final_port_listeners=(201,),
        final_ready={"schema_version": 1, "product": "avibe", "ready": True},
        final_health={"status": "ok"},
        final_version={"current": "3.2.15rc8", "managed_by": None},
        desktop_alive=True,
        bootstrap_lines_during_variant=[],
        final_desktop_private_count=0,
        migration_journal_exists=True,
    )
    assert verdict["status"] == "fail"
    assert verdict["migration_journal_absent"] is False
    assert "unexpected_migration_journal_created" in verdict["failures"]
