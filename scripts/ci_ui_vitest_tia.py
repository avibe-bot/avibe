"""Sound, fail-closed UI Vitest Test Impact Analysis (TIA) for fast PRs.

Selects a minimal, verified Vitest subset on 1 runner (`shards=[1]`) for
eligible portfolio PRs (`FAST_PR_ENABLED=true`):
- UI test-only PRs (`ui/src/**/*.test.{ts,tsx}`)
- leaf UI source PRs (`ui/src/**/*.{ts,tsx}`) with bounded reverse static
  import, re-export, Vitest mock, and `readFileSync` dependency closures
- design-frame / design-kit PRs (`ui/design/frames/**/*.design.tsx` and
  `ui/design/kit/**/*.{ts,tsx}`) after statically verifying zero `ui/src/**`
  (or non-guard Vitest) files import `ui/design/**`

Non-negotiable fail-closed invariants:
- `MASTER_FULL`, `MG_THIN`, and PRs without `FAST_PR_ENABLED=true` ALWAYS run
  the full 3-shard Vitest suite (`mode="full"`, `shards=[1, 2, 3]`,
  `selected_files=[]`).
- Any change outside eligible `ui/src/**` or eligible `ui/design/frames/**/*.design.tsx`
  / `ui/design/kit/**/*.{ts,tsx}` (other than UI-independent narrative docs or
  pure Python files verified disjoint from `UI_EXTERNAL_INPUT_*`), or any
  change to UI build/test configs, shared/context/store/API/i18n/theme/styles/
  test-setup/security/auth/Vault/sandbox/routing/bootstrap directories,
  CSS/JSON/assets/ambient `.d.ts`, symlinks, or deleted non-test `ui/src/**`
  source files ALWAYS fails closed to `mode="full"`.
- Any unparseable TS/JS file, computed dynamic `import(var)` / `require(var)` /
  `vi.mock(var)`, non-`node_modules` `import.meta.glob(...)`, or any `ui/src/**`
  import of `ui/design/**` ALWAYS fails closed to `mode="full"`.
- A deleted `ui/src/**/*.test.{ts,tsx}` file is eligible only if it has zero
  reverse importers/references in `ui/` and zero scenario-catalog citations;
  if 0 tests remain selected, it fails closed to `mode="full"`.
- Zero selected files or `> MAX_UI_SELECTED_FILES` ALWAYS fails closed to
  `mode="full"`.

Stdlib-only: executed inside the `changes` job before third-party Python/Node
dependencies are installed.
"""
from __future__ import annotations

from collections import OrderedDict, deque
from dataclasses import dataclass
import hashlib
import json
from pathlib import Path, PurePosixPath
import posixpath
import re

from scripts.ci_docs_only import Scope, narrative_path, well_formed
from scripts.ci_fast_pr import _is_shared_or_uncertain_for_linux, _needs_ui_jobs

UI_FULL_SHARDS: tuple[int, ...] = (1, 2, 3)
UI_SELECTED_SHARDS: tuple[int, ...] = (1,)
# Empirical sweet spot on ui/src/: covers ~73% of ui/src test files and ~31% of
# ui/src production files (median 15, p90 23 selected files including the 8
# repo-wide UI guard tests) while keeping 1-runner wall time well under ~60s.
MAX_UI_SELECTED_FILES = 30

# Matches Vitest's default `include` (`**/*.{test,spec}.?(c|m)[jt]s?(x)`)
# configured in `ui/vite.config.ts`.
VITEST_FILE_RE = re.compile(r"\.(?:test|spec)\.(?:c|m)?[jt]sx?$")
# Safe Vitest CLI positional filter characters (no regex metacharacters like
# `[`, `]`, `(`, `)`, `+`, `*`, `?`, `{`, `}`, `^`, `$`, `|` that could mis-match).
SAFE_VITEST_FILTER_RE = re.compile(r"^[A-Za-z0-9_./-]+$")

# Excluded directories matching `ui/vite.config.ts` (`[...configDefaults.exclude, 'e2e/**']`).
VITEST_EXCLUDED_DIRS = frozenset({
    "node_modules",
    "dist",
    "e2e",
    "cypress",
    ".git",
    ".cache",
    ".idea",
    ".output",
    ".temp",
})

JS_TS_EXTS = (".ts", ".tsx", ".mts", ".cts", ".js", ".jsx", ".mjs", ".cjs")
RESOLVE_EXTS = (".ts", ".tsx", ".mts", ".cts", ".js", ".jsx", ".mjs", ".cjs", ".json", ".d.ts")
ESM_REMAP: dict[str, tuple[str, ...]] = {
    ".js": (".ts", ".tsx", ".d.ts", ".js", ".jsx"),
    ".jsx": (".tsx", ".jsx", ".ts"),
    ".mjs": (".mts", ".mjs"),
    ".cjs": (".cts", ".cjs"),
}
FILE_REF_SUFFIXES = (".ts", ".tsx", ".js", ".jsx", ".mjs", ".mts", ".cjs", ".cts", ".css", ".json")

# Non-UI repository paths that must always fail closed to the full 3-shard UI
# suite (in addition to `_is_shared_or_uncertain_for_linux` and `_needs_ui_jobs`).
ALWAYS_FULL_REPO_PREFIXES = (
    ".github/",
    "scripts/",
    "desktop/",
    "ios/",
    "tests/fixtures/",
    "vibe/data/",
    "vibe/i18n/",
    "docs/plans/model-hub-contracts/",
    "assets/",
    "patches/",
    "packaging/",
    "npm/",
    "skills/",
    "storage/",
    "config/",
)
ALWAYS_FULL_REPO_FILES = frozenset({
    "vibe/support-email.txt",
    "vibe/message_types.json",
    "vibe/ui_server.py",
    "core/bots.py",
    "Dockerfile",
    "pyproject.toml",
    "uv.lock",
    "main.py",
})

