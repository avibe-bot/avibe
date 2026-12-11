"""Compile the production Swift formatter and check its synthetic rows with the real reader."""
from __future__ import annotations

import hashlib
import io
from pathlib import Path
import runpy
import subprocess
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / "ios/AvibeRealGateUITests/ReviewRehearsalUITests.swift"
FIXTURE = ROOT / "tests/fixtures/ios_rehearsal_step_contract.swift"
READER = ROOT / "ios/scripts/review_rehearsal.py"
BEGIN = "// BEGIN REHEARSAL RECORD FORMATTER\n"
END = "// END REHEARSAL RECORD FORMATTER\n"
# A real predecessor failure permits after_failure; an absent predecessor is not needed here.
FIRST_FAILURE = (
    b"[rehearsal] step=signin_password result=failed ms=0 detail=test_issue issue_type=unknown_type"
    b" issue_class=unrecognized issue_raw_type=other issue_raw_value=none"
    b" issue_severity=unknown issue_is_failure=unknown"
    b" issue_first_step=signin_password issue_first_phase=step_body\n"
)
SIGNIN_PREFIX = (
    b"[rehearsal] step=signin_password result=passed ms=0 detail=ok\n"
    b"[rehearsal] step=list_instance result=passed ms=0 detail=ok\n"
)
# Conservative grammar bound including both window counts and unread lookup counts.
# Even before excluding impossible combinations, the global physical bound suffices.
# The widest Swift Send row includes a continued issue, longest trace, a
# non-text value, unread placeholder and comparisons, and a known text-field match.
SEND_LINE_BUDGET = 828
SEND_NOT_HITTABLE_LINE_BUDGET = 865
CONVERSATION_LINE_BUDGET = 672
ACCOUNT_LINE_BUDGET = 940


