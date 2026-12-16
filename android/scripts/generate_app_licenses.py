#!/usr/bin/env python3
"""Generate the grouped JavaScript notices bundled in the Android account UI."""

import argparse
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "ios" / "scripts"))
from app_licenses import OUTPUT_NAME, SCHEMA_VERSION, WEB_NAME, Texts, encode, sha256, web_notices  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bundle", required=True, type=Path, help="the bundled mobile UI directory")
    bundle = parser.parse_args().bundle
    output = bundle / OUTPUT_NAME
    try:
        web = (bundle / WEB_NAME).read_bytes()
        texts = Texts()
        packages = web_notices(web, texts)
        groups = texts.result()
        components = {(c["name"], c["version"], c["origin"]) for group in groups for c in group["components"]}
        output.write_bytes(encode({
            "schema_version": SCHEMA_VERSION,
            "native": None,
            "web": {"sha256": sha256(web), "packages": packages},
            "components": len(components),
            "sources": [],
            "groups": groups,
        }))
    except (OSError, ValueError) as error:
        print(f"error: {error}", file=sys.stderr)
        return 1
    print(f"{output}: bundled JavaScript notices")
    return 0


if __name__ == "__main__":
    sys.exit(main())