# Shared, bootstrap, routing, test-setup, i18n, theme, style, store, API,
# context, and security/auth/Vault/sandbox directories inside `ui/src/` that
# must NEVER narrow Vitest execution.
ALWAYS_FULL_UI_SRC_PREFIXES = (
    "ui/src/test/",
    "ui/src/tests/",
    "ui/src/__tests__/",
    "ui/src/__mocks__/",
    "ui/src/setup",
    "ui/src/i18n/",
    "ui/src/locales/",
    "ui/src/theme/",
    "ui/src/styles/",
    "ui/src/api/",
    "ui/src/types/",
    "ui/src/context/",
    "ui/src/store/",
    "ui/src/lib/localStore/",
    "ui/src/lib/testing/",
    "ui/src/lib/__fixtures__/",
    "ui/src/vault/",
    "ui/src/auth/",
    "ui/src/security/",
    "ui/src/sandbox/",
    "ui/src/sign-in/",
    "ui/src/features/permissions/",
    "ui/src/desktop/",
    "ui/src/mobile/",
    "ui/src/components/onboarding/",
    "ui/src/components/remoteAccess/",
    "ui/src/components/devices/",
    "ui/src/assets/",
)
ALWAYS_FULL_UI_SRC_FILES = frozenset({
    "ui/src/App.tsx",
    "ui/src/main.tsx",
    "ui/src/routePages.ts",
    "ui/src/index.css",
    "ui/src/storageEnvironment.test.ts",
})

# Security, auth, sign-in/out, pairing/binding, Vault/sandbox/crypto/signing,
# permissions, boot-session, and desktop-bridge filenames under `ui/src/` that
# always fail closed to the full 3-shard Vitest suite.
SENSITIVE_UI_NAME_RE = re.compile(
    r"auth|sign.?in|log.?in|log.?out|sign.?out|admission|onboard|pairing|binding|"
    r"passkey|credential|remote.?access|device.?(?:claim|trust|cutover)|"
    r"access.?token|vault|sandbox|signing|wallet|mnemonic|crypto|otp|"
    r"permission|secret|boot.?session|desktop.?shell|application.?routes",
    re.I,
)

# Repo-wide UI contract/guard Vitest files that scan the entire `ui/src/` tree
# (via `readdirSync` or graph crawl from `src/main.tsx`). Always included when
# any non-test `ui/src/` source file changes. Guarded against drift by
# `tests/test_ci_ui_vitest_tia.py`.
UI_SRC_TREE_GUARD_TESTS: tuple[str, ...] = (
    "scripts/designKitGuard.test.mjs",
    "scripts/travellingTokens.test.mjs",
    "src/components/settings/models/backendCatalog.test.ts",
    "src/components/settings/models/mockDataImportBoundary.test.ts",
    "src/context/workbenchEventOwnership.test.ts",
    "src/desktop/claimRequestPages.test.ts",
    "src/i18n/desktopAccountCopy.test.ts",
    "src/i18n/keyCoverage.test.ts",
    "src/lib/pageWriteHoldInventory.test.ts",
    "src/lib/pwaNavigation.test.ts",
)

# Design-frame & design-kit guard Vitest file(s) that inspect `ui/design/frames/`
# and `ui/design/kit/` (reachability, shipped-vs-approved kit boundaries). Always
# included when any eligible design frame or design kit file changes. Guarded
# against drift by `tests/test_ci_ui_vitest_tia.py`.
UI_DESIGN_GUARD_TESTS: tuple[str, ...] = (
    "scripts/designKitGuard.test.mjs",
)

# Subtree-scanning UI guard tests that walk a specific `ui/src/` directory via
# `readdirSync`. Guarded against drift by `tests/test_ci_ui_vitest_tia.py`.
UI_SUBTREE_GUARD_TESTS: dict[str, tuple[str, ...]] = {
    "src/components/settings/models/": (
        "src/components/settings/models/collectionReadAuthority.test.ts",
        "src/components/settings/models/dialogFields.test.tsx",
        "src/components/settings/models/hopIdentity.test.ts",
        "src/components/settings/models/modelHubStylePolicy.test.ts",
        "src/components/settings/models/regionRead.test.ts",
        "src/components/settings/models/repair.test.ts",
    ),
}

_SCENARIO_UI_TEST_CITE_RE = re.compile(r"ui/[A-Za-z0-9_./-]+\.(?:test|spec)\.(?:c|m)?[jt]sx?")

_REGEX_PREV_KEYWORDS = frozenset({
    "return", "throw", "case", "in", "of", "typeof", "void", "delete",
    "await", "yield", "new", "else", "do", "export", "default",
})
_REGEX_PREV_PUNCTS = frozenset({
    "(", "[", "{", ",", ";", ":", "=", "!", "?", "&", "|", "^", "~", "+", "-", "*", "%", ">",
})
_VITEST_MOCK_METHODS = frozenset({
    "mock", "doMock", "unmock", "doUnmock", "importActual", "importMock", "requireActual",
})


class UiGraphError(ValueError):
    """Raised when the UI dependency graph cannot be proven sound."""


@dataclass(frozen=True)
class UiTiaPlan:
    """Result of UI Vitest test impact analysis."""

    mode: str  # "full" or "selected"
    reason: str
    shards: tuple[int, ...] = UI_FULL_SHARDS
    selected_files: tuple[str, ...] = ()


def is_ui_vitest_path(ui_rel_path: str) -> bool:
    """Return True if a `ui/`-relative path matches Vitest's test discovery rules."""
    if not well_formed(ui_rel_path):
        return False
    parts = PurePosixPath(ui_rel_path).parts
    if not parts or any(part in VITEST_EXCLUDED_DIRS for part in parts[:-1]):
        return False
    return VITEST_FILE_RE.search(parts[-1]) is not None


