"""Tests for the fast Linux Desktop shared i18n catalog contract gate."""
from __future__ import annotations

import copy
import json
from pathlib import Path
import subprocess
import sys

import pytest

from scripts.ci_desktop_i18n_contract import validate_catalogs

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts/ci_desktop_i18n_contract.py"


def _load_pair() -> tuple[dict, dict]:
    en = json.loads((ROOT / "ui/src/i18n/en.json").read_text(encoding="utf-8"))
    zh = json.loads((ROOT / "ui/src/i18n/zh.json").read_text(encoding="utf-8"))
    return en, zh


def _write_pair(tmp_path: Path, en: dict, zh: dict) -> tuple[Path, Path]:
    en_path = tmp_path / "en.json"
    zh_path = tmp_path / "zh.json"
    en_path.write_text(json.dumps(en, ensure_ascii=False, indent=2), encoding="utf-8")
    zh_path.write_text(json.dumps(zh, ensure_ascii=False, indent=2), encoding="utf-8")
    return en_path, zh_path


def _delete_dotted(obj: dict, dotted: str) -> None:
    parts = dotted.split(".")
    cur = obj
    for part in parts[:-1]:
        cur = cur[part]
    del cur[parts[-1]]


def _set_dotted(obj: dict, dotted: str, value: object) -> None:
    parts = dotted.split(".")
    cur = obj
    for part in parts[:-1]:
        cur = cur[part]
    cur[parts[-1]] = value


