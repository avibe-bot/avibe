#!/usr/bin/env python3
"""Fast Linux contract check for Desktop-consumed keys in shared UI i18n catalogs.

Verifies `ui/src/i18n/en.json` and `ui/src/i18n/zh.json` in a single pure-stdlib
pass without installing UI/Desktop node dependencies or spawning native runners:

1. Reuses and enforces all `desktop/scripts/verify-i18n.mjs` constraints
   (bootstrap notices, notice codes, structured do/why shapes, notification keys,
   updater keys, non-empty strings, types, and placeholder parity).
2. Enforces every additional key actually consumed by Desktop Rust (`include_str!`
   `DesktopBootstrapCatalog`, `product_text`, `native_copy`, `appLock.lock`),
   Vite (`desktop/vite.config.ts` `desktopBootstrap` injection), desktop TS
   (`ui/src/desktop/bootstrapView.ts`), and desktop probes/fixtures (`DSMOKE`,
   `provider-callback-browser-probe.mjs`, `native_update/panel_dom.py`).
3. Enforces absolute key presence and exact placeholder contracts aligned to the
   actual format call sites — deleting a consumed key or drifting a placeholder
   in BOTH `en.json` and `zh.json` together fails red.
4. Cross-checks the live Rust/TS/MJS source definitions in the repository so
   newly added Desktop catalog fields or notice/notification codes cannot
   silently drift out of this fast gate.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import re
import sys
import time
from typing import Any

PLACEHOLDER_RE = re.compile(r"\{\{([a-zA-Z0-9_]+)\}\}")
MAIL_SUPPORT_TOKEN = "<mail>{{support}}</mail>"
LOCKED_COPY_MANIFEST_REL = "tests/fixtures/desktop_i18n_locked_copy.json"

# Frozen bootstrap notice contract (cross-checked against desktop/scripts/verify-i18n.mjs
# and ui/src/desktop/bootstrapView.ts).
PLAIN_NOTICE_CODES = frozenset({
    "adopted",
    "database_disk_full",
    "database_disk_full_unconfirmed",
    "database_migrating",
    "database_migration_timeout",
    "external_service_unavailable",
    "interrupted_first_start",
    "invalid_origin",
    "launcher_exited",
    "preparing",
    "probing",
    "ready",
    "ready_timeout",
    "runtime_discovery_failed",
    "runtime_install_failed",
    "runtime_not_found",
    "runtime_ownership_lost",
    "runtime_spawn_failed",
    "runtime_stop_failed",
    "runtime_stopped",
    "starting",
    "takeover_recovering",
    "takeover_rolling_back",
    "takeover_starting",
    "takeover_stopping",
    "takeover_updating_cli",
    "workbench_navigation_failed",
})
STRUCTURED_NOTICE_CODES = frozenset({
    "device_recovery_busy",
    "device_recovery_failed",
    "partial_cut_record_conflict",
    "partial_cut_waiting_for_process",
    "partial_cut_waiting_for_recovery",
    "registry_busy",
    "registry_link_target_missing",
    "registry_phase_unknown",
    "registry_recovery_files_present",
    "registry_unreadable",
    "takeover_unrecovered_cli",
})
PLATFORM_STRUCTURED_NOTICE_CODES = frozenset({
    "takeover_unrecovered_desktop",
    "takeover_unrecovered_reinstall",
})
DISK_SPACE_NOTICE_CODE = "insufficient_disk_space"
EXPECTED_NOTICE_CODES = tuple(
    sorted(PLAIN_NOTICE_CODES | STRUCTURED_NOTICE_CODES | PLATFORM_STRUCTURED_NOTICE_CODES | {DISK_SPACE_NOTICE_CODE})
)

# Top-level bootstrapView.ts BootstrapCatalog string fields (injected by desktop/vite.config.ts).
BOOTSTRAP_TOP_STRINGS = (
    "genericFailure",
    "installationHelp",
    "notRunningTitle",
    "retry",
    "shellUnavailable",
    "slowStart",
    "takeoverKeepOpen",
)

# Frozen notification leaf keys (cross-checked against desktop/scripts/verify-i18n.mjs
# and desktop/src-tauri/src/notifications.rs).
EXPECTED_NOTIFICATION_KEYS = (
    "answer.alreadyChoice",
    "answer.alreadyText",
    "answer.answerAgain",
    "answer.gone",
    "answer.notDelivered",
    "answer.notSent",
    "answer.placeholder",
    "answer.reply",
    "answer.send",
    "answer.stale",
    "answer.unavailable",
    "answerRequested.body",
    "answerRequested.title",
    "approvalRequested.body",
    "approvalRequested.title",
    "remoteAccessPaused.body",
    "remoteAccessPaused.title",
    "runCanceled.body",
    "runCanceled.title",
    "runFailed.body",
    "runFailed.title",
    "runSucceeded.body",
    "runSucceeded.title",
    "toggle",
)

# Rust `serde` deserialized structs under `desktopBootstrap` (cross-checked against live Rust structs).
RUST_DESKTOP_BOOTSTRAP_STRING_SECTIONS: dict[str, tuple[str, ...]] = {
    "askVibey": (
        "kept",
        "unavailable",
    ),
    "tray": (
        "busyMessage",
        "busyTitle",
        "cancel",
        "failureTitle",
        "login",
        "loginFailure",
        "open",
        "quit",
        "quitKeep",
        "quitMessage",
        "quitStop",
        "quitTitle",
        "remoteAccessPaused",
        "remoteAccessUnlock",
        "serving",
        "settings",
        "starting",
        "stop",
        "stopAction",
        "stopMessage",
        "stopTitle",
        "stopped",
        "stopping",
        "unreachable",
    ),
    "computerUse": (
        "error",
        "initializationFailed",
        "invalidState",
        "needsPermission",
        "needsPermissionAccessibility",
        "needsPermissionScreenRecording",
        "needsRuntime",
        "off",
        "ready",
        "retrying",
        "runtimeTooOld",
        "runtimeUnavailable",
        "saveFailed",
        "starting",
        "unavailable",
    ),
    "updater": (
        "available",
        "checkFailed",
        "checking",
        "current",
        "disabled",
        "disabledDetail",
        "downloading",
        "error",
        "installFailed",
        "installed",
        "installing",
        "latest",
        "menu",
        "testChannel",
        "title",
        "upToDate",
    ),
    "pet": (
        "hide",
        "shortcutSettings",
        "toggle",
    ),
    "providerCallback": (
        "accountConflict",
        "accountConflictNext",
        "cancelled",
        "denied",
        "details",
        "done",
        "emailUnverified",
        "failed",
        "openApp",
        "retry",
        "serverError",
        "timedOut",
        "verifyInApp",
    ),
    "providerError": (
        "accountConflict",
        "denied",
        "failed",
        "serverError",
        "timedOut",
    ),
    "uninstall": (
        "blockedMessage",
        "blockedTitle",
        "busyMessage",
        "busyTitle",
        "cancelAction",
        "confirmAction",
        "confirmMessage",
        "confirmTitle",
        "failureMessage",
        "failureTitle",
        "menuLabel",
        "successMessage",
        "successTitle",
        "unverifiedDelete",
        "unverifiedKeep",
        "unverifiedMessage",
        "unverifiedTitle",
    ),
}

# Closed Rust computer-use error reason vocabulary (desktop/runtime-host/src/computer_use.rs).
COMPUTER_USE_ERROR_REASONS = (
    "ax_capability",
    "bundle_identity",
    "capture_failed",
    "daemon_exited",
    "driver_health_failed",
    "endpoint_busy",
    "endpoint_unremovable",
    "health_timeout",
    "socket_path_too_long",
    "socket_unreachable",
    "spawn_failed",
    "state_unwritable",
)

# Keys outside `desktopBootstrap` directly read by Desktop Rust, probes, or fixtures.
# Note: `show_entry.rs` calls `product_text("common.ok").unwrap_or_else(|| "OK".into())`
# which intentionally falls back to `"OK"` because `common.ok` is not in en.json/zh.json.
EXTERNAL_DESKTOP_REQUIRED_KEYS = (
    # desktop/src-tauri/src/lib.rs + instance_client.rs (`native_copy`)
    "desktopClient.accountService",
    "desktopClient.auxiliaryIncomplete",
    "desktopClient.signOut",
    "desktopClient.switchInstance",
    # desktop/src-tauri/src/app_lock/macos.rs + app_lock.rs (`appLock.lock.*`)
    "appLock.lock.changeReason",
    "appLock.lock.lockedTitle",
    "appLock.lock.macLockout",
    "appLock.lock.macNotEnrolled",
    "appLock.lock.macUnavailable",
    "appLock.lock.pendingContent",
    "appLock.lock.pendingLink",
    "appLock.lock.restoreAllWindows",
    "appLock.lock.unlockPassword",
    "appLock.lock.unlockReason",
    "appLock.lock.unlockTouchID",
    "appLock.lock.verificationFailed",
    "appLock.lock.verifying",
    # desktop/src-tauri/src/direct/shell.rs + tests/direct/menu*.rs (`devices.connection.*`)
    "devices.connection.automatic",
    "devices.connection.directOnly",
    "devices.connection.title",
    "devices.connection.tunnelOnly",
    # desktop/src-tauri/src/{show_entry,app_windows,app_lock/macos}.rs (`product_text`)
    "apps.editor.confirmDiscardClose",
    "apps.editor.discardAndClose",
    "apps.window.openChat",
    "apps.window.openInBrowser",
    "chat.showPage.annotate.toggle",
    "chat.showPage.macAppOpenFailedBody",
    "chat.showPage.macAppOpenFailedTitle",
    "chat.showPage.share",
    "common.cancel",
    # desktop/src-tauri/tests/run_desktop_main_flow_smoke.py (`errors.*`)
    "errors.sandbox_build_mismatch",
    "errors.sandbox_integrity_failed",
    "errors.sandbox_offline",
    "errors.sandbox_unreachable",
    # desktop/src-tauri/tests/native_update/{panel_dom,run}.py (`update.*`)
    "update.action.check",
    "update.action.update",
    "update.setting.autoUpdate",
    "update.setting.prereleases",
    # desktop/scripts/provider-callback-browser-probe.mjs
    "mobileApp.welcome.continueWithEmail",
    "signIn.provider.continueInBrowser",
)

# Exact placeholder requirements aligned to the real format call sites:
#   - `ui/src/desktop/bootstrapView.ts` (`seconds`, `need`, `<mail>{{support}}</mail>`)
#   - `desktop/src-tauri/src/lib.rs:511` (`{{address}}`)
#   - `desktop/src-tauri/src/notifications/answer.rs:61` (`{{choice}}`)
# Every other Desktop-consumed key MUST have zero `{{...}}` placeholders.
EXPECTED_PLACEHOLDERS: dict[str, tuple[str, ...]] = {
    "desktopBootstrap.notices.ready_timeout": ("seconds",),
    "desktopBootstrap.notices.insufficient_disk_space.do": ("need",),
    "desktopBootstrap.notices.device_recovery_failed.why": ("support",),
    "desktopBootstrap.notices.partial_cut_record_conflict.why": ("support",),
    "desktopBootstrap.notices.registry_phase_unknown.why": ("support",),
    "desktopBootstrap.notices.registry_recovery_files_present.why": ("support",),
    "desktopBootstrap.tray.serving": ("address",),
    "desktopBootstrap.notifications.answer.alreadyChoice": ("choice",),
}
MAIL_SUPPORT_NOTICE_KEYS = frozenset({
    "desktopBootstrap.notices.device_recovery_failed.why",
    "desktopBootstrap.notices.partial_cut_record_conflict.why",
    "desktopBootstrap.notices.registry_phase_unknown.why",
    "desktopBootstrap.notices.registry_recovery_files_present.why",
})


def _snake_to_camel(name: str) -> str:
    parts = name.split("_")
    return parts[0] + "".join(p[:1].upper() + p[1:] for p in parts[1:])


def _leaf_shape(value: Any, prefix: str = "") -> list[str]:
    if not isinstance(value, dict):
        return [prefix] if prefix else []
    leaves: list[str] = []
    for key, child in value.items():
        path = f"{prefix}.{key}" if prefix else str(key)
        if isinstance(child, dict):
            leaves.extend(_leaf_shape(child, path))
        else:
            leaves.append(path)
    return sorted(leaves)


def _get_dotted(root: dict[str, Any], dotted: str) -> tuple[bool, Any]:
    cur: Any = root
    for segment in dotted.split("."):
        if not isinstance(cur, dict) or segment not in cur:
            return False, None
        cur = cur[segment]
    return True, cur


def _extract_placeholders(text: str) -> list[str]:
    return sorted(PLACEHOLDER_RE.findall(text))


def _has_malformed_braces(text: str) -> bool:
    stripped = PLACEHOLDER_RE.sub("", text)
    return "{{" in stripped or "}}" in stripped


def _parse_js_string_array(source: str, marker: str) -> tuple[str, ...]:
    idx = source.find(marker)
    if idx < 0:
        raise ValueError(f"Could not find {marker!r}")
    start = source.find("[", idx)
    end = source.find("]", start)
    if start < 0 or end < 0:
        raise ValueError(f"Malformed array literal after {marker!r}")
    return tuple(sorted(re.findall(r"['\"]([a-zA-Z0-9_.]+)['\"]", source[start : end + 1])))


def _parse_rust_struct_fields(source: str, struct_name: str, *, camel_case: bool) -> dict[str, str]:
    pattern = re.compile(rf"(?:pub(?:\([^)]*\))?\s+)?struct\s+{re.escape(struct_name)}\s*\{{(.*?)\n\}}", re.S)
    match = pattern.search(source)
    if not match:
        raise ValueError(f"Could not find Rust struct {struct_name}")
    body = match.group(1)
    fields: dict[str, str] = {}
    pending_rename: str | None = None
    for raw_line in body.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("//"):
            continue
        rename_match = re.search(r'#\[serde\(rename\s*=\s*"([^"]+)"\)\]', line)
        if rename_match:
            pending_rename = rename_match.group(1)
            continue
        if line.startswith("#["):
            continue
        field_match = re.match(r"^(?:pub(?:\([^)]*\))?\s+)?([a-zA-Z0-9_]+)\s*:\s*([^,]+),?", line)
        if field_match:
            rust_name, rust_type = field_match.group(1), field_match.group(2).strip()
            json_name = pending_rename or (_snake_to_camel(rust_name) if camel_case else rust_name)
            fields[json_name] = rust_type
            pending_rename = None
    return fields


def check_source_contract_drift(repo_root: Path) -> list[str]:
    """Cross-check frozen contract tables against live Desktop Rust/TS/MJS sources."""
    errors: list[str] = []

    verify_mjs = (repo_root / "desktop/scripts/verify-i18n.mjs").read_text(encoding="utf-8")
    mjs_notices = _parse_js_string_array(verify_mjs, "const expectedNoticeCodes =")
    if mjs_notices != EXPECTED_NOTICE_CODES:
        errors.append(
            f"source drift: desktop/scripts/verify-i18n.mjs expectedNoticeCodes {mjs_notices!r} != {EXPECTED_NOTICE_CODES!r}"
        )
    mjs_notifications = _parse_js_string_array(verify_mjs, "const notificationKeys =")
    if mjs_notifications != EXPECTED_NOTIFICATION_KEYS:
        errors.append(
            f"source drift: desktop/scripts/verify-i18n.mjs notificationKeys {mjs_notifications!r} != {EXPECTED_NOTIFICATION_KEYS!r}"
        )

    bootstrap_view = (repo_root / "ui/src/desktop/bootstrapView.ts").read_text(encoding="utf-8")
    ts_notices = _parse_js_string_array(bootstrap_view, "export const NOTICE_CODES")
    if ts_notices != EXPECTED_NOTICE_CODES:
        errors.append(
            f"source drift: ui/src/desktop/bootstrapView.ts NOTICE_CODES {ts_notices!r} != {EXPECTED_NOTICE_CODES!r}"
        )
    if f"'{MAIL_SUPPORT_TOKEN}'" not in bootstrap_view:
        errors.append(f"source drift: {MAIL_SUPPORT_TOKEN!r} no longer matches ui/src/desktop/bootstrapView.ts")

    vite_cfg = (repo_root / "desktop/vite.config.ts").read_text(encoding="utf-8")
    if "en: en.desktopBootstrap" not in vite_cfg or "zh: zh.desktopBootstrap" not in vite_cfg:
        errors.append("source drift: desktop/vite.config.ts no longer injects en.desktopBootstrap/zh.desktopBootstrap")

    lib_rs = (repo_root / "desktop/src-tauri/src/lib.rs").read_text(encoding="utf-8")
    updater_rs = (repo_root / "desktop/src-tauri/src/updater.rs").read_text(encoding="utf-8")
    pet_rs = (repo_root / "desktop/src-tauri/src/pet.rs").read_text(encoding="utf-8")
    page_rs = (repo_root / "desktop/runtime-host/src/instance_client/loopback/page.rs").read_text(encoding="utf-8")
    notifications_rs = (repo_root / "desktop/src-tauri/src/notifications.rs").read_text(encoding="utf-8")

    # Verify top-level DesktopBootstrapCatalog sections match what we validate.
    db_fields = set(_parse_rust_struct_fields(lib_rs, "DesktopBootstrapCatalog", camel_case=False))
    expected_db_fields = {
        "askVibey",
        "computerUse",
        "notifications",
        "pet",
        "providerCallback",
        "tray",
        "uninstall",
        "updater",
    }
    if db_fields != expected_db_fields:
        errors.append(f"source drift: DesktopBootstrapCatalog fields {sorted(db_fields)} != {sorted(expected_db_fields)}")

    struct_checks: tuple[tuple[str, str, str, bool, tuple[str, ...]], ...] = (
        ("askVibey", lib_rs, "NativeAskVibeyCatalog", False, RUST_DESKTOP_BOOTSTRAP_STRING_SECTIONS["askVibey"]),
        ("tray", lib_rs, "NativeTrayCatalog", True, RUST_DESKTOP_BOOTSTRAP_STRING_SECTIONS["tray"]),
        ("uninstall", lib_rs, "NativeUninstallCatalog", True, RUST_DESKTOP_BOOTSTRAP_STRING_SECTIONS["uninstall"]),
        ("updater", updater_rs, "Catalog", True, RUST_DESKTOP_BOOTSTRAP_STRING_SECTIONS["updater"]),
        ("pet", pet_rs, "NativePetCatalog", True, RUST_DESKTOP_BOOTSTRAP_STRING_SECTIONS["pet"]),
        ("providerCallback", page_rs, "CallbackCopy", True, RUST_DESKTOP_BOOTSTRAP_STRING_SECTIONS["providerCallback"]),
    )
    for section, src, struct_name, camel, expected in struct_checks:
        parsed = tuple(sorted(_parse_rust_struct_fields(src, struct_name, camel_case=camel)))
        if parsed != tuple(sorted(expected)):
            errors.append(
                f"source drift: Rust struct {struct_name} ({section}) fields {parsed!r} != {tuple(sorted(expected))!r}"
            )

    cu_fields = _parse_rust_struct_fields(lib_rs, "NativeComputerUseCatalog", camel_case=True)
    cu_string_fields = tuple(sorted(k for k, t in cu_fields.items() if t == "String"))
    if cu_string_fields != tuple(sorted(RUST_DESKTOP_BOOTSTRAP_STRING_SECTIONS["computerUse"])):
        errors.append(
            f"source drift: NativeComputerUseCatalog string fields {cu_string_fields!r} != "
            f"{tuple(sorted(RUST_DESKTOP_BOOTSTRAP_STRING_SECTIONS['computerUse']))!r}"
        )
    if "errorReasons" not in cu_fields:
        errors.append("source drift: NativeComputerUseCatalog missing errorReasons map field")

    notif_fields = _parse_rust_struct_fields(notifications_rs, "NativeNotificationCatalog", camel_case=True)
    answer_fields = _parse_rust_struct_fields(notifications_rs, "AnswerCatalog", camel_case=True)
    derived_notif_keys: list[str] = []
    for k, typ in notif_fields.items():
        if typ == "String":
            derived_notif_keys.append(k)
        elif typ == "NotificationCopy":
            derived_notif_keys.extend((f"{k}.title", f"{k}.body"))
        elif typ == "AnswerCatalog":
            derived_notif_keys.extend(f"{k}.{ak}" for ak in answer_fields)
    if tuple(sorted(derived_notif_keys)) != EXPECTED_NOTIFICATION_KEYS:
        errors.append(
            f"source drift: NativeNotificationCatalog keys {tuple(sorted(derived_notif_keys))!r} != {EXPECTED_NOTIFICATION_KEYS!r}"
        )

    # Verify desktopClient native_copy keys in desktop/src-tauri/src/lib.rs.
    native_copy_keys = set(re.findall(r'native_copy\("([a-zA-Z0-9_]+)"\)', lib_rs)) | set(
        re.findall(r'"desktop-client-[a-z-]+",\s*(?:key:\s*)?"([a-zA-Z0-9_]+)"', lib_rs)
    )
    expected_dc = {k.split(".", 1)[1] for k in EXTERNAL_DESKTOP_REQUIRED_KEYS if k.startswith("desktopClient.")}
    if native_copy_keys != expected_dc:
        errors.append(f"source drift: desktopClient native_copy keys {sorted(native_copy_keys)} != {sorted(expected_dc)}")

    # Verify literal `product_text("...")` keys across desktop/src-tauri/src/.
    product_text_keys: set[str] = set()
    for rs_path in sorted((repo_root / "desktop/src-tauri/src").rglob("*.rs")):
        text = rs_path.read_text(encoding="utf-8")
        product_text_keys.update(re.findall(r'product_text\("([a-zA-Z0-9_.]+)"\)', text))
    # `show_entry.rs` uses an explicit `.unwrap_or_else(|| "OK".into())` fallback for `common.ok`.
    product_text_keys.discard("common.ok")
    missing_pt = sorted(k for k in product_text_keys if k not in EXTERNAL_DESKTOP_REQUIRED_KEYS)
    if missing_pt:
        errors.append(f"source drift: untracked product_text(...) keys in desktop/src-tauri/src: {missing_pt!r}")

    # Verify appLock.lock keys read by desktop/src-tauri/src/app_lock/macos.rs and app_lock.rs.
    app_lock_rs = (repo_root / "desktop/src-tauri/src/app_lock.rs").read_text(encoding="utf-8")
    app_lock_macos_rs = (repo_root / "desktop/src-tauri/src/app_lock/macos.rs").read_text(encoding="utf-8")
    expected_app_lock = {k.split("appLock.lock.", 1)[1] for k in EXTERNAL_DESKTOP_REQUIRED_KEYS if k.startswith("appLock.lock.")}
    parsed_app_lock_test = set(_parse_js_string_array(app_lock_rs, "for key in ["))
    missing_app_lock = sorted(parsed_app_lock_test - expected_app_lock)
    if missing_app_lock:
        errors.append(f"source drift: untracked appLock.lock keys in app_lock.rs: {missing_app_lock!r}")
    for key in re.findall(r'catalog\("([a-zA-Z0-9_]+)"\)', app_lock_macos_rs):
        if key not in expected_app_lock:
            errors.append(f"source drift: untracked appLock.lock catalog({key!r}) in app_lock/macos.rs")

    # Verify DSMOKE vault error keys in run_desktop_main_flow_smoke.py.
    dsmoke_py = (repo_root / "desktop/src-tauri/tests/run_desktop_main_flow_smoke.py").read_text(encoding="utf-8")
    for var in ("_UNREACHABLE_KEYS", "_UNPROMOTED_KEYS"):
        match = re.search(rf"{var}\s*=\s*\(([^)]+)\)", dsmoke_py)
        if not match:
            errors.append(f"source drift: missing {var} in run_desktop_main_flow_smoke.py")
            continue
        for key in re.findall(r'"([a-zA-Z0-9_]+)"', match.group(1)):
            if f"errors.{key}" not in EXTERNAL_DESKTOP_REQUIRED_KEYS:
                errors.append(f"source drift: untracked DSMOKE errors.{key} in run_desktop_main_flow_smoke.py")

    # Verify native_update panel_dom.py / run.py update.setting.* keys.
    native_update_run = (repo_root / "desktop/src-tauri/tests/native_update/run.py").read_text(encoding="utf-8")
    for key in re.findall(r'\.(?:switch|checked)\("([a-zA-Z0-9_]+)"', native_update_run):
        if f"update.setting.{key}" not in EXTERNAL_DESKTOP_REQUIRED_KEYS:
            errors.append(f"source drift: untracked update.setting.{key} in native_update/run.py")

    # Verify computer_use.rs error_reasons vocabulary stays covered.
    cu_runtime_rs = (repo_root / "desktop/runtime-host/src/computer_use.rs").read_text(encoding="utf-8")
    for reason in COMPUTER_USE_ERROR_REASONS:
        if f'"{reason}"' not in cu_runtime_rs:
            errors.append(f"source drift: computerUse error reason {reason!r} not found in runtime-host/src/computer_use.rs")

    # Verify the locked-copy test fixture never becomes a shipping runtime dependency.
    fixture_name = Path(LOCKED_COPY_MANIFEST_REL).name
    fixture_bytes = fixture_name.encode("utf-8")
    for rel_dir in ("desktop/src", "ui/src"):
        base = repo_root / rel_dir
        if not base.is_dir():
            continue
        for src_file in sorted(base.rglob("*")):
            if src_file.suffix not in {".ts", ".tsx", ".js", ".mjs", ".jsx", ".json"}:
                continue
            if ".test." in src_file.name:
                continue
            if src_file.is_file() and fixture_bytes in src_file.read_bytes():
                errors.append(
                    f"shipping boundary violation: {src_file.relative_to(repo_root)} must not reference {fixture_name}"
                )
    if fixture_name in vite_cfg:
        errors.append(f"shipping boundary violation: desktop/vite.config.ts must not reference {fixture_name}")
    # Inside desktop/src-tauri/src, only #[cfg(test)] code may reference the fixture.
    for rs_path in sorted((repo_root / "desktop/src-tauri/src").rglob("*.rs")):
        text = rs_path.read_text(encoding="utf-8")
        if fixture_name not in text:
            continue
        cfg_idx = text.find("#[cfg(test)]")
        ref_idx = text.find(fixture_name)
        if cfg_idx < 0 or ref_idx < cfg_idx:
            errors.append(
                f"shipping boundary violation: {rs_path.relative_to(repo_root)} references {fixture_name} outside #[cfg(test)]"
            )

    return errors


def _validate_locked_copy_manifest(
    errors: list[str],
    en: dict[str, Any],
    zh: dict[str, Any],
    manifest_path: Path,
    repo_root: Path | None = None,
) -> int:
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except Exception as exc:
        errors.append(f"failed to parse locked copy manifest ({manifest_path}): {exc}")
        return 0
    if not isinstance(manifest, dict) or manifest.get("schema_version") != 1:
        errors.append(f"locked copy manifest ({manifest_path}) must be a JSON object with schema_version=1")
        return 0
    entries = manifest.get("entries")
    if not isinstance(entries, list) or not entries:
        errors.append(f"locked copy manifest ({manifest_path}) must contain a non-empty 'entries' list")
        return 0

    catalogs = {"ui/src/i18n": {"en": en, "zh": zh}}
    if repo_root is not None:
        backend_catalogs: dict[str, dict[str, Any]] = {}
        for lang in ("en", "zh"):
            backend_path = repo_root / "vibe" / "i18n" / f"{lang}.json"
            if backend_path.is_file():
                try:
                    loaded = json.loads(backend_path.read_text(encoding="utf-8"))
                    if isinstance(loaded, dict):
                        backend_catalogs[lang] = loaded
                except Exception as exc:
                    errors.append(f"failed to parse vibe/i18n/{lang}.json ({backend_path}): {exc}")
        if len(backend_catalogs) == 2:
            catalogs["vibe/i18n"] = backend_catalogs
    seen_ids: set[str] = set()
    checked = 0
    for idx, entry in enumerate(entries):
        if not isinstance(entry, dict):
            errors.append(f"locked copy manifest entry[{idx}] must be an object")
            continue
        entry_id = entry.get("id")
        catalog_name = entry.get("catalog", "ui/src/i18n")
        locale = entry.get("locale")
        key = entry.get("key")
        expected = entry.get("expected")
        params = entry.get("params", {})
        if not isinstance(entry_id, str) or not entry_id:
            errors.append(f"locked copy manifest entry[{idx}] missing non-empty string 'id'")
            continue
        if entry_id in seen_ids:
            errors.append(f"locked copy manifest duplicate entry id: {entry_id!r}")
            continue
        seen_ids.add(entry_id)
        if not isinstance(catalog_name, str) or catalog_name not in catalogs:
            errors.append(f"locked copy manifest [{entry_id}] invalid catalog: {catalog_name!r}")
            continue
        if locale not in catalogs[catalog_name]:
            errors.append(f"locked copy manifest [{entry_id}] invalid locale: {locale!r}")
            continue
        if not isinstance(key, str) or not key:
            errors.append(f"locked copy manifest [{entry_id}] missing non-empty string 'key'")
            continue
        if not isinstance(expected, str) or not expected:
            errors.append(f"locked copy manifest [{entry_id}] missing non-empty string 'expected'")
            continue
        if not isinstance(params, dict) or not all(
            isinstance(pk, str) and isinstance(pv, str) for pk, pv in params.items()
        ):
            errors.append(f"locked copy manifest [{entry_id}] 'params' must be an object of string pairs")
            continue

        checked += 1
        ok, raw_val = _get_dotted(catalogs[catalog_name][locale], key)
        if not ok or not isinstance(raw_val, str):
            errors.append(
                f"locked copy missing [id={entry_id}] ({locale}.json:{key}): key not found or not a string"
            )
            continue
        rendered = raw_val
        for pk, pv in params.items():
            token = f"{{{{{pk}}}}}"
            if token not in rendered:
                errors.append(
                    f"locked copy placeholder missing [id={entry_id}] ({locale}.json:{key}): "
                    f"expected token {token!r} in {raw_val!r}"
                )
                continue
            rendered = rendered.replace(token, pv)
        if rendered != expected:
            errors.append(
                f"locked copy mismatch [id={entry_id}] ({locale}.json:{key}): "
                f"expected {expected!r}, got {rendered!r}"
            )
    return checked


def _check_string_pair(
    errors: list[str],
    en: dict[str, Any],
    zh: dict[str, Any],
    dotted: str,
) -> tuple[str | None, str | None]:
    en_ok, en_val = _get_dotted(en, dotted)
    zh_ok, zh_val = _get_dotted(zh, dotted)
    if not en_ok:
        errors.append(f"missing key in en.json: {dotted}")
    elif not isinstance(en_val, str) or not en_val.strip():
        errors.append(f"invalid or empty string in en.json: {dotted} ({type(en_val).__name__})")
    if not zh_ok:
        errors.append(f"missing key in zh.json: {dotted}")
    elif not isinstance(zh_val, str) or not zh_val.strip():
        errors.append(f"invalid or empty string in zh.json: {dotted} ({type(zh_val).__name__})")
    if not (isinstance(en_val, str) and en_val.strip() and isinstance(zh_val, str) and zh_val.strip()):
        return None, None

    expected_ph = sorted(EXPECTED_PLACEHOLDERS.get(dotted, ()))
    for locale, text in (("en.json", en_val), ("zh.json", zh_val)):
        if _has_malformed_braces(text):
            errors.append(f"malformed placeholder braces in {locale}: {dotted}")
        actual_ph = _extract_placeholders(text)
        if actual_ph != expected_ph:
            errors.append(
                f"placeholder contract mismatch in {locale} for {dotted}: "
                f"expected {expected_ph!r}, got {actual_ph!r}"
            )
        if dotted in MAIL_SUPPORT_NOTICE_KEYS and MAIL_SUPPORT_TOKEN not in text:
            errors.append(f"missing {MAIL_SUPPORT_TOKEN!r} token in {locale} for {dotted}")
    return en_val, zh_val


def validate_catalogs(
    repo_root: Path,
    *,
    en_path: Path | None = None,
    zh_path: Path | None = None,
    locked_manifest_path: Path | None = None,
    check_sources: bool = True,
) -> tuple[list[str], int, int]:
    """Validate both shared i18n catalogs against all Desktop contracts."""
    errors: list[str] = []
    if check_sources:
        errors.extend(check_source_contract_drift(repo_root))

    en_file = en_path or (repo_root / "ui/src/i18n/en.json")
    zh_file = zh_path or (repo_root / "ui/src/i18n/zh.json")
    manifest_file = locked_manifest_path or (repo_root / LOCKED_COPY_MANIFEST_REL)

    parsed: dict[str, dict[str, Any]] = {}
    for label, path in (("en.json", en_file), ("zh.json", zh_file)):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except Exception as exc:
            errors.append(f"failed to parse {label} ({path}): {exc}")
            continue
        if not isinstance(data, dict):
            errors.append(f"{label} root must be a JSON object")
            continue
        parsed[label] = data

    if len(parsed) != 2:
        return errors, 0, 0

    en, zh = parsed["en.json"], parsed["zh.json"]
    en_db = en.get("desktopBootstrap")
    zh_db = zh.get("desktopBootstrap")
    if not isinstance(en_db, dict) or not isinstance(zh_db, dict):
        errors.append("both en.json and zh.json must contain a desktopBootstrap object")
        return errors, 0, 0

    # 1. verify-i18n.mjs parity across all desktopBootstrap leaves.
    en_leaves = _leaf_shape(en_db)
    zh_leaves = _leaf_shape(zh_db)
    if en_leaves != zh_leaves:
        only_en = sorted(set(en_leaves) - set(zh_leaves))
        only_zh = sorted(set(zh_leaves) - set(en_leaves))
        errors.append(f"desktopBootstrap leaf shape mismatch: only_in_en={only_en!r}, only_in_zh={only_zh!r}")

    checked_keys: set[str] = set()

    def check_key(dotted: str) -> tuple[str | None, str | None]:
        checked_keys.add(dotted)
        return _check_string_pair(errors, en, zh, dotted)

    # 2. Top-level BootstrapCatalog strings (Vite + bootstrapView.ts).
    for field in BOOTSTRAP_TOP_STRINGS:
        check_key(f"desktopBootstrap.{field}")

    # 3. Frozen notice codes, types, non-empty, do/why/whyUnconfirmed, and exact placeholders.
    for label, db in (("en.json", en_db), ("zh.json", zh_db)):
        notices = db.get("notices")
        if not isinstance(notices, dict):
            errors.append(f"{label}: desktopBootstrap.notices must be an object")
        else:
            actual_codes = tuple(sorted(notices.keys()))
            if actual_codes != EXPECTED_NOTICE_CODES:
                missing = sorted(set(EXPECTED_NOTICE_CODES) - set(actual_codes))
                extra = sorted(set(actual_codes) - set(EXPECTED_NOTICE_CODES))
                errors.append(
                    f"{label}: desktopBootstrap.notices codes mismatch "
                    f"(missing={missing!r}, extra={extra!r})"
                )

    en_notices = en_db.get("notices") if isinstance(en_db.get("notices"), dict) else {}
    zh_notices = zh_db.get("notices") if isinstance(zh_db.get("notices"), dict) else {}
    for code in EXPECTED_NOTICE_CODES:
        if code in PLAIN_NOTICE_CODES:
            check_key(f"desktopBootstrap.notices.{code}")
        elif code in STRUCTURED_NOTICE_CODES:
            for label, notices in (("en.json", en_notices), ("zh.json", zh_notices)):
                entry = notices.get(code)
                if not isinstance(entry, dict) or sorted(entry.keys()) != ["do", "why"]:
                    errors.append(
                        f"{label}: desktopBootstrap.notices.{code} must be an object with exact keys ['do', 'why']"
                    )
            check_key(f"desktopBootstrap.notices.{code}.do")
            check_key(f"desktopBootstrap.notices.{code}.why")
        elif code in PLATFORM_STRUCTURED_NOTICE_CODES:
            for label, notices in (("en.json", en_notices), ("zh.json", zh_notices)):
                entry = notices.get(code)
                if not isinstance(entry, dict) or sorted(entry.keys()) != ["do", "doWindows", "why"]:
                    errors.append(
                        f"{label}: desktopBootstrap.notices.{code} must be an object with exact keys "
                        "['do', 'doWindows', 'why']"
                    )
            check_key(f"desktopBootstrap.notices.{code}.do")
            check_key(f"desktopBootstrap.notices.{code}.doWindows")
            check_key(f"desktopBootstrap.notices.{code}.why")
        elif code == DISK_SPACE_NOTICE_CODE:
            for label, notices in (("en.json", en_notices), ("zh.json", zh_notices)):
                entry = notices.get(code)
                if not isinstance(entry, dict) or sorted(entry.keys()) != ["do", "why", "whyUnconfirmed"]:
                    errors.append(
                        f"{label}: desktopBootstrap.notices.{code} must be an object with exact keys "
                        "['do', 'why', 'whyUnconfirmed']"
                    )
            check_key(f"desktopBootstrap.notices.{code}.do")
            check_key(f"desktopBootstrap.notices.{code}.why")
            check_key(f"desktopBootstrap.notices.{code}.whyUnconfirmed")

    # 4. Frozen notification keys (verify-i18n.mjs + NativeNotificationCatalog).
    for label, db in (("en.json", en_db), ("zh.json", zh_db)):
        notifs = db.get("notifications")
        if not isinstance(notifs, dict):
            errors.append(f"{label}: desktopBootstrap.notifications must be an object")
        else:
            actual_notifs = tuple(_leaf_shape(notifs))
            if actual_notifs != EXPECTED_NOTIFICATION_KEYS:
                missing = sorted(set(EXPECTED_NOTIFICATION_KEYS) - set(actual_notifs))
                extra = sorted(set(actual_notifs) - set(EXPECTED_NOTIFICATION_KEYS))
                errors.append(
                    f"{label}: desktopBootstrap.notifications keys mismatch "
                    f"(missing={missing!r}, extra={extra!r})"
                )
    for key in EXPECTED_NOTIFICATION_KEYS:
        check_key(f"desktopBootstrap.notifications.{key}")

    # 5. All Rust serde-deserialized sections under desktopBootstrap + updater extra parity.
    for section, fields in RUST_DESKTOP_BOOTSTRAP_STRING_SECTIONS.items():
        for field in fields:
            check_key(f"desktopBootstrap.{section}.{field}")

    # Also enforce non-empty + placeholder parity on any additional updater keys (verify-i18n.mjs).
    if isinstance(en_db.get("updater"), dict) and isinstance(zh_db.get("updater"), dict):
        for leaf in _leaf_shape(en_db["updater"]):
            check_key(f"desktopBootstrap.updater.{leaf}")

    # 6. Closed Rust computerUse.errorReasons map.
    for reason in COMPUTER_USE_ERROR_REASONS:
        en_val, zh_val = check_key(f"desktopBootstrap.computerUse.errorReasons.{reason}")
        for label, text in (("en.json", en_val), ("zh.json", zh_val)):
            if text and reason in text:
                errors.append(
                    f"{label}: desktopBootstrap.computerUse.errorReasons.{reason} must not echo raw reason code"
                )

    # Also enforce non-empty + placeholder parity on any additional desktopBootstrap leaves.
    for leaf in en_leaves:
        dotted = f"desktopBootstrap.{leaf}"
        if dotted not in checked_keys:
            check_key(dotted)

    # 7. External Desktop keys outside desktopBootstrap (Rust, DSMOKE, native_update, provider probe).
    for dotted in EXTERNAL_DESKTOP_REQUIRED_KEYS:
        check_key(dotted)

    # 8. Structural semantic invariants enforced by Desktop Rust unit/boundary tests.
    for label, root in (("en.json", en), ("zh.json", zh)):
        _, confirm_msg = _get_dotted(root, "desktopBootstrap.uninstall.confirmMessage")
        if isinstance(confirm_msg, str) and "~/.avibe" not in confirm_msg:
            errors.append(f"{label}: desktopBootstrap.uninstall.confirmMessage must reference '~/.avibe'")

        tray_btns = [
            _get_dotted(root, f"desktopBootstrap.tray.{k}")[1]
            for k in ("quitStop", "quitKeep", "cancel")
        ]
        if all(isinstance(v, str) for v in tray_btns) and len(set(tray_btns)) != 3:
            errors.append(f"{label}: desktopBootstrap.tray quitStop/quitKeep/cancel labels must be distinct")

        conn_labels = [
            _get_dotted(root, f"devices.connection.{k}")[1]
            for k in ("title", "automatic", "tunnelOnly", "directOnly")
        ]
        if all(isinstance(v, str) for v in conn_labels) and len(set(conn_labels)) != 4:
            errors.append(f"{label}: devices.connection title/automatic/tunnelOnly/directOnly labels must be distinct")

        _, ac_next = _get_dotted(root, "desktopBootstrap.providerCallback.accountConflictNext")
        _, retry_copy = _get_dotted(root, "desktopBootstrap.providerCallback.retry")
        if isinstance(ac_next, str) and isinstance(retry_copy, str) and ac_next == retry_copy:
            errors.append(f"{label}: desktopBootstrap.providerCallback.accountConflictNext must differ from retry")

        _, aux = _get_dotted(root, "desktopClient.auxiliaryIncomplete")
        if isinstance(aux, str) and ("Phase 1" in aux or "第一阶段" in aux):
            errors.append(f"{label}: desktopClient.auxiliaryIncomplete must not mention 'Phase 1' / '第一阶段'")

    _, en_done = _get_dotted(en, "desktopBootstrap.providerCallback.done")
    _, zh_done = _get_dotted(zh, "desktopBootstrap.providerCallback.done")
    if isinstance(en_done, str) and isinstance(zh_done, str) and en_done == zh_done:
        errors.append("desktopBootstrap.providerCallback.done must be localized (en != zh)")

    # 9. Single-source-of-truth exact locked-sentence manifest shared with Desktop tests.
    locked_count = _validate_locked_copy_manifest(errors, en, zh, manifest_file, repo_root=repo_root)

    return errors, len(checked_keys), locked_count


def main(argv: list[str] | None = None) -> int:
    started = time.perf_counter()
    parser = argparse.ArgumentParser(description="Verify Desktop shared i18n catalog contract.")
    parser.add_argument("--repo-root", type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument("--en", type=Path, default=None)
    parser.add_argument("--zh", type=Path, default=None)
    parser.add_argument("--locked-manifest", type=Path, default=None)
    args = parser.parse_args(argv)

    errors, count, locked_count = validate_catalogs(
        args.repo_root,
        en_path=args.en,
        zh_path=args.zh,
        locked_manifest_path=args.locked_manifest,
    )
    elapsed_ms = (time.perf_counter() - started) * 1000.0
    if errors:
        print(
            f"desktop shared i18n contract FAILED ({len(errors)} error(s) across {count} checked keys "
            f"and {locked_count} locked entries in {elapsed_ms:.1f}ms):",
            file=sys.stderr,
        )
        for err in errors:
            print(f"  - {err}", file=sys.stderr)
        return 1
    print(f"desktop shared i18n contract OK ({count} keys + {locked_count} locked entries verified in {elapsed_ms:.1f}ms)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