def is_safe_vitest_cli_filter(ui_rel_path: str) -> bool:
    """Return True if the path can be passed safely as a Vitest positional filter."""
    return is_ui_vitest_path(ui_rel_path) and SAFE_VITEST_FILTER_RE.fullmatch(ui_rel_path) is not None


def _is_protected_ui_src_path(repo_rel_path: str) -> bool:
    if repo_rel_path in ALWAYS_FULL_UI_SRC_FILES or repo_rel_path.startswith(ALWAYS_FULL_UI_SRC_PREFIXES):
        return True
    if "/__fixtures__/" in repo_rel_path:
        return True
    return SENSITIVE_UI_NAME_RE.search(repo_rel_path) is not None


def is_eligible_ui_design_path(repo_rel_path: str) -> bool:
    """Return True if path is an eligible design-frame or design-kit source under `ui/design/`."""
    if not well_formed(repo_rel_path) or not repo_rel_path.startswith("ui/design/"):
        return False
    if repo_rel_path.endswith(".d.ts"):
        return False
    ui_rel = repo_rel_path.removeprefix("ui/")
    if is_ui_vitest_path(ui_rel):
        return False
    if repo_rel_path.startswith("ui/design/frames/") and repo_rel_path.endswith(".design.tsx"):
        return True
    if repo_rel_path.startswith("ui/design/kit/") and repo_rel_path.endswith((".ts", ".tsx")):
        return True
    return False


def discover_ui_vitest_files(ui_root: Path) -> list[str]:
    """Discover all `ui/`-relative Vitest test files matching `ui/vite.config.ts`."""
    if not ui_root.is_dir():
        return []
    discovered: list[str] = []
    stack = [ui_root]
    while stack:
        current = stack.pop()
        for entry in sorted(current.iterdir(), key=lambda p: p.name):
            if entry.is_symlink():
                continue
            if entry.is_dir():
                if entry.name not in VITEST_EXCLUDED_DIRS:
                    stack.append(entry)
                continue
            if not entry.is_file():
                continue
            rel = entry.relative_to(ui_root).as_posix()
            if is_ui_vitest_path(rel):
                discovered.append(rel)
    return sorted(set(discovered))


def _strip_jsonc(text: str) -> str:
    """Strip `//` and `/* ... */` comments and trailing commas from JSONC."""
    out: list[str] = []
    i, n = 0, len(text)
    in_str = False
    while i < n:
        ch = text[i]
        if in_str:
            out.append(ch)
            if ch == "\\" and i + 1 < n:
                out.append(text[i + 1])
                i += 2
                continue
            if ch == '"':
                in_str = False
            i += 1
            continue
        if ch == '"':
            in_str = True
            out.append(ch)
            i += 1
        elif ch == "/" and i + 1 < n and text[i + 1] == "/":
            i += 2
            while i < n and text[i] != "\n":
                i += 1
        elif ch == "/" and i + 1 < n and text[i + 1] == "*":
            end = text.find("*/", i + 2)
            if end == -1:
                raise UiGraphError("Unterminated block comment in tsconfig")
            i = end + 2
        else:
            out.append(ch)
            i += 1
    cleaned = "".join(out)
    # Remove trailing commas before } or ] (outside strings is sufficient here;
    # tsconfig files in this repo use standard JSON keys/paths).
    return re.sub(r",(\s*[}\]])", r"\1", cleaned)


def load_tsconfig_aliases(ui_root: Path) -> list[tuple[str, list[str]]]:
    """Load TypeScript path aliases from `ui/tsconfig.app.json` (and `tsconfig.tests.json`).

    Returns a list of `(prefix, [replacement_prefixes...])` entries derived from
    `compilerOptions.paths`, falling back to `[('@/', ['src/'])]` when no
    tsconfig exists in minimal test repos.
    """
    aliases: dict[str, list[str]] = {}
    found_any_tsconfig = False
    for filename in ("tsconfig.app.json", "tsconfig.tests.json", "tsconfig.json"):
        cfg_path = ui_root / filename
        if not cfg_path.is_file():
            continue
        found_any_tsconfig = True
        try:
            raw = cfg_path.read_text(encoding="utf-8")
            parsed = json.loads(_strip_jsonc(raw))
        except (OSError, UnicodeDecodeError, ValueError) as exc:
            raise UiGraphError(f"Failed to parse {filename}: {exc}") from exc
        if not isinstance(parsed, dict):
            raise UiGraphError(f"Invalid tsconfig object in {filename}")
        compiler_opts = parsed.get("compilerOptions")
        if not isinstance(compiler_opts, dict):
            continue
        paths_map = compiler_opts.get("paths")
        if not isinstance(paths_map, dict):
            continue
        for pattern, targets in paths_map.items():
            if not isinstance(pattern, str) or not isinstance(targets, list):
                continue
            if "*" not in pattern:
                continue
            prefix, suffix = pattern.split("*", 1)
            if suffix:
                continue
            resolved_targets: list[str] = []
            for target in targets:
                if not isinstance(target, str) or "*" not in target:
                    continue
                t_prefix, t_suffix = target.split("*", 1)
                if t_suffix:
                    continue
                norm = t_prefix.lstrip("./")
                if norm and not norm.endswith("/"):
                    norm += "/"
                resolved_targets.append(norm)
            if resolved_targets:
                aliases[prefix] = resolved_targets
    if not aliases and not found_any_tsconfig:
        return [("@/", ["src/"])]
    if "@/" not in aliases:
        # `ui/vite.config.ts` always binds `'@'` -> `./src`.
        aliases["@/"] = ["src/"]
    return sorted(aliases.items(), key=lambda item: -len(item[0]))


