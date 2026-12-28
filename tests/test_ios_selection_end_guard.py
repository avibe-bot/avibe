"""Run the Node table tests for the iOS isolated-world selection-end guard."""

from __future__ import annotations

from pathlib import Path
import subprocess


ROOT = Path(__file__).resolve().parents[1]
TEST_FILE = ROOT / "ios" / "AvibeTests" / "SelectionEndGuard.test.mjs"


def test_ios_selection_end_guard_pure_rules():
    result = subprocess.run(
        ["node", "--test", str(TEST_FILE)],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert result.returncode == 0, (
        f"node --test {TEST_FILE} failed (rc={result.returncode}):\n"
        f"{result.stdout}\n{result.stderr}"
    )
