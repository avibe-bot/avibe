"""Minimal PR path set and live build-graph drift guard for the desktop bootstrap build.

`desktop` `npm run build` runs `tsc --noEmit && vite build && npm --prefix ../ui run build:desktop-account`
against both `desktop/node_modules` and `ui/node_modules` on Linux `ui-checks (static)`.
This module keeps the PR trigger strictly limited to the actual transitive build inputs
(excluding native Rust test-only reads and docs) and verifies the declared list against
the live repository graph so future cross-root edges cannot silently escape PR checks.
"""
from __future__ import annotations

import json
from pathlib import Path
import re

from scripts.ci_docs_only import Scope

DESKTOP_BOOTSTRAP_PREFIXES = (
    "desktop/src/",
    "desktop/account/",
)

# CI files that own the routing/step definition itself.
DESKTOP_BOOTSTRAP_CI_FILES = frozenset({
    ".github/workflows/lint.yml",
    "scripts/ci_desktop_bootstrap_paths.py",
    "scripts/ci_scope.py",
})

# Explicit routing policy (not claimed as current build-graph imports):
# Any root-level Vite config under `ui/` (`ui/vite*.config.*`) — covering main
# (`ui/vite.config.ts`), mobile (`ui/vite.mobile.config.ts`), desktop
# (`ui/vite.desktop.config.ts`), and future sibling Vite configs — triggers the
# Linux desktop bootstrap build when `desktop-shell` is not already running.
UI_ROOT_VITE_CONFIG_POLICY = "ui/vite*.config.*"
UI_ROOT_VITE_CONFIG_RE = re.compile(r"ui/vite[^/]*\.config\.[^/]+")

# Exact build-graph inputs outside DESKTOP_BOOTSTRAP_PREFIXES.
# Kept strictly equal to trace_desktop_bootstrap_build_graph(ROOT) by tests/test_ci_scope.py.
DESKTOP_BOOTSTRAP_BUILD_FILES = frozenset({
    # Desktop root manifests, build configs, bootstrap HTML and icon asset
    "desktop/index.html",
    "desktop/package-lock.json",
    "desktop/package.json",
    "desktop/src-tauri/icons/128x128.png",
    "desktop/tsconfig.json",
    "desktop/vite.config.ts",
    # UI build manifests and desktop-account Vite config
    "ui/package-lock.json",
    "ui/package.json",
    "ui/vite.desktop.config.ts",
    # Transitive UI sources, type definitions, styles, i18n catalogs, and assets
    "assets/mascot/cloud-tuanzi-v2.png",
    "ui/src/assets/pet/vibey-message.png",
    "ui/src/components/DomainField.tsx",
    "ui/src/components/InstanceVersion.tsx",
    "ui/src/components/SidebarStatusRow.tsx",
    "ui/src/components/domainName.ts",
    "ui/src/components/settings/SettingsPrimitives.tsx",
    "ui/src/components/ui/badge-variants.ts",
    "ui/src/components/ui/badge.tsx",
    "ui/src/components/ui/button-variants.ts",
    "ui/src/components/ui/button.tsx",
    "ui/src/components/ui/dialog.tsx",
    "ui/src/components/ui/dialogOutsideClick.ts",
    "ui/src/components/ui/field.ts",
    "ui/src/components/ui/input.tsx",
    "ui/src/components/ui/label.tsx",
    "ui/src/components/ui/select.tsx",
    "ui/src/components/ui/skeleton.tsx",
    "ui/src/components/ui/switch.tsx",
    "ui/src/components/update/UpdatePanel.tsx",
    "ui/src/components/update/types.ts",
    "ui/src/components/update/updatePanelModel.ts",
    "ui/src/components/update/useAcceptedInstall.ts",
    "ui/src/components/update/versions.ts",
    "ui/src/components/visual/BrandMarkIcon.tsx",
    "ui/src/components/visual/backendBrandMarks.ts",
    "ui/src/context/StatusContext.ts",
    "ui/src/context/ThemeContext.ts",
    "ui/src/context/ThemeProvider.tsx",
    "ui/src/desktop/AccountApp.tsx",
    "ui/src/desktop/AccountDetailsView.tsx",
    "ui/src/desktop/AccountSecondFactorView.tsx",
    "ui/src/desktop/AccountSignOutView.tsx",
    "ui/src/desktop/AddInstanceView.tsx",
    "ui/src/desktop/BindComputerView.tsx",
    "ui/src/desktop/DesktopSignIn.tsx",
    "ui/src/desktop/InstanceSwitcherView.tsx",
    "ui/src/desktop/SetupCompleteView.tsx",
    "ui/src/desktop/bootstrap.css",
    "ui/src/desktop/bootstrapDom.ts",
    "ui/src/desktop/bootstrapView.ts",
    "ui/src/desktop/bridge.ts",
    "ui/src/desktop/instanceUpdateModel.ts",
    "ui/src/desktop/mount.tsx",
    "ui/src/desktop/signInAdapter.ts",
    "ui/src/desktop/useAccountClient.ts",
    "ui/src/desktop/useDesktopClaim.ts",
    "ui/src/i18n/desktop/en.json",
    "ui/src/i18n/desktop/index.ts",
    "ui/src/i18n/desktop/zh.json",
    "ui/src/i18n/device.ts",
    "ui/src/i18n/en.json",
    "ui/src/i18n/i18next.d.ts",
    "ui/src/i18n/index.ts",
    "ui/src/i18n/options.ts",
    "ui/src/i18n/resourceTypes.ts",
    "ui/src/i18n/types.ts",
    "ui/src/i18n/zh.json",
    "ui/src/index.css",
    "ui/src/lib/agentBackendCatalog.generated.ts",
    "ui/src/lib/agentBackends.ts",
    "ui/src/lib/applicationRoutes.ts",
    "ui/src/lib/clipboardFiles.ts",
    "ui/src/lib/desktopShell.ts",
    "ui/src/lib/dragCursor.ts",
    "ui/src/lib/imeComposition.ts",
    "ui/src/lib/motion.ts",
    "ui/src/lib/platform.ts",
    "ui/src/lib/pwaNavigation.ts",
    "ui/src/lib/relativeTime.ts",
    "ui/src/lib/routeSurfaceActivity.ts",
    "ui/src/lib/sheetDrag.ts",
    "ui/src/lib/softKeyboard.ts",
    "ui/src/lib/support.ts",
    "ui/src/lib/useIsMobile.ts",
    "ui/src/lib/useLatestRef.ts",
    "ui/src/lib/useServiceReadiness.ts",
    "ui/src/lib/utils.ts",
    "ui/src/sign-in/PasteCodeButton.tsx",
    "ui/src/sign-in/SignInProviders.tsx",
    "ui/src/sign-in/chrome.tsx",
    "ui/src/sign-in/chromeContext.ts",
    "ui/src/sign-in/errors.ts",
    "ui/src/sign-in/links.ts",
    "ui/src/sign-in/operationOwner.ts",
    "ui/src/sign-in/screens.tsx",
    "ui/src/sign-in/types.ts",
    "ui/src/sign-in/useSignInFlow.tsx",
    "ui/src/sign-in/welcome.tsx",
})