_MAX_MODULE_REFS_CACHE_ENTRIES = 4096
_MODULE_REFS_CACHE: OrderedDict[bytes, tuple[frozenset[str], tuple[str, ...], tuple[str, ...]]] = OrderedDict()


def _tokenize_js(source: str) -> list[tuple[str, str]]:
    """Lex TS/TSX/JS/JSX source into tokens while skipping comments and regexes.

    Raises `UiGraphError` on unterminated block comments or template literals so
    callers fail closed.
    """
    tokens: list[tuple[str, str]] = []
    n = len(source)

    def can_start_regex() -> bool:
        if not tokens:
            return True
        kind, val = tokens[-1]
        if kind == "punct":
            return val in _REGEX_PREV_PUNCTS
        if kind == "ident":
            return val in _REGEX_PREV_KEYWORDS
        return False

    def lex_until(i: int, stop_on_rbrace: bool) -> int:
        brace_depth = 0
        while i < n:
            ch = source[i]
            if ch in " \t\r\n\f\v":
                i += 1
                continue
            if ch == "/" and i + 1 < n:
                nxt = source[i + 1]
                if nxt == "/":
                    i += 2
                    while i < n and source[i] != "\n":
                        i += 1
                    continue
                if nxt == "*":
                    end = source.find("*/", i + 2)
                    if end == -1:
                        raise UiGraphError("Unterminated block comment")
                    i = end + 2
                    continue
                if can_start_regex():
                    j = i + 1
                    in_class = False
                    closed = False
                    while j < n and source[j] != "\n":
                        rc = source[j]
                        if rc == "\\" and j + 1 < n and source[j + 1] != "\n":
                            j += 2
                            continue
                        if rc == "[":
                            in_class = True
                        elif rc == "]":
                            in_class = False
                        elif rc == "/" and not in_class:
                            closed = True
                            j += 1
                            while j < n and source[j].isalpha():
                                j += 1
                            break
                        j += 1
                    if closed:
                        tokens.append(("regex", source[i:j]))
                        i = j
                        continue
            if ch in ("'", '"'):
                quote = ch
                j = i + 1
                buf: list[str] = []
                closed = False
                while j < n and source[j] != "\n":
                    sc = source[j]
                    if sc == "\\" and j + 1 < n:
                        if source[j + 1] == "\n":
                            j += 2
                            continue
                        buf.append(source[j + 1])
                        j += 2
                        continue
                    if sc == quote:
                        closed = True
                        j += 1
                        break
                    buf.append(sc)
                    j += 1
                if closed:
                    tokens.append(("str", "".join(buf)))
                    i = j
                else:
                    # Unclosed quote on this line (e.g. apostrophe in JSX text).
                    i += 1
                continue
            if ch == "`":
                i = lex_template(i)
                continue
            if ch.isalpha() or ch in "_$":
                j = i + 1
                while j < n and (source[j].isalnum() or source[j] in "_$"):
                    j += 1
                tokens.append(("ident", source[i:j]))
                i = j
                continue
            if ch.isdigit():
                j = i + 1
                while j < n and (source[j].isalnum() or source[j] in "._"):
                    j += 1
                tokens.append(("num", source[i:j]))
                i = j
                continue
            if stop_on_rbrace:
                if ch == "{":
                    brace_depth += 1
                elif ch == "}":
                    if brace_depth == 0:
                        return i + 1
                    brace_depth -= 1
            tokens.append(("punct", ch))
            i += 1
        if stop_on_rbrace:
            raise UiGraphError("Unterminated template expression")
        return i

    def lex_template(start: int) -> int:
        j = start + 1
        chars: list[str] = []
        has_expr = False
        tok_idx = len(tokens)
        tokens.append(("str", ""))
        while j < n:
            c = source[j]
            if c == "\\" and j + 1 < n:
                chars.append(source[j + 1])
                j += 2
                continue
            if c == "`":
                tokens[tok_idx] = ("tpl_dynamic" if has_expr else "str", "".join(chars))
                return j + 1
            if c == "$" and j + 1 < n and source[j + 1] == "{":
                has_expr = True
                tokens.append(("punct", ";"))
                j = lex_until(j + 2, stop_on_rbrace=True)
                tokens.append(("punct", ";"))
                continue
            chars.append(c)
            j += 1
        raise UiGraphError("Unterminated template literal")

    lex_until(0, stop_on_rbrace=False)
    return tokens


def _extract_module_references_from_source(source: str) -> tuple[set[str], list[str], tuple[str, ...]]:
    """Content-addressed wrapper around `_tokenize_js` + `_extract_module_references`."""
    cache_key = hashlib.blake2b(source.encode("utf-8"), digest_size=16).digest()
    cached = _MODULE_REFS_CACHE.get(cache_key)
    if cached is not None:
        _MODULE_REFS_CACHE.move_to_end(cache_key)
        return set(cached[0]), list(cached[1]), cached[2]
    tokens = _tokenize_js(source)
    specifiers, dynamic_reasons = _extract_module_references(tokens)
    file_ref_strs = tuple(tv for tk, tv in tokens if tk == "str" and tv.endswith(FILE_REF_SUFFIXES))
    _MODULE_REFS_CACHE[cache_key] = (frozenset(specifiers), tuple(dynamic_reasons), file_ref_strs)
    _MODULE_REFS_CACHE.move_to_end(cache_key)
    while len(_MODULE_REFS_CACHE) > _MAX_MODULE_REFS_CACHE_ENTRIES:
        _MODULE_REFS_CACHE.popitem(last=False)
    return specifiers, dynamic_reasons, file_ref_strs


#: Pictures and data taken by their address. No code comes in by them, and a change of any asset runs everything anyway.
_ASSET_GLOB = re.compile(r"(?:\.\./)+assets/(?:[\w-]+/)*\*\.(?:webp|png|svg|json)")