def verify(executable: Path) -> tuple[int, int]:
    reader = runpy.run_path(str(READER))
    read_steps = reader["read_steps"]
    seen_steps = set()
    conversation_pass_entries = set()
    conversation_fail_entries = set()
    conversation_paths = set()
    conversation_contexts = set()
    geometry_cases = set()
    home_unmet_cases = set()
    longest_conversation = 0
    longest_send_row = b""
    longest_send_prefix = b""
    longest_send_not_hittable_row = b""
    longest_send_not_hittable_prefix = b""
    send_not_hittable_targets = set()
    send_not_hittable_stages = set()
    send_not_hittable_counts = set()
    send_not_hittable_origins = set()
    send_pass_modes = set()
    send_fail_modes = set()
    send_settled_values = set()
    send_before_shots = set()
    longest_account_row = b""
    longest_account_prefix = b""
    account_origins = set()
    count = longest = 0
    longest_row = b""
    continued_prefixes = {}
    known_issue_metadata = set()
    with subprocess.Popen([str(executable)], stdout=subprocess.PIPE) as producer:
        assert producer.stdout is not None
        try:
            for count, raw in enumerate(iter(lambda: producer.stdout.readline(reader["STEP_LINE_LIMIT"] + 1), b""), 1):
                if len(raw) > longest:
                    longest = len(raw)
                    longest_row = raw
                after_failure = b" result=skipped " in raw and b" detail=after_failure" in raw
                if b" result=passed_with_issue " in raw:
                    prefix = SIGNIN_PREFIX
                    landing = b"tabbar" if b" landing=workbench_member " in raw else b"composer"
                    continued_prefixes.setdefault(landing, prefix + raw)
                elif b" issues_before=" in raw:
                    key = b"composer" if b" landing_by=composer " in raw else b"tabbar"
                    prefix = continued_prefixes.get(key)
                    if prefix is None:
                        raise ValueError("Continued row arrived before its Swift fixture predecessor")
                else:
                    prefix = FIRST_FAILURE if after_failure else b""
                # In an isolated after_failure example with a continued prefix, a missing
                # resumed step may have hard-failed; the full sequence has its own tests.
                rows, withheld = read_steps(io.BytesIO(prefix + raw))
                if withheld or len(rows) != prefix.count(b"\n") + 1:
                    raise ValueError(f"Swift record {count} rejected: {withheld}")
                step, (result, ms, detail, suffix) = next(reversed(rows.items()))
                if raw != f"[rehearsal] step={step} result={result} ms={ms} detail={detail}{suffix}\n".encode("ascii"):
                    raise ValueError(f"Swift record {count} did not round-trip byte for byte")
                seen_steps.add(step)
                if b" issue_severity=9 issue_is_failure=false " in raw:
                    known_issue_metadata.add(step == "open_instance")
                if step == "send_message" and result != "skipped":
                    send_fields = dict(token.split("=", 1) for token in suffix.split())
                    if result == "passed":
                        send_pass_modes.add(send_fields["send_by"])
                    else:
                        send_fail_modes.add(send_fields["send_by"])
                    if "send_frame_settled" in send_fields:
                        send_settled_values.add(send_fields["send_frame_settled"])
                        send_before_shots.add(send_fields["send_before_tap_shot"])
                if (step, result, detail) == ("send_message", "failed", "no_bubble") and len(raw) > len(longest_send_row):
                    longest_send_row, longest_send_prefix = raw, prefix
                if (step, result, detail) == ("send_message", "failed", "not_hittable"):
                    fields = dict(token.split("=", 1) for token in suffix.split())
                    send_not_hittable_targets.add(fields["target"])
                    send_not_hittable_stages.add(fields["send_stage"])
                    send_not_hittable_counts.add(fields["composer_count"])
                    send_not_hittable_origins.update(fields["send_unknowns"].split(","))
                    if len(raw) > len(longest_send_not_hittable_row):
                        longest_send_not_hittable_row, longest_send_not_hittable_prefix = raw, prefix
                if (step, result) == ("account_and_data", "failed"):
                    fields = dict(token.split("=", 1) for token in suffix.split())
                    account_origins.update(fields["account_unknowns"].split(","))
                    if len(raw) > len(longest_account_row):
                        longest_account_row, longest_account_prefix = raw, prefix
                if (step, result, detail) == ("open_conversation", "passed", "ok"):
                    fields = dict(token.split("=", 1) for token in suffix.split())
                    conversation_pass_entries.add(fields["entry"])
                if (step, result, detail) == ("open_conversation", "failed", "new_conversation_unavailable"):
                    fields = dict(token.split("=", 1) for token in suffix.split())
                    conversation_fail_entries.add(fields["entry"])
                    conversation_paths.add(fields["lookup_path"])
                    conversation_contexts.add("issues_before" in fields)
                    if fields["entry"] == "home_composer":
                        home_unmet_cases.add(fields["last_unmet"])
                    else:
                        geometry_cases.add(fields["last_unmet"])
                    longest_conversation = max(longest_conversation, len(raw))
                    if len(raw) > CONVERSATION_LINE_BUDGET:
                        raise ValueError("Conversation diagnostics exceeded their closed-field byte budget")
        except BaseException:
            producer.kill()
            raise
        if producer.wait():
            raise ValueError("Swift fixture failed")
    if seen_steps != set(reader["STEPS"]) or count <= 2**15 or set(continued_prefixes) != {b"tabbar", b"composer"}:
        raise ValueError("Swift fixtures did not cover the expected step, fingerprint and continuation matrix")
    if conversation_pass_entries != {"home_composer", "plus_sheet"} or conversation_fail_entries != {"home_composer", "plus_sheet"}:
        raise ValueError("Swift fixtures must cover both home_composer and plus_sheet entries on pass and failure")
    if home_unmet_cases != {"no_project", "sheet_error", "ambiguous", "composer_not_ready", "send_not_disabled", "none"}:
        raise ValueError("Swift fixtures must cover all closed home_composer unmet gates")
    if conversation_paths != {"name", "semantic_nav", "row_geometry", "coordinate", "none"} or conversation_contexts != {True, False}:
        raise ValueError("Swift fixtures must cover live and reserved conversation lookup paths, with and without a prior issue")
    if not {"invalid_window", "web_frame_invalid", "no_geometry_match", "ambiguous", "not_hittable", "anchor_missing", "sheet_not_opened"} <= geometry_cases:
        raise ValueError("Swift fixtures must distinguish reference, selection, and coordinate sheet failures")
    print(f"Conversation diagnostics: longest fixture {longest_conversation} bytes (budget {CONVERSATION_LINE_BUDGET})")
    if not 850 < len(longest_account_row) <= ACCOUNT_LINE_BUDGET == reader["STEP_LINE_LIMIT"]:
        raise ValueError("The widest Swift Account row must exercise the expanded physical line limit")
    padding = b" " * (reader["STEP_LINE_LIMIT"] - len(longest_row) + 1)
    rows, withheld = read_steps(io.BytesIO(longest_row[:-1] + padding + b"\n"))
    if rows or withheld != {"length": 1}:
        raise ValueError("A Swift row padded one byte beyond the bound must be rejected before parsing")
    if account_origins != {"known", "budget_exhausted", "query_error", "late_issue", "not_attempted"}:
        raise ValueError("Swift Account rows do not cover all provenance tokens")
    if known_issue_metadata != {True, False}:
        raise ValueError("Known severity and failure flag must round-trip in both issue field groups")
    verify_publication(reader, longest_account_prefix, longest_account_row, "budget_exhausted")
    print(f"Account diagnostics: longest fixture {len(longest_account_row)} bytes (budget {ACCOUNT_LINE_BUDGET})")
    if len(longest_send_row) != SEND_LINE_BUDGET:
        raise ValueError(f"The widest Swift Send diagnostic must exercise {SEND_LINE_BUDGET} bytes, got {len(longest_send_row)}")
    if send_pass_modes != {"hittable", "coordinate"} or send_fail_modes != {"hittable", "coordinate"}:
        raise ValueError("Swift Send fixtures must cover both send_by=hittable and send_by=coordinate on pass and failure")
    if send_settled_values != {"true", "false", "unknown"} or send_before_shots != {"ok", "withheld"}:
        raise ValueError("Swift Send fixtures must cover all send_frame_settled and send_before_tap_shot tokens")
    verify_publication(reader, longest_send_prefix, longest_send_row, "send_before_tap_shot=withheld")
    verify_publication(reader, longest_send_prefix, longest_send_row, "matches_known_chat_placeholder=unknown")
    print(f"Send diagnostics: longest fixture {len(longest_send_row)} bytes (global budget {reader['STEP_LINE_LIMIT']})")
    if send_not_hittable_targets != {"composer", "send_button"}:
        raise ValueError("Swift Send not_hittable fixtures must cover both composer and send_button targets")
    if send_not_hittable_stages != {"composer_inspect", "composer_tap", "composer_draft", "send_tap"}:
        raise ValueError("Swift Send not_hittable fixtures must cover all four failure stages")
    if send_not_hittable_counts != {"0", "1", "ambiguous", "unknown"}:
        raise ValueError("Swift Send not_hittable fixtures must cover all composer_count tokens")
    if send_not_hittable_origins != {"known", "budget_exhausted", "query_error", "late_issue", "not_attempted"}:
        raise ValueError("Swift Send not_hittable fixtures must cover all provenance tokens")
    if len(longest_send_not_hittable_row) != SEND_NOT_HITTABLE_LINE_BUDGET:
        raise ValueError(
            f"The widest Swift Send not_hittable row must exercise {SEND_NOT_HITTABLE_LINE_BUDGET} bytes, "
            f"got {len(longest_send_not_hittable_row)}"
        )
    verify_publication(reader, longest_send_not_hittable_prefix, longest_send_not_hittable_row, "in_viewport=unknown")
    verify_publication(reader, longest_send_not_hittable_prefix, longest_send_not_hittable_row, "covered_by_keyboard=unknown")
    print(
        f"Send not_hittable diagnostics: longest fixture {len(longest_send_not_hittable_row)} bytes "
        f"(budget {SEND_NOT_HITTABLE_LINE_BUDGET}, global {reader['STEP_LINE_LIMIT']})"
    )
    return count, longest