DESKTOP_BOOTSTRAP_FILES = DESKTOP_BOOTSTRAP_BUILD_FILES | DESKTOP_BOOTSTRAP_CI_FILES

_TOKEN_RE = re.compile(
    r"""
    (?P<str>
        '(?:\\.|[^'\\])*'
      | "(?:\\.|[^"\\])*"
      | `(?:\\.|[^`\\])*`
    )
    | (?P<block>/\*[\s\S]*?\*/)
    | (?P<line>//[^\n]*)
    """,
    re.VERBOSE,
)

_TS_PATTERNS = (
    re.compile(r"""\bimport\s+(?P<q>['"])(?P<spec>[^'"]+)(?P=q)"""),
    re.compile(r"""\b(?:import|export)\s+(?:type\s+)?[^;]*?\bfrom\s*(?P<q>['"])(?P<spec>[^'"]+)(?P=q)"""),
    re.compile(r"""\bimport\s*\(\s*(?P<q>['"])(?P<spec>[^'"]+)(?P=q)"""),
    re.compile(r"""\brequire\s*\(\s*(?P<q>['"])(?P<spec>[^'"]+)(?P=q)"""),
    re.compile(r"""\bnew\s+URL\s*\(\s*(?P<q>['"])(?P<spec>[^'"]+)(?P=q)"""),
)
_TRIPLE_SLASH_RE = re.compile(r"""///\s*<reference\s+path\s*=\s*(?P<q>['"])(?P<spec>[^'"]+)(?P=q)""")
_GLOB_RE = re.compile(r"""\bimport\.meta\.glob\b""")
_CSS_IMPORT_RE = re.compile(r"""@(?:import|source)\s+(?:url\(\s*)?(?P<q>['"]?)(?P<spec>[^'")\s;]+)(?P=q)\s*\)?""")
_CSS_URL_RE = re.compile(r"""url\(\s*(?P<q>['"]?)(?P<spec>[^'")\s]+)(?P=q)\s*\)""")
_HTML_ATTR_RE = re.compile(r"""(?:src|href)\s*=\s*(?P<q>['"])(?P<spec>[^'"]+)(?P=q)""")
_TS_EXTS = (".ts", ".tsx", ".mts", ".cts", ".js", ".jsx", ".mjs", ".cjs", ".d.ts", ".json", ".css")
_CONFIG_SEEDS = (
    "desktop/package.json",
    "desktop/package-lock.json",
    "desktop/tsconfig.json",
    "desktop/vite.config.ts",
    "desktop/index.html",
    "desktop/account/index.html",
    "ui/package.json",
    "ui/package-lock.json",
    "ui/vite.desktop.config.ts",
)


