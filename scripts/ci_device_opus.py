"""Linux unit shards must not silently lose real device/codec coverage."""
from __future__ import annotations

from pathlib import Path
import re
import sys
from xml.etree import ElementTree


def check_reports(directory: Path) -> None:
    reports = list(directory.rglob("*.xml"))
    if not reports:
        raise SystemExit("No unit JUnit reports to check for Opus skips")
    missing = []
    for report in reports:
        for case in ElementTree.parse(report).iter("testcase"):
            skip = case.find("skipped")
            if skip is None:
                continue
            # Pytest can put the module in name rather than classname for collection skips.
            name = case.get("name", "")
            classname = case.get("classname", "")
            module = name if classname in ("", "tests") else classname
            if not re.match(r"^(?:tests[./])?test_(?:device_|voice_codec_runtime\b)", module):
                continue
            reason = skip.get("message") or skip.text or ""
            if re.search(r"libopus|\bopus\b", reason, re.IGNORECASE):
                missing.append(f"{classname}::{name}")
    if missing:
        raise SystemExit(f"Missing Opus skipped {len(missing)} device tests, including {missing[0]}")


if __name__ == "__main__":
    check_reports(Path(sys.argv[1]))
