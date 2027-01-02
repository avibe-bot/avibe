"""Static Release-exclusion guard for the DEBUG-only Lockdown Mode launch hook.

Contract protected:
* `AvibeLockdownMode`, `DebugLockdownMode`, and `isLockdownModeEnabled` occur in `ios/Avibe/`
  only inside exact `#if DEBUG` regions, never in Release code paths;
* `AvibeLockdownMode` is read once via `UserDefaults.integer(forKey: "AvibeLockdownMode") == 1`
  and never written by App code;
* every `WKWebViewConfiguration()` creation site in `ios/Avibe/` applies `DebugLockdownMode`
  inside `#if DEBUG`.
"""

from __future__ import annotations

from pathlib import Path
import pytest

from tests.test_ios_first_open_rounds import outside_debug_lines

ROOT = Path(__file__).resolve().parents[1]
APP_SOURCES = ROOT / "ios/Avibe"
NATIVE_BRIDGE = APP_SOURCES / "NativeBridge.swift"
WEBVIEW_CONFIG_CARRIERS = sorted(
    [
        APP_SOURCES / "AIServiceDiscoveryClient.swift",
        APP_SOURCES / "AvibePage.swift",
        APP_SOURCES / "DepartedInstanceData.swift",
        APP_SOURCES / "MobileAuthTransport.swift",
        APP_SOURCES / "MobileOnboardingBridge.swift",
        NATIVE_BRIDGE,
        APP_SOURCES / "VoiceCaptureInstanceClient.swift",
    ]
)

LOCKDOWN_HOOK = "AvibeLockdownMode"
LOCKDOWN_HELPER = "DebugLockdownMode"
LOCKDOWN_PROPERTY = "isLockdownModeEnabled"


@pytest.mark.parametrize(
    ("needle", "expected_files"),
    [
        (LOCKDOWN_HOOK, [NATIVE_BRIDGE]),
        (LOCKDOWN_PROPERTY, [NATIVE_BRIDGE]),
        (LOCKDOWN_HELPER, WEBVIEW_CONFIG_CARRIERS),
    ],
)
def test_lockdown_hook_only_appears_inside_debug_regions(needle: str, expected_files: list[Path]):
    carriers: list[Path] = []
    for path in sorted(APP_SOURCES.rglob("*.swift")):
        text = path.read_text(encoding="utf-8")
        if needle in text:
            carriers.append(path)
        assert outside_debug_lines(text, needle) == [], (needle, path.relative_to(ROOT))
    assert carriers == expected_files


def test_lockdown_hook_read_once_and_never_written_in_app_sources():
    source = NATIVE_BRIDGE.read_text(encoding="utf-8")
    assert source.count(f'defaults.integer(forKey: "{LOCKDOWN_HOOK}") == 1') == 1
    for path in sorted(APP_SOURCES.rglob("*.swift")):
        text = path.read_text(encoding="utf-8")
        assert f'set(1, forKey: "{LOCKDOWN_HOOK}")' not in text
        assert f'set(true, forKey: "{LOCKDOWN_HOOK}")' not in text


def test_every_app_webview_configuration_applies_debug_lockdown_mode():
    actual: list[Path] = []
    for path in sorted(APP_SOURCES.rglob("*.swift")):
        text = path.read_text(encoding="utf-8")
        if "WKWebViewConfiguration()" in text:
            actual.append(path)
            assert "DebugLockdownMode.apply(to:" in text, (
                f"{path.relative_to(ROOT)} constructs WKWebViewConfiguration() without calling "
                "DebugLockdownMode.apply(to:) inside #if DEBUG"
            )
            assert outside_debug_lines(text, "DebugLockdownMode.apply(to:") == [], path.relative_to(ROOT)
    assert actual == WEBVIEW_CONFIG_CARRIERS, (
        "Every ios/Avibe/*.swift file that creates WKWebViewConfiguration() must apply "
        "DebugLockdownMode.apply(to:) inside #if DEBUG and be listed in WEBVIEW_CONFIG_CARRIERS."
    )
