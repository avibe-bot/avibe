#!/usr/bin/env python3
"""Run a trusted development hook against one synthetic request, without Avibe."""

import argparse
import asyncio
import json
import os
from pathlib import Path
import re
import signal
import sys
import tempfile

HERE = Path(__file__).resolve().parent
MAX_BYTES = 4 * 1024 * 1024
TIMEOUT = 600


def validate(value: object, schema: dict, path: str = "response", defs: dict | None = None) -> None:
    """Check just the keywords in the bundled response schemas, not arbitrary JSON Schema."""
    if "$ref" in schema:
        schema = defs[schema["$ref"].removeprefix("#/$defs/")]
    if "oneOf" in schema:
        # Every union is tagged by a required, unique action, ok or block type.
        branches = schema["oneOf"]
        tag = branches[0]["required"][0]
        for branch in branches:
            expected = branch["properties"][tag]["const"]
            if isinstance(value, dict) and type(value.get(tag)) is type(expected) and value[tag] == expected:
                return validate(value, branch, path, schema.get("$defs", defs))
        raise ValueError(f"{path}.{tag}: missing or invalid")

    kind = schema.get("type")
    if kind == ["string", "null"]:
        if value is None:
            return
        kind = "string"
    if "enum" in schema and value not in schema["enum"]:
        raise ValueError(f"{path}: invalid choice")
    types = {"string": str, "object": dict, "array": list, "boolean": bool}
    if kind and not isinstance(value, types[kind]):
        raise ValueError(f"{path}: expected {kind}")
    if isinstance(value, dict):
        props = schema["properties"]
        for key in schema["required"]:
            if key not in value:
                raise ValueError(f"{path}.{key}: missing")
        if schema.get("additionalProperties") is False and value.keys() - props.keys():
            raise ValueError(f"{path}: unexpected field")
        for key, sub in props.items():
            if key in value and "const" not in sub:  # already checked the tag
                validate(value[key], sub, f"{path}.{key}", defs)
    elif isinstance(value, list):
        if not schema.get("minItems", 0) <= len(value) <= schema.get("maxItems", MAX_BYTES):
            raise ValueError(f"{path}: wrong number of items")
        for i, item in enumerate(value):
            validate(item, schema["items"], f"{path}[{i}]", defs)
    elif isinstance(value, str):
        if not schema.get("minLength", 0) <= len(value) <= schema.get("maxLength", MAX_BYTES):
            raise ValueError(f"{path}: wrong string length")
        if "pattern" in schema and not re.search(schema["pattern"], value):
            raise ValueError(f"{path}: invalid string")


async def run(script: Path, data: bytes, home: str) -> tuple[int, bytes, str]:
    keys = ("PATH", "HOME", "AVIBE_GATEWAY_URL", "AVIBE_GATEWAY_KEY")
    env = {k: os.environ[k] for k in keys if k in os.environ}
    env.update(AVIBE_HOME=home, PYTHONUTF8="1", PYTHONIOENCODING="utf-8")
    child = await asyncio.create_subprocess_exec(
        sys.executable, "-B", str(script), cwd=script.parent, env=env,
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL, start_new_session=os.name != "nt",
    )
    out = bytearray()

    async def exchange():
        child.stdin.write(data)
        child.stdin.close()
        while chunk := await child.stdout.read(min(65536, MAX_BYTES + 1 - len(out))):
            out.extend(chunk)
            if len(out) > MAX_BYTES:
                return f"stdout exceeds {MAX_BYTES} bytes"
        return "" if await child.wait() == 0 else "script failed"

    try:
        error = await asyncio.wait_for(exchange(), TIMEOUT)
    except asyncio.TimeoutError:
        error = f"timeout after {TIMEOUT}s"
    finally:
        try:
            if os.name != "nt":
                os.killpg(child.pid, signal.SIGKILL)
            elif child.returncode is None:
                child.kill()
        except ProcessLookupError:
            pass
        if child.returncode is None:
            # A descendant can hold the other end of a pipe even after the script died.
            try:
                await asyncio.wait_for(child.communicate(), timeout=5)
            except asyncio.TimeoutError:
                pass
    return child.returncode, bytes(out), error


def invalid_number(token: str) -> None:
    raise ValueError("non-JSON number")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    hooks = sorted(p.name.split(".")[0] for p in (HERE / "schemas").glob("*.response.schema.json"))
    parser.add_argument("script", type=Path)
    parser.add_argument("hook", choices=hooks)
    parser.add_argument("--variant", choices=("failed", "error", "image"))
    args = parser.parse_args()
    script = args.script.resolve()
    if any(p.name.casefold() == "source_filter" and p.parent.name.casefold() == "hooks" for p in script.parents):
        parser.error("use a development copy outside hooks/source_filter")
    suffix = f".{args.variant}" if args.variant else ""
    request = HERE / "samples" / f"{args.hook}.request{suffix}.json"
    if not request.is_file() or not script.is_file():
        parser.error("script or sample not found")
    schema = json.loads((HERE / "schemas" / f"{args.hook}.response.schema.json").read_bytes())
    data = json.dumps(json.loads(request.read_bytes()), ensure_ascii=False).encode("utf-8")
    with tempfile.TemporaryDirectory() as home:
        code, out, error = asyncio.run(run(script, data, home))
    if not error:
        try:
            value = json.loads(out.decode("utf-8"), parse_constant=invalid_number)
        except (ValueError, RecursionError):
            error = "expected one UTF-8 JSON response"
        else:
            try:
                validate(value, schema)
            except ValueError as exc:
                error = f"schema error: {exc}"
    print(f"exit={code} stdout={len(out)} bytes: {error or 'schema OK'}")
    return int(bool(error))


if __name__ == "__main__":
    sys.exit(main())