def verify_publication(reader: dict, prefix: bytes, row: bytes, matching_password: str) -> None:
    # Feed the actual longest Swift row through the report builder and the same
    # credential scan/attestation command used by the workflow.
    with tempfile.TemporaryDirectory() as tmp:
        directory = Path(tmp)
        (directory / "raw-rehearsal.log").write_bytes(prefix + row)
        report_path = directory / "public-report.log"
        for password, matched in (("synthetic-control-not-in-the-protocol", False), (matching_password, True)):
            scan = subprocess.run(
                [sys.executable, "-I", str(READER), "scan-password", tmp, "failed"],
                env={"TEST_RUNNER_REHEARSAL_PASSWORD": password, "PREFLIGHT": "success"},
                capture_output=True, check=False, timeout=10,
            )
            if matched:
                if (scan.returncode, scan.stdout, scan.stderr) != (1, b"true\n", b"") or report_path.exists():
                    raise ValueError("Maximal Swift record was not withheld on a password match")
            else:
                report = report_path.read_bytes()
                digest = hashlib.sha256(report).hexdigest().encode("ascii")
                report_path.unlink()
                if (scan.returncode, scan.stdout, scan.stderr) != (0, b"false " + digest + b"\n", b""):
                    raise ValueError("Maximal Swift record did not produce a clean, attested report")
                if row not in report.splitlines(keepends=True) or len(report) >= reader["PUBLIC_REPORT_LIMIT"]:
                    raise ValueError("Maximal Swift record was not preserved below the public report bound")


def main() -> int:
    source = SOURCE.read_text(encoding="utf-8")
    if source.count(BEGIN) != 1 or source.count(END) != 1:
        raise ValueError("Expected exactly one production Swift formatter block")
    _, content = source.split(BEGIN)
    formatter, _ = content.split(END)
    with tempfile.TemporaryDirectory() as tmp:
        directory = Path(tmp)
        block = directory / "RehearsalRecordFormatter.swift"
        block.write_text(formatter, encoding="utf-8")
        executable = directory / "contract"
        # Compilation is setup, not a performance assertion. Leave headroom for
        # cold runners while reserving time for verification in the five-minute job.
        compile_started = time.monotonic()
        try:
            subprocess.run(["swiftc", "-Onone", str(block), str(FIXTURE), "-o", str(executable)], check=True, timeout=180)
        finally:
            print(f"[contract] swiftc elapsed_s={time.monotonic() - compile_started:.1f}", flush=True)
        count, longest = verify(executable)
        print(f"Swift/Python rehearsal contract: {count} records accepted and reconstructed exactly (max {longest} bytes)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
