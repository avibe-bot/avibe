"""Pytest entrypoint for Desktop release gate pure parser and shell checks."""

from __future__ import annotations

from pathlib import Path
import sys

_GATE_TESTS_DIR = Path(__file__).resolve().parents[1] / "scripts" / "desktop_gate" / "tests"
if str(_GATE_TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(_GATE_TESTS_DIR))

from test_gate_parse import (  # noqa: E402, F401
    TestJsonEmissionAndRedaction,
    TestRecordParser,
    TestSelfUpdateParsers,
    TestShellScriptsPureIntegration,
    TestStderrParser,
    TestVibeUiLogAndDirectStatus,
)
from test_link_recovery import TestLinkRecovery  # noqa: E402, F401
