"""On Python 3.10 this project runs with SQLAlchemy 2.0, on every newer one with 2.1, and the tests in CI see only the second."""
import ast
from pathlib import Path


def test_no_filter_by_stands_behind_a_join():
    """2.0 looks for its names in the table that was joined last, 2.1 in all of them. So write ``filter_by`` before the join, or say the column with ``where``."""
    root, found = Path(__file__).resolve().parents[1], []
    for path in sorted(each for folder in ("config", "core", "modules", "storage", "vibe") for each in (root / folder).rglob("*.py")):
        text = path.read_text(encoding="utf-8")
        if "filter_by" not in text or "join" not in text:
            continue
        for call in ast.walk(ast.parse(text)):
            if isinstance(call, ast.Call) and isinstance(call.func, ast.Attribute) and call.func.attr == "filter_by":
                before, names = call.func.value, []
                while isinstance(before, (ast.Call, ast.Attribute)):
                    names += [before.attr] if isinstance(before, ast.Attribute) else []
                    before = before.value if isinstance(before, ast.Attribute) else before.func
                if {"join", "outerjoin", "join_from", "outerjoin_from"} & set(names):
                    found.append(f"{path.relative_to(root)}:{call.lineno}")
    assert not found, found
