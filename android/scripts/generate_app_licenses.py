#!/usr/bin/env python3
"""Generate the grouped JavaScript notices bundled in the Android account UI."""

import argparse
import json
from pathlib import Path
import re
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "ios" / "scripts"))
from app_licenses import OUTPUT_NAME, SCHEMA_VERSION, WEB_NAME, Texts, encode, sha256, web_notices  # noqa: E402

ANDROID_ROOT = Path(__file__).resolve().parents[1]
LICENSES = ANDROID_ROOT / "licenses"
MANIFEST = LICENSES / "components.json"


def require(condition: bool, message: str) -> None:
    if not condition:
        raise ValueError(message)


def android_notices(texts: Texts, manifest_path: Path = MANIFEST) -> list[dict]:
    """Add the exact notices for the resolved Android runtime components."""
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    require(isinstance(manifest, dict) and manifest.get("schema_version") == 1,
            "Android license manifest has an unknown schema")

    entries = manifest.get("texts")
    require(isinstance(entries, list) and entries, "Android license manifest has no texts")
    notice_files: dict[str, tuple[bytes, str]] = {}
    for entry in entries:
        require(isinstance(entry, dict), "invalid Android license text entry")
        text_id, path, spdx = entry.get("id"), entry.get("path"), entry.get("spdx")
        source, expected = entry.get("source"), entry.get("sha256")
        require(all(isinstance(value, str) and value for value in (text_id, path, spdx, source, expected)),
                "invalid Android license text entry")
        require(text_id not in notice_files, f"duplicate Android license text id: {text_id}")
        require(Path(path).name == path, f"unsafe Android license text path: {path}")
        require(source.startswith("https://"), f"Android license text has no HTTPS origin: {text_id}")
        require(re.fullmatch(r"[0-9a-f]{64}", expected) is not None,
                f"Android license text has an invalid checksum: {text_id}")
        content = (manifest_path.parent / path).read_bytes()
        require(sha256(content) == expected, f"Android license text checksum changed: {path}")
        notice_files[text_id] = (content, spdx)

    components = manifest.get("components")
    require(isinstance(components, list) and components, "Android license manifest has no components")
    seen: set[tuple[str, str, str]] = set()
    result: list[dict] = []
    for item in components:
        require(isinstance(item, dict), "invalid Android license component")
        name, version, origin, expression = (
            item.get("name"), item.get("version"), item.get("origin"), item.get("license")
        )
        notices = item.get("texts")
        require(all(isinstance(value, str) and value for value in (name, version, origin, expression)),
                "invalid Android license component")
        require(name.count(":") == 1, f"Android component is not a Maven coordinate: {name}")
        require(origin == "native", f"unknown Android license origin for {name}: {origin}")
        require(isinstance(notices, list) and notices
                and all(isinstance(text_id, str) and text_id in notice_files for text_id in notices),
                f"Android component has unknown license texts: {name} {version}")
        component = {"name": name, "version": version, "origin": origin}
        identity = (name, version, origin)
        require(identity not in seen, f"duplicate Android license component: {name} {version}")
        seen.add(identity)
        result.append({**component, "license": expression, "texts": list(notices)})
        for text_id in notices:
            content, spdx = notice_files[text_id]
            texts.add(component, "LICENSE", content, spdx)
    return result


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bundle", required=True, type=Path, help="the bundled mobile UI directory")
    bundle = parser.parse_args().bundle
    output = bundle / OUTPUT_NAME
    try:
        web = (bundle / WEB_NAME).read_bytes()
        texts = Texts()
        packages = web_notices(web, texts)
        android_notices(texts)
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
    print(f"{output}: bundled JavaScript and Android notices")
    return 0


if __name__ == "__main__":
    sys.exit(main())