def _is_node_modules_only_glob(tokens: list[tuple[str, str]], lparen_idx: int) -> bool:
    """Return True iff `import.meta.glob(...)` only globs `/node_modules/...` literals, or files of `assets/`."""
    n = len(tokens)
    j = lparen_idx + 1
    if j >= n:
        return False
    # Single string literal: import.meta.glob('/node_modules/...')
    if tokens[j][0] == "str":
        if j + 1 < n and tokens[j + 1] in (("punct", ")"), ("punct", ",")):
            return (tokens[j][1].startswith(("/node_modules/", "!/node_modules/", "!**/"))
                    or _ASSET_GLOB.fullmatch(tokens[j][1]) is not None)
        return False
    # Array of string literals: import.meta.glob(['/node_modules/...', '!**/...'])
    if tokens[j] == ("punct", "["):
        j += 1
        seen_any = False
        while j < n and tokens[j] != ("punct", "]"):
            if tokens[j] == ("punct", ","):
                j += 1
                continue
            if tokens[j][0] != "str":
                return False
            pattern = tokens[j][1]
            if not (pattern.startswith("/node_modules/") or pattern.startswith("!")):
                return False
            seen_any = True
            j += 1
        return seen_any and j < n and tokens[j] == ("punct", "]")
    return False


def _extract_module_references(tokens: list[tuple[str, str]]) -> tuple[set[str], list[str]]:
    """Extract static module specifiers and any computed/dynamic import reasons."""
    specifiers: set[str] = set()
    dynamic_reasons: list[str] = []
    n = len(tokens)
    i = 0
    while i < n:
        kind, val = tokens[i]
        prev = tokens[i - 1] if i > 0 else None

        # Static/dynamic `import` and `import.meta.glob`
        if kind == "ident" and val == "import" and prev != ("punct", "."):
            if i + 1 < n:
                nk, nv = tokens[i + 1]
                # `import.meta.glob<...>(...)`
                if (
                    (nk, nv) == ("punct", ".")
                    and i + 4 < n
                    and tokens[i + 2] == ("ident", "meta")
                    and tokens[i + 3] == ("punct", ".")
                    and tokens[i + 4] == ("ident", "glob")
                ):
                    j = i + 5
                    if j < n and tokens[j] == ("punct", "<"):
                        angle_depth = 1
                        j += 1
                        while j < n and angle_depth > 0:
                            if tokens[j] == ("punct", "<"):
                                angle_depth += 1
                            elif tokens[j] == ("punct", ">"):
                                angle_depth -= 1
                            j += 1
                    if j < n and tokens[j] == ("punct", "("):
                        if not _is_node_modules_only_glob(tokens, j):
                            dynamic_reasons.append("import.meta.glob")
                    else:
                        dynamic_reasons.append("import.meta.glob")
                    i = j + 1
                    continue
                # Dynamic `import(...)`
                if (nk, nv) == ("punct", "("):
                    if (
                        i + 3 < n
                        and tokens[i + 2][0] == "str"
                        and tokens[i + 3] in (("punct", ")"), ("punct", ","))
                    ):
                        specifiers.add(tokens[i + 2][1])
                    else:
                        snippet = " ".join(v for _, v in tokens[i : min(n, i + 6)])
                        dynamic_reasons.append(f"computed dynamic import: {snippet}")
                    i += 2
                    continue
                # Side-effect `import 'specifier'`
                if nk == "str":
                    specifiers.add(nv)
                    i += 2
                    continue
                # Static `import ... from 'specifier'`
                if nk == "ident" or (nk == "punct" and nv in ("*", "{")):
                    j = i + 1
                    brace_depth = 0
                    while j < n:
                        jk, jv = tokens[j]
                        if (jk, jv) == ("punct", "{"):
                            brace_depth += 1
                        elif (jk, jv) == ("punct", "}"):
                            brace_depth = max(0, brace_depth - 1)
                        elif brace_depth == 0:
                            if (jk, jv) == ("punct", ";"):
                                break
                            if (jk, jv) == ("ident", "from") and j + 1 < n and tokens[j + 1][0] == "str":
                                specifiers.add(tokens[j + 1][1])
                                i = j + 1
                                break
                            if (jk, jv) in (("ident", "import"), ("ident", "export")):
                                break
                        j += 1
            i += 1
            continue

        # Static re-export `export ... from 'specifier'`
        if kind == "ident" and val == "export" and prev != ("punct", "."):
            j = i + 1
            if j < n and tokens[j] == ("ident", "type"):
                j += 1
            if j < n and tokens[j] == ("punct", "*"):
                j += 1
                if j + 1 < n and tokens[j] == ("ident", "as") and tokens[j + 1][0] == "ident":
                    j += 2
                if j + 1 < n and tokens[j] == ("ident", "from") and tokens[j + 1][0] == "str":
                    specifiers.add(tokens[j + 1][1])
                    i = j + 2
                    continue
            elif j < n and tokens[j] == ("punct", "{"):
                brace_depth = 1
                j += 1
                while j < n and brace_depth > 0:
                    if tokens[j] == ("punct", "{"):
                        brace_depth += 1
                    elif tokens[j] == ("punct", "}"):
                        brace_depth -= 1
                    j += 1
                if j + 1 < n and tokens[j] == ("ident", "from") and tokens[j + 1][0] == "str":
                    specifiers.add(tokens[j + 1][1])
                    i = j + 2
                    continue
            i += 1
            continue

        # CommonJS `require(...)`
        if kind == "ident" and val == "require" and prev not in (("punct", "."), ("ident", "function")):
            if i + 1 < n and tokens[i + 1] == ("punct", "("):
                if i + 3 < n and tokens[i + 2][0] == "str" and tokens[i + 3] == ("punct", ")"):
                    specifiers.add(tokens[i + 2][1])
                else:
                    snippet = " ".join(v for _, v in tokens[i : min(n, i + 6)])
                    dynamic_reasons.append(f"computed dynamic require: {snippet}")
                i += 2
                continue

        # Vitest/Jest mock & module helpers (`vi.mock`, `vi.doMock`, `vi.importActual`, ...)
        if kind == "ident" and val in ("vi", "jest") and prev != ("punct", "."):
            if (
                i + 2 < n
                and tokens[i + 1] == ("punct", ".")
                and tokens[i + 2][0] == "ident"
                and tokens[i + 2][1] in _VITEST_MOCK_METHODS
            ):
                j = i + 3
                if j < n and tokens[j] == ("punct", "<"):
                    angle_depth = 1
                    j += 1
                    while j < n and angle_depth > 0:
                        if tokens[j] == ("punct", "<"):
                            angle_depth += 1
                        elif tokens[j] == ("punct", ">"):
                            angle_depth -= 1
                        j += 1
                if j < n and tokens[j] == ("punct", "("):
                    if (
                        j + 2 < n
                        and tokens[j + 1][0] == "str"
                        and tokens[j + 2] in (("punct", ")"), ("punct", ","))
                    ):
                        specifiers.add(tokens[j + 1][1])
                    else:
                        snippet = " ".join(v for _, v in tokens[i : min(n, j + 5)])
                        dynamic_reasons.append(f"computed dynamic mock: {snippet}")
        i += 1
    return specifiers, dynamic_reasons


