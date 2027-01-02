#!/usr/bin/env python3
"""Keep the release resolver's signature check and both standalone installers' copy of it byte-identical.

The check and the root keys have one source, desktop/program-layer: they are
written into vibe/release_dependencies.py, and that file into both installers.
"""
from pathlib import Path
import argparse
import json

ROOT = Path(__file__).resolve().parents[1]
START = "# BEGIN GENERATED RELEASE DEPENDENCIES\n"
END = "# END GENERATED RELEASE DEPENDENCIES\n"
CHECK_START = "# BEGIN GENERATED SIGNATURE CHECK\n"
CHECK_END = "# END GENERATED SIGNATURE CHECK\n"
SEAL = ROOT / "desktop/program-layer"


def signature_check() -> str:
    """The loader's own code between its curve and its files, and the root keys the app carries."""
    loader = (SEAL / "_avibe_program_layer.py").read_text(encoding="utf-8")
    code = loader[loader.index("_P = 2**256") : loader.index("# ----- files --")].rstrip("\n")
    roots = json.loads((SEAL / "roots.json").read_text(encoding="utf-8"))["roots"]
    keys = "".join(f'    "{root["key_id"]}": "{root["public_key"]}",\n' for root in roots)
    return f"ROOTS = {{\n{keys}}}\n\n{code}\n"


def between(text: str, start: str, body: str, end: str) -> str:
    before, rest = text.split(start)
    _, after = rest.split(end)
    return before + start + body + end + after


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args()
    resolver = ROOT / "vibe/release_dependencies.py"
    source = between(resolver.read_text(encoding="utf-8"), CHECK_START, signature_check(), CHECK_END)
    if "\n'@\n" in source:
        raise SystemExit("Release helper contains a PowerShell here-string terminator")
    for path in (resolver, ROOT / "install.sh", ROOT / "install.ps1"):
        text = path.read_text(encoding="utf-8")
        expected = source if path == resolver else between(text, START, source, END)
        if args.check:
            if text != expected:
                raise SystemExit(f"{path.name}: run python scripts/sync_install_dependencies.py")
        elif text != expected:
            path.write_text(expected, encoding="utf-8")


if __name__ == "__main__":
    main()