def matches_ui_root_vite_config_policy(path: str) -> bool:
    """Match explicit policy `ui/vite*.config.*` (root-level Vite configs only)."""
    return UI_ROOT_VITE_CONFIG_RE.fullmatch(path) is not None


def matches_desktop_bootstrap(path: str) -> bool:
    return (
        path in DESKTOP_BOOTSTRAP_FILES
        or path.startswith(DESKTOP_BOOTSTRAP_PREFIXES)
        or matches_ui_root_vite_config_policy(path)
    )


def desktop_bootstrap_route(
    mode: str,
    scope: Scope | None,
    *,
    desktop_shell_dispatched: str = "skip",
) -> str:
    """Return 'run' or 'skip' for the Linux desktop bootstrap build step.

    Deduplicates against `MASTER_FULL` and any PR run that already dispatches
    the full macOS+Windows `desktop-shell` workflow, keeps `MG_THIN` active,
    and fails closed to 'run' on an unknown/unverified PR diff when
    `desktop-shell` is not running.
    """
    if mode == "MASTER_FULL":
        return "skip"
    if mode == "MG_THIN":
        return "run"
    if mode != "PR":
        raise ValueError(f"Unknown CI mode: {mode!r}")
    if desktop_shell_dispatched not in ("run", "skip"):
        raise ValueError(f"Invalid desktop-shell disposition: {desktop_shell_dispatched!r}")
    if desktop_shell_dispatched == "run":
        return "skip"
    if scope is None or not scope.routable:
        return "run"
    if scope.docs_only and scope.paths:
        return "skip"
    paths = scope.verified_paths or scope.paths
    if not paths:
        return "run"
    if any(matches_desktop_bootstrap(p) for p in paths):
        return "run"
    return "skip"


def _strip_comments(text: str) -> str:
    def repl(match: re.Match[str]) -> str:
        if match.group("str") is not None:
            return match.group("str")
        return "\n" * match.group(0).count("\n")
    return _TOKEN_RE.sub(repl, text)


def _resolve_local_spec(repo_root: Path, from_file: Path, spec: str, aliases: dict[str, Path]) -> tuple[Path | None, bool]:
    """Resolve a relative, alias, or HTML-root specifier. Returns (file_path, is_existing_dir)."""
    clean = spec.split("?", 1)[0].split("#", 1)[0]
    if not clean:
        return None, False
    base: Path | None = None
    for prefix, target_dir in aliases.items():
        if clean.startswith(prefix):
            base = target_dir / clean[len(prefix):]
            break
    if base is None:
        if clean.startswith("."):
            base = (from_file.parent / clean).resolve()
        elif clean.startswith("/") and from_file.suffix.lower() == ".html":
            base = (repo_root / "desktop" / clean.lstrip("/")).resolve()
        else:
            return None, False

    candidates: list[Path] = [base]
    if base.suffix in (".js", ".jsx"):
        stem = base.with_suffix("")
        candidates.extend([stem.with_suffix(".ts"), stem.with_suffix(".tsx"), stem.with_suffix(".d.ts")])
    elif base.suffix == ".mjs":
        candidates.append(base.with_suffix(".mts"))
    for ext in _TS_EXTS:
        candidates.append(Path(str(base) + ext))
    for ext in _TS_EXTS:
        candidates.append(base / f"index{ext}")

    for cand in candidates:
        if cand.is_file():
            return cand.resolve(), False
    if base.is_dir():
        return None, True
    return None, False