def _specifier_candidates(
    importer_ui_rel: str,
    specifier: str,
    aliases: list[tuple[str, list[str]]],
) -> list[str]:
    clean = specifier.split("?", 1)[0].split("#", 1)[0]
    candidates: list[str] = []
    if clean.startswith("."):
        imp_dir = posixpath.dirname(importer_ui_rel)
        cand = posixpath.normpath(f"{imp_dir}/{clean}" if imp_dir else clean)
        if not cand.startswith(".."):
            candidates.append(cand)
    else:
        for prefix, targets in aliases:
            if clean.startswith(prefix):
                rest = clean[len(prefix):]
                for target_prefix in targets:
                    cand = posixpath.normpath(f"{target_prefix}{rest}")
                    if not cand.startswith(".."):
                        candidates.append(cand)
                break
        if clean == "design" or clean.startswith("design/"):
            candidates.append(posixpath.normpath(clean))
    return candidates


def _specifier_targets_design(
    importer_ui_rel: str,
    specifier: str,
    aliases: list[tuple[str, list[str]]],
    *,
    frames_or_kit_only: bool = False,
) -> bool:
    """Return True if a module specifier resolves into `ui/design/` (or frames/kit)."""
    for cand in _specifier_candidates(importer_ui_rel, specifier, aliases):
        if frames_or_kit_only:
            if cand in ("design/frames", "design/kit") or cand.startswith(("design/frames/", "design/kit/")):
                return True
        else:
            if cand == "design" or cand.startswith("design/"):
                return True
    return False


def _resolve_specifier(
    importer_ui_rel: str,
    specifier: str,
    all_targets: set[str],
    aliases: list[tuple[str, list[str]]],
) -> str | None:
    candidates = _specifier_candidates(importer_ui_rel, specifier, aliases)
    for cand_base in candidates:
        if cand_base in all_targets:
            return cand_base
        for ext, alts in ESM_REMAP.items():
            if cand_base.endswith(ext):
                stem = cand_base[: -len(ext)]
                for alt in alts:
                    if stem + alt in all_targets:
                        return stem + alt
        for ext in RESOLVE_EXTS:
            if cand_base + ext in all_targets:
                return cand_base + ext
        for ext in RESOLVE_EXTS:
            if f"{cand_base}/index{ext}" in all_targets:
                return f"{cand_base}/index{ext}"
    return None


def _collect_ui_graph_files(
    ui_root: Path,
    discovered_tests: set[str],
) -> tuple[set[str], list[str]]:
    """Collect tracked `ui/` files and JS/TS code files to parse for the graph."""
    all_files: set[str] = set()
    code_files: list[str] = []
    scan_roots = ("src", "scripts")
    for sub in scan_roots:
        base = ui_root / sub
        if not base.is_dir():
            continue
        stack = [base]
        while stack:
            current = stack.pop()
            for entry in sorted(current.iterdir(), key=lambda p: p.name):
                if entry.is_symlink():
                    raise UiGraphError(f"Symlink encountered in UI graph: {entry.relative_to(ui_root).as_posix()}")
                if entry.is_dir():
                    if entry.name not in VITEST_EXCLUDED_DIRS:
                        stack.append(entry)
                    continue
                if not entry.is_file():
                    continue
                rel = entry.relative_to(ui_root).as_posix()
                all_files.add(rel)
                if entry.suffix in JS_TS_EXTS:
                    code_files.append(rel)
    # Also include any discovered Vitest tests outside `src/` and `scripts/`
    # (e.g. `design/export/DesignFrame.test.tsx`) and their directory siblings.
    extra_dirs: set[Path] = set()
    for test_rel in sorted(discovered_tests):
        if test_rel not in all_files:
            test_path = ui_root / test_rel
            if test_path.is_symlink():
                raise UiGraphError(f"Symlink test file encountered: {test_rel}")
            if test_path.is_file():
                extra_dirs.add(test_path.parent)
    for extra_dir in sorted(extra_dirs):
        for entry in sorted(extra_dir.iterdir(), key=lambda p: p.name):
            if entry.is_symlink():
                raise UiGraphError(f"Symlink encountered in UI graph: {entry.relative_to(ui_root).as_posix()}")
            if not entry.is_file():
                continue
            rel = entry.relative_to(ui_root).as_posix()
            if rel not in all_files:
                all_files.add(rel)
                if entry.suffix in JS_TS_EXTS:
                    code_files.append(rel)
    return all_files, sorted(set(code_files))


