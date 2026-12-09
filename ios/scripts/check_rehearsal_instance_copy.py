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
# Only the two controls renamed during the rollout may accept legacy labels.
COMPATIBILITY_COPY = {
    "newSessionCenter": ("appShell.newSession", ("New", "新建")),
    "projectPickerNew": ("projects.newProject", ("New", "新建")),
}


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
        if not line.strip() or line.lstrip().startswith("//"):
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
        # For the two rollout labels, require the current catalog values and the legacy
        # spellings; all other declarations remain exact. Canonical spelling excludes
        # JSON-only escaping and Swift interpolation in both cases.
        expected = values
        if name in COMPATIBILITY_COPY:
            expected_key, legacy = COMPATIBILITY_COPY[name]
            labels = json.loads(literal)
            if (key != expected_key or not isinstance(labels, list)
                    or not all(isinstance(label, str) and label.strip() for label in labels)
                    or len(set(labels)) != len(labels) or not set((*legacy, *values)) <= set(labels)):
                raise ValueError("Instance copy lacks required rollout labels")
            expected = labels
        if literal != json.dumps(expected, ensure_ascii=False):
            raise ValueError("Instance copy differs from its catalogs")
    if not COMPATIBILITY_COPY.keys() <= seen:
        raise ValueError("Missing instance copy declarations")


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
