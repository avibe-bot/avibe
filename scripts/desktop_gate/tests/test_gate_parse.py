#!/usr/bin/env python3
"""Unit tests for Desktop gate pure parsers, redaction, JSON emission, and shell scripts.

Uses Python standard library unittest only (also discovered by pytest) and runs
strictly against local fixture files with zero GUI, VM, clipboard, or keychain access.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

GATE_DIR = Path(__file__).resolve().parents[1]
FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures"

if str(GATE_DIR) not in sys.path:
    sys.path.insert(0, str(GATE_DIR))

import gate_parse  # noqa: E402


class TestJsonEmissionAndRedaction(unittest.TestCase):
    def test_emit_schema_and_redaction(self) -> None:
        line = gate_parse.format_result_line(
            check="sample_check",
            passed=True,
            observed={
                "url": "https://example-host.avibe.bot/health",
                "ip": "10.0.1.25",
                "token": "Bearer eyJhbGciOiJIUzI1NiJ9.payload.sig",
            },
            expected="ok",
            evidence=(
                "user qa+test@example.invalid cookie=secret123 "
                "account_id=acct-99 profile_id=00000000-0000-4000-8000-000000000001 "
                "host demo-app.avibe.bot"
            ),
        )
        parsed = json.loads(line)
        self.assertEqual(
            set(parsed.keys()),
            {"check", "pass", "observed", "expected", "evidence"},
        )
        self.assertEqual(parsed["check"], "sample_check")
        self.assertTrue(parsed["pass"])
        # Verify no sensitive strings survived anywhere in the serialized line.
        for forbidden in (
            "example-host.avibe.bot",
            "demo-app.avibe.bot",
            "10.0.1.25",
            "eyJhbGciOiJIUzI1NiJ9",
            "qa+test@example.invalid",
            "secret123",
            "acct-99",
            "00000000-0000-4000-8000-000000000001",
        ):
            self.assertNotIn(forbidden, line)


class TestRecordParser(unittest.TestCase):
    def test_remote_signed_in_record_never_leaks_ids(self) -> None:
        result = gate_parse.parse_record_file(FIXTURES_DIR / "record_remote_signed_in.json")
        self.assertTrue(result["exists"])
        self.assertTrue(result["valid"])
        self.assertEqual(result["schema_version"], 1)
        self.assertEqual(result["last_committed_kind"], "remote")
        self.assertTrue(result["account_id_key_present"])
        self.assertEqual(result["account_id_state"], "present")
        self.assertTrue(result["signed_in"])
        self.assertFalse(result["signed_out"])

        serialized = json.dumps(result)
        self.assertNotIn("acct-fixture-synthetic-01", serialized)
        self.assertNotIn("00000000-0000-4000-8000-000000000001", serialized)
        self.assertNotIn("fixture-instance.example.invalid", serialized)
        self.assertNotIn("inst-fixture-01", serialized)

    def test_local_signed_out_record_checks_null_value(self) -> None:
        result = gate_parse.parse_record_file(FIXTURES_DIR / "record_local_signed_out.json")
        self.assertTrue(result["exists"])
        self.assertTrue(result["valid"])
        self.assertEqual(result["last_committed_kind"], "local")
        self.assertTrue(result["account_id_key_present"])
        self.assertEqual(result["account_id_state"], "null")
        self.assertFalse(result["signed_in"])
        self.assertTrue(result["signed_out"])

    def test_empty_string_account_id_is_not_signed_in_or_null(self) -> None:
        raw = json.dumps(
            {
                "schema_version": 1,
                "profile_id": "00000000-0000-4000-8000-000000000003",
                "account_id": "",
                "last_committed": {"kind": "local", "name": "This Mac", "instance_id": None},
            }
        )
        result = gate_parse.parse_record_text(raw)
        self.assertTrue(result["valid"])
        self.assertEqual(result["account_id_state"], "empty_string")
        self.assertFalse(result["signed_in"])
        self.assertFalse(result["signed_out"])

    def test_native_loader_record_validation_rejects_bad_profile_and_shape(self) -> None:
        bad_uuid = json.dumps(
            {
                "schema_version": 1,
                "profile_id": "not-a-uuid",
                "account_id": "acct-fixture-synthetic-01",
                "last_committed": {
                    "kind": "remote",
                    "name": "Example Remote",
                    "instance_id": "inst-fixture-01",
                    "canonical_origin": "https://fixture-instance.example.invalid",
                },
            }
        )
        res_uuid = gate_parse.parse_record_text(bad_uuid)
        self.assertFalse(res_uuid["valid"])
        self.assertEqual(res_uuid["error"], "invalid_profile_id")
        self.assertFalse(res_uuid["signed_in"])

        unknown_field = json.dumps(
            {
                "schema_version": 1,
                "profile_id": "00000000-0000-4000-8000-000000000001",
                "account_id": None,
                "last_committed": {"kind": "local", "name": "This Mac", "instance_id": None},
                "unexpected": True,
            }
        )
        res_unknown = gate_parse.parse_record_text(unknown_field)
        self.assertFalse(res_unknown["valid"])
        self.assertEqual(res_unknown["error"], "unknown_fields")
        self.assertFalse(res_unknown["signed_out"])

        missing_origin = json.dumps(
            {
                "schema_version": 1,
                "profile_id": "00000000-0000-4000-8000-000000000001",
                "account_id": "acct-fixture-synthetic-01",
                "last_committed": {
                    "kind": "remote",
                    "name": "Example Remote",
                    "instance_id": "inst-fixture-01",
                },
            }
        )
        res_origin = gate_parse.parse_record_text(missing_origin)
        self.assertFalse(res_origin["valid"])
        self.assertEqual(res_origin["error"], "invalid_last_committed")
        self.assertFalse(res_origin["signed_in"])

    def test_malformed_and_missing_records(self) -> None:
        # Written at run time: a tracked invalid .json would fail the repo-wide manifest guard.
        with tempfile.TemporaryDirectory() as tmp:
            bad = Path(tmp) / "record_malformed.json"
            bad.write_bytes(b'{ "schema_version": 1, "broken":\n')
            malformed = gate_parse.parse_record_file(bad)
        self.assertTrue(malformed["exists"])
        self.assertFalse(malformed["valid"])
        self.assertEqual(malformed["error"], "invalid_json")

        missing = gate_parse.parse_record_file(FIXTURES_DIR / "does_not_exist.json")
        self.assertFalse(missing["exists"])
        self.assertFalse(missing["valid"])
        self.assertEqual(missing["error"], "file_not_found")


class TestStderrParser(unittest.TestCase):
    def test_relaunch_ok_within_10s(self) -> None:
        text = (FIXTURES_DIR / "stderr_relaunch_ok.ts.txt").read_text(encoding="utf-8")
        res = gate_parse.parse_desktop_stderr(text)
        self.assertEqual(res["panic_count"], 0)
        self.assertEqual(res["direct_session_started_count"], 1)
        self.assertAlmostEqual(res["first_direct_session_started_sec"], 4.8)
        self.assertEqual(res["restore_errors"], [])
        self.assertEqual(res["reload_signal_count"], 0)

    def test_relaunch_slow_reports_elapsed_above_10s(self) -> None:
        text = (FIXTURES_DIR / "stderr_relaunch_slow.ts.txt").read_text(encoding="utf-8")
        res = gate_parse.parse_desktop_stderr(text)
        self.assertEqual(res["direct_session_started_count"], 1)
        self.assertAlmostEqual(res["first_direct_session_started_sec"], 12.4)

    def test_relaunch_panic_detected(self) -> None:
        text = (FIXTURES_DIR / "stderr_relaunch_panic.ts.txt").read_text(encoding="utf-8")
        res = gate_parse.parse_desktop_stderr(text)
        self.assertEqual(res["panic_count"], 1)
        self.assertEqual(res["direct_session_started_count"], 0)

    def test_restore_unreachable_code_extracted(self) -> None:
        text = (FIXTURES_DIR / "stderr_restore_unreachable.ts.txt").read_text(encoding="utf-8")
        res = gate_parse.parse_desktop_stderr(text)
        self.assertEqual(res["panic_count"], 0)
        self.assertEqual(res["direct_session_started_count"], 0)
        self.assertEqual(res["restore_errors"], ["instance_authorization_unavailable"])

    def test_direct_toggle_stderr_started_and_ended(self) -> None:
        text = (FIXTURES_DIR / "stderr_direct_toggle.ts.txt").read_text(encoding="utf-8")
        res = gate_parse.parse_desktop_stderr(text)
        self.assertEqual(res["direct_session_started_count"], 2)
        self.assertEqual(res["direct_session_ended_count"], 1)
        self.assertAlmostEqual(res["first_direct_session_ended_sec"], 14.2)


class TestVibeUiLogAndDirectStatus(unittest.TestCase):
    def test_direct_toggle_log_off_and_on(self) -> None:
        text = (FIXTURES_DIR / "vibe_ui_direct_toggle.txt").read_text(encoding="utf-8")
        off_res = gate_parse.parse_vibe_ui_log(text, since_hms="21:46:34", client_filter="desktop")
        self.assertTrue(off_res["tunnel_fallback_seen"])
        self.assertAlmostEqual(off_res["first_tunnel_elapsed_sec"], 0.0)

        on_res = gate_parse.parse_vibe_ui_log(
            text, since_hms="21:46:36", target_selected="direct", client_filter="desktop"
        )
        self.assertEqual(on_res["latest_direct_selected"], "ipv4")
        self.assertAlmostEqual(on_res["first_direct_elapsed_sec"], 5.0)
        self.assertAlmostEqual(on_res["first_target_elapsed_sec"], 5.0)

    def test_historical_rendezvous_path_use_not_fresh_tunnel_fallback(self) -> None:
        log = "\n".join(
            [
                "2026-11-30 21:46:35,200 - vibe.direct_rendezvous - INFO - [direct_rendezvous.py:208] - log_path_use - direct rendezvous path_use client=desktop age_min=30 path=none direct=0 tunnel=5 handover_asked=0",
            ]
        )
        res = gate_parse.parse_vibe_ui_log(log, since_hms="21:46:34", client_filter="desktop")
        self.assertFalse(res["tunnel_fallback_seen"])
        self.assertIsNone(res["first_tunnel_elapsed_sec"])

    def test_client_filter_ignores_other_clients(self) -> None:
        log = "\n".join(
            [
                "2026-11-30 21:50:10,000 - vibe.direct_transport - INFO - [direct_transport.py:647] - handle - direct path connection=1 phase=close selected=ipv4 scope=local partial=False suppressed=0 client=ios",
                "2026-11-30 21:50:15,000 - vibe.direct_transport - INFO - [direct_transport.py:647] - handle - direct path connection=2 phase=change selected=ipv4 scope=local partial=False suppressed=0 client=ios",
                "2026-11-30 21:50:16,000 - vibe.direct_transport - INFO - [direct_transport.py:647] - handle - direct path connection=3 phase=change selected=ipv4 scope=local partial=False suppressed=0 client=unknown",
                "2026-11-30 21:50:18,000 - vibe.direct_transport - INFO - [direct_transport.py:647] - handle - direct path connection=4 phase=change selected=relay scope=none partial=False suppressed=0 client=desktop",
            ]
        )
        res = gate_parse.parse_vibe_ui_log(
            log, since_hms="21:50:00", target_selected="ipv4", client_filter="desktop"
        )
        self.assertEqual(res["event_count"], 1)
        self.assertEqual(res["latest_selected"], "relay")
        self.assertIsNone(res["latest_direct_selected"])
        self.assertFalse(res["tunnel_fallback_seen"])
        self.assertIsNone(res["first_target_elapsed_sec"])

    def test_link_recovery_timing_after_lift(self) -> None:
        text = (FIXTURES_DIR / "vibe_ui_link_recovery.txt").read_text(encoding="utf-8")
        res = gate_parse.parse_vibe_ui_log(
            text,
            since_hms="21:50:05",
            lift_hms="21:50:25",
            target_selected="ipv4",
            client_filter="desktop",
            require_disruption=True,
        )
        self.assertTrue(res["disruption_seen"])
        self.assertEqual(res["latest_selected"], "ipv4")
        self.assertEqual(res["latest_scope"], "local")
        self.assertAlmostEqual(res["first_target_elapsed_sec"], 3.0)
        self.assertEqual(res["first_target_hms"], "21:50:28")

        no_recovery = gate_parse.parse_vibe_ui_log(
            text,
            since_hms="21:50:05",
            lift_hms="21:50:35",
            target_selected="ipv4",
            client_filter="desktop",
            require_disruption=True,
        )
        self.assertIsNone(no_recovery["first_target_elapsed_sec"])

    def test_link_recovery_requires_disruption_before_restoration(self) -> None:
        undisrupted_global = "\n".join(
            [
                "2026-11-30 21:50:00,000 - vibe.direct_transport - INFO - [direct_transport.py:647] - handle - direct path connection=2 phase=change selected=ipv4 scope=global partial=False suppressed=0 client=desktop",
                "2026-11-30 21:50:28,000 - vibe.direct_transport - INFO - [direct_transport.py:647] - handle - direct path connection=3 phase=open selected=ipv4 scope=global partial=False suppressed=0 client=desktop",
            ]
        )
        res = gate_parse.parse_vibe_ui_log(
            undisrupted_global,
            since_hms="21:50:05",
            lift_hms="21:50:25",
            target_selected="ipv4",
            client_filter="desktop",
            require_disruption=True,
        )
        self.assertEqual(res["latest_scope"], "global")
        self.assertFalse(res["disruption_seen"])
        self.assertIsNone(res["first_target_elapsed_sec"])

    def test_active_path_survives_unrelated_logs_and_clears_on_close_or_restart(self) -> None:
        log = "\n".join(
            [
                "2026-11-30 21:50:00,000 - vibe.direct_transport - INFO - [direct_transport.py:647] - handle - direct path connection=2 phase=open selected=ipv4 scope=local partial=False suppressed=0 client=desktop",
                *("2026-11-30 21:50:05,000 - vibe.ui_server - INFO - unrelated log line" for _ in range(250)),
            ]
        )
        res = gate_parse.parse_vibe_ui_log(log, client_filter="desktop")
        self.assertEqual(res["active_selected"], "ipv4")
        self.assertEqual(res["active_scope"], "local")

        closed = (
            log
            + "\n2026-11-30 21:51:00,000 - vibe.direct_transport - INFO - [direct_transport.py:647] - handle - direct path connection=2 phase=close selected=ipv4 scope=local partial=False suppressed=0 client=desktop"
        )
        res_closed = gate_parse.parse_vibe_ui_log(closed, client_filter="desktop")
        self.assertIsNone(res_closed["active_selected"])
        self.assertIsNone(res_closed["active_scope"])

        restarted = (
            log
            + "\n2026-11-30 21:52:00,000 - uvicorn.error - INFO - [on.py:62] - startup() - Application startup complete."
        )
        res_restarted = gate_parse.parse_vibe_ui_log(restarted, client_filter="desktop")
        self.assertIsNone(res_restarted["active_selected"])
        self.assertIsNone(res_restarted["active_scope"])

    def test_service_status_parser(self) -> None:
        running = gate_parse.parse_service_status(
            (FIXTURES_DIR / "service_status_running.json").read_text(encoding="utf-8")
        )
        self.assertTrue(running["valid"])
        self.assertTrue(running["running"])
        self.assertTrue(running["reachable"])
        self.assertFalse(running["stopped"])

        stopped = gate_parse.parse_service_status(
            (FIXTURES_DIR / "service_status_stopped.json").read_text(encoding="utf-8")
        )
        self.assertTrue(stopped["valid"])
        self.assertFalse(stopped["running"])
        self.assertFalse(stopped["reachable"])
        self.assertTrue(stopped["stopped"])

        starting = gate_parse.parse_service_status(json.dumps({"running": True, "state": "starting"}))
        self.assertFalse(starting["reachable"])
        self.assertFalse(starting["stopped"])

        malformed = gate_parse.parse_service_status("not json")
        self.assertFalse(malformed["valid"])
        self.assertFalse(malformed["reachable"])
        self.assertFalse(malformed["stopped"])

    def test_match_process_pids_preserves_spaces_in_bundle_path(self) -> None:
        exe = "/Applications/Avibe Preview.app/Contents/MacOS/avibe-desktop"
        ps_out = "\n".join(
            [
                "  101 /Applications/Avibe Preview.app/Contents/MacOS/avibe-desktop",
                "  202 /Applications/Avibe Preview.app/Contents/MacOS/avibe-desktop --foreground",
                "  303 /Applications/Avibe Preview.app/Contents/MacOS/avibe-desktop-helper",
                "  404 /Applications/Avibe.app/Contents/MacOS/avibe-desktop",
            ]
        )
        self.assertEqual(gate_parse.match_process_pids(ps_out, exe), ["101", "202"])

    def test_direct_status_parser(self) -> None:
        running = gate_parse.parse_direct_status(
            (FIXTURES_DIR / "direct_status_running.txt").read_text(encoding="utf-8")
        )
        self.assertEqual(running["state"], "running")
        self.assertEqual(running["reason"], "published")
        self.assertEqual(running["transport"], "running")

        disabled = gate_parse.parse_direct_status(
            (FIXTURES_DIR / "direct_status_disabled.txt").read_text(encoding="utf-8")
        )
        self.assertEqual(disabled["state"], "disabled")
        self.assertEqual(disabled["reason"], "setting_off")
        self.assertEqual(disabled["transport"], "stopped")


class TestSelfUpdateParsers(unittest.TestCase):
    def test_info_plist_version(self) -> None:
        raw = (FIXTURES_DIR / "info_plist_sample.plist").read_bytes()
        res = gate_parse.parse_info_plist_bytes(raw)
        self.assertTrue(res["valid"])
        self.assertEqual(res["version"], "3.2.10-rc.4")
        self.assertEqual(res["bundle_id"], "bot.avibe.desktop")

    def test_codesign_dvv_signed_and_adhoc(self) -> None:
        signed = gate_parse.parse_codesign_dvv(
            (FIXTURES_DIR / "codesign_dvv_signed.txt").read_text(encoding="utf-8")
        )
        self.assertTrue(signed["team_identifier_present"])
        self.assertEqual(signed["team_identifier_state"], "present")
        self.assertFalse(signed["adhoc"])
        self.assertNotIn("TEAMID1234", json.dumps(signed))

        matched = gate_parse.parse_codesign_dvv(
            (FIXTURES_DIR / "codesign_dvv_signed.txt").read_text(encoding="utf-8"),
            expected_team_id="TEAMID1234",
        )
        self.assertEqual(matched["team_identifier_state"], "matches_expected")

        mismatched = gate_parse.parse_codesign_dvv(
            (FIXTURES_DIR / "codesign_dvv_signed.txt").read_text(encoding="utf-8"),
            expected_team_id="OTHER99999",
        )
        self.assertEqual(mismatched["team_identifier_state"], "mismatch")

        adhoc = gate_parse.parse_codesign_dvv(
            (FIXTURES_DIR / "codesign_dvv_adhoc.txt").read_text(encoding="utf-8")
        )
        self.assertFalse(adhoc["team_identifier_present"])
        self.assertEqual(adhoc["team_identifier_state"], "not_set")
        self.assertTrue(adhoc["adhoc"])

    def test_xattr_quarantine_parser(self) -> None:
        with_q = gate_parse.parse_xattr_quarantine(
            (FIXTURES_DIR / "xattr_quarantine.txt").read_text(encoding="utf-8")
        )
        self.assertEqual(with_q["quarantine_count"], 1)
        self.assertFalse(with_q["quarantine_absent"])

        clean = gate_parse.parse_xattr_quarantine("")
        self.assertEqual(clean["quarantine_count"], 0)
        self.assertTrue(clean["quarantine_absent"])


class TestShellScriptsPureIntegration(unittest.TestCase):
    def test_all_shell_scripts_pass_bash_syntax_check(self) -> None:
        scripts = sorted(GATE_DIR.glob("*.sh"))
        self.assertGreaterEqual(len(scripts), 10)
        for script in scripts:
            proc = subprocess.run(
                ["bash", "-n", str(script)],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(
                proc.returncode,
                0,
                msg=f"bash -n failed for {script.name}: {proc.stderr}",
            )

    def test_check_account_record_script_on_fixtures(self) -> None:
        script = GATE_DIR / "check_account_record.sh"
        confirmed_env = dict(os.environ, AVIBE_GATE_GUEST_CONFIRM="1")

        # 1. Signed-out fixture passes --expect signed-out.
        proc_out = subprocess.run(
            [
                "bash",
                str(script),
                "--expect",
                "signed-out",
                "--record",
                str(FIXTURES_DIR / "record_local_signed_out.json"),
            ],
            env=confirmed_env,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc_out.returncode, 0, msg=proc_out.stdout + proc_out.stderr)
        lines = [ln for ln in proc_out.stdout.splitlines() if ln.strip()]
        json_lines = [json.loads(ln) for ln in lines if ln.startswith("{")]
        self.assertEqual(len(json_lines), 3)
        self.assertTrue(all(item["pass"] for item in json_lines))
        self.assertTrue(lines[-1].startswith("SUMMARY check_account_record(signed-out): 3/3 passed"))

        # 2. Signed-in fixture passes --expect signed-in and never leaks account_id.
        proc_in = subprocess.run(
            [
                "bash",
                str(script),
                "--expect",
                "signed-in",
                "--expect-kind",
                "remote",
                "--record",
                str(FIXTURES_DIR / "record_remote_signed_in.json"),
            ],
            env=confirmed_env,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc_in.returncode, 0, msg=proc_in.stdout + proc_in.stderr)
        self.assertNotIn("acct-fixture-synthetic-01", proc_in.stdout)
        self.assertNotIn("fixture-instance.example.invalid", proc_in.stdout)

        # 3. Signed-in fixture fails --expect signed-out with non-zero exit code.
        proc_fail = subprocess.run(
            [
                "bash",
                str(script),
                "--expect",
                "signed-out",
                "--record",
                str(FIXTURES_DIR / "record_remote_signed_in.json"),
            ],
            env=confirmed_env,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertNotEqual(proc_fail.returncode, 0)
        fail_records = [json.loads(ln) for ln in proc_fail.stdout.splitlines() if ln.startswith("{")]
        by_name = {item["check"]: item for item in fail_records}
        self.assertFalse(by_name["account_signed_out_account_id_null"]["pass"])
        self.assertFalse(by_name["account_signed_out_kind_local"]["pass"])

    def test_run_all_list_and_unknown_check(self) -> None:
        runner = GATE_DIR / "run_all.sh"
        unconfirmed_env = {k: v for k, v in os.environ.items() if k != "AVIBE_GATE_GUEST_CONFIRM"}
        confirmed_env = dict(unconfirmed_env, AVIBE_GATE_GUEST_CONFIRM="1")

        # --list is read-only and works without AVIBE_GATE_GUEST_CONFIRM.
        proc_list = subprocess.run(
            ["bash", str(runner), "--list"],
            env=unconfirmed_env,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc_list.returncode, 0)
        names = proc_list.stdout.splitlines()
        for expected in (
            "relaunch",
            "record_absent",
            "4496_unreachable",
            "4496_local_relaunch",
            "direct_toggle",
            "link_recovery",
            "cold_start_quit",
            "account_signed_in",
            "account_signed_out",
            "self_update",
        ):
            self.assertIn(expected, names)

        proc_bad = subprocess.run(
            ["bash", str(runner), "--only", "nonexistent_check"],
            env=confirmed_env,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc_bad.returncode, 2)

    def test_guest_confirm_guard_refuses_without_side_effects(self) -> None:
        base_env = {k: v for k, v in os.environ.items() if k != "AVIBE_GATE_GUEST_CONFIRM"}
        with tempfile.TemporaryDirectory() as tmp:
            work_dir = Path(tmp) / "should_not_be_created"
            record_file = Path(tmp) / "instance-client.json"
            record_file.write_text('{"sentinel":true}\n', encoding="utf-8")
            test_env = dict(
                base_env,
                AVIBE_GATE_WORK_DIR=str(work_dir),
                AVIBE_GATE_RECORD_PATH=str(record_file),
            )
            commands = [
                ["bash", str(GATE_DIR / "run_all.sh"), "--only", "account_signed_in"],
                ["bash", str(GATE_DIR / "check_relaunch.sh")],
                ["bash", str(GATE_DIR / "check_record_absent.sh")],
                ["bash", str(GATE_DIR / "check_4496_unreachable.sh")],
                ["bash", str(GATE_DIR / "check_direct_toggle.sh")],
                ["bash", str(GATE_DIR / "check_link_recovery.sh")],
                ["bash", str(GATE_DIR / "check_cold_start_quit.sh")],
                [
                    "bash",
                    str(GATE_DIR / "check_account_record.sh"),
                    "--expect",
                    "signed-out",
                    "--record",
                    str(record_file),
                ],
                ["bash", str(GATE_DIR / "check_self_update.sh")],
            ]
            for cmd in commands:
                proc = subprocess.run(
                    cmd,
                    env=test_env,
                    capture_output=True,
                    text=True,
                    timeout=5,
                    check=False,
                )
                self.assertNotEqual(proc.returncode, 0, msg=f"expected refusal for {cmd}")
                self.assertIn("isolated macOS guest only", proc.stderr)
                self.assertIn("AVIBE_GATE_GUEST_CONFIRM=1", proc.stderr)
                self.assertEqual(proc.stdout.strip(), "", msg=f"unexpected stdout for {cmd}")
            self.assertFalse(work_dir.exists(), "guard must exit before creating workdir")
            self.assertEqual(record_file.read_text(encoding="utf-8"), '{"sentinel":true}\n')

    def test_missing_option_values_exit_nonzero_without_hanging(self) -> None:
        cases = [
            ["bash", str(GATE_DIR / "run_all.sh"), "--only"],
            ["bash", str(GATE_DIR / "run_all.sh"), "--skip"],
            ["bash", str(GATE_DIR / "run_all.sh"), "--include"],
            ["bash", str(GATE_DIR / "check_account_record.sh"), "--expect"],
            ["bash", str(GATE_DIR / "check_4496_unreachable.sh"), "--phase"],
            ["bash", str(GATE_DIR / "check_self_update.sh"), "--app"],
            ["bash", str(GATE_DIR / "check_relaunch.sh"), "--rounds"],
            ["bash", str(GATE_DIR / "check_link_recovery.sh"), "--rounds"],
            ["bash", str(GATE_DIR / "check_cold_start_quit.sh"), "--delays"],
        ]
        for cmd in cases:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
            self.assertEqual(proc.returncode, 2, msg=f"expected exit 2 for {cmd}, got {proc.returncode}")

    def test_gate_vibe_cmd_aborts_on_missing_or_failing_instance_env(self) -> None:
        lib_sh = GATE_DIR / "lib.sh"
        # Missing AVIBE_GATE_INSTANCE_ENV must fail without running AVIBE_GATE_VIBE_BIN.
        proc_missing = subprocess.run(
            [
                "bash",
                "-c",
                f'set -u; . "{lib_sh}"; '
                'AVIBE_GATE_INSTANCE_ENV="/nonexistent/avibe-env.sh"; '
                'AVIBE_GATE_VIBE_BIN="printf"; '
                'gate_vibe_cmd "SHOULD_NOT_RUN"',
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertNotEqual(proc_missing.returncode, 0)
        self.assertNotIn("SHOULD_NOT_RUN", proc_missing.stdout)

        # Unsuccessful sourcing of AVIBE_GATE_INSTANCE_ENV must also abort before invoking vibe.
        proc_fail = subprocess.run(
            [
                "bash",
                "-c",
                f'set -u; . "{lib_sh}"; '
                'TMP_ENV="$(mktemp)"; trap "rm -f \\"$TMP_ENV\\"" EXIT; '
                'printf "return 1\\n" > "$TMP_ENV"; '
                'AVIBE_GATE_INSTANCE_ENV="$TMP_ENV"; '
                'AVIBE_GATE_VIBE_BIN="printf"; '
                'gate_vibe_cmd "SHOULD_NOT_RUN"',
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertNotEqual(proc_fail.returncode, 0)
        self.assertNotIn("SHOULD_NOT_RUN", proc_fail.stdout)


if __name__ == "__main__":
    unittest.main()