def test_live_repo_desktop_shared_i18n_contract_passes_cli():
    result = subprocess.run(
        [sys.executable, str(SCRIPT)],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "desktop shared i18n contract OK" in result.stdout


@pytest.mark.parametrize(
    "key",
    [
        "desktopBootstrap.retry",
        "desktopBootstrap.tray.serving",
        "desktopBootstrap.updater.title",
        "desktopBootstrap.notifications.answer.alreadyChoice",
        "desktopBootstrap.notices.insufficient_disk_space.whyUnconfirmed",
        "desktopBootstrap.notices.takeover_unrecovered_desktop.doWindows",
        "desktopBootstrap.notices.takeover_unrecovered_reinstall.doWindows",
        "desktopBootstrap.computerUse.errorReasons.ax_capability",
        "desktopBootstrap.providerCallback.accountConflictNext",
        "desktopBootstrap.uninstall.confirmMessage",
        "desktopBootstrap.askVibey.kept",
        "desktopClient.auxiliaryIncomplete",
        "appLock.lock.pendingLink",
        "devices.connection.tunnelOnly",
        "chat.showPage.macAppOpenFailedTitle",
        "apps.editor.confirmDiscardClose",
        "errors.sandbox_unreachable",
        "update.action.check",
        "signIn.provider.continueInBrowser",
    ],
)
def test_deleting_consumed_key_in_both_catalogs_fails_red(tmp_path, key):
    en, zh = _load_pair()
    _delete_dotted(en, key)
    _delete_dotted(zh, key)
    en_path, zh_path = _write_pair(tmp_path, en, zh)
    errors, _, _ = validate_catalogs(ROOT, en_path=en_path, zh_path=zh_path, check_sources=False)
    assert errors, f"expected failure when deleting {key} from both en.json and zh.json"
    assert any(key in err for err in errors), errors


def test_cli_fails_on_isolated_deleted_key_and_passes_after_restore(tmp_path):
    en, zh = _load_pair()
    mutated_en = copy.deepcopy(en)
    mutated_zh = copy.deepcopy(zh)
    key = "desktopBootstrap.tray.serving"
    _delete_dotted(mutated_en, key)
    _delete_dotted(mutated_zh, key)
    en_path, zh_path = _write_pair(tmp_path, mutated_en, mutated_zh)

    cmd = [sys.executable, str(SCRIPT), "--repo-root", str(ROOT), "--en", str(en_path), "--zh", str(zh_path)]
    failed = subprocess.run(cmd, cwd=ROOT, capture_output=True, text=True, check=False)
    assert failed.returncode == 1
    assert key in failed.stderr

    _write_pair(tmp_path, en, zh)
    restored = subprocess.run(cmd, cwd=ROOT, capture_output=True, text=True, check=False)
    assert restored.returncode == 0, restored.stderr


@pytest.mark.parametrize(
    "key,bad_value,expected_fragment",
    [
        # Placeholder renamed in BOTH en and zh (parity alone would miss this!)
        ("desktopBootstrap.tray.serving", "Runtime: serving on {{host}}", "placeholder contract mismatch"),
        ("desktopBootstrap.notifications.answer.alreadyChoice", "Already answered.", "placeholder contract mismatch"),
        ("desktopBootstrap.notices.ready_timeout", "Timed out.", "placeholder contract mismatch"),
        ("desktopBootstrap.notices.insufficient_disk_space.do", "Free disk space.", "placeholder contract mismatch"),
        # Missing <mail>{{support}}</mail> wrapper even if {{support}} exists
        ("desktopBootstrap.notices.device_recovery_failed.why", "Send logs to {{support}}.", "<mail>{{support}}</mail>"),
        # Unexpected placeholder injected in BOTH catalogs
        ("desktopBootstrap.tray.open", "Open {{app}}", "placeholder contract mismatch"),
        # Structural semantic invariants
        ("desktopBootstrap.uninstall.confirmMessage", "Removes private files only.", "~/.avibe"),
        ("desktopClient.auxiliaryIncomplete", "Phase 1 limitation", "Phase 1"),
        ("desktopBootstrap.computerUse.errorReasons.ax_capability", "Error: ax_capability", "raw reason code"),
    ],
)
def test_placeholder_and_semantic_drift_in_both_catalogs_fails_red(tmp_path, key, bad_value, expected_fragment):
    en, zh = _load_pair()
    _set_dotted(en, key, bad_value)
    _set_dotted(zh, key, bad_value)
    en_path, zh_path = _write_pair(tmp_path, en, zh)
    errors, _, _ = validate_catalogs(ROOT, en_path=en_path, zh_path=zh_path, check_sources=False)
    assert any(expected_fragment in err for err in errors), errors


def test_locked_sentence_ordinary_word_change_fails_and_unlocked_word_change_passes(tmp_path):
    # Positive locked-copy check: changing one ordinary word in a locked sentence
    # while preserving the JSON key and placeholder fails with a distinguishable
    # `locked copy mismatch` diagnostic, and restoring passes.
    en, zh = _load_pair()
    mutated_en = copy.deepcopy(en)
    _set_dotted(mutated_en, "desktopBootstrap.tray.serving", "Runtime: listening on {{address}}")
    en_path, zh_path = _write_pair(tmp_path, mutated_en, zh)

    cmd = [sys.executable, str(SCRIPT), "--repo-root", str(ROOT), "--en", str(en_path), "--zh", str(zh_path)]
    failed = subprocess.run(cmd, cwd=ROOT, capture_output=True, text=True, check=False)
    assert failed.returncode == 1
    assert "locked copy mismatch [id=tray.serving.en]" in failed.stderr
    assert "desktopBootstrap.tray.serving" in failed.stderr

    _write_pair(tmp_path, en, zh)
    restored = subprocess.run(cmd, cwd=ROOT, capture_output=True, text=True, check=False)
    assert restored.returncode == 0, restored.stderr

    # Negative boundary: changing an ordinary word in an UNLOCKED Desktop-consumed
    # key while preserving structure and placeholder validity MUST NOT fail.
    unlocked_en = copy.deepcopy(en)
    unlocked_zh = copy.deepcopy(zh)
    _set_dotted(unlocked_en, "desktopBootstrap.tray.open", "Launch Avibe")
    _set_dotted(unlocked_zh, "desktopBootstrap.tray.open", "启动 Avibe")
    _set_dotted(unlocked_en, "desktopBootstrap.notices.ready_timeout", "Avibe Runtime timed out after {{seconds}}s.")
    _write_pair(tmp_path, unlocked_en, unlocked_zh)
    unlocked_res = subprocess.run(cmd, cwd=ROOT, capture_output=True, text=True, check=False)
    assert unlocked_res.returncode == 0, unlocked_res.stdout + unlocked_res.stderr


def test_malformed_json_and_wrong_notice_shape_fail_red(tmp_path):
    en, zh = _load_pair()
    en_path, zh_path = _write_pair(tmp_path, en, zh)
    en_path.write_text("{not valid json", encoding="utf-8")
    errors, _, _ = validate_catalogs(ROOT, en_path=en_path, zh_path=zh_path, check_sources=False)
    assert any("failed to parse en.json" in err for err in errors), errors

    en, zh = _load_pair()
    _set_dotted(en, "desktopBootstrap.notices.registry_busy", "plain string instead of do/why")
    _set_dotted(zh, "desktopBootstrap.notices.registry_busy", "plain string instead of do/why")
    en_path, zh_path = _write_pair(tmp_path, en, zh)
    errors, _, _ = validate_catalogs(ROOT, en_path=en_path, zh_path=zh_path, check_sources=False)
    assert any("exact keys ['do', 'why']" in err for err in errors), errors