def build_ui_reverse_dependency_graph(
    ui_root: Path,
    *,
    discovered_tests: set[str] | None = None,
    extra_target_files: tuple[str, ...] = (),
    verify_no_src_design_imports: bool = False,
) -> dict[str, set[str]]:
    """Build `{target_ui_rel: {dependent_ui_rel, ...}}` for `ui/`.

    Raises `UiGraphError` or `OSError` on unreadable/unparseable files, symlinks,
    computed dynamic imports/mocks, or (when `verify_no_src_design_imports=True`)
    any `ui/src/**` or non-guard Vitest reference into `ui/design/**` so callers
    fail closed to the full suite.
    """
    tests_set = discovered_tests if discovered_tests is not None else set(discover_ui_vitest_files(ui_root))
    aliases = load_tsconfig_aliases(ui_root)
    all_files, code_files = _collect_ui_graph_files(ui_root, tests_set)
    all_targets = all_files | set(extra_target_files)
    design_guards = set(UI_DESIGN_GUARD_TESTS)

    reverse: dict[str, set[str]] = {}
    for rel in code_files:
        try:
            source = (ui_root / rel).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            raise UiGraphError(f"Could not read {rel}: {exc}") from exc
        specifiers, dynamic_reasons, file_ref_strs = _extract_module_references_from_source(source)
        if dynamic_reasons:
            raise UiGraphError(f"{rel} contains {dynamic_reasons[0]}")

        check_design_all = verify_no_src_design_imports and (
            rel.startswith("src/") or (rel in tests_set and not rel.startswith("design/") and rel not in design_guards)
        )
        check_design_frames_kit = verify_no_src_design_imports and rel.startswith("design/")

        deps: set[str] = set()
        for spec in specifiers:
            if check_design_all and _specifier_targets_design(rel, spec, aliases):
                raise UiGraphError(f"{rel} imports ui/design/ via {spec!r}")
            if check_design_frames_kit and _specifier_targets_design(rel, spec, aliases, frames_or_kit_only=True):
                raise UiGraphError(f"{rel} imports ui/design/frames or kit via {spec!r}")
            target = _resolve_specifier(rel, spec, all_targets, aliases)
            if target is not None:
                deps.add(target)

        # Resolve string-literal file references in Vitest tests (e.g.
        # `readFileSync(join(__dirname, 'Foo.tsx'))` or `new URL('./Foo.tsx', import.meta.url)`).
        if rel in tests_set:
            imp_dir = posixpath.dirname(rel)
            for tv in file_ref_strs:
                candidates = [tv]
                if imp_dir:
                    candidates.append(posixpath.normpath(f"{imp_dir}/{tv}"))
                for prefix, targets in aliases:
                    if tv.startswith(prefix):
                        rest = tv[len(prefix):]
                        for target_prefix in targets:
                            candidates.append(posixpath.normpath(f"{target_prefix}{rest}"))
                        break
                for cand in candidates:
                    if check_design_all and (cand == "design" or cand.startswith("design/")):
                        raise UiGraphError(f"{rel} references ui/design/ file {tv!r}")
                    if check_design_frames_kit and (
                        cand in ("design/frames", "design/kit")
                        or cand.startswith(("design/frames/", "design/kit/"))
                    ):
                        raise UiGraphError(f"{rel} references ui/design/frames or kit file {tv!r}")
                    if cand in all_targets:
                        deps.add(cand)

        deps.discard(rel)
        for target in deps:
            reverse.setdefault(target, set()).add(rel)
    return reverse


def _scenario_cited_ui_test_files(repo_root: Path) -> set[str]:
    scenarios_dir = repo_root / "tests" / "scenarios"
    if not scenarios_dir.is_dir():
        return set()
    cited: set[str] = set()
    catalogs = [scenarios_dir / "INDEX.yaml", *sorted(scenarios_dir.glob("*/catalog.yaml"))]
    for catalog in catalogs:
        if not catalog.is_file():
            continue
        try:
            text = catalog.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        for match in _SCENARIO_UI_TEST_CITE_RE.findall(text):
            cited.add(match)
    return cited


def _is_ui_independent_non_ui_path(path: str) -> bool:
    """Return True if a non-`ui/` path is proven irrelevant to UI Vitest."""
    if _is_shared_or_uncertain_for_linux(path):
        return False
    if _needs_ui_jobs(path):
        return False
    if path in ALWAYS_FULL_REPO_FILES or path.startswith(ALWAYS_FULL_REPO_PREFIXES):
        return False
    if narrative_path(path):
        return True
    if path.startswith(("core/", "modules/", "vibe/", "tests/")) and path.endswith(".py"):
        return True
    return False


