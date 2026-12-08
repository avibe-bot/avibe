#!/usr/bin/env python3
"""Keep the rehearsal's compiled instance selectors tied to both UI catalogs."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import re

BEGIN = "// BEGIN REHEARSAL INSTANCE COPY"
END = "// END REHEARSAL INSTANCE COPY"
ROW = re.compile(r"\s*static let ([a-zA-Z][a-zA-Z0-9]*) = (\[.*\]) // i18n: ([a-zA-Z0-9_]+(?:\.[a-zA-Z0-9_]+)+)")


def check(driver: Path, catalogs: Path) -> None:
    text = driver.read_text(encoding="utf-8")
    lines = text.splitlines()
    starts = [i for i, line in enumerate(lines) if line.strip() == BEGIN]
    ends = [i for i, line in enumerate(lines) if line.strip() == END]
    if len(starts) != 1 or len(ends) != 1 or starts[0] + 1 >= ends[0]:
        raise ValueError("Expected one nonempty instance copy block")
    languages = [json.loads((catalogs / f"{tag}.json").read_text(encoding="utf-8")) for tag in ("en", "zh")]
    seen: set[str] = set()
    for line in lines[starts[0] + 1:ends[0]]:
        if not line.strip():
            continue
        match = ROW.fullmatch(line)
        if match is None or match[1] in seen:
            raise ValueError("Invalid or duplicate instance copy declaration")
        name, literal, key = match.groups()
        seen.add(name)
        values = []
        for language in languages:
            value = language
            for part in key.split("."):
                if not isinstance(value, dict) or part not in value:
                    raise ValueError("Missing instance copy in a catalog")
                value = value[part]
            if not isinstance(value, str) or not value.strip() or any(ord(char) < 32 for char in value):
                raise ValueError("Unsupported instance copy value")
            values.append(value)
        # This exact spelling (rather than semantic JSON equality) excludes JSON-only escaping and
        # Swift interpolation. Backslashes in catalog strings are emitted as literal backslashes.
        if literal != json.dumps(values, ensure_ascii=False):
            raise ValueError("Instance copy differs from its catalogs")
    if not seen:
        raise ValueError("Empty instance copy block")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("driver", type=Path)
    parser.add_argument("catalogs", type=Path)
    args = parser.parse_args()
    try:
        check(args.driver, args.catalogs)
    except (OSError, ValueError):
        # Candidate source/catalog values are deliberately not part of the workflow's output.
        parser.exit(1, "The reviewer test's instance copy does not match both UI catalogs.\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
