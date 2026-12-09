"""Compile the production Swift formatter and check its synthetic rows with the real reader."""
from __future__ import annotations

import io
from pathlib import Path
import runpy
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / "ios/AvibeRealGateUITests/ReviewRehearsalUITests.swift"
FIXTURE = ROOT / "tests/fixtures/ios_rehearsal_step_contract.swift"
READER = ROOT / "ios/scripts/review_rehearsal.py"
BEGIN = "// BEGIN REHEARSAL RECORD FORMATTER\n"
END = "// END REHEARSAL RECORD FORMATTER\n"
# A real predecessor failure permits after_failure; an absent predecessor is not needed here.
FIRST_FAILURE = b"[rehearsal] step=signin_password result=failed ms=0 detail=test_issue\n"


def verify(executable: Path) -> int:
    reader = runpy.run_path(str(READER))
    read_steps = reader["read_steps"]
    seen_steps = set()
    count = 0
    with subprocess.Popen([str(executable)], stdout=subprocess.PIPE) as producer:
        assert producer.stdout is not None
        try:
            for count, raw in enumerate(iter(lambda: producer.stdout.readline(reader["STEP_LINE_LIMIT"] + 1), b""), 1):
                after_failure = b" result=skipped " in raw and b" detail=after_failure\n" in raw
                rows, withheld = read_steps(io.BytesIO((FIRST_FAILURE if after_failure else b"") + raw))
                if after_failure:
                    rows.pop("signin_password", None)
                if withheld or len(rows) != 1:
                    raise ValueError(f"Swift record {count} rejected: {withheld}")
                step, (result, ms, detail, suffix) = next(iter(rows.items()))
                if raw != f"[rehearsal] step={step} result={result} ms={ms} detail={detail}{suffix}\n".encode("ascii"):
                    raise ValueError(f"Swift record {count} did not round-trip byte for byte")
                seen_steps.add(step)
        except BaseException:
            producer.kill()
            raise
        if producer.wait():
            raise ValueError("Swift fixture failed")
    if seen_steps != set(reader["STEPS"]) or count <= 2**15:
        raise ValueError("Swift fixtures did not cover the expected step and fingerprint matrix")
    return count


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
        subprocess.run(["swiftc", "-O", str(block), str(FIXTURE), "-o", str(executable)], check=True, timeout=45)
        print(f"Swift/Python rehearsal contract: {verify(executable)} records accepted and reconstructed exactly")
    return 0


if __name__ == "__main__":
    sys.exit(main())