def _extract_specs(file_path: Path) -> list[str]:
    text = file_path.read_text(encoding="utf-8", errors="replace")
    suffix = file_path.suffix.lower()
    specs: list[str] = []
    if suffix in (".ts", ".tsx", ".mts", ".cts", ".js", ".jsx", ".mjs", ".cjs"):
        for match in _TRIPLE_SLASH_RE.finditer(text):
            specs.append(match.group("spec"))
        cleaned = _strip_comments(text)
        if _GLOB_RE.search(cleaned):
            raise ValueError(f"Unsupported import.meta.glob in desktop bootstrap build graph: {file_path}")
        for pattern in _TS_PATTERNS:
            for match in pattern.finditer(cleaned):
                specs.append(match.group("spec"))
    elif suffix == ".css":
        cleaned = _strip_comments(text)
        for match in _CSS_IMPORT_RE.finditer(cleaned):
            specs.append(match.group("spec"))
        for match in _CSS_URL_RE.finditer(cleaned):
            spec = match.group("spec")
            if not spec.startswith(("data:", "http:", "https:", "#")):
                specs.append(spec)
    elif suffix == ".html":
        cleaned = re.sub(r"<!--[\s\S]*?-->", "", text)
        for match in _HTML_ATTR_RE.finditer(cleaned):
            spec = match.group("spec")
            if not spec.startswith(("http:", "https:", "mailto:", "data:", "#")):
                specs.append(spec)
    return list(dict.fromkeys(specs))


def trace_desktop_bootstrap_build_graph(repo_root: Path) -> set[str]:
    """Trace every repository file reachable by `desktop` `npm run build`."""
    root = repo_root.resolve()
    tsconfig_path = root / "desktop/tsconfig.json"
    tsconfig = json.loads(tsconfig_path.read_text(encoding="utf-8"))

    aliases: dict[str, Path] = {}
    for key, values in tsconfig.get("compilerOptions", {}).get("paths", {}).items():
        if key.endswith("*") and values:
            aliases[key[:-1]] = (root / "desktop" / values[0][:-1]).resolve()

    seeds: list[Path] = []
    traced: set[str] = set()
    for rel in _CONFIG_SEEDS:
        p = (root / rel).resolve()
        if p.is_file():
            traced.add(rel)
            seeds.append(p)

    extends = tsconfig.get("extends")
    if isinstance(extends, str) and extends.startswith("."):
        ext_path = (tsconfig_path.parent / extends).resolve()
        if ext_path.is_file():
            seeds.append(ext_path)

    for entry in tsconfig.get("include", []):
        p = (root / "desktop" / entry).resolve()
        if p.is_dir():
            for child in sorted(p.rglob("*")):
                if child.is_file() and child.suffix.lower() in (".ts", ".tsx", ".mts", ".cts", ".js", ".jsx", ".mjs", ".cjs"):
                    seeds.append(child)
        elif p.is_file():
            seeds.append(p)
        else:
            raise ValueError(f"Unresolved desktop/tsconfig.json include entry: {entry}")

    visited: set[str] = set()
    queue = list(seeds)
    while queue:
        cur = queue.pop(0).resolve()
        cur_rel = cur.relative_to(root).as_posix()
        if cur_rel in visited:
            continue
        visited.add(cur_rel)
        traced.add(cur_rel)
        for spec in _extract_specs(cur):
            dst, is_dir = _resolve_local_spec(root, cur, spec, aliases)
            if dst is not None:
                dst_rel = dst.relative_to(root).as_posix()
                if dst_rel not in visited:
                    queue.append(dst)
            elif not is_dir and (spec.startswith(".") or any(spec.startswith(prefix) for prefix in aliases)):
                raise ValueError(f"Unresolved local import in desktop bootstrap graph: {cur_rel} -> {spec!r}")
    return traced


def check_desktop_bootstrap_graph_drift(
    repo_root: Path,
    declared_files: frozenset[str] = DESKTOP_BOOTSTRAP_BUILD_FILES,
    declared_prefixes: tuple[str, ...] = DESKTOP_BOOTSTRAP_PREFIXES,
) -> tuple[list[str], list[str]]:
    """Return (missing_from_declared, stale_in_declared) for the desktop bootstrap build graph."""
    traced = trace_desktop_bootstrap_build_graph(repo_root)
    missing = sorted(
        path for path in traced
        if path not in declared_files and not path.startswith(declared_prefixes)
    )
    stale = sorted(
        path for path in declared_files
        if path not in traced or path.startswith(declared_prefixes)
    )
    return missing, stale
