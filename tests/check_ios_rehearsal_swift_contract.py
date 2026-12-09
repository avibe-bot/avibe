"""Compile the production Swift formatter and check its synthetic rows with the real reader."""
from __future__ import annotations

import hashlib
import io
from pathlib import Path
import re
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
    b" issue_first_step=signin_password issue_first_phase=step_body\n"
)
SIGNIN_PREFIX = (
    b"[rehearsal] step=signin_password result=passed ms=0 detail=ok\n"
    b"[rehearsal] step=list_instance result=passed ms=0 detail=ok\n"
)
# Conservative grammar bound including both window counts and unread lookup counts.
# Even before excluding impossible combinations, the global physical bound suffices.
CONVERSATION_LINE_BUDGET = 672


def verify(executable: Path) -> tuple[int, int]:
    reader = runpy.run_path(str(READER))
    read_steps = reader["read_steps"]
    seen_steps = set()
    conversation_paths = set()
    conversation_contexts = set()
    geometry_cases = set()
    longest_conversation = 0
    count = longest = 0
    longest_row = b""
    continued_prefixes = {}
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
                if raw.startswith(reader["ISSUE_TEXT_PREFIX"]):
                    raise ValueError("Standalone text must be exercised as a complete protocol sequence")
                rows, withheld, issue_text = read_steps(io.BytesIO(prefix + raw))
                if withheld or issue_text is not None or len(rows) != prefix.count(b"\n") + 1:
                    raise ValueError(f"Swift record {count} rejected: {withheld}")
                step, (result, ms, detail, suffix) = next(reversed(rows.items()))
                if raw != f"[rehearsal] step={step} result={result} ms={ms} detail={detail}{suffix}\n".encode("ascii"):
                    raise ValueError(f"Swift record {count} did not round-trip byte for byte")
                seen_steps.add(step)
                if (step, result, detail) == ("open_conversation", "failed", "new_conversation_unavailable"):
                    fields = dict(token.split("=", 1) for token in suffix.split())
                    conversation_paths.add(fields["lookup_path"])
                    conversation_contexts.add("issues_before" in fields)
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
    if conversation_paths != {"name", "semantic_nav", "row_geometry", "coordinate", "none"} or conversation_contexts != {True, False}:
        raise ValueError("Swift fixtures must cover live and reserved conversation lookup paths, with and without a prior issue")
    if not {"invalid_window", "web_frame_invalid", "no_geometry_match", "ambiguous", "not_hittable", "anchor_missing", "sheet_not_opened"} <= geometry_cases:
        raise ValueError("Swift fixtures must distinguish reference, selection, and coordinate sheet failures")
    print(f"Conversation diagnostics: longest fixture {longest_conversation} bytes (budget {CONVERSATION_LINE_BUDGET})")
    if longest != reader["STEP_LINE_LIMIT"]:
        raise ValueError(f"The longest Swift record ({longest} bytes) must exercise the exact physical line limit")
    rows, withheld, issue_text = read_steps(io.BytesIO(longest_row[:-1] + b" \n"))
    if rows or issue_text is not None or withheld != {"length": 1}:
        raise ValueError("A Swift row grown one byte beyond the bound must be rejected before parsing")
    verify_maximum_publication(reader, longest_row)
    return count, longest


def verify_maximum_publication(reader: dict, row: bytes) -> None:
    # Feed the actual longest Swift row through the report builder and the same
    # credential scan/attestation command used by the workflow.
    with tempfile.TemporaryDirectory() as tmp:
        directory = Path(tmp)
        (directory / "raw-rehearsal.log").write_bytes(SIGNIN_PREFIX + row)
        report_path = directory / "public-report.log"
        for password, matched in (("synthetic-control-not-in-the-protocol", False), ("post_tap_nav=still_list", True)):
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


def verify_issue_text(executable: Path, source: str) -> None:
    reader = runpy.run_path(str(READER))
    read_steps = reader["read_steps"]
    begin, end = "// BEGIN REHEARSAL ISSUE TEXT VOCAB", "// END REHEARSAL ISSUE TEXT VOCAB"
    if source.count(begin) != 1 or source.count(end) != 1:
        raise ValueError("Expected one fixed Swift issue text vocabulary")
    source_vocab = re.findall(r'"([a-z]+)"', source.split(begin, 1)[1].split(end, 1)[0])
    if len(source_vocab) != len(set(source_vocab)) or not 150 <= len(source_vocab) <= 300:
        raise ValueError("Swift issue text vocabulary is duplicated or exceeds its budget")
    if {word.encode("ascii") for word in source_vocab} != reader["ISSUE_TEXT_VOCAB"]:
        raise ValueError("Swift and Python issue text vocabularies diverged")
    examples = subprocess.check_output([str(executable), "--mode", "issue_text"], timeout=10).splitlines(keepends=True)
    if len(examples) < 24 or len(examples) % 2:
        raise ValueError("Missing paired Swift step and issue text cases")
    steps = reader["STEPS"]
    longest = b""
    longest_raw = b""
    for step_row, text_row in zip(examples[::2], examples[1::2]):
        step = step_row.split(b" ", 2)[1].removeprefix(b"step=").decode("ascii")
        prior = b"".join(
            f"[rehearsal] step={name} result=passed ms=0 detail=ok".encode("ascii")
            + (b" issue_phase=none issue_type=none ax_issues=0 consent_tapped=false consent_outcome=not_shown"
               b" row_tap_returned=true post_tap_nav=left_list landing=workbench" if name == "open_instance"
               else b" agent_bubble=unknown" if name == "agent_reply" else b"") + b"\n"
            for name in steps[:steps.index(step)]
        )
        raw = prior + step_row + text_row
        rows, withheld, text = read_steps(io.BytesIO(raw))
        if withheld or step not in rows or text is None or text[0] != step:
            raise ValueError(f"Swift issue text rejected for {step}: {withheld}")
        if text_row != f"[rehearsal] issue_text step={step} text={text[1]}\n".encode("ascii"):
            raise ValueError("Swift issue text did not round-trip byte for byte")
        if len(text_row) > len(longest):
            longest, longest_raw = text_row, raw
    if len(longest) != reader["ISSUE_TEXT_LINE_LIMIT"]:
        raise ValueError(f"The longest Swift issue text ({len(longest)} bytes) must exercise the exact physical limit")
    _, withheld, text = read_steps(io.BytesIO(longest_raw[:-1] + b".\n"))
    if text is not None or withheld != {"length": 1}:
        raise ValueError("One byte over the text record limit must be rejected")
    with tempfile.TemporaryDirectory() as tmp:
        directory = Path(tmp)
        (directory / "raw-rehearsal.log").write_bytes(longest_raw)
        candidate = reader["render_report"](directory, "success", "failed")
        if longest not in candidate.splitlines(keepends=True):
            raise ValueError("Maximal Swift issue text was not preserved in the report")
        if reader["scan_publication"](candidate, "failed failed") != "true":
            raise ValueError("Swift issue text must be included in the exact report password scan")
    print(f"Swift issue text: {len(examples) // 2} sequences accepted (max {len(longest)} bytes)")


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
        verify_issue_text(executable, source)
        count, longest = verify(executable)
        print(f"Swift/Python rehearsal contract: {count} records accepted and reconstructed exactly (max {longest} bytes)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