def select_ui_vitest_tests(
    *,
    mode: str,
    portfolio: bool,
    ui_tests_job_route: str,
    scope: Scope | None,
    repo_root: Path,
) -> UiTiaPlan:
    """Compute a sound, fail-closed UI Vitest selection plan."""
    if mode != "PR":
        return UiTiaPlan("full", f"mode={mode} always runs full UI Vitest suite")
    if not portfolio:
        return UiTiaPlan("full", "FAST_PR_ENABLED is not active")
    if ui_tests_job_route != "run":
        return UiTiaPlan("full", "ui-tests is not dispatched")
    if scope is None or not scope.routable:
        return UiTiaPlan("full", "diff classification is not routable")
    paths = scope.verified_paths or scope.paths
    if not paths:
        return UiTiaPlan("full", "no verified changed paths")
    if scope.platform_reason.startswith("added name "):
        return UiTiaPlan("full", f"non-portable added filename ({scope.platform_reason})")

    changed_ui_tests: list[str] = []
    deleted_ui_tests: list[str] = []
    changed_ui_sources: list[str] = []
    changed_ui_design: list[str] = []

    for path in paths:
        if not well_formed(path):
            return UiTiaPlan("full", f"malformed path: {path!r}")
        disk_path = repo_root / path
        if disk_path.is_symlink():
            return UiTiaPlan("full", f"symlink path requires full suite: {path}")

        if not path.startswith("ui/"):
            if _is_ui_independent_non_ui_path(path):
                continue
            return UiTiaPlan("full", f"shared/external path requires full UI suite: {path}")

        if not path.startswith("ui/src/"):
            if is_eligible_ui_design_path(path):
                if disk_path.exists() and not disk_path.is_file():
                    return UiTiaPlan("full", f"non-file UI design path requires full suite: {path}")
                changed_ui_design.append(path.removeprefix("ui/"))
                continue
            return UiTiaPlan("full", f"non-src UI path requires full suite: {path}")
        if _is_protected_ui_src_path(path):
            return UiTiaPlan("full", f"shared/security/bootstrap UI path requires full suite: {path}")
        if path.endswith(".d.ts") or not path.endswith(JS_TS_EXTS):
            return UiTiaPlan("full", f"non-JS/TS UI asset/style/type file requires full suite: {path}")

        ui_rel = path.removeprefix("ui/")
        if is_ui_vitest_path(ui_rel):
            if not disk_path.exists():
                deleted_ui_tests.append(ui_rel)
            elif not disk_path.is_file():
                return UiTiaPlan("full", f"non-file UI test path requires full suite: {path}")
            else:
                changed_ui_tests.append(ui_rel)
        else:
            if not disk_path.is_file():
                return UiTiaPlan("full", f"deleted/renamed non-test UI source file requires full suite: {path}")
            changed_ui_sources.append(ui_rel)

    if not (changed_ui_tests or deleted_ui_tests or changed_ui_sources or changed_ui_design):
        return UiTiaPlan("full", "no TIA-eligible UI paths found")

    ui_root = repo_root / "ui"
    if not ui_root.is_dir():
        return UiTiaPlan("full", "ui/ directory missing; failing closed to full suite")
    discovered = discover_ui_vitest_files(ui_root)
    discovered_set = set(discovered)
    if not discovered_set:
        return UiTiaPlan("full", "no Vitest files discovered; failing closed to full suite")

    try:
        reverse = build_ui_reverse_dependency_graph(
            ui_root,
            discovered_tests=discovered_set,
            extra_target_files=(*deleted_ui_tests, *changed_ui_design),
            verify_no_src_design_imports=bool(changed_ui_design),
        )
    except (OSError, UiGraphError, ValueError) as exc:
        return UiTiaPlan("full", f"UI dependency graph failed ({exc}); failing closed")

    if changed_ui_design:
        design_guards = set(UI_DESIGN_GUARD_TESTS)
        for design_rel in changed_ui_design:
            importers = reverse.get(design_rel, set()) - design_guards
            if importers:
                return UiTiaPlan(
                    "full",
                    f"design path {design_rel} has reverse importer(s) ({sorted(importers)[0]}); failing closed",
                )

    if deleted_ui_tests:
        scenario_cited = _scenario_cited_ui_test_files(repo_root)
        for deleted in deleted_ui_tests:
            importers = reverse.get(deleted)
            if importers:
                return UiTiaPlan(
                    "full",
                    f"deleted UI test {deleted} has {len(importers)} reverse reference(s); failing closed",
                )
            if f"ui/{deleted}" in scenario_cited:
                return UiTiaPlan(
                    "full",
                    f"deleted UI test ui/{deleted} is cited in scenario catalog; failing closed",
                )

    seeds = [*changed_ui_tests, *changed_ui_sources]
    visited: set[str] = set(seeds)
    queue: deque[str] = deque(seeds)
    while queue:
        current = queue.popleft()
        for dependent in reverse.get(current, ()):
            if dependent not in visited:
                visited.add(dependent)
                queue.append(dependent)

    selected = {f for f in visited if f in discovered_set}

    if changed_ui_sources:
        for guard in UI_SRC_TREE_GUARD_TESTS:
            if guard in discovered_set:
                selected.add(guard)
        for prefix, guards in UI_SUBTREE_GUARD_TESTS.items():
            if any(src.startswith(prefix) for src in changed_ui_sources):
                for guard in guards:
                    if guard in discovered_set:
                        selected.add(guard)

    if changed_ui_design:
        for guard in UI_DESIGN_GUARD_TESTS:
            if guard in discovered_set:
                selected.add(guard)

    selected_list = sorted(f for f in selected if f in discovered_set)
    if not selected_list:
        return UiTiaPlan("full", "UI TIA selected 0 Vitest files; failing closed to full suite")
    if len(selected_list) > MAX_UI_SELECTED_FILES:
        return UiTiaPlan(
            "full",
            f"UI TIA selected {len(selected_list)} files (> {MAX_UI_SELECTED_FILES}); using full 3 shards",
        )
    unsafe_filters = [f for f in selected_list if not is_safe_vitest_cli_filter(f)]
    if unsafe_filters:
        return UiTiaPlan(
            "full",
            f"UI TIA selected path with unsafe Vitest CLI filter characters ({unsafe_filters[0]}); failing closed",
        )

    categories: list[str] = []
    if changed_ui_tests or deleted_ui_tests:
        categories.append("ui-tests")
    if changed_ui_sources:
        categories.append("leaf-ui-src")
    if changed_ui_design:
        categories.append("design-frames")
    category_label = "+".join(categories)
    return UiTiaPlan(
        mode="selected",
        reason=(
            f"selected {len(selected_list)}/{len(discovered)} Vitest file(s) "
            f"on 1 runner for {category_label} PR"
        ),
        shards=UI_SELECTED_SHARDS,
        selected_files=tuple(selected_list),
    )
