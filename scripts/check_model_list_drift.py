#!/usr/bin/env python3
"""Read-only check that official CLI model lists do not drift from tracked catalogs."""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Iterable

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from vibe.claude_model_catalog import infer_bundle_path_from_cli, infer_models_from_bundle

CLAUDE_CATALOG = REPO_ROOT / "vibe" / "data" / "claude_models.json"
BACKEND_CATALOG = REPO_ROOT / "vibe" / "data" / "backend_models.json"
_HIDDEN_VISIBILITIES = {"hide", "hidden"}


class CouldNotLook(Exception):
    """The official list could not be read, so drift is unknown."""


def official_claude_ids(claude_cli: str) -> list[str]:
    bundle = infer_bundle_path_from_cli(claude_cli)
    if bundle is None:
        raise CouldNotLook("Claude Code bundle was not found")
    try:
        models = infer_models_from_bundle(bundle)
    except (OSError, ValueError) as exc:
        raise CouldNotLook(f"Claude Code bundle could not be read ({type(exc).__name__})") from None
    if not models:
        raise CouldNotLook("Claude Code bundle named no models")
    return models


def official_codex_ids(codex_cli: str) -> list[str]:
    try:
        completed = subprocess.run(
            [codex_cli, "debug", "models", "--bundled", "-c", "model_catalog_json=null"],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise CouldNotLook(f"Codex model catalog export failed ({type(exc).__name__})") from None
    if completed.returncode != 0:
        raise CouldNotLook(f"Codex model catalog export exited {completed.returncode}")
    try:
        payload = json.loads(completed.stdout)
    except ValueError:
        raise CouldNotLook("Codex returned an invalid bundled model catalog") from None
    rows = payload.get("models") if isinstance(payload, dict) else None
    if not isinstance(rows, list) or not rows:
        raise CouldNotLook("Codex bundled model catalog has no models")
    visible = []
    for row in rows:
        if not isinstance(row, dict) or not isinstance(row.get("slug"), str) or not row["slug"].strip():
            raise CouldNotLook("Codex bundled model catalog has an invalid model")
        visibility = str(row.get("visibility") or "list").strip().lower()
        if visibility not in _HIDDEN_VISIBILITIES:
            visible.append(row["slug"].strip())
    if not visible:
        raise CouldNotLook("Codex bundled model catalog lists no visible models")
    return list(dict.fromkeys(visible))


def load_claude_tracked(path: Path = CLAUDE_CATALOG) -> set[str]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise CouldNotLook(f"tracked Claude catalog could not be read ({type(exc).__name__})") from None
    models = payload.get("models") if isinstance(payload, dict) else None
    if not isinstance(models, list) or not all(isinstance(model, str) and model.strip() for model in models):
        raise CouldNotLook("tracked Claude catalog has no models list")
    return {model.strip() for model in models}


def load_codex_tracked(path: Path = BACKEND_CATALOG) -> set[str]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise CouldNotLook(f"tracked Codex catalog could not be read ({type(exc).__name__})") from None
    backends = payload.get("backends") if isinstance(payload, dict) else None
    codex = backends.get("codex") if isinstance(backends, dict) else None
    rows = codex.get("models") if isinstance(codex, dict) else None
    if not isinstance(rows, list) or not rows:
        raise CouldNotLook("tracked Codex catalog has no models list")
    visible = set()
    for row in rows:
        if not isinstance(row, dict) or not isinstance(row.get("id"), str) or not row["id"].strip():
            raise CouldNotLook("tracked Codex catalog has an invalid model")
        visibility = str(row.get("visibility") or "list").strip().lower()
        if visibility not in _HIDDEN_VISIBILITIES:
            visible.add(row["id"].strip())
    return visible


def missing_ids(official: Iterable[str], tracked: Iterable[str]) -> list[str]:
    known = set(tracked)
    return sorted({model for model in official if model not in known})


def main() -> int:
    try:
        claude_cli = shutil.which("claude")
        if claude_cli is None:
            raise CouldNotLook("claude CLI was not found on PATH")
        codex_cli = shutil.which("codex")
        if codex_cli is None:
            raise CouldNotLook("codex CLI was not found on PATH")
        official_claude = official_claude_ids(claude_cli)
        official_codex = official_codex_ids(codex_cli)
        tracked_claude = load_claude_tracked()
        tracked_codex = load_codex_tracked()
    except CouldNotLook as exc:
        print(f"::error::model-list drift could not look: {exc}")
        return 2

    claude_missing = missing_ids(official_claude, tracked_claude)
    codex_missing = missing_ids(official_codex, tracked_codex)
    if not claude_missing and not codex_missing:
        print(
            "model-list drift: none "
            f"(claude official={len(official_claude)} tracked={len(tracked_claude)}; "
            f"codex official={len(official_codex)} tracked={len(tracked_codex)})"
        )
        return 0

    print("::error::model-list drift: ids missing from tracked catalogs")
    if claude_missing:
        print(f"claude missing from vibe/data/claude_models.json: {', '.join(claude_missing)}")
    if codex_missing:
        print(f"codex missing from vibe/data/backend_models.json: {', '.join(codex_missing)}")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
