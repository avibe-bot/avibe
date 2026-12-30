"""Catch Python 3.10 asyncio regressions even on newer CI interpreters."""

import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PACKAGES = ("config", "core", "modules", "storage", "vibe", "packaging/avibe-device/avibe_device", "skills")
NEW_APIS = {"timeout", "timeout_at", "TaskGroup", "Runner"}


def _violations(source):
    tree = ast.parse(source)
    asyncio_names = {"asyncio"}
    waits = {"async_timeouts.timeout", "async_timeouts.timeout_at"}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            asyncio_names.update(a.asname or a.name for a in node.names if a.name == "asyncio")
        elif isinstance(node, ast.ImportFrom) and node.module in ("asyncio", "core.async_timeouts"):
            for name in node.names:
                if node.module == "asyncio" and name.name in NEW_APIS:
                    yield node.lineno, name.name
                if name.name in ("wait_for", "timeout", "timeout_at"):
                    waits.add(name.asname or name.name)
    waits.update(f"{name}.wait_for" for name in asyncio_names)
    async_errors = {f"{name}.TimeoutError" for name in asyncio_names}
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and node.attr in NEW_APIS:
            if isinstance(node.value, ast.Name) and node.value.id in asyncio_names:
                yield node.lineno, node.attr
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "cancelling":
            yield node.lineno, "Task.cancelling"
        if isinstance(node, ast.Try):
            caught = set()
            for handler in node.handlers:
                if handler.type is not None:
                    types = handler.type.elts if isinstance(handler.type, ast.Tuple) else [handler.type]
                    caught.update(map(ast.unparse, types))
            if "TimeoutError" not in caught or caught & async_errors:
                continue
            if any(isinstance(n, ast.Call) and ast.unparse(n.func) in waits for s in node.body for n in ast.walk(s)):
                yield node.lineno, "catch asyncio.TimeoutError too"


def test_product_supports_python_310_asyncio():
    failures = []
    for path in [ROOT / "main.py", *(p for package in PACKAGES for p in (ROOT / package).rglob("*.py"))]:
        if path == ROOT / "core/async_timeouts.py":
            continue
        source = path.read_text(encoding="utf-8")
        if ("asyncio" in source or "async_timeouts" in source) and any(
            word in source for word in (*NEW_APIS, "TimeoutError", "cancelling")
        ):
            failures.extend(f"{path.relative_to(ROOT)}:{n}: {why}" for n, why in _violations(source))
    assert not failures, "\n".join(failures)
